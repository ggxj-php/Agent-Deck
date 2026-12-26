"""用户主动开启的自动记忆：按账号隔离的 SQLite 存储 + 限时语义检索。

约束（改代码时别松掉）：
  · 默认关闭。关闭后保留数据供管理，但禁止自动写入和召回。
  · owner 必须是服务端解析出的登录账号正整数 ID；所有 SQL 都带 owner 过滤。
  · 库文件在主机私有位置：TAFFY_MEMORY_DB 绝对路径，默认项目 .cache 下。
  · 自动保存只接受用户本人本轮原文的连续片段；整段来源都做敏感信息扫描，
    命中就整条拒绝，不把任何一段疑似凭据写进库、也不发往向量服务。
  · 向量发往管理员配置的 OpenAI 兼容 /embeddings 接口（本机或云端都行）；
    本机回环地址 250ms 预算、远程接口放宽到 1.5s。没有 key、超时、忙、断线、
    返回异常一律降级为本地关键词排序，绝不让聊天跟着失败。
  · 后台可以整站关闭这个功能：关闭后用户无法开启、也不会召回或写入。
  · 管理修改参数无效抛 ValueError，条目 ID 不存在抛 KeyError。

版本号（revision）是不透明的整数：开关、编辑、删除、清空和成功保存都会让它加一，
旧轮次拿着过期版本号回写会被事务拒绝（保存期间用户关掉或清空也不会复活）。
"""
import hashlib
import os
import re
import sqlite3
import threading
import time
from contextlib import contextmanager

import numpy as np
import requests

from . import memory_trace, settings
from .config import PROJECT_ROOT

# 主机私有库。环境变量必须是绝对路径，免得误写进项目目录。
DEFAULT_DB_PATH = os.path.join(PROJECT_ROOT, ".cache", "taffy_memory.db")

# 默认向量配置（后台 / .env 没配时用；也是老版本行为，等价于本机 BGE）。
BGE_URL = "http://127.0.0.1:18765/v1/embeddings"
BGE_MODEL = "bge-small-zh-v1.5"
BGE_DIM = 512
# 本机回环：向量查询总预算 250ms，请求本身只等 0.22s，剩下约 30ms 留给连接、解析抖动。
BGE_TIMEOUT = 0.22
# 远程云端：网络往返比回环慢，但也不能让聊天干等；超过这个时间就只用关键词。
REMOTE_TIMEOUT = 1.5

MAX_ITEMS = 200                        # 每人最多多少条
MAX_TEXT = 160                         # 每条最多多少字
MAX_RECALL = 3                         # 每轮最多注入几条
MAX_SOURCE = 500                       # 本轮原文超过这么长就不自动保存（不整段扫/发）
MAX_QUERY = 500                        # 召回只看前 500 字，不把长文整段送出去
EMBED_QUERY_CHARS = 200                # 真正发给 BGE 的查询片段上限（512 token 内）

# 本地关键词与向量分数怎么合、门槛在哪。低相关宁可不注入。
# 206 满库实测（200 条）：词面零重合时，真正相关约 0.549（「真的找猫」），无关内容能到
# 0.461（「三角函数」对无关书籍笔记）；纯语义门槛卡 0.52，既挡住误入又留住真命中。
KW_MIN_COVERAGE = 0.34
VEC_MIN_SIM = 0.52
_KW_WEIGHT = 0.6
_VEC_WEIGHT = 0.4

_SCHEMA = """
CREATE TABLE IF NOT EXISTS memory_owners (
    owner    INTEGER PRIMARY KEY,
    enabled  INTEGER NOT NULL DEFAULT 0,
    revision INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS memory_items (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    owner      INTEGER NOT NULL REFERENCES memory_owners(owner) ON DELETE CASCADE,
    text       TEXT    NOT NULL,
    vector     BLOB,
    vector_origin TEXT,
    created_at REAL    NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_memory_items_owner ON memory_items(owner, id);
"""

# 敏感信息：命中任意一条就整段拒绝。宁可误拦，也不落库、不上传。
_SENSITIVE_PATTERNS = (
    # 注意用 lookbehind 而不是 \b：中文紧挨着 key（「密钥sk-xxx」）也要能认出来。
    re.compile(r"(?<![A-Za-z0-9])sk-[A-Za-z0-9_\-]{8,}"),
    re.compile(r"(?<![A-Za-z0-9])(?:gh[pousr]|glpat)_[A-Za-z0-9_\-]{8,}"),
    re.compile(r"(?<![A-Za-z0-9])github_pat_[A-Za-z0-9_]{16,}"),
    re.compile(r"(?<![A-Za-z0-9])xox[baprs]-[A-Za-z0-9\-]{8,}"),
    re.compile(r"(?<![A-Za-z0-9])AKIA[0-9A-Z]{16}(?![A-Za-z0-9])"),
    re.compile(r"(?<![A-Za-z0-9])AIza[0-9A-Za-z_\-]{30,}"),
    re.compile(
        r"(?<![A-Za-z0-9])eyJ[A-Za-z0-9_\-]{6,}\.[A-Za-z0-9_\-]{6,}\.[A-Za-z0-9_\-]+"
    ),
    re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----"),
    re.compile(r"(?i)\bbearer\s+[A-Za-z0-9._\-]{8,}"),
    # URL 里带用户名/口令
    re.compile(r"(?i)\b[a-z][a-z0-9+.\-]*://[^/\s:@]+:[^/\s@]+@"),
    # URL 查询参数里塞凭据：?token= / &password= / ?api_key=
    re.compile(
        r"(?i)[?&](?:password|passwd|pwd|token|api_key|access_token|secret|key)="
    ),
    # 「密码是 xxx」「password: xxx」这类
    re.compile(
        r"(?i)(?:密码|口令|验证码|密钥|令牌|password|passwd|pwd|passphrase|secret|"
        r"api[_\- ]?key|access[_\- ]?key|private[_\- ]?key|token)\s*"
        r"(?:是|为|=|:|：)\s*\S{2,}"
    ),
    # 中文里紧跟密码/口令的裸串（没有「是/：」也算）
    re.compile(r"(?:密码|口令|验证码)\s*[A-Za-z0-9!@#$%^&*._\-]{4,}"),
    # 长 hex：常见的 key / hash 形态
    re.compile(r"\b[0-9a-fA-F]{32,}\b"),
    # 手机号 / 身份证
    re.compile(r"(?<!\d)1[3-9]\d{9}(?!\d)"),
    re.compile(r"(?<!\d)\d{17}[\dXx](?!\d)"),
)
_LONG_TOKEN = re.compile(
    r"(?<![A-Za-z0-9+/_\-])[A-Za-z0-9+/_\-]{24,}={0,2}(?![A-Za-z0-9+/_\-=])"
)
_BARE_TOKEN = re.compile(r"(?<![A-Za-z0-9])[A-Za-z0-9]{9,}(?![A-Za-z0-9])")

# 关键词切分用的小停用词表：只挡纯功能字组成的二元组，不挡内容词。
_CJK_STOP = set("我你他她它的了是在和与也都就很多吗呢吧啊有不这那又还个么什怎哪很太最更着过被把让给对从到说要去来会能可没别")
_EN_STOP = {
    "the", "a", "an", "and", "or", "of", "to", "in", "on", "for", "is", "are", "was",
    "were", "be", "i", "you", "he", "she", "it", "we", "they", "my", "your", "me",
    "this", "that", "with", "at", "as", "by", "from", "but", "not", "no", "yes", "do",
    "does", "did", "have", "has", "had", "can", "will", "would", "should", "could",
    "am", "what", "which", "who", "how", "why", "when", "where",
}

_schema_lock = threading.Lock()
_schema_ready = set()

# 回环请求不读代理（trust_env=False）；云端请求允许走系统代理，方便国内网络访问云服务。
_loopback_session = requests.Session()
_loopback_session.trust_env = False
_remote_session = requests.Session()


def _is_loopback(host):
    """地址是不是本机回环（只用来决定要不要绕过系统代理，不参与凭据判定）。"""
    name = (host or "").strip().strip("[]").casefold()
    return name in {"127.0.0.1", "localhost", "::1"}


def _conf_from_state(state):
    """把一次后台配置快照转成发请求用的向量配置（不再读第二次配置）。"""
    local = bool(state["local"])
    return {
        "model": state["model"],
        "url": state["url"],
        "key": state["key"],
        "dim": state["dimension"],
        "local": local,
        "timeout": BGE_TIMEOUT if local else REMOTE_TIMEOUT,
    }


def _vector_config():
    """当前记忆向量配置：模型、完整 URL、key、维度、是否本机、超时。

    全部实时从后台设置读（改完下一次召回就生效，不用重启），且来自同一次配置
    快照：并发换地址时不会出现「新地址配旧 Key」。
    """
    return _conf_from_state(settings.memory_vector_state())


def _http_post(url, headers, payload, timeout):
    """发一次请求。单独留出来给测试替换。

    回环走不读代理的 session；云端允许系统代理。allow_redirects=False：禁掉跳转，
    Authorization 头就不会被带到别的主机上。
    """
    host = ""
    try:
        host = requests.utils.urlparse(url).hostname or ""
    except Exception:  # noqa: BLE001
        host = ""
    session = _loopback_session if _is_loopback(host) else _remote_session
    return session.post(
        url, headers=headers, json=payload, timeout=timeout, allow_redirects=False
    )


def _db_path():
    raw = os.environ.get("TAFFY_MEMORY_DB", "").strip()
    if not raw:
        return DEFAULT_DB_PATH
    if not os.path.isabs(raw):
        raise ValueError("TAFFY_MEMORY_DB 必须是绝对路径")
    return raw


@contextmanager
def _connect():
    """一次操作一个连接；第一次碰到某个库文件时建表（幂等）。"""
    path = _db_path()
    folder = os.path.dirname(path)
    if folder:
        os.makedirs(folder, exist_ok=True)
    conn = sqlite3.connect(path, timeout=0.1, isolation_level=None)   # 忙也最多等 100ms
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA foreign_keys=ON")
        with _schema_lock:
            if path not in _schema_ready:
                from . import memory_records
                conn.executescript(_SCHEMA)
                conn.executescript(memory_records.SCHEMA)
                # 老库没有向量身份列：补上，旧行保持 NULL（只按关键词，绝不重发历史）
                columns = {
                    row["name"]
                    for row in conn.execute("PRAGMA table_info(memory_items)")
                }
                if "vector_origin" not in columns:
                    conn.execute("ALTER TABLE memory_items ADD COLUMN vector_origin TEXT")
                with _transaction(conn):
                    memory_trace.migrate(conn)
                _schema_ready.add(path)
        yield conn
    finally:
        conn.close()


@contextmanager
def _transaction(conn):
    """写事务：BEGIN IMMEDIATE 先拿写锁，版本检查和写入之间不留竞态窗口。"""
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    else:
        conn.execute("COMMIT")


def _check_owner(owner):
    if isinstance(owner, bool) or not isinstance(owner, int) or owner <= 0:
        raise ValueError("owner 必须是正整数")
    return owner


def _check_item_id(item_id):
    if isinstance(item_id, bool) or not isinstance(item_id, int) or item_id <= 0:
        raise ValueError("记忆 id 必须是正整数")
    return item_id


def _clean_managed_text(text):
    """管理接口写回的文本：无效参数一律 ValueError。"""
    if not isinstance(text, str):
        raise ValueError("记忆内容必须是文本")
    cleaned = text.strip()
    if not cleaned:
        raise ValueError("记忆内容不能为空")
    if len(cleaned) > MAX_TEXT:
        raise ValueError(f"记忆内容不能超过 {MAX_TEXT} 字")
    if _sensitive(cleaned):
        raise ValueError("记忆内容疑似包含敏感信息")
    return cleaned


def _sensitive(text):
    """这一段文本里有没有疑似凭据/密码。命中就整段来源都不用于记忆。"""
    if not isinstance(text, str) or not text:
        return False
    # 正则只看有界的片段：调用方本身也限了长度，这里再兜一层，避免超长文本拖慢。
    text = text[:1000]
    for pattern in _SENSITIVE_PATTERNS:
        if pattern.search(text):
            return True
    for match in _LONG_TOKEN.finditer(text):
        if _looks_like_secret(match.group(0)):
            return True
    for match in _BARE_TOKEN.finditer(text):
        if _looks_like_bare_password(match.group(0)):
            return True
    return False


def _looks_like_secret(token):
    """长随机串：同时有字母和数字，再带符号或大小写混排。普通单词不会中。"""
    has_digit = any(char.isdigit() for char in token)
    has_alpha = any(char.isalpha() for char in token)
    has_lower = any(char.islower() for char in token)
    has_upper = any(char.isupper() for char in token)
    has_symbol = any(char in "+/_-" for char in token)
    return has_digit and has_alpha and (has_symbol or (has_lower and has_upper))


def _looks_like_bare_password(token):
    """合成式裸密码：至少有俩大写、俩小写、俩数字的 9 位以上字母数字串。

    比它短的正常型号（iPhone15）不误伤；随机口令 xP43jA78qz 这种会命中。
    """
    if len(token) < 9 or not token.isalnum():
        return False
    lower = sum(1 for char in token if char.islower())
    upper = sum(1 for char in token if char.isupper())
    digits = sum(1 for char in token if char.isdigit())
    return lower >= 2 and upper >= 2 and digits >= 2


def _owner_row(conn, owner):
    return conn.execute(
        "SELECT enabled, revision FROM memory_owners WHERE owner = ?", (owner,)
    ).fetchone()


def _ensure_owner(conn, owner):
    conn.execute(
        "INSERT OR IGNORE INTO memory_owners(owner, enabled, revision) VALUES (?, 0, 0)",
        (owner,),
    )


def _bump_revision(conn, owner):
    conn.execute(
        "UPDATE memory_owners SET revision = revision + 1 WHERE owner = ?", (owner,)
    )


def snapshot(owner):
    """管理端快照：开关、版本号、条目（只给 id 和 text，不暴露向量）。"""
    _check_owner(owner)
    with _connect() as conn:
        row = _owner_row(conn, owner)
        items = [
            {"id": item["id"], "text": item["text"]}
            for item in conn.execute(
                "SELECT id, text FROM memory_items WHERE owner = ? ORDER BY id", (owner,)
            )
        ]
    return {
        "enabled": bool(row["enabled"]) if row is not None else False,
        "revision": row["revision"] if row is not None else 0,
        "items": items,
    }


def set_enabled(owner, enabled):
    """开关。关闭只停止读写，已有记录保留供管理；每次切换都让旧版本失效。"""
    _check_owner(owner)
    if not isinstance(enabled, bool):
        raise ValueError("enabled 必须是布尔值")
    if enabled and not settings.memory_feature_enabled():
        raise ValueError("长期记忆功能已在后台关闭")
    with _connect() as conn, _transaction(conn):
        _ensure_owner(conn, owner)
        from . import memory_records
        if not enabled:
            memory_records.cancel(conn, owner)
        conn.execute(
            "UPDATE memory_owners SET enabled = ?, revision = revision + 1 WHERE owner = ?",
            (1 if enabled else 0, owner),
        )
    return snapshot(owner)


def edit(owner, item_id, text):
    """修改一条。文本无效 / 记忆已关闭 ValueError；条目不存在（或属于别人）KeyError。

    先只读校验归属和开关，再发向量请求；写事务里复核条目与开关，避免越权或刚被
    关闭时还照旧写回。校验没通过时绝不联网。
    """
    _check_owner(owner)
    _check_item_id(item_id)
    cleaned = _clean_managed_text(text)
    with _connect() as conn:
        item = conn.execute(
            "SELECT id FROM memory_items WHERE owner = ? AND id = ?", (owner, item_id)
        ).fetchone()
        if item is None:
            raise KeyError(item_id)
        row = _owner_row(conn, owner)
        if row is None or not row["enabled"] or not settings.memory_feature_enabled():
            raise ValueError("记忆已关闭，不能编辑")
    vector, origin = _embed_request(cleaned, "passage")   # 网络不占着写锁
    with _connect() as conn, _transaction(conn):
        row = _owner_row(conn, owner)
        if row is None or not row["enabled"] or not settings.memory_feature_enabled():
            raise ValueError("记忆已关闭，不能编辑")
        changed = conn.execute(
            "UPDATE memory_items SET text = ?, vector = ?, vector_origin = ?, basis = 'edited' "
            "WHERE owner = ? AND id = ?",
            (cleaned, _vector_blob(vector), origin, owner, item_id),
        )
        if changed.rowcount != 1:
            raise KeyError(item_id)
        from . import memory_records
        memory_records.invalidate(conn,owner,-item_id)
        _bump_revision(conn, owner)
    return snapshot(owner)


def remove(owner, item_id):
    """删除一条；不存在 KeyError。"""
    _check_owner(owner)
    _check_item_id(item_id)
    with _connect() as conn, _transaction(conn):
        changed = conn.execute(
            "DELETE FROM memory_items WHERE owner = ? AND id = ?", (owner, item_id)
        )
        if changed.rowcount != 1:
            raise KeyError(item_id)
        from . import memory_records
        memory_records.invalidate(conn,owner,-item_id)
        _bump_revision(conn, owner)
    return snapshot(owner)


def clear(owner):
    """清空某个账号的全部记忆，但保留开关状态；旧轮次的版本号随即失效。"""
    _check_owner(owner)
    with _connect() as conn, _transaction(conn):
        conn.execute("DELETE FROM memory_items WHERE owner = ?", (owner,))
        conn.execute("DELETE FROM growth_state WHERE owner = ?", (owner,))
        _bump_revision(conn, owner)
    return snapshot(owner)


def purge(owner):
    """账号注销时连开关一起删掉；幂等，返回 None。"""
    _check_owner(owner)
    with _connect() as conn, _transaction(conn):
        conn.execute("DELETE FROM memory_items WHERE owner = ?", (owner,))
        conn.execute("DELETE FROM memory_owners WHERE owner = ?", (owner,))
    return None


def current(owner, revision):
    """每次请求前复核，工具轮次之间关闭或清空不再沿用旧召回。"""
    try:
        with _connect() as conn:
            row = _owner_row(conn,owner)
            return bool(row and row['enabled'] and row['revision']==revision and settings.memory_feature_enabled())
    except Exception:
        return False


def trace_refs(texts):
    """只接受召回时绑定的来源。纯文本没有可靠来源，不能反查同文条目。"""
    return [dict(t.ref) for t in texts if isinstance(t, memory_trace.Recalled)]


def recall(owner, text):
    """召回本轮可用记忆，返回 (revision, 文本列表)。

    关闭 / 库错 / 非法输入 → (None, [])。开启时即使没有命中也会返回当前版本号，
    这样本轮仍然可以调用 remember 保存新事实。敏感查询只走本地关键词，不发向量。
    """
    _check_owner(owner)
    if not settings.memory_feature_enabled():
        return (None, [])
    if not isinstance(text, str):
        return (None, [])
    query = text.strip()[:MAX_QUERY]
    if not query:
        return (None, [])
    try:
        with _connect() as conn:
            row = _owner_row(conn, owner)
            if row is None or not row["enabled"]:
                return (None, [])
            revision = row["revision"]
            items = conn.execute(
                "SELECT id, text, vector, vector_origin AS origin, trace_tag FROM memory_items "
                "WHERE owner = ? ORDER BY id", (owner,),
            ).fetchall()
    except sqlite3.Error:
        return (None, [])
    query_terms = _terms(query)
    # 长文只拿开头一小段去向量化，绝不把整段用户原文发给 206。
    query_vector, query_origin = None, None
    if items and not _sensitive(query):
        query_vector, query_origin = _embed_request(
            query[:EMBED_QUERY_CHARS], "query"
        )
    ranked = []
    for item in items:
        coverage = _coverage(query_terms, _terms(item["text"]))
        similarity = 0.0
        # 只跟「同一模型 + 同一接口地址」算出来的向量比语义；老库 / 换模型 / 换地址
        # 的旧向量身份对不上，只按关键词参与，绝不重发历史正文去补向量。
        if (
            query_vector is not None
            and query_origin
            and item["origin"] == query_origin
        ):
            similarity = _cosine(query_vector, _vector_from_blob(item["vector"]))
        # 低相关宁可不注入：关键词覆盖够、或向量足够近，才算候选。
        if coverage < KW_MIN_COVERAGE and similarity < VEC_MIN_SIM:
            continue
        score = _KW_WEIGHT * coverage + _VEC_WEIGHT * max(0.0, similarity)
        ranked.append((score, item))
    ranked.sort(key=lambda entry: (entry[0], entry[1]["id"]), reverse=True)
    texts = [memory_trace.Recalled(item["text"], "memory", item) for _, item in ranked[:MAX_RECALL]]
    # 向量请求可能耗掉 250ms：期间被关闭 / 清空 / 删除，就别再返回旧内容。
    try:
        with _connect() as conn:
            from . import memory_records
            texts.extend(memory_records.recall(conn, owner, query, set(texts)))
            row = _owner_row(conn, owner)
            if (
                row is None
                or not row["enabled"]
                or row["revision"] != revision
                or not settings.memory_feature_enabled()
            ):
                return (None, [])
    except sqlite3.Error:
        return (None, [])
    return (revision, texts)


def remember(owner, revision, source, quote):
    """自动保存一条：只收本轮原文的连续片段，成功返回 True。

    source 是本轮用户原始文字，quote 必须逐字出现在 source 里。开关关着、版本号
    过期、来源/片段不合法、疑似敏感、超过 200 条或者存储出错，一律返回 False，
    绝不让聊天被自动记忆拖挂。
    """
    _check_owner(owner)
    if not settings.memory_feature_enabled():
        return False
    if isinstance(revision, bool) or not isinstance(revision, int):
        return False
    if not isinstance(source, str) or not isinstance(quote, str):
        return False
    if len(source) > MAX_SOURCE:             # 长文不自动保存：不整段扫、也不发
        return False
    quote = quote.strip()
    if not source.strip() or not quote:
        return False
    if len(quote) > MAX_TEXT or quote not in source:
        return False
    from .memory_analysis import private_or_refused
    if _sensitive(source) or _sensitive(quote) or private_or_refused(source):
        return False

    # 先只读确认开关和版本，关闭 / 过期时连向量都不发（任务验收要求「关闭无调用」）。
    try:
        with _connect() as conn:
            row = _owner_row(conn, owner)
            if row is None or not row["enabled"] or row["revision"] != revision:
                return False
    except sqlite3.Error:
        return False

    vector, origin = _embed_request(quote, "passage")   # 网络放在事务外面
    try:
        with _connect() as conn, _transaction(conn):
            row = _owner_row(conn, owner)
            if (
                row is None
                or not row["enabled"]
                or row["revision"] != revision
                or not settings.memory_feature_enabled()
            ):
                return False                  # 期间被关闭 / 清空 / 改过，旧轮次作废
            existing = conn.execute(
                "SELECT id FROM memory_items WHERE owner = ? AND text = ? LIMIT 1",
                (owner, quote),
            ).fetchone()
            if existing is not None:
                return True                   # 重复保存幂等
            count = conn.execute(
                "SELECT COUNT(*) AS total FROM memory_items WHERE owner = ?", (owner,)
            ).fetchone()["total"]
            if count >= MAX_ITEMS:
                return False
            conn.execute(
                "INSERT INTO memory_items(owner, text, vector, vector_origin, "
                "created_at) VALUES (?, ?, ?, ?, ?)",
                (owner, quote, _vector_blob(vector), origin, time.time()),
            )
            _bump_revision(conn, owner)
        return True
    except sqlite3.Error:
        return False


# ---------- 向量（默认本机 BGE / OpenAI 兼容）与本地关键词 ----------

_DIM_MIN = 8
_DIM_MAX = 8192
# 向量身份 = 模型 + 实际请求地址的稳定摘要。只有身份完全一致的向量才互相比语义；
# 用摘要避免把完整 URL / 可能混入的秘密写进库和后台状态。
# 最近一次真实拿到的向量也带身份：后台状态只显示当前配置对应服务的维度，不串台。
_last_vector_lock = threading.Lock()
_last_vector = {"dim": 0, "identity": "", "at": 0.0}


def _identity_of(conf):
    """一条向量的身份：模型 + 实际请求 URL 的稳定摘要。"""
    raw = f"{conf['model']}\n{conf['url']}".encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def _normalize_vector(vector):
    """1 维、有限、范数有限且非零 → 单位向量；异常形状 / 溢出 / 非有限值一律 None。"""
    if not isinstance(vector, np.ndarray) or vector.ndim != 1:
        return None
    if not _DIM_MIN <= vector.size <= _DIM_MAX:
        return None
    if not np.isfinite(vector).all():         # NaN / inf 一律当没拿到向量
        return None
    try:
        with np.errstate(over="raise", invalid="raise", divide="raise"):
            norm = float(np.linalg.norm(vector))
            if not np.isfinite(norm) or norm <= 0.0:
                return None
            normalized = (vector / norm).astype(np.float32, copy=False)
    except (FloatingPointError, OverflowError, ValueError):
        return None
    if not np.isfinite(normalized).all():
        return None
    return normalized


def last_vector_dim():
    """最近一次成功拿到的向量维度（限当前模型 + 地址）；0 = 还没成功过。"""
    current = _identity_of(_vector_config())
    with _last_vector_lock:
        stored_identity = _last_vector.get("identity") or ""
        stored_dim = int(_last_vector.get("dim") or 0)
    if stored_identity and stored_identity == current:
        return stored_dim
    return 0


def _embed_request(text, input_type):
    """用同一份配置快照判断全站 / 语义开关并发请求，返回 (vector, origin)。

    全站关闭、语义向量关闭、默认本机无 key、超时、返回异常 / 形状不对 / 溢出，
    一律返回 (None, None)，绝不让聊天失败，也绝不向禁用或旧地址发请求。
    """
    state = settings.memory_vector_state()
    if not state["feature_enabled"] or not state["semantic_enabled"]:
        return None, None
    conf = _conf_from_state(state)
    if not conf["model"] or not conf["url"]:
        return None, None
    if conf["local"] and not conf["key"]:
        return None, None
    headers = {"Content-Type": "application/json"}
    if conf["key"]:
        headers["Authorization"] = f"Bearer {conf['key']}"
    payload = {"model": conf["model"], "input": [text]}
    if conf["local"]:
        payload["input_type"] = input_type
    try:
        response = _http_post(conf["url"], headers, payload, conf["timeout"])
    except Exception:                          # 超时 / 忙 / 断线都只降级
        return None, None
    if getattr(response, "status_code", 0) != 200:
        return None, None
    try:
        rows = (response.json() or {}).get("data") or []
        rows = sorted(rows, key=lambda row: row.get("index", 0))
        vector = np.asarray(rows[0]["embedding"], dtype=np.float32)
    except (AttributeError, KeyError, IndexError, TypeError, ValueError, OverflowError):
        return None, None
    normalized = _normalize_vector(vector)
    if normalized is None:
        return None, None
    identity = _identity_of(conf)
    with _last_vector_lock:
        _last_vector.update(
            {"dim": int(normalized.size), "identity": identity, "at": time.time()}
        )
    return normalized, identity


def _embed(text, input_type):
    """兼容入口：只返回归一向量（关闭 / 异常时 None）；内部统一走 _embed_request。"""
    return _embed_request(text, input_type)[0]


def _vector_blob(vector):
    if vector is None:
        return None
    return np.asarray(vector, dtype=np.float32).tobytes()


def _vector_from_blob(blob):
    if not blob:
        return None
    try:
        vector = np.frombuffer(blob, dtype=np.float32)
    except (TypeError, ValueError):
        return None
    return _normalize_vector(vector)


def _cosine(left, right):
    if left is None or right is None:
        return 0.0
    if left.shape != right.shape:             # 换过模型 / 维度：这条只按关键词算
        return 0.0
    return float(np.dot(left, right))


def _terms(text):
    """中文取二元组、英文/数字取词；只用来做透明、可解释的本地兜底排序。"""
    terms = set()
    for run in re.findall(r"[a-z0-9]+|[\u4e00-\u9fff]+", text.casefold()):
        if run[0].isascii():
            if len(run) >= 2 and run not in _EN_STOP:
                terms.add(run)
        elif len(run) == 1:
            if run not in _CJK_STOP:
                terms.add(run)
        else:
            for index in range(len(run) - 1):
                pair = run[index:index + 2]
                if pair[0] in _CJK_STOP and pair[1] in _CJK_STOP:
                    continue
                terms.add(pair)
    return terms


def _coverage(query_terms, item_terms):
    if not query_terms:
        return 0.0
    return len(query_terms & item_terms) / len(query_terms)
