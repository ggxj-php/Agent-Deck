"""用户隔离记忆：默认关、越权、删除、敏感拦截、超时降级、版本失效、有限性。

全部用例只碰临时库和假传输；不连真实 BGE，也不访问外部网络。
"""
import math
import sqlite3
import time

import pytest
import requests

from deck import memory


class _Resp:
    """假的 requests 响应：只实现实现里用到的两个属性。"""

    def __init__(self, status_code, body):
        self.status_code = status_code
        self._body = body

    def json(self):
        return self._body


def _basis(index):
    """512 维单位基向量，方便算余弦。"""
    vector = [0.0] * memory.BGE_DIM
    vector[index] = 1.0
    return vector


def _vector_with_cosine(axis, filler, cosine):
    """造一个和 axis 基向量余弦恰好为 cosine 的单位向量，用来卡阈值。"""
    vector = [0.0] * memory.BGE_DIM
    vector[axis] = cosine
    vector[filler] = math.sqrt(max(0.0, 1.0 - cosine * cosine))
    return vector


def _default_vector(text):
    """按关键词映射到不同基向量：同义内容同向，无关内容正交。"""
    if "咖啡" in text:
        return _basis(0)
    if "杭州" in text or "西湖" in text:
        return _basis(1)
    if "猫" in text:
        return _basis(2)
    return _basis(300)


def _install_bge(monkeypatch, vector=_default_vector, calls=None):
    """把 memory 的 HTTP 出口换成假实现，返回调用记录（含地址 / 头 / 参数）。"""
    calls = [] if calls is None else calls

    def post(url, headers, payload, timeout):
        calls.append({
            "url": url,
            "headers": dict(headers),
            "payload": dict(payload),
            "timeout": timeout,
        })
        text = payload["input"]
        if isinstance(text, list):
            text = text[0]
        return _Resp(200, {"data": [{"index": 0, "embedding": vector(text)}]})

    monkeypatch.setattr(memory, "_http_post", post)
    return calls


def _prepare(tmp_path, monkeypatch, token=False):
    """独立临时库；token=True 时假装配置过 BGE_TOKEN。"""
    monkeypatch.setenv("TAFFY_MEMORY_DB", str(tmp_path / "memory.db"))
    if token:
        monkeypatch.setenv("BGE_TOKEN", "test-token")
    else:
        monkeypatch.delenv("BGE_TOKEN", raising=False)


def _enabled(owner=1):
    """打开记忆并返回当前版本号。"""
    return memory.set_enabled(owner, True)["revision"]


def _remember(owner, source, quote):
    """用当前版本号保存一条，返回 (是否成功, 新版本号)。"""
    revision = memory.snapshot(owner)["revision"]
    return memory.remember(owner, revision, source, quote), revision


# ---------- 默认关与账号隔离 ----------

def test_默认关闭且空快照(tmp_path, monkeypatch):
    _prepare(tmp_path, monkeypatch)
    assert memory.snapshot(1) == {"enabled": False, "revision": 0, "items": []}
    assert memory.recall(1, "咖啡") == (None, [])


@pytest.mark.parametrize("owner", [0, -1, "1", None, True, False, 1.0])
def test_owner必须是正整数(tmp_path, monkeypatch, owner):
    _prepare(tmp_path, monkeypatch)
    with pytest.raises(ValueError):
        memory.snapshot(owner)
    with pytest.raises(ValueError):
        memory.recall(owner, "咖啡")
    with pytest.raises(ValueError):
        memory.set_enabled(owner, True)
    with pytest.raises(ValueError):
        memory.remember(owner, 0, "我喜欢喝咖啡", "我喜欢喝咖啡")


def test_跨账号隔离(tmp_path, monkeypatch):
    _prepare(tmp_path, monkeypatch)
    _enabled(1)
    _remember(1, "我喜欢喝咖啡", "我喜欢喝咖啡")
    assert memory.snapshot(2)["items"] == []
    assert memory.recall(2, "咖啡") == (None, [])

    item_id = memory.snapshot(1)["items"][0]["id"]
    with pytest.raises(KeyError):
        memory.edit(2, item_id, "我喜欢喝茶")
    with pytest.raises(KeyError):
        memory.remove(2, item_id)
    memory.purge(2)                       # 注销别人的账号不能动到我
    assert [item["text"] for item in memory.snapshot(1)["items"]] == ["我喜欢喝咖啡"]


# ---------- 开关、保存、召回 ----------

def test_开启后保存并召回(tmp_path, monkeypatch):
    _prepare(tmp_path, monkeypatch)
    snap = memory.set_enabled(1, True)
    assert snap["enabled"] is True
    source = "我今天喝了咖啡，以后记住我喜欢喝咖啡。"
    assert memory.remember(1, snap["revision"], source, "我喜欢喝咖啡") is True

    items = memory.snapshot(1)["items"]
    assert [item["text"] for item in items] == ["我喜欢喝咖啡"]
    assert set(items[0]) == {"id", "text"}          # 向量和来源不暴露

    revision, texts = memory.recall(1, "咖啡")
    assert revision == memory.snapshot(1)["revision"]
    assert texts == ["我喜欢喝咖啡"]


def test_重复保存幂等(tmp_path, monkeypatch):
    _prepare(tmp_path, monkeypatch)
    _enabled(1)
    assert _remember(1, "我喜欢喝咖啡", "我喜欢喝咖啡")[0] is True
    assert _remember(1, "我喜欢喝咖啡", "我喜欢喝咖啡")[0] is True
    assert len(memory.snapshot(1)["items"]) == 1


def test_未配置_TOKEN_降级关键词(tmp_path, monkeypatch):
    _prepare(tmp_path, monkeypatch)
    _enabled(1)
    assert _remember(1, "我喜欢喝咖啡", "我喜欢喝咖啡")[0] is True
    monkeypatch.setattr(
        memory, "_http_post",
        lambda *args, **kwargs: pytest.fail("没有 BGE_TOKEN 时不该发请求"),
    )
    _, texts = memory.recall(1, "咖啡")
    assert texts == ["我喜欢喝咖啡"]


def test_向量超时降级关键词(tmp_path, monkeypatch):
    _prepare(tmp_path, monkeypatch, token=True)
    calls = []

    def timeout(*args, **kwargs):
        calls.append(1)
        raise requests.Timeout("模拟 250ms 超时")

    monkeypatch.setattr(memory, "_http_post", timeout)
    _enabled(1)
    assert _remember(1, "我喜欢喝咖啡", "我喜欢喝咖啡")[0] is True
    _, texts = memory.recall(1, "咖啡")
    assert texts == ["我喜欢喝咖啡"]
    assert calls                              # 确实尝试过，然后降级


def test_向量语义召回与固定客户端参数(tmp_path, monkeypatch):
    _prepare(tmp_path, monkeypatch, token=True)
    calls = _install_bge(monkeypatch)
    _enabled(1)
    assert _remember(1, "用户住在杭州", "用户住在杭州")[0] is True

    _, texts = memory.recall(1, "西湖在哪个城市")
    assert texts == ["用户住在杭州"]          # 词面对不上，靠向量捞回来

    query_calls = [c for c in calls if c["payload"]["input_type"] == "query"]
    passage_calls = [c for c in calls if c["payload"]["input_type"] == "passage"]
    assert len(query_calls) == 1 and len(passage_calls) == 1
    call = query_calls[0]
    assert call["url"] == "http://127.0.0.1:18765/v1/embeddings"
    assert call["payload"]["model"] == "bge-small-zh-v1.5"
    assert call["headers"]["Authorization"] == "Bearer test-token"
    assert 0 < call["timeout"] <= 0.25


def test_纯语义阈值0_52挡住0_461并保留0_549(tmp_path, monkeypatch):
    """满库实测回归：0.461 无词重合是误入，0.549 无词重合是真命中。"""
    _prepare(tmp_path, monkeypatch, token=True)

    def vector(text):
        if "线性代数" in text:
            return _basis(0)
        if "猫咪" in text:
            return _basis(1)
        if "三角函数" in text:
            return _vector_with_cosine(0, 2, 0.461)   # 与「线性代数」余弦 0.461
        if "找猫" in text:
            return _vector_with_cosine(1, 2, 0.549)   # 与「猫咪」余弦 0.549
        return _basis(300)

    _install_bge(monkeypatch, vector)
    _enabled(1)
    assert _remember(1, "线性代数复习笔记", "线性代数复习笔记")[0] is True
    assert _remember(1, "猫咪行为学", "猫咪行为学")[0] is True

    # 与「线性代数复习笔记」词面零重合，余弦 0.461 < 0.52：不能注入
    assert memory.recall(1, "三角函数怎么算")[1] == []
    # 与「猫咪行为学」词面零重合，余弦 0.549 >= 0.52：必须召回
    assert memory.recall(1, "真的找猫")[1] == ["猫咪行为学"]


def test_无关查询不注入(tmp_path, monkeypatch):
    _prepare(tmp_path, monkeypatch, token=True)
    _install_bge(monkeypatch)
    _enabled(1)
    assert _remember(1, "我喜欢喝咖啡", "我喜欢喝咖啡")[0] is True
    assert _remember(1, "用户住在杭州", "用户住在杭州")[0] is True
    assert memory.recall(1, "今天天气怎么样")[1] == []


def test_召回最多三条(tmp_path, monkeypatch):
    _prepare(tmp_path, monkeypatch)
    _enabled(1)
    for index in range(4):
        assert _remember(1, f"咖啡偏好第{index}条", f"咖啡偏好第{index}条")[0] is True
    _, texts = memory.recall(1, "咖啡")
    assert len(texts) == memory.MAX_RECALL == 3


# ---------- 管理操作与版本失效 ----------

def test_删除后不可召回(tmp_path, monkeypatch):
    _prepare(tmp_path, monkeypatch)
    _enabled(1)
    assert _remember(1, "我喜欢喝咖啡", "我喜欢喝咖啡")[0] is True
    item_id = memory.snapshot(1)["items"][0]["id"]

    snap = memory.remove(1, item_id)
    assert snap["items"] == []
    assert memory.recall(1, "咖啡")[1] == []
    with pytest.raises(KeyError):
        memory.remove(1, item_id)


def test_清空编辑删除使旧版本失效(tmp_path, monkeypatch):
    _prepare(tmp_path, monkeypatch)
    revision = _enabled(1)
    stale = revision
    assert memory.remember(1, revision, "我喜欢喝咖啡", "我喜欢喝咖啡") is True
    assert memory.remember(1, stale, "我在杭州", "我在杭州") is False   # 旧版本写入失败

    memory.clear(1)
    assert memory.snapshot(1)["items"] == []
    assert memory.remember(1, stale, "我在杭州", "我在杭州") is False

    revision = memory.snapshot(1)["revision"]
    assert memory.remember(1, revision, "我在杭州", "我在杭州") is True
    item_id = memory.snapshot(1)["items"][0]["id"]
    memory.edit(1, item_id, "我住在上海")
    assert memory.remember(1, revision, "我喜欢猫", "我喜欢猫") is False

    current = memory.snapshot(1)["revision"]
    assert memory.remember(1, current, "我喜欢猫", "我喜欢猫") is True
    cat_id = [i["id"] for i in memory.snapshot(1)["items"] if i["text"] == "我喜欢猫"][0]
    memory.remove(1, cat_id)
    assert memory.remember(1, current, "我养了一只狗", "我养了一只狗") is False


def test_关闭后禁写禁召回但保留管理(tmp_path, monkeypatch):
    _prepare(tmp_path, monkeypatch)
    _enabled(1)
    assert _remember(1, "我喜欢喝咖啡", "我喜欢喝咖啡")[0] is True

    snap = memory.set_enabled(1, False)
    assert snap["enabled"] is False
    assert [item["text"] for item in snap["items"]] == ["我喜欢喝咖啡"]
    assert memory.recall(1, "咖啡") == (None, [])
    assert memory.remember(1, snap["revision"], "我喜欢喝咖啡", "我喜欢喝咖啡") is False

    item_id = snap["items"][0]["id"]
    with pytest.raises(ValueError):          # 关闭时管理端也不能改内容
        memory.edit(1, item_id, "我喜欢喝美式咖啡")
    assert memory.snapshot(1)["items"][0]["text"] == "我喜欢喝咖啡"

    memory.set_enabled(1, True)
    edited = memory.edit(1, item_id, "我喜欢喝美式咖啡")
    assert edited["items"][0]["text"] == "我喜欢喝美式咖啡"
    assert memory.recall(1, "咖啡")[1] == ["我喜欢喝美式咖啡"]


def test_管理参数校验(tmp_path, monkeypatch):
    _prepare(tmp_path, monkeypatch)
    _enabled(1)
    assert _remember(1, "我喜欢喝咖啡", "我喜欢喝咖啡")[0] is True
    item_id = memory.snapshot(1)["items"][0]["id"]

    for bad in ["", "   ", "咖" * (memory.MAX_TEXT + 1), "我的密码是 abc12345"]:
        with pytest.raises(ValueError):
            memory.edit(1, item_id, bad)
    with pytest.raises(KeyError):
        memory.edit(1, 999999, "我喜欢喝茶")
    with pytest.raises(KeyError):
        memory.remove(1, 999999)
    with pytest.raises(ValueError):
        memory.set_enabled(1, "yes")


def test_编辑越权或关闭时不发网络(tmp_path, monkeypatch):
    _prepare(tmp_path, monkeypatch, token=True)
    monkeypatch.delenv("BGE_TOKEN", raising=False)     # 先无向量地存一条
    _enabled(1)
    assert _remember(1, "我喜欢喝咖啡", "我喜欢喝咖啡")[0] is True
    item_id = memory.snapshot(1)["items"][0]["id"]

    monkeypatch.setenv("BGE_TOKEN", "test-token")
    calls = _install_bge(monkeypatch)
    with pytest.raises(KeyError):                      # 别人的 id：校验就拦下
        memory.edit(2, item_id, "我喜欢喝美式咖啡")
    with pytest.raises(KeyError):                      # 不存在：也先拦下
        memory.edit(1, 999999, "我喜欢喝美式咖啡")
    memory.set_enabled(1, False)
    with pytest.raises(ValueError):                    # 关闭：先拦下
        memory.edit(1, item_id, "我喜欢喝美式咖啡")
    assert calls == []                                 # 以上都没有联网
    assert memory.snapshot(1)["items"][0]["text"] == "我喜欢喝咖啡"


def test_purge删除数据并重置开关(tmp_path, monkeypatch):
    _prepare(tmp_path, monkeypatch)
    _enabled(1)
    assert _remember(1, "我喜欢喝咖啡", "我喜欢喝咖啡")[0] is True
    assert memory.purge(1) is None
    assert memory.snapshot(1) == {"enabled": False, "revision": 0, "items": []}
    assert memory.recall(1, "咖啡") == (None, [])


def test_关闭时不发向量请求(tmp_path, monkeypatch):
    _prepare(tmp_path, monkeypatch, token=True)
    _enabled(1)
    memory.set_enabled(1, False)
    monkeypatch.setattr(
        memory, "_http_post",
        lambda *args, **kwargs: pytest.fail("关闭时不该发向量请求"),
    )
    revision = memory.snapshot(1)["revision"]
    assert memory.remember(1, revision, "我喜欢喝咖啡", "我喜欢喝咖啡") is False
    assert memory.recall(1, "咖啡") == (None, [])


# ---------- 敏感信息 ----------

@pytest.mark.parametrize("source", [
    "我的密码是 hunter2，记住我不吃香菜",
    "数据库在 postgres://root:s3cret@db.local:5432/app",
    "接口 key 是 sk-abcdefghijklmnopqrstuvwx",
    "口令：abc12345",
    "token=ghp_abcdefghijklmnopqrstuvwxyz1234",
    "-----BEGIN RSA PRIVATE KEY-----",
])
def test_敏感来源整体拦截且不联网(tmp_path, monkeypatch, source):
    _prepare(tmp_path, monkeypatch, token=True)
    _enabled(1)
    calls = _install_bge(monkeypatch)
    source = source + "，我不吃香菜"
    assert memory.remember(
        1, memory.snapshot(1)["revision"], source, "我不吃香菜") is False
    assert calls == []                       # 传输前就拦下
    assert memory.snapshot(1)["items"] == []


def test_敏感查询不传给向量服务(tmp_path, monkeypatch):
    _prepare(tmp_path, monkeypatch)
    _enabled(1)
    assert _remember(1, "我喜欢喝咖啡", "我喜欢喝咖啡")[0] is True

    monkeypatch.setenv("BGE_TOKEN", "test-token")
    calls = _install_bge(monkeypatch)
    revision, texts = memory.recall(1, "我的密码是 sk-abcdefghijklmnop 咖啡")
    assert calls == []
    assert revision is not None               # 本轮回合仍可继续
    assert isinstance(texts, list)           # 不外传，也不炸


@pytest.mark.parametrize("secret", [
    "xP43jA78qz",                            # 合成混合裸密码
    "密钥sk-abcdefghijklmnop",               # 中文紧邻 key
    "验证码 123456",
    "手机号 13800138000",
    "身份证 110101199001011234",
    "密码\nhunter2",                         # 换行后的口令
    "https://example.com/reset?token=abc123",  # URL 参数里的凭据
    "github_pat_11ABCDEFG0123456789",
])
def test_更多敏感形态整体拦截(tmp_path, monkeypatch, secret):
    _prepare(tmp_path, monkeypatch, token=True)
    _enabled(1)
    calls = _install_bge(monkeypatch)
    source = secret + "，我不吃香菜"
    assert memory.remember(
        1, memory.snapshot(1)["revision"], source, "我不吃香菜") is False
    assert calls == []
    assert memory.snapshot(1)["items"] == []


def test_敏感内容不能用管理接口写回(tmp_path, monkeypatch):
    _prepare(tmp_path, monkeypatch)
    _enabled(1)
    assert _remember(1, "我喜欢喝咖啡", "我喜欢喝咖啡")[0] is True
    item_id = memory.snapshot(1)["items"][0]["id"]
    with pytest.raises(ValueError):
        memory.edit(1, item_id, "密码是 hunter2")
    assert memory.snapshot(1)["items"][0]["text"] == "我喜欢喝咖啡"


# ---------- 自动保存的片段约束 ----------

def test_片段必须是本轮原文连续片段(tmp_path, monkeypatch):
    _prepare(tmp_path, monkeypatch)
    revision = _enabled(1)
    assert memory.remember(1, revision, "我喜欢喝咖啡", "我喝咖啡") is False
    assert memory.remember(1, revision, "我喜欢喝咖啡", "我喜欢喝茶") is False
    assert memory.snapshot(1)["items"] == []
    assert memory.remember(1, revision, "我喜欢喝咖啡", "我喜欢喝咖啡") is True

    revision = memory.snapshot(1)["revision"]
    assert memory.remember(1, revision, None, "我喜欢喝咖啡") is False
    assert memory.remember(1, revision, "我喜欢喝咖啡", None) is False
    assert memory.remember(1, revision, "", "我喜欢喝咖啡") is False
    assert memory.remember(1, revision, "我喜欢喝咖啡", "") is False


def test_单条最长160字(tmp_path, monkeypatch):
    _prepare(tmp_path, monkeypatch)
    revision = _enabled(1)
    assert memory.remember(1, revision, "咖" * 161, "咖" * 161) is False
    assert memory.remember(1, revision, "咖" * 160, "咖" * 160) is True
    assert memory.snapshot(1)["items"][0]["text"] == "咖" * 160


def test_每人最多200条(tmp_path, monkeypatch):
    _prepare(tmp_path, monkeypatch)
    monkeypatch.setattr(memory, "MAX_ITEMS", 2)
    _enabled(1)
    assert _remember(1, "事实甲", "事实甲")[0] is True
    assert _remember(1, "事实乙", "事实乙")[0] is True
    assert _remember(1, "事实丙", "事实丙")[0] is False
    assert len(memory.snapshot(1)["items"]) == 2


def test_来源超长拒绝自动保存(tmp_path, monkeypatch):
    _prepare(tmp_path, monkeypatch, token=True)
    calls = _install_bge(monkeypatch)
    _enabled(1)
    source = "我喜欢喝咖啡" + "啊" * (memory.MAX_SOURCE + 100)
    assert memory.remember(
        1, memory.snapshot(1)["revision"], source, "我喜欢喝咖啡") is False
    assert calls == []                        # 超长来源既不扫也不发向量
    assert memory.snapshot(1)["items"] == []


def test_超长召回查询只发受控长度(tmp_path, monkeypatch):
    _prepare(tmp_path, monkeypatch, token=True)
    calls = _install_bge(monkeypatch)
    _enabled(1)
    assert _remember(1, "我喜欢喝咖啡", "我喜欢喝咖啡")[0] is True

    long_query = "咖啡" + "长" * 1500
    revision, texts = memory.recall(1, long_query)
    assert revision is not None
    assert texts == ["我喜欢喝咖啡"]          # 开头片段仍能向量命中
    query_calls = [c for c in calls if c["payload"]["input_type"] == "query"]
    assert len(query_calls) == 1
    sent = query_calls[0]["payload"]["input"][0]
    assert len(sent) <= memory.EMBED_QUERY_CHARS < len(long_query)
    assert "咖啡" in sent


# ---------- 竞态与存储位置 ----------

def test_保存期间清空或关闭则不写回(tmp_path, monkeypatch):
    _prepare(tmp_path, monkeypatch, token=True)

    def clear_then_embed(*args, **kwargs):
        memory.clear(1)
        return _Resp(200, {"data": [{"index": 0, "embedding": _basis(0)}]})

    monkeypatch.setattr(memory, "_http_post", clear_then_embed)
    revision = _enabled(1)
    assert memory.remember(1, revision, "我喜欢喝咖啡", "我喜欢喝咖啡") is False
    assert memory.snapshot(1)["items"] == []

    def close_then_embed(*args, **kwargs):
        memory.set_enabled(1, False)
        return _Resp(200, {"data": [{"index": 0, "embedding": _basis(0)}]})

    monkeypatch.setattr(memory, "_http_post", close_then_embed)
    revision = _enabled(1)
    assert memory.remember(1, revision, "我喜欢喝咖啡", "我喜欢喝咖啡") is False
    assert memory.snapshot(1)["items"] == []


def test_召回请求后复核开关与版本(tmp_path, monkeypatch):
    _prepare(tmp_path, monkeypatch, token=True)
    _install_bge(monkeypatch)
    _enabled(1)
    assert _remember(1, "我喜欢喝咖啡", "我喜欢喝咖啡")[0] is True

    def close_during_query(*args, **kwargs):
        memory.set_enabled(1, False)
        return _Resp(200, {"data": [{"index": 0, "embedding": _basis(0)}]})

    monkeypatch.setattr(memory, "_http_post", close_during_query)
    assert memory.recall(1, "咖啡") == (None, [])

    memory.set_enabled(1, True)

    def clear_during_query(*args, **kwargs):
        memory.clear(1)
        return _Resp(200, {"data": [{"index": 0, "embedding": _basis(0)}]})

    monkeypatch.setattr(memory, "_http_post", clear_during_query)
    assert memory.recall(1, "咖啡") == (None, [])


@pytest.mark.parametrize("bad", [float("nan"), float("inf"), float("-inf")])
def test_非有限向量不参与召回(tmp_path, monkeypatch, bad):
    _prepare(tmp_path, monkeypatch, token=True)
    vector = [0.0] * memory.BGE_DIM
    vector[1] = bad

    def broken(*args, **kwargs):
        return _Resp(200, {"data": [{"index": 0, "embedding": vector}]})

    monkeypatch.setattr(memory, "_http_post", broken)
    _enabled(1)
    assert _remember(1, "用户住在杭州", "用户住在杭州")[0] is True   # 丢向量仍能存文字
    assert memory.recall(1, "西湖在哪个城市")[1] == []            # 坏向量不算命中


def test_数据库忙时快速失败(tmp_path, monkeypatch):
    _prepare(tmp_path, monkeypatch)
    _enabled(1)
    revision = memory.snapshot(1)["revision"]
    lock = sqlite3.connect(str(tmp_path / "memory.db"), timeout=0.1, isolation_level=None)
    try:
        lock.execute("BEGIN IMMEDIATE")
        started = time.monotonic()
        saved = memory.remember(1, revision, "我喜欢喝咖啡", "我喜欢喝咖啡")
        elapsed = time.monotonic() - started
    finally:
        lock.execute("ROLLBACK")
        lock.close()
    assert saved is False
    assert elapsed < 1.0                      # sqlite busy 上限 100ms，不能卡聊天
    assert memory.snapshot(1)["items"] == []


def test_库文件在环境变量指定的绝对路径(tmp_path, monkeypatch):
    db = tmp_path / "private" / "memory.db"
    monkeypatch.setenv("TAFFY_MEMORY_DB", str(db))
    memory.set_enabled(1, True)
    assert db.exists()


def test_拒绝相对路径(tmp_path, monkeypatch):
    monkeypatch.setenv("TAFFY_MEMORY_DB", "relative/memory.db")
    with pytest.raises(ValueError):
        memory.snapshot(1)
