"""成长记忆与旧记忆共用私有库，生命周期操作在同一事务中完成。"""

import datetime as dt
import re
import secrets
import time

from . import memory, memory_trace

BJ = dt.timezone(dt.timedelta(hours=8))
SCHEMA = """
CREATE TABLE IF NOT EXISTS growth_state(
 owner INTEGER PRIMARY KEY REFERENCES memory_owners(owner) ON DELETE CASCADE,
 epoch TEXT NOT NULL, review TEXT NOT NULL DEFAULT 'idle', failed INTEGER NOT NULL DEFAULT 0,
 last_week TEXT NOT NULL DEFAULT '', dirty TEXT NOT NULL DEFAULT '0'
);
CREATE TABLE IF NOT EXISTS growth_profiles(
 item INTEGER PRIMARY KEY REFERENCES memory_items(id) ON DELETE CASCADE,
 owner INTEGER NOT NULL REFERENCES growth_state(owner) ON DELETE CASCADE,
 day TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS growth_entries(
 id INTEGER PRIMARY KEY AUTOINCREMENT,
 owner INTEGER NOT NULL REFERENCES growth_state(owner) ON DELETE CASCADE,
 kind TEXT NOT NULL, basis TEXT NOT NULL, day TEXT NOT NULL, text TEXT NOT NULL,
 retired INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS growth_by_owner ON growth_entries(owner,kind,day);
CREATE UNIQUE INDEX IF NOT EXISTS growth_one_diary ON growth_entries(owner,day) WHERE kind='diary';
CREATE TABLE IF NOT EXISTS growth_jobs(
 id INTEGER PRIMARY KEY AUTOINCREMENT,
 owner INTEGER NOT NULL REFERENCES growth_state(owner) ON DELETE CASCADE,
 kind TEXT NOT NULL, day TEXT NOT NULL, payload TEXT NOT NULL, due REAL NOT NULL,
 attempts INTEGER NOT NULL DEFAULT 0, lease TEXT, until_ts REAL NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS growth_pending ON growth_jobs(owner,kind,day);
CREATE INDEX IF NOT EXISTS growth_due ON growth_jobs(due);
CREATE UNIQUE INDEX IF NOT EXISTS growth_unique_job ON growth_jobs(owner,kind,day) WHERE kind!='turn';
CREATE TABLE IF NOT EXISTS growth_notes(
 id INTEGER PRIMARY KEY AUTOINCREMENT,
 owner INTEGER NOT NULL REFERENCES growth_state(owner) ON DELETE CASCADE,
 day TEXT NOT NULL, text TEXT NOT NULL, UNIQUE(owner,day,text)
);
CREATE TABLE IF NOT EXISTS growth_sources(
 note INTEGER NOT NULL REFERENCES growth_notes(id) ON DELETE CASCADE,
 item INTEGER NOT NULL, PRIMARY KEY(note,item)
);
"""


def date_at(now):
    return dt.datetime.fromtimestamp(now, BJ).date()


def ensure(c, owner):
    c.execute(
        "INSERT OR IGNORE INTO growth_state(owner,epoch) VALUES (?,?)",
        (owner, secrets.token_hex(16)),
    )


def cancel(c, owner):
    # 撤销已在网络中的任务以及刚开始但尚未结束的聊天，防止关闭后再开复活。
    c.execute("DELETE FROM growth_jobs WHERE owner=?", (owner,))
    c.execute("DELETE FROM growth_notes WHERE owner=?", (owner,))
    c.execute(
        "UPDATE growth_state SET epoch=?,review='idle',failed=0,dirty=0 WHERE owner=?",
        (secrets.token_hex(16), owner),
    )


def invalidate(c, owner, item, diary_day=None):
    """旧条目用负号区分。废弃可能含旧数据的排队输入，保留无关日记素材。"""
    c.execute(
        "UPDATE growth_state SET epoch=?,review=CASE WHEN review='running' THEN 'idle' ELSE review END WHERE owner=?",
        (secrets.token_hex(16), owner),
    )
    c.execute("DELETE FROM growth_jobs WHERE owner=?", (owner,))
    c.execute(
        "DELETE FROM growth_notes WHERE owner=? AND (day=? OR id IN "
        "(SELECT note FROM growth_sources WHERE item=?))",
        (owner, diary_day, item),
    )


def revoke_all():
    """管理员停用时作废所有待处理授权。只涉及原本已有的私有库。"""
    import os

    if not os.path.isfile(memory._db_path()):
        return
    with memory._connect() as c, memory._transaction(c):
        for row in c.execute("SELECT owner FROM growth_state").fetchall():
            cancel(c, row["owner"])
        c.execute("UPDATE memory_owners SET revision=revision+1 WHERE enabled=1")


def recall(c, owner, query, exclude):
    """画像常驻，补充一篇近期日记及相关事实/事项/历史日记。只做本地排序。"""
    today = date_at(time.time())
    terms = memory._terms(query)
    dates = {
        f"{int(y):04d}-{int(m):02d}-{int(d):02d}"
        for y, m, d in re.findall(r"(\d{4})[-年/](\d{1,2})[-月/](\d{1,2})", query)
    }
    for days, word in enumerate(("今天", "昨天", "前天")):
        if word in query:
            dates.add((today - dt.timedelta(days=days)).isoformat())
    rows = c.execute(
        "SELECT kind,day,text,basis,id,trace_tag,'growth' AS source FROM growth_entries "
        "WHERE owner=? AND retired=0 UNION ALL "
        "SELECT 'profile',p.day,i.text,i.basis,i.id,i.trace_tag,'memory' FROM growth_profiles p "
        "JOIN memory_items i ON i.id=p.item AND i.owner=p.owner WHERE p.owner=? ORDER BY day DESC",
        (owner, owner),
    )
    candidates = []
    for row in rows:
        text, kind, basis = row["text"], row["kind"], row["basis"]
        if text in exclude:
            continue
        age = max(0, (today - dt.date.fromisoformat(row["day"])).days)
        related = memory._coverage(terms, memory._terms(text))
        if kind == "diary" and row["day"] in dates:
            related += 2
        if kind == "profile":
            group = "profile"
        elif kind == "diary" and age <= 3:
            group = "recent"
        elif related or (kind == "task" and age <= 14):
            group = "other"
        else:
            continue
        score = related + (0.25 if basis in ("edited", "confirmed") else 0) + 0.3 / (1 + age / 30)
        candidates.append((score, group, row))
    slots = {"profile": 5, "recent": 1, "other": 3}
    result = []
    labels = {
        "explicit": "本人原话",
        "inferred": "推断，未确认",
        "summary": "日记摘要",
        "edited": "本人修订",
        "confirmed": "本人已确认",
    }
    kinds = {"task": "事项", "profile": "画像", "fact": "事实", "diary": "日记"}
    for _, group, r in sorted(candidates, key=lambda item: -item[0]):
        if slots[group] and r["text"] not in exclude:
            slots[group] -= 1
            exclude.add(r["text"])
            text = f"[{r['day']} {kinds[r['kind']]}·{labels[r['basis']]}] {r['text'][:300]}"
            result.append(memory_trace.Recalled(text, r["source"], r))
    return result
