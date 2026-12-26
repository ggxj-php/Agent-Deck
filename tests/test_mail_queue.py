import time
from types import SimpleNamespace

import pytest

from deck import auth, db, mailer


@pytest.fixture
def queue(monkeypatch, tmp_path):
    monkeypatch.setattr(db, 'DB_PATH', str(tmp_path / 'queue.db'))
    monkeypatch.setattr(db, '_ready', False)
    monkeypatch.setenv('TAFFY_EMAIL_SINK_DIR', str(tmp_path / 'sink'))
    db.init()
    from deck import mail_queue
    return mail_queue


def enqueue(q, count):
    for i in range((count+9)//10):
        user, err = auth.create_user(f'user{i}', 'password123')
        assert not err
        for n in range(i*10, min(count, i*10+10)):
            assert auth.add_email(user['id'], f'x{n}@example.com')[0]
    return q.enqueue(1, 'subject', 'body', None)


def test_large_job(queue):
    assert enqueue(queue, 201)['recipients'] == 201
    with pytest.raises(queue.Busy):
        queue.enqueue(1, 'duplicate', 'body', None)


def test_resume(queue, tmp_path):
    job = enqueue(queue, 3)['job_id']
    assert queue.run_once()
    now = time.time()
    assert queue._claim(now)
    with db.cursor() as c:
        c.execute("DELETE FROM user_emails WHERE email='x2@example.com'")
    db.init()
    assert queue.run_once(now + 120)
    assert queue.run_once(now + 121)
    assert not queue.run_once(now + 122)
    data = queue.status(job)
    assert data['sent'] == 2 and data['removed'] == 1 and data['state'] == 'done'
    assert len(list((tmp_path/'sink').glob('*.json'))) == 2
    with db.cursor() as c:
        assert not c.execute('SELECT payload FROM mail_jobs').fetchone()[0]


@pytest.mark.parametrize('code,attempts', [(429, 3), (503, 3), (400, 1), (200, 1)])
def test_retry(queue, monkeypatch, code, attempts):
    job = enqueue(queue, 1)['job_id']
    calls = []

    def send(url, headers, json, timeout):
        calls.append((headers['Idempotency-Key'], json))
        return SimpleNamespace(ok=code == 200, status_code=code, json=lambda: {'id':'test'})

    monkeypatch.delenv('TAFFY_EMAIL_SINK_DIR')
    monkeypatch.setenv('RESEND_API_KEY', 'test')
    monkeypatch.setattr(mailer.requests, 'post', send)
    now = time.time()
    for i in range(4):
        queue.run_once(now + i*180)
    assert len(calls) == attempts and all(c == calls[0] for c in calls)
    assert queue.status(job)['failed'] == int(code != 200)
    assert queue.status(job)['state'] == 'done'


def test_stale_claim(queue, tmp_path):
    job = enqueue(queue, 1)['job_id']
    now = time.time()
    assert queue._claim(now)
    queue.run_once(now + 86401)
    assert queue.status(job)['failed'] == 1
    assert not list((tmp_path/'sink').glob('*.json'))


def test_deleted_after_claim(queue, monkeypatch, tmp_path):
    job = enqueue(queue, 1)['job_id']
    claim = queue._claim

    def claim_then_delete(now):
        row = claim(now)
        with db.cursor() as c:
            c.execute('DELETE FROM user_emails WHERE id=?', (row['email_id'],))
        return row

    monkeypatch.setattr(queue, '_claim', claim_then_delete)
    assert queue.run_once()
    assert queue.status(job)['removed'] == 1
    assert not list((tmp_path/'sink').glob('*.json'))
