"""本机 BGE（206）向量：查询编码、预编码 SQLite 向量库读取、增量补写。

为什么单独一个模块：知识库的向量那一路要显式切到**本机**模型，而旧路径是远程
OpenAI 兼容接口。这里只放「本机」这一套，旧提供商逻辑完全不碰——`TAFFY_KB_BGE_DB`
非空时才启用（见 enabled()），调用方据此决定走哪条路。

约束（改代码时别松掉）：
  · 唯一出口固定回环 127.0.0.1:18765，不读 HTTP(S)_PROXY、不跟随跳转、不带正文日志；
  · 查询 0.25s 预算、失败不重试（调用方退回纯词检索，BM25 不受影响）；
  · 查询最多 400 字；疑似凭据 / 密码沿用 memory 的敏感判定，直接不发送；
  · 文档编码单条限速，超 512 token 的块切 320 字段，均值后再归一；
  · 向量库是离线进程预编码的：vec(k, v) + meta(model 指纹)。指纹不符、维度损坏、
    非有限、零向量一律整库拒绝，绝不拿半套错向量去算分数；
  · 增量只补缺失、只写新键（INSERT OR IGNORE），每条写完立刻落盘，重启可续。
"""

import hashlib
import os
import sqlite3
import time

import numpy as np
import requests

# 本机服务：地址、模型、维度都是固定的，不从配置里读，杜绝外联。
BGE_URL = "http://127.0.0.1:18765/v1/embeddings"
MODEL = "bge-small-zh-v1.5"
DIM = 512
# 一个向量在库里的样子：512 个小端 float16，单位范数，正好 1024 字节，不含正文。
VECTOR_BYTES = DIM * 2
# 离线建库进程的模型指纹。库里 meta.model 对不上就整库拒绝（换模型 = 换向量空间）。
FINGERPRINT = "bge-small-zh-v1.5-int8-15b717c3-v1"

# 查询：总预算 0.25s 且不重试。健康时一次几十毫秒；卡满这个数说明 206 忙/挂了，
# 这一轮直接用词检索，别让聊天等向量。
QUERY_TIMEOUT = 0.25
# 查询片段上限：400 字（中文 1 字约 1 token）加检索前缀也在 512 token 以内。
QUERY_MAX_CHARS = 400

# 文档编码：单条请求超时给足（206 单实例、忙时快速 503），每请求之间限速；
# 超过模型窗口的块切成 320 字段分别编码，取均值再归一。
DOC_TIMEOUT = 5.0
DOC_MAX_TOKENS = 512
DOC_PIECE_CHARS = 320
DOC_INTERVAL = 0.05
# 单轮最多补多少条：调用者在后台循环推进，避免一次占住 206 把在线查询挤成 503。
FILL_LIMIT = 16

# 建库 / 补向量的实时计数，后台拿 progress() 显示进度用。
_progress = {"vectors": 0, "requests": 0, "failed": 0}

# 限速用的睡眠单独留出来，测试可以替换掉，不用真的等。
_sleep = time.sleep

# 唯一网络出口。trust_env=False：不读 HTTP(S)_PROXY，保证只连回环上的 206。
_session = requests.Session()
_session.trust_env = False


class LocalBgeError(RuntimeError):
    """本机向量不可用（没配 token、服务忙、返回看不懂、库损坏）。调用方降级即可。"""


# ---------- 模式 / 指纹 ----------

def enabled():
    """显式启用本地 BGE：TAFFY_KB_BGE_DB 非空才算。关闭时旧提供商逻辑照旧。"""
    return bool(db_path())


def db_path():
    """预编码向量库路径。空串 = 没启用。"""
    return os.environ.get("TAFFY_KB_BGE_DB", "").strip()


def signature():
    """向量空间的指纹：和库里 meta.model 是同一个值，缓存据此判断模型换没换。"""
    return FINGERPRINT


def describe():
    return f"{MODEL} @ 127.0.0.1:18765（本机）"


def progress():
    """补向量的实时计数（后台显示用）。"""
    return dict(_progress)


def reset_progress():
    _progress.update(vectors=0, requests=0, failed=0)


def _hash(text):
    """内容指纹，跟离线预编码进程一致：sha256(正文 utf-8)。"""
    return hashlib.sha256(text.encode("utf-8")).digest()


def _text_of(chunk):
    """从块里取正文；不是字典 / 没有正文就算空块。"""
    if not isinstance(chunk, dict):
        return ""
    text = chunk.get("text")
    return text if isinstance(text, str) else ""


# ---------- 206 请求 ----------

def _http_post(url, headers, payload, timeout):
    """唯一的网络出口。测试替换它；生产上只可能打到固定回环地址。

    allow_redirects=False：回环服务不需要跳转；禁掉跳转，Authorization 头就不会被
    带到别的主机上。
    """
    return _session.post(
        url, headers=headers, json=payload, timeout=timeout, allow_redirects=False
    )


def _sensitive(text):
    """沿用记忆模块的敏感判定：疑似凭据 / 密码的内容不发给向量服务。

    判定本身出错（导入失败 / 正则异常）时按「敏感」处理：宁可这一块不出网、
    少一条向量，也不能因为判定坏了把隐私发出去。
    """
    try:
        from ..memory import _sensitive as memory_sensitive
    except Exception:  # noqa: BLE001
        return True
    try:
        return bool(memory_sensitive(text))
    except Exception:  # noqa: BLE001
        return True


def _unit(vector):
    """校验并归一成 512 维单位向量。任何不对都抛 LocalBgeError（调用方降级）。"""
    try:
        array = np.asarray(vector, dtype=np.float32).reshape(-1)
    except (TypeError, ValueError) as exc:
        raise LocalBgeError("向量格式不对") from exc
    if array.shape != (DIM,):
        raise LocalBgeError("向量维度不对")
    if not np.isfinite(array).all():
        raise LocalBgeError("向量里有非有限值")
    norm = float(np.linalg.norm(array))
    if norm <= 0.0:
        raise LocalBgeError("向量是零向量")
    return array / norm


def _blob(vector):
    """按库里的格式打包：小端 float16（单位向量已在 _unit 里归一过）。"""
    return np.asarray(vector, dtype="<f2").tobytes()


def _request(texts, input_type, timeout):
    """发一次请求，返回校验过的单位向量列表；只发一次，不重试。

    input_type 只允许 query / passage：206 对 query 会加官方中文检索前缀。
    """
    token = os.environ.get("BGE_TOKEN", "").strip()
    if not token:
        raise LocalBgeError("没有配置 BGE_TOKEN")
    headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}
    payload = {"model": MODEL, "input": list(texts), "input_type": input_type}
    _progress["requests"] += 1
    try:
        response = _http_post(BGE_URL, headers, payload, timeout)
    except Exception as exc:  # noqa: BLE001  超时 / 忙 / 断线都只降级
        _progress["failed"] += 1
        raise LocalBgeError(f"本机向量服务请求失败：{type(exc).__name__}") from exc
    if input_type == "passage":
        _sleep(DOC_INTERVAL)          # 文档单条限速：串行慢补，别挤占在线查询
    status = getattr(response, "status_code", 0)
    if status != 200:
        _progress["failed"] += 1
        raise LocalBgeError(f"本机向量服务返回 HTTP {status}")   # 不回显正文
    try:
        rows = (response.json() or {}).get("data") or []
        rows = sorted(rows, key=lambda row: row.get("index", 0))  # 别信它给的顺序
        vectors = [row["embedding"] for row in rows]
    except (AttributeError, KeyError, TypeError, ValueError) as exc:
        _progress["failed"] += 1
        raise LocalBgeError("本机向量服务返回格式不对") from exc
    if len(vectors) != len(texts):
        _progress["failed"] += 1
        raise LocalBgeError("返回条数对不上")
    out = [_unit(vector) for vector in vectors]
    _progress["vectors"] += len(out)
    return out


# ---------- 查询 ----------

def embed_query(text):
    """把检索问题编码成 512 维单位向量；任何问题都返回 None（调用方退回词检索）。

    只发一次、0.25s 预算；超长截到 400 字；疑似凭据不发送。
    """
    if not enabled():
        return None
    if not isinstance(text, str):
        return None
    text = text.strip()
    if not text or _sensitive(text):
        return None
    try:
        return _request([text[:QUERY_MAX_CHARS]], "query", QUERY_TIMEOUT)[0]
    except LocalBgeError:
        return None


def search_similarities(query, passages):
    """网页摘要在线重排。一次查询加一批短文本，不走建库/远程付费向量。"""
    if not enabled() or not passages or len(passages) > 20:
        return None
    texts = [text[:240].strip() for text in passages]
    if any(not text or _sensitive(text) for text in texts):
        return None
    try:
        vector = embed_query(query)
        if vector is None:
            return None
        docs = _request(texts, 'passage', 0.8)
        return [float(np.dot(vector, doc)) for doc in docs]
    except (LocalBgeError, ValueError, TypeError):
        return None


# ---------- 文档编码 ----------

def _doc_pieces(text):
    """超 512 token 的块切成 320 字段分别编码（跟建块用的是同一套 token 估法）。"""
    from ..context import text_tokens

    if text_tokens(text) <= DOC_MAX_TOKENS:
        return [text]
    return [text[start:start + DOC_PIECE_CHARS] for start in range(0, len(text), DOC_PIECE_CHARS)]


def _encode_passage(text):
    """把一段文档编码成单位向量；敏感 / 206 失败返回 None（这一块先缺着，下次再补）。"""
    text = (text or "").strip()
    if not text or _sensitive(text):
        return None
    vectors = []
    for piece in _doc_pieces(text):
        try:
            vectors.append(_request([piece], "passage", DOC_TIMEOUT)[0])
        except LocalBgeError:
            return None
    try:
        return _unit(np.mean(np.stack(vectors), axis=0))
    except LocalBgeError:
        return None


# ---------- 预编码 SQLite 库 ----------

def _connect(path, query_only):
    """一次操作一个连接；读库设 query_only，防手滑写坏。"""
    conn = sqlite3.connect(path, timeout=5.0, isolation_level="" if query_only else None)
    try:
        if query_only:
            conn.execute("PRAGMA query_only = ON")
    except sqlite3.Error:
        conn.close()
        raise
    return conn


def _verify(conn):
    """确认库是隔离离线进程用同一模型建的：meta.model 必须等于模型指纹。"""
    try:
        row = conn.execute("SELECT value FROM meta WHERE key = 'model'").fetchone()
    except sqlite3.Error as exc:
        raise LocalBgeError("向量库缺少 meta 表") from exc
    if row is None or str(row[0]) != FINGERPRINT:
        raise LocalBgeError("向量库模型指纹不符")


def _decode(blob):
    """把库里存的一行解成单位向量；维度损坏 / 非有限 / 零向量都拒绝。"""
    if not isinstance(blob, (bytes, bytearray, memoryview)):
        raise LocalBgeError("向量不是二进制")
    raw = bytes(blob)
    if len(raw) != VECTOR_BYTES:
        raise LocalBgeError("向量长度不对")
    return _unit(np.frombuffer(raw, dtype="<f2").astype(np.float32))


def load_matrix(chunks):
    """按块顺序读预编码向量，返回 (N×512 float32 矩阵, 缺失块数)。

    矩阵一次预分配成单精度：加载完直接常驻，查询就是一次 `matrix @ query`，
    不用每次从 float16 逐块升精度。库里没有的块留零向量并计入缺失（先可查词，
    后台慢慢补）。

    任何异常——没启用、库不存在、指纹不符、维度损坏、非有限、零向量——一律
    返回 (None, N)：调用方据此退回纯词检索，BM25 不受影响。
    """
    chunks = list(chunks or ())
    total = len(chunks)
    if not enabled():
        return None, total
    if not total:
        return np.zeros((0, DIM), dtype=np.float32), 0
    path = db_path()
    if not os.path.isfile(path):
        return None, total

    positions = {}
    for index, chunk in enumerate(chunks):
        positions.setdefault(_hash(_text_of(chunk)), []).append(index)
    matrix = np.zeros((total, DIM), dtype=np.float32)
    found = 0
    conn = None
    try:
        conn = _connect(path, query_only=True)
        _verify(conn)
        for key, value in conn.execute("SELECT k, v FROM vec"):
            slots = positions.get(bytes(key)) if isinstance(key, (bytes, bytearray)) else None
            if not slots:
                continue                # 用不到的行走不校验：少解几千行，只验真正要用的
            matrix[slots] = _decode(value)
            found += len(slots)
    except (sqlite3.Error, LocalBgeError, OSError, TypeError, ValueError):
        return None, total
    finally:
        if conn is not None:
            conn.close()
    return matrix, total - found


def fill_missing(chunks, limit=FILL_LIMIT):
    """把还缺向量的块按内容指纹补进预编码库，单轮最多 limit 条。

    · 先验证库签名，只往**已验证**的库里写，绝不覆盖已有行（INSERT OR IGNORE）；
    · 只挑真正缺失的块编码，没有缺失就一个请求都不发；
    · 每条编码完立刻落盘：后台进程中途被杀，已经补上的也不会白算；
    · 206 忙 / 返回异常 / 敏感内容都只跳过，返回这次真正新增的条数。
    """
    chunks = list(chunks or ())
    try:
        limit = max(0, int(limit))
    except (TypeError, ValueError):
        return 0
    if not enabled() or not limit or not chunks:
        return 0
    path = db_path()
    if not os.path.isfile(path):
        return 0

    conn = None
    try:
        conn = _connect(path, query_only=False)
        _verify(conn)
        known = {bytes(key) for (key,) in conn.execute("SELECT k FROM vec")}
        targets = []
        seen = set()
        for chunk in chunks:
            text = _text_of(chunk)
            if not text.strip():
                continue                  # 空白块没东西可编码
            digest = _hash(text)
            if digest in known or digest in seen:
                continue                  # 库里已有 / 本轮重复
            if _sensitive(text):
                continue                  # 敏感内容不发送，也不占本轮名额
            seen.add(digest)
            targets.append(text)
            if len(targets) >= limit:
                break
        added = 0
        for text in targets:
            vector = _encode_passage(text)
            if vector is None:
                continue
            cursor = conn.execute(
                "INSERT OR IGNORE INTO vec(k, v) VALUES (?, ?)", (_hash(text), _blob(vector))
            )
            if cursor.rowcount > 0:
                added += 1
            conn.commit()             # 尽快落盘
        return added
    except (sqlite3.Error, LocalBgeError, OSError, TypeError, ValueError):
        return 0
    finally:
        if conn is not None:
            conn.close()
