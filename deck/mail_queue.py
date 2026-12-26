"""SQLite 群发队列。每次短事务认领一个地址，HTTP 在事务外，重试沿用原请求与幂等键。"""
import json
import threading
import time
import uuid

from . import db, mailer


class Busy(Exception):
    pass


def enqueue(admin_id, subject, body, user_ids):
    job_id = uuid.uuid4().hex
    payload = json.dumps(mailer.admin_payload(subject, body), ensure_ascii=False)
    wanted = None if user_ids is None else set(user_ids)
    with db.cursor() as c:
        c.execute('BEGIN IMMEDIATE')
        if c.execute('SELECT 1 FROM mail_jobs WHERE payload IS NOT NULL').fetchone():
            raise Busy('上一封群发还在发送，请稍等')
        skipped, items = [], []
        for row in c.execute('SELECT u.id,u.name,e.id AS eid FROM users u '
                             'LEFT JOIN user_emails e ON e.user_id=u.id ORDER BY u.id,e.id'):
            if wanted is not None and row['id'] not in wanted:
                continue
            if row['eid'] is None:
                skipped.append({'id': row['id'], 'name': row['name']})
            else:
                items.append((job_id, row['eid'], row['id']))
        if not items:
            raise ValueError('所选用户都没有绑定邮箱，发不了' if skipped else '指定的用户不存在')
        now = time.time()
        c.execute('DELETE FROM mail_jobs WHERE payload IS NULL AND created < ?', (now - 7*86400,))
        c.execute('INSERT INTO mail_jobs(id,admin_id,created,subject,payload,skipped) '
                  'VALUES (?,?,?,?,?,?)', (job_id, admin_id, now, subject, payload, json.dumps(skipped)))
        c.executemany('INSERT INTO mail_items(job_id,email_id,user_id) VALUES (?,?,?)', items)
    return status(job_id)


def status(job_id=None):
    with db.cursor() as c:
        c.execute('BEGIN')
        job = (c.execute('SELECT * FROM mail_jobs WHERE id=?', (job_id,)) if job_id else
               c.execute('SELECT * FROM mail_jobs ORDER BY rowid DESC LIMIT 1')).fetchone()
        if not job:
            return None
        counts = dict(c.execute('SELECT state,count(*) FROM mail_items WHERE job_id=? GROUP BY state',
                                (job['id'],)).fetchall())
        errors = [dict(row) for row in c.execute(
            "SELECT i.user_id,u.name,coalesce(e.email,'已删除') AS email,i.error FROM mail_items i "
            "LEFT JOIN users u ON i.user_id=u.id LEFT JOIN user_emails e ON e.id=i.email_id "
            "WHERE i.job_id=? AND i.state='failed' LIMIT 50", (job['id'],))]
    skipped = json.loads(job['skipped'])
    failed = counts.get('failed', 0)
    return dict(ok=True, job_id=job['id'], subject=job['subject'], recipients=sum(counts.values()),
                state='running' if counts.get('pending') else 'done', sent=counts.get('sent', 0),
                removed=counts.get('removed', 0), failed=failed, skipped=len(skipped),
                skipped_users=skipped, errors=errors, truncated_errors=failed-len(errors))


def _claim(now):
    with db.cursor() as c:
        c.execute('BEGIN IMMEDIATE')
        row = c.execute(
            "SELECT i.*,j.payload FROM mail_items i JOIN mail_jobs j ON j.id=i.job_id "
            "WHERE i.state='pending' AND i.due<=? ORDER BY i.due,i.rowid LIMIT 1", (now,)
        ).fetchone()
        if not row:
            return None
        c.execute('UPDATE mail_items SET attempts=attempts+1,first_try=coalesce(first_try,?),due=? '
                  'WHERE job_id=? AND email_id=?', (now, now+90, row['job_id'], row['email_id']))
        return row


def run_once(now=None):
    now = time.time() if now is None else now
    row = _claim(now)
    if not row:
        return False
    job, eid, attempt = row['job_id'], row['email_id'], row['attempts'] + 1
    state, error, due = 'sent', '', 0
    if attempt > 3 or (row['first_try'] is not None and now-row['first_try'] >= 23*3600):
        state, error = 'failed', '上次投递结果不确定，请人工核对'
    else:
        try:
            payload = json.loads(row['payload'])
            with db.cursor() as c:
                address = c.execute('SELECT email FROM user_emails WHERE id=? AND user_id=?',
                                    (eid, row['user_id'])).fetchone()
            if not address:
                state = 'removed'
            else:
                payload['to'] = [address['email']]
                mailer.deliver(payload, idempotency_key=f'campaign/{job}/{eid}')
        except mailer.MailError as exc:
            state, error = 'failed', str(exc)
            if isinstance(exc, mailer.TemporaryMailError) and attempt < 3:
                state, due = 'pending', now + (30 if attempt == 1 else 120)
        except Exception as exc:
            state, error = 'failed', '发送异常：' + type(exc).__name__
    with db.cursor() as c:
        c.execute('BEGIN IMMEDIATE')
        c.execute("UPDATE mail_items SET state=?,error=?,due=? WHERE job_id=? AND email_id=? "
                  "AND attempts=? AND state='pending'", (state, error, due, job, eid, attempt))
        c.execute("UPDATE mail_jobs SET payload=NULL WHERE id=? AND NOT EXISTS "
                  "(SELECT 1 FROM mail_items WHERE job_id=? AND state='pending')", (job, job))
    return True


def start():
    stop = threading.Event()

    def worker():
        while not stop.is_set():
            try:
                stop.wait(0.6 if run_once() else 2)
            except Exception as exc:
                print('[mail] 队列暂时不可用:', type(exc).__name__, flush=True)
                stop.wait(5)

    thread = threading.Thread(target=worker, name='mail-queue', daemon=True)
    thread.start()

    def shutdown():
        stop.set()
        thread.join(timeout=17)

    return shutdown
