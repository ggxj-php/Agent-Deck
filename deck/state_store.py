"""按 owner + session 持久化隐藏状态（todo / goal）。

用现有 SQLite 库，不再把状态堆在进程字典里。只存最新快照，30 天没更新的
行在写入时顺手清掉；APP 不需要知道这张表。
"""
import json
import sqlite3
import time

from . import db, sandbox

_TABLE_READY = False


def _conn():
    conn = sqlite3.connect(db.DB_PATH, timeout=30)
    conn.execute(
        """CREATE TABLE IF NOT EXISTS agent_state (
               owner TEXT NOT NULL,
               session TEXT NOT NULL,
               kind TEXT NOT NULL,
               payload TEXT NOT NULL,
               updated_at INTEGER NOT NULL,
               PRIMARY KEY (owner, session, kind)
           )"""
    )
    return conn


def _key():
    owner = sandbox.current_owner()
    session = sandbox.current_session()
    return (str(owner) if owner is not None else "shared",
            str(session) if session else "_default")


def set_for(owner, session, kind, value):
    """给 HTTP/后台任务用：按显式 owner/session 写，不依赖线程本地。"""
    now = int(time.time())
    payload = json.dumps(value, ensure_ascii=False)
    with _conn() as conn:
        conn.execute(
            """INSERT INTO agent_state(owner, session, kind, payload, updated_at)
               VALUES(?,?,?,?,?)
               ON CONFLICT(owner, session, kind)
               DO UPDATE SET payload=excluded.payload, updated_at=excluded.updated_at""",
            (str(owner), str(session), str(kind), payload, now),
        )
    return value


def get_for(owner, session, kind, default=None):
    """给 HTTP 历史接口用：按显式 owner/session 读取，不依赖线程本地。"""
    try:
        with _conn() as conn:
            row = conn.execute(
                "SELECT payload FROM agent_state WHERE owner=? AND session=? AND kind=?",
                (str(owner), str(session), str(kind)),
            ).fetchone()
    except Exception:  # noqa: BLE001
        return default
    if not row:
        return default
    try:
        return json.loads(row[0])
    except Exception:  # noqa: BLE001
        return default


def get(kind, default=None):
    owner, session = _key()
    try:
        with _conn() as conn:
            row = conn.execute(
                "SELECT payload FROM agent_state WHERE owner=? AND session=? AND kind=?",
                (owner, session, str(kind)),
            ).fetchone()
    except Exception:  # noqa: BLE001
        return default
    if not row:
        return default
    try:
        return json.loads(row[0])
    except Exception:  # noqa: BLE001
        return default


def set(kind, value):
    owner, session = _key()
    now = int(time.time())
    payload = json.dumps(value, ensure_ascii=False)
    with _conn() as conn:
        conn.execute(
            """INSERT INTO agent_state(owner, session, kind, payload, updated_at)
               VALUES(?,?,?,?,?)
               ON CONFLICT(owner, session, kind)
               DO UPDATE SET payload=excluded.payload, updated_at=excluded.updated_at""",
            (owner, session, str(kind), payload, now),
        )
        conn.execute("DELETE FROM agent_state WHERE updated_at < ?", (now - 30 * 86400,))
    return value


def delete(kind):
    owner, session = _key()
    try:
        with _conn() as conn:
            conn.execute(
                "DELETE FROM agent_state WHERE owner=? AND session=? AND kind=?",
                (owner, session, str(kind)),
            )
    except Exception:  # noqa: BLE001
        pass
