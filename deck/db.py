"""SQLite 存储：用户、登录态、会话、消息。

为什么把会话搬出内存：以前每个会话对应一个常驻的 DeckAgent，聊天历史全在 RAM 里，
开一百个会话就吃一百份内存，重启还全丢。现在每轮请求现从库里读、跑完写回去，
内存只跟「此刻正在跑的那几条」有关，会话数量不设上限。

单文件 SQLite + WAL，几千个用户毫无压力；真到并发撑不住再换 Postgres。
"""
import os
import sqlite3
import threading
from contextlib import contextmanager

from .config import PROJECT_ROOT

# 库文件放 .cache 下（已在 .gitignore 里），可以用环境变量换位置
DB_PATH = os.environ.get("TAFFY_DB_PATH", "").strip() or os.path.join(
    PROJECT_ROOT, ".cache", "taffy.db")

_SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    name          TEXT    NOT NULL UNIQUE,
    password_hash TEXT    NOT NULL,
    invite_code   TEXT    NOT NULL UNIQUE,
    invited_by    TEXT    NOT NULL DEFAULT '',
    created_at    REAL    NOT NULL,
    is_admin      INTEGER NOT NULL DEFAULT 0,   -- 1 = 能进后台
    disabled      INTEGER NOT NULL DEFAULT 0,   -- 1 = 封号，登录/接口一律拒绝
    ban_until     REAL    NOT NULL DEFAULT 0,   -- 封到这个时间（0 = 永久；到点自动解封）
    note          TEXT    NOT NULL DEFAULT '',  -- 后台备注
    last_login    REAL    NOT NULL DEFAULT 0,
    last_active   REAL    NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS auth_tokens (
    token_hash TEXT    PRIMARY KEY,
    user_id    INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    created_at REAL    NOT NULL,
    expires_at REAL    NOT NULL,
    ip         TEXT    NOT NULL DEFAULT '',
    ua         TEXT    NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_tokens_user ON auth_tokens(user_id);

CREATE TABLE IF NOT EXISTS user_emails (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id     INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    email       TEXT    NOT NULL,
    verified_at REAL    NOT NULL,
    created_at  REAL    NOT NULL,
    source      TEXT    NOT NULL DEFAULT 'bind'
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_user_emails_email ON user_emails(email);
CREATE INDEX IF NOT EXISTS idx_user_emails_user ON user_emails(user_id);

CREATE TABLE IF NOT EXISTS mail_jobs (
    id TEXT PRIMARY KEY, admin_id INTEGER NOT NULL, created REAL NOT NULL,
    subject TEXT NOT NULL, payload TEXT, skipped TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS mail_items (
    job_id TEXT NOT NULL REFERENCES mail_jobs(id) ON DELETE CASCADE,
    email_id INTEGER NOT NULL, user_id INTEGER NOT NULL,
    state TEXT NOT NULL DEFAULT 'pending', due REAL NOT NULL DEFAULT 0,
    attempts INTEGER NOT NULL DEFAULT 0, first_try REAL, error TEXT NOT NULL DEFAULT '',
    PRIMARY KEY(job_id, email_id)
);
CREATE INDEX IF NOT EXISTS mail_due ON mail_items(due) WHERE state='pending';

CREATE TABLE IF NOT EXISTS email_codes (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    email       TEXT    NOT NULL,
    purpose     TEXT    NOT NULL,
    user_id     INTEGER NOT NULL DEFAULT 0,
    code_hash   TEXT    NOT NULL,
    token_hash  TEXT    NOT NULL,
    created_at  REAL    NOT NULL,
    expires_at  REAL    NOT NULL,
    used_at     REAL    NOT NULL DEFAULT 0,
    attempts    INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_email_codes_lookup
    ON email_codes(email, purpose, created_at DESC);

CREATE TABLE IF NOT EXISTS email_sends (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    email       TEXT    NOT NULL,
    purpose     TEXT    NOT NULL,
    token_hash  TEXT    NOT NULL,
    created_at  REAL    NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_email_sends_token ON email_sends(token_hash, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_email_sends_email ON email_sends(email, created_at DESC);

CREATE TABLE IF NOT EXISTS password_reset_tokens (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id     INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    email_id    INTEGER NOT NULL REFERENCES user_emails(id) ON DELETE CASCADE,
    token_hash  TEXT    NOT NULL UNIQUE,
    created_at  REAL    NOT NULL,
    expires_at  REAL    NOT NULL,
    used_at     REAL    NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_reset_user
    ON password_reset_tokens(user_id, created_at DESC);

CREATE TABLE IF NOT EXISTS sessions (
    id         TEXT    PRIMARY KEY,
    user_id    INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    title      TEXT    NOT NULL DEFAULT '',
    cut_off    INTEGER NOT NULL DEFAULT 0,
    created_at REAL    NOT NULL,
    updated_at REAL    NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_sessions_user ON sessions(user_id, updated_at DESC);

CREATE TABLE IF NOT EXISTS chat_queue (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id  TEXT NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
    user_id     INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    request_id  TEXT NOT NULL,
    fingerprint BLOB NOT NULL,
    version     INTEGER NOT NULL DEFAULT 1,
    interactive INTEGER NOT NULL,
    active      INTEGER NOT NULL DEFAULT 0,  -- 正在发送，暂不能编辑；重启需用户核对
    payload     TEXT,  -- 发出或撤回后清空正文，留下请求凭据，断线重试不再创建第二条
    reason      TEXT NOT NULL DEFAULT '',
    UNIQUE(session_id, request_id)
);
CREATE INDEX IF NOT EXISTS idx_chat_queue_waiting
    ON chat_queue(session_id, id) WHERE payload IS NOT NULL;

CREATE TABLE IF NOT EXISTS fish_runs (
    id TEXT PRIMARY KEY,
    session_id TEXT NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
    batch TEXT NOT NULL, slot INTEGER NOT NULL, title TEXT NOT NULL,
    state TEXT NOT NULL, events TEXT NOT NULL, created REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS fish_history ON fish_runs(session_id,created);

CREATE TABLE IF NOT EXISTS messages (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id TEXT    NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
    seq        INTEGER NOT NULL,
    payload    TEXT    NOT NULL,
    ts         REAL    NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_messages_session ON messages(session_id, seq);

CREATE TABLE IF NOT EXISTS artifacts (
    -- render_html 产物：存下来，刷新页面 / 重启服务之后还能看到那张卡片
    id         TEXT    PRIMARY KEY,
    session_id TEXT    NOT NULL DEFAULT '',
    user_id    INTEGER NOT NULL DEFAULT 0,
    title      TEXT    NOT NULL DEFAULT '',
    html       TEXT    NOT NULL DEFAULT '',
    created_at REAL    NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_artifacts_session ON artifacts(session_id);

CREATE TABLE IF NOT EXISTS video_jobs (
    -- 视频生成任务。渲染服务只有一个全局队列，这里按 user_id 记归属：
    -- 列表 / 查询 / 下载 / 取消全部先过滤 user_id，别人的任务 id 拿到手也打不开。
    id               TEXT    PRIMARY KEY,          -- 渲染服务给的任务 id
    user_id          INTEGER NOT NULL DEFAULT 0,
    topic            TEXT    NOT NULL DEFAULT '',
    title            TEXT    NOT NULL DEFAULT '',  -- 成片标题（渲染服务写脚本时定）
    state            TEXT    NOT NULL DEFAULT 'queued',
    stage            TEXT    NOT NULL DEFAULT '',
    progress         REAL    NOT NULL DEFAULT 0,
    position         INTEGER,                      -- 排队位置，1 = 下一个
    error            TEXT    NOT NULL DEFAULT '',
    duration         INTEGER NOT NULL DEFAULT 0,   -- 用户要的目标时长（秒）
    tts              INTEGER NOT NULL DEFAULT 1,
    voice            TEXT    NOT NULL DEFAULT '',  -- 配音音色 id（edge-tts，空 = 服务端默认）
    duration_seconds REAL    NOT NULL DEFAULT 0,   -- 实际成片时长
    eta_seconds      REAL,                         -- 渲染服务给的动态预估（秒），NULL = 还没拿到
    eta_note         TEXT    NOT NULL DEFAULT '',  -- 渲染服务给的说明（提交/刷新时的快照）
    frames_done      INTEGER,                      -- 已渲染帧数（渲染过程中才有）
    frames_total     INTEGER,                      -- 本片总帧数（渲染开始后才有）
    created_at       REAL    NOT NULL DEFAULT 0,
    updated_at       REAL    NOT NULL DEFAULT 0,
    seen_at          REAL    NOT NULL DEFAULT 0    -- 本地最后一次问远端的时间（轮询限流用）
);
CREATE INDEX IF NOT EXISTS idx_video_user ON video_jobs(user_id, created_at DESC);
"""

_lock = threading.Lock()
_ready = False


def connect():
    folder = os.path.dirname(DB_PATH)
    if folder:
        os.makedirs(folder, exist_ok=True)
    conn = sqlite3.connect(DB_PATH, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


def _migrate(conn):
    """老库补列（建表语句只在第一次生效，后来加的字段得单独 ALTER）。"""
    user_cols = {row[1] for row in conn.execute("PRAGMA table_info(users)")}
    additions = {
        "is_admin": "INTEGER NOT NULL DEFAULT 0",
        "disabled": "INTEGER NOT NULL DEFAULT 0",
        "ban_until": "REAL NOT NULL DEFAULT 0",
        "note": "TEXT NOT NULL DEFAULT ''",
        "last_login": "REAL NOT NULL DEFAULT 0",
        "last_active": "REAL NOT NULL DEFAULT 0",
    }
    for name, ddl in additions.items():
        if name not in user_cols:
            conn.execute(f"ALTER TABLE users ADD COLUMN {name} {ddl}")
    # 老用户以前没记 last_login（默认 0）：按「注册即上次登录」补成注册时间
    conn.execute("UPDATE users SET last_login = created_at WHERE last_login = 0")

    # 视频任务后加的列（音色、动态预估）
    job_cols = {row[1] for row in conn.execute("PRAGMA table_info(video_jobs)")}
    if job_cols and "voice" not in job_cols:
        conn.execute("ALTER TABLE video_jobs ADD COLUMN voice TEXT NOT NULL DEFAULT ''")
    if job_cols and "eta_seconds" not in job_cols:
        conn.execute("ALTER TABLE video_jobs ADD COLUMN eta_seconds REAL")
    if job_cols and "eta_note" not in job_cols:
        conn.execute("ALTER TABLE video_jobs ADD COLUMN eta_note TEXT NOT NULL DEFAULT ''")
    if job_cols and "frames_done" not in job_cols:
        conn.execute("ALTER TABLE video_jobs ADD COLUMN frames_done INTEGER")
    if job_cols and "frames_total" not in job_cols:
        conn.execute("ALTER TABLE video_jobs ADD COLUMN frames_total INTEGER")


def init():
    """建表（幂等）。第一次用到库的时候自动跑一次。"""
    global _ready
    with _lock:
        if _ready:
            return
        conn = connect()
        try:
            conn.executescript(_SCHEMA)
            _migrate(conn)
            conn.commit()
        finally:
            conn.close()
        _ready = True


@contextmanager
def cursor():
    """一个事务：正常结束提交，抛异常回滚。"""
    if not _ready:
        init()
    conn = connect()
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def health():
    """给自检用：能不能连上、有哪些表。"""
    try:
        conn = connect()
        try:
            names = [r[0] for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' ORDER BY name")]
        finally:
            conn.close()
        return {"ok": True, "path": DB_PATH, "tables": names}
    except Exception as exc:                     # noqa: BLE001
        return {"ok": False, "path": DB_PATH, "error": str(exc)}
