"""本机 BGE（206）：查询编码、预编码 SQLite 向量库读取与增量补写。

全部用例只碰临时库和假传输：不连 206、不访问外部网络。
"""

import hashlib
import sqlite3

import numpy as np
import pytest

from deck.kb import local_bge

DIM = 512
URL = "http://127.0.0.1:18765/v1/embeddings"
MODEL = "bge-small-zh-v1.5"


class _Resp:
    """假的 requests 响应：只实现实现里用到的两个属性。"""

    def __init__(self, status_code, body):
        self.status_code = status_code
        self._body = body

    def json(self):
        return self._body


def _basis(axis, dim=DIM):
    """512 维单位基向量。"""
    vector = np.zeros(dim, dtype=np.float32)
    vector[axis] = 1.0
    return vector


def _blob(vector):
    """按库里约定的格式打包：归一化后的小端 float16，1024 字节。"""
    array = np.asarray(vector, dtype=np.float32)
    array = array / np.linalg.norm(array)
    return array.astype("<f2").tobytes()


def _key(text):
    """内容指纹：sha256(正文 utf-8)，跟离线预编码进程一致。"""
    return hashlib.sha256(text.encode("utf-8")).digest()


def _make_db(path, items=(), model=local_bge.FINGERPRINT, extra=None, meta=True):
    """造一个预编码库。items 是 (正文, 向量)，extra 是直接塞进 vec 的 (k, v) 损坏行。"""
    path.unlink(missing_ok=True)
    conn = sqlite3.connect(path)
    conn.execute("CREATE TABLE vec(k BLOB PRIMARY KEY, v BLOB NOT NULL)")
    if meta:
        conn.execute("CREATE TABLE meta(key TEXT PRIMARY KEY, value TEXT NOT NULL)")
        conn.execute("INSERT INTO meta VALUES ('model', ?)", (model,))
    for text, vector in items:
        conn.execute("INSERT INTO vec VALUES (?, ?)", (_key(text), _blob(vector)))
    for key, value in extra or ():
        conn.execute("INSERT OR REPLACE INTO vec VALUES (?, ?)", (key, value))
    conn.commit()
    conn.close()


def _install_206(monkeypatch, handler=None):
    """换掉 HTTP 出口，返回调用记录（地址 / 鉴权头 / 请求体 / 超时）。"""
    calls = []

    def post(url, headers, payload, timeout):
        calls.append(
            {
                "url": url,
                "headers": dict(headers),
                "payload": dict(payload),
                "timeout": timeout,
            }
        )
        if handler is not None:
            result = handler(payload)
            if isinstance(result, Exception):
                raise result
            return result
        rows = [
            {"index": index, "embedding": _basis(index % DIM).tolist()}
            for index in range(len(payload["input"]))
        ]
        return _Resp(200, {"data": rows})

    monkeypatch.setattr(local_bge, "_http_post", post)
    return calls


def _forbid_network(monkeypatch):
    """读库不该联网：任何请求都直接判失败。"""

    def post(*args, **kwargs):
        raise AssertionError("只读向量库不该发网络请求")

    monkeypatch.setattr(local_bge, "_http_post", post)


def _enable(tmp_path, monkeypatch):
    """打开本地模式，返回临时库路径。"""
    path = tmp_path / "kb_bge.sqlite"
    monkeypatch.setenv("TAFFY_KB_BGE_DB", str(path))
    monkeypatch.setenv("BGE_TOKEN", "test-token")
    return path


# ---------- 查询编码 ----------

def test_embed_query_uses_loopback_query_route_and_short_budget(tmp_path, monkeypatch):
    """查询用 query 编码、固定回环地址、0.25s 预算、只发一次。"""
    monkeypatch.delenv("TAFFY_KB_BGE_DB", raising=False)
    assert local_bge.enabled() is False               # 没配库路径就不启用
    _enable(tmp_path, monkeypatch)
    assert local_bge.enabled() is True
    calls = _install_206(monkeypatch)

    assert local_bge.embed_query("") is None
    assert local_bge.embed_query("   ") is None
    assert calls == []                                # 空输入不发请求

    vector = local_bge.embed_query("内存取证 易失性数据的采集顺序")

    assert isinstance(vector, np.ndarray)
    assert vector.shape == (DIM,)
    assert vector.dtype == np.float32
    assert np.isfinite(vector).all()
    assert float(np.linalg.norm(vector)) == pytest.approx(1.0, abs=1e-5)
    assert len(calls) == 1
    call = calls[0]
    assert call["url"] == URL
    assert call["payload"]["model"] == MODEL
    assert call["payload"]["input"] == ["内存取证 易失性数据的采集顺序"]
    assert call["payload"]["input_type"] == "query"
    assert call["timeout"] == local_bge.QUERY_TIMEOUT
    assert local_bge.QUERY_TIMEOUT <= 0.25
    assert call["headers"]["Authorization"] == "Bearer test-token"
    assert local_bge._session.trust_env is False      # 不读 HTTP(S)_PROXY，只连回环


def test_http_post_disables_redirects(tmp_path, monkeypatch):
    """回环服务不需要跳转：禁掉跳转，鉴权头不会被带到别的主机。"""
    _enable(tmp_path, monkeypatch)
    seen = {}

    class _Session:
        def post(self, url, **kwargs):
            seen["url"] = url
            seen.update(kwargs)
            return _Resp(200, {"data": [{"index": 0, "embedding": _basis(0).tolist()}]})

    monkeypatch.setattr(local_bge, "_session", _Session())
    assert local_bge.embed_query("测试") is not None
    assert seen["allow_redirects"] is False
    assert seen["url"] == URL


def test_embed_query_truncates_long_text_and_skips_sensitive(tmp_path, monkeypatch):
    """最多 400 字；疑似凭据绝不出网。"""
    _enable(tmp_path, monkeypatch)
    calls = _install_206(monkeypatch)

    assert local_bge.embed_query("我的密码是 hunter2xyz") is None
    assert calls == []

    local_bge.embed_query("内" * 1000)
    assert local_bge.QUERY_MAX_CHARS == 400
    assert len(calls) == 1
    assert len(calls[0]["payload"]["input"][0]) == 400


@pytest.mark.parametrize("mode", ["busy", "timeout", "bad_json", "short", "nan", "zero"])
def test_embed_query_returns_none_on_bad_response_and_never_retries(
    tmp_path, monkeypatch, mode
):
    """206 忙 / 超时 / 返回异常一律 None，查询不重试（失败由调用方退回词检索）。"""
    _enable(tmp_path, monkeypatch)
    bad = {
        "busy": lambda payload: _Resp(503, {}),
        "timeout": lambda payload: TimeoutError("超时"),
        "bad_json": lambda payload: _Resp(200, {"data": [{"index": 0, "embedding": "x"}]}),
        "short": lambda payload: _Resp(
            200, {"data": [{"index": 0, "embedding": _basis(0, 3).tolist()}]}
        ),
        "nan": lambda payload: _Resp(
            200, {"data": [{"index": 0, "embedding": [float("nan")] * DIM}]}
        ),
        "zero": lambda payload: _Resp(
            200, {"data": [{"index": 0, "embedding": [0.0] * DIM}]}
        ),
    }
    calls = _install_206(monkeypatch, bad[mode])

    assert local_bge.embed_query("内存取证") is None
    assert len(calls) == 1


# ---------- 读预编码库 ----------

def test_load_matrix_fills_chunk_order_and_counts_missing(tmp_path, monkeypatch):
    """按 self.chunks 顺序预分配 float32 矩阵；库里没有的块留零并计数。"""
    path = _enable(tmp_path, monkeypatch)
    _make_db(path, items=[("甲", _basis(0)), ("乙", _basis(1))])
    _forbid_network(monkeypatch)
    chunks = [
        {"source": "a.txt", "page": 1, "text": "甲", "tokens": []},
        {"source": "a.txt", "page": 1, "text": "乙", "tokens": []},
        {"source": "a.txt", "page": 1, "text": "丙", "tokens": []},
    ]

    matrix, missing = local_bge.load_matrix(chunks)

    assert isinstance(matrix, np.ndarray)
    assert matrix.dtype == np.float32
    assert matrix.shape == (3, DIM)
    assert np.allclose(matrix[0], _basis(0))
    assert np.allclose(matrix[1], _basis(1))
    assert not matrix[2].any()
    assert missing == 1


@pytest.mark.parametrize(
    "case", ["no_db", "wrong_model", "no_meta", "short_vector", "nan_vector", "zero_vector"]
)
def test_load_matrix_rejects_unverified_or_corrupt_db(tmp_path, monkeypatch, case):
    """签名没验证过、维度损坏、非有限、零向量：整库拒绝，返回 (None, 块数)。"""
    path = _enable(tmp_path, monkeypatch)
    if case == "wrong_model":
        _make_db(path, items=[("甲", _basis(0))], model="other-model-v0")
    elif case == "no_meta":
        _make_db(path, items=[("甲", _basis(0))], meta=False)
    elif case == "short_vector":
        _make_db(path, extra=[(_key("甲"), b"\x00" * 100)])
    elif case == "nan_vector":
        _make_db(path, extra=[(_key("甲"), np.full(DIM, np.nan, dtype="<f2").tobytes())])
    elif case == "zero_vector":
        _make_db(path, extra=[(_key("甲"), np.zeros(DIM, dtype="<f2").tobytes())])
    _forbid_network(monkeypatch)

    matrix, missing = local_bge.load_matrix([{"text": "甲"}, {"text": "乙"}])

    assert matrix is None
    assert missing == 2


# ---------- 增量补写 ----------

def test_fill_missing_writes_only_new_chunks_and_resumes(tmp_path, monkeypatch):
    """只补库里没有的块，写完立刻落盘；下次读得到、没有缺失就不再发请求。"""
    path = _enable(tmp_path, monkeypatch)
    _make_db(path, items=[("甲", _basis(0))])
    calls = _install_206(
        monkeypatch,
        lambda payload: _Resp(200, {"data": [{"index": 0, "embedding": _basis(5).tolist()}]}),
    )
    chunks = [{"text": "甲"}, {"text": "乙"}]

    assert local_bge.fill_missing(chunks) == 1
    assert len(calls) == 1
    assert calls[0]["payload"]["input"] == ["乙"]           # 已有的不再编码
    assert calls[0]["payload"]["input_type"] == "passage"

    matrix, missing = local_bge.load_matrix(chunks)
    assert missing == 0
    assert np.allclose(matrix[1], _basis(5))

    assert local_bge.fill_missing(chunks) == 0
    assert len(calls) == 1                                # 没有缺失就不碰 206


def test_fill_missing_honours_limit(tmp_path, monkeypatch):
    """单轮最多补 limit 条，调用者在后台循环推进。"""
    path = _enable(tmp_path, monkeypatch)
    _make_db(path)
    calls = _install_206(
        monkeypatch,
        lambda payload: _Resp(200, {"data": [{"index": 0, "embedding": _basis(0).tolist()}]}),
    )
    chunks = [{"text": text} for text in ("甲", "乙", "丙")]

    assert local_bge.fill_missing(chunks, limit=1) == 1
    assert len(calls) == 1
    assert local_bge.fill_missing(chunks, limit=1) == 1
    assert len(calls) == 2
    assert local_bge.fill_missing(chunks, limit=16) == 1
    assert len(calls) == 3


def test_fill_missing_sensitive_chunks_do_not_block_later_ones(tmp_path, monkeypatch):
    """前面一整批都是敏感内容时不占名额：后面的正常块照样补上，不被卡死。"""
    path = _enable(tmp_path, monkeypatch)
    _make_db(path)
    calls = _install_206(
        monkeypatch,
        lambda payload: _Resp(200, {"data": [{"index": 0, "embedding": _basis(0).tolist()}]}),
    )
    secrets = [{"text": f"我的密码是 hunter{index:04d}"} for index in range(20)]
    chunks = secrets + [{"text": "乙"}]

    assert local_bge.fill_missing(chunks, limit=16) == 1
    assert len(calls) == 1
    assert calls[0]["payload"]["input"] == ["乙"]


def test_fill_missing_ignores_duplicate_texts(tmp_path, monkeypatch):
    """同一段正文出现多次只编码一次，重复的也不占 limit 名额。"""
    path = _enable(tmp_path, monkeypatch)
    _make_db(path)
    calls = _install_206(monkeypatch)
    chunks = [{"text": "甲"}, {"text": "甲"}, {"text": "乙"}]

    assert local_bge.fill_missing(chunks, limit=2) == 2
    assert len(calls) == 2
    _, missing = local_bge.load_matrix(chunks)
    assert missing == 0


def test_fill_missing_splits_long_text_and_sleeps_between_documents(
    tmp_path, monkeypatch
):
    """超 512 token 的块切 320 字段编码、取均值再归一；文档请求之间限速。"""
    path = _enable(tmp_path, monkeypatch)
    _make_db(path)
    sleeps = []
    monkeypatch.setattr(local_bge, "_sleep", lambda seconds: sleeps.append(seconds))
    state = {"calls": 0}

    def handler(payload):
        axis = state["calls"] % 2
        state["calls"] += 1
        return _Resp(200, {"data": [{"index": 0, "embedding": _basis(axis).tolist()}]})

    calls = _install_206(monkeypatch, handler)
    long_text = "内" * 700

    assert local_bge.fill_missing([{"text": long_text}], limit=1) == 1

    assert len(calls) == 3
    assert [len(call["payload"]["input"][0]) for call in calls] == [320, 320, 60]
    assert all(call["payload"]["input_type"] == "passage" for call in calls)
    assert len(sleeps) == len(calls)
    assert all(seconds == local_bge.DOC_INTERVAL for seconds in sleeps)
    assert local_bge.DOC_INTERVAL > 0

    matrix, missing = local_bge.load_matrix([{"text": long_text}])
    assert missing == 0
    # 三段分别落在 0 / 1 / 0 三个方向上：先取均值再归一
    expected = np.zeros(DIM, dtype=np.float32)
    expected[0] = 2.0
    expected[1] = 1.0
    expected /= np.linalg.norm(expected)
    assert np.allclose(matrix[0], expected, atol=1e-3)


def test_fill_missing_skips_sensitive_and_unverified_db(tmp_path, monkeypatch):
    """未验证签名的库一律不写；敏感内容不出网；206 失败就一条都不落库。"""
    path = _enable(tmp_path, monkeypatch)
    calls = _install_206(monkeypatch, lambda payload: _Resp(503, {}))
    chunks = [{"text": "我的密码是 hunter2xyz"}, {"text": "乙"}]

    _make_db(path, model="other-model-v0")
    assert local_bge.fill_missing(chunks) == 0
    assert calls == []                                    # 未验证签名：不发请求、不写

    _make_db(path)
    calls.clear()
    assert local_bge.fill_missing(chunks) == 0            # 206 忙：一条都不落库
    assert len(calls) == 1                                # 敏感那条直接跳过，只有「乙」出网
    assert b"hunter2xyz" not in str(calls[0]["payload"]).encode()

    _, missing = local_bge.load_matrix(chunks)
    assert missing == 2
