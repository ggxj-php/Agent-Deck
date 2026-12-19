"""长期记忆隔离回归：凭据跟地址走、语义可单独关、向量带身份、全站关闭的边界。

全是单元级验证：临时 admin.json + 临时 SQLite 库 + 假 HTTP 传输，
不连真实本机 BGE、不访问外网、不碰生产配置。

对应需求（task-1-brief）：
1. 换地址不带任何旧 Key（BGE_TOKEN / 环境 / 后台都算），同一地址留空保留，
   显式清除后连环境兜底也不能复活；
2. 地址的路径 / 端口 / 协议任何一处变了就算换接口；
3. 关闭语义向量后零请求（召回、自动保存、手动编辑都不发）；
4. 旧库升级不丢文本；无身份的旧向量只按关键词，绝不自动重发历史；
5. 同维度换模型 / 换地址时，旧向量不能误命中，身份匹配时才走语义；
6. 全站关闭后 edit 被拒且零请求，查看 / 删除 / 清空 / 关闭仍可用；
7. 召回与写入在等待向量返回期间被全站关闭，不返回旧内容、也不写回；
8. 后台状态不暴露 Key，实际维度不串到别的服务身份上。
"""
import itertools
import json
import sqlite3
from types import SimpleNamespace

import numpy as np
import pytest
from fastapi import HTTPException
from starlette.datastructures import Headers

from deck import auth, memory, settings
from deck.web import admin as admin_mod
from deck.web import memory_api


class _Resp:
    """假的 requests 响应：只实现 memory._embed 用到的两个属性。"""

    def __init__(self, status, body):
        self.status_code = status
        self._body = body

    def json(self):
        return self._body


@pytest.fixture
def cfg(monkeypatch, tmp_path):
    """独立 admin.json + 独立记忆库；清掉所有可能影响断言的环境变量。"""
    monkeypatch.setattr(settings, "SETTINGS_PATH", str(tmp_path / "admin.json"))
    monkeypatch.setattr(settings, "_cache", None)
    # 环境变量在 import config 时就固化了，这里直接把模块常量清空，
    # 免得开发机 / CI 上的 .env 影响用例。
    monkeypatch.setattr(settings, "MEMORY_VECTOR_MODEL", "")
    monkeypatch.setattr(settings, "MEMORY_VECTOR_BASE_URL", "")
    monkeypatch.setattr(settings, "MEMORY_VECTOR_API_KEY", "")
    monkeypatch.setattr(settings, "MEMORY_VECTOR_DIM", 0)
    monkeypatch.setattr(
        memory, "_last_vector", {"dim": 0, "identity": "", "at": 0.0}, raising=False
    )
    monkeypatch.setenv("TAFFY_MEMORY_DB", str(tmp_path / "memory.db"))
    for name in (
        "BGE_TOKEN",
        "MEMORY_VECTOR_MODEL",
        "MEMORY_VECTOR_BASE_URL",
        "MEMORY_VECTOR_API_KEY",
        "MEMORY_VECTOR_DIM",
    ):
        monkeypatch.delenv(name, raising=False)
    return tmp_path


def _vec(index=0, dim=8):
    """第 index 个基向量（单位长度），维度可控。"""
    vector = np.zeros(dim, dtype=np.float32)
    vector[index] = 1.0
    return vector


def _capture(monkeypatch, vector=None):
    """把 memory 的 HTTP 出口换成记录器；返回调用列表。"""
    calls = []
    data = _vec() if vector is None else vector

    def post(url, headers, payload, timeout):
        calls.append(
            {
                "url": url,
                "headers": dict(headers),
                "payload": dict(payload),
                "timeout": timeout,
            }
        )
        return _Resp(200, {"data": [{"index": 0, "embedding": list(data)}]})

    monkeypatch.setattr(memory, "_http_post", post)
    return calls


def _forbid(monkeypatch):
    """任何向量请求都算失败。"""

    def post(*args, **kwargs):
        pytest.fail("这个场景不该发任何向量请求")

    monkeypatch.setattr(memory, "_http_post", post)


def _enable(owner=1):
    return memory.set_enabled(owner, True)["revision"]


def _remember(owner, text):
    """用当前版本号保存一条，返回是否成功。"""
    revision = memory.snapshot(owner)["revision"]
    return memory.remember(owner, revision, text, text)


# ---------- 1. 凭据绑定地址 ----------


def test_后台key绑定实际地址_换地址后不再发送(cfg, monkeypatch):
    settings.update_memory_vector("model-a", "https://a.example/v1", "sk-a", 8)
    assert memory._vector_config()["key"] == "sk-a"

    # 换地址时后台留空 Key：旧 Key 只属于旧地址，不能跟过去
    settings.update_memory_vector("", "https://b.example/v1", "", 0)
    conf = memory._vector_config()
    assert conf["key"] == ""
    assert conf["url"] == "https://b.example/v1/embeddings"

    calls = _capture(monkeypatch)
    assert memory._embed("你好", "query") is not None
    assert "Authorization" not in calls[0]["headers"]


def test_同一地址留空key保留(cfg):
    settings.update_memory_vector("model-a", "https://a.example/v1", "sk-a", 8)

    # 末尾斜杠不算换地址；只改模型、Key 留空 = 不动 Key
    settings.update_memory_vector("model-b", "https://a.example/v1/", "", 0)

    conf = memory._vector_config()
    assert conf["model"] == "model-b"
    assert conf["key"] == "sk-a"


@pytest.mark.parametrize(
    "new_base",
    [
        "http://a.example/v1",            # 协议变了
        "https://a.example:8443/v1",      # 端口变了
        "https://a.example/v2",           # 路径变了
        "https://a.example/v1/v2",        # 路径加了一层
    ],
)
def test_协议端口路径任何一处变化都隔离旧key(cfg, new_base):
    settings.update_memory_vector("model-a", "https://a.example/v1", "sk-a", 8)
    settings.update_memory_vector("", new_base, "", 0)
    assert memory._vector_config()["key"] == ""


def test_显式清key后不回退环境且重载仍无key(cfg, monkeypatch):
    monkeypatch.setenv("BGE_TOKEN", "bge-token")
    monkeypatch.setattr(settings, "MEMORY_VECTOR_API_KEY", "env-key")
    # 默认地址：环境里的 key 本来是可以用的
    assert memory._vector_config()["key"] == "env-key"

    settings.update_memory_vector("", "", "", 0, clear_key=True)
    assert memory._vector_config()["key"] == ""
    assert settings.memory_vector_key_source() == ""

    # 模拟进程重启：丢掉内存缓存，重新读 admin.json，清除标记必须还在
    monkeypatch.setattr(settings, "_cache", None)
    assert memory._vector_config()["key"] == ""
    assert settings.memory_vector_key_source() == ""

    # 本机 BGE 的「没 key 不发请求」老约定继续生效
    _forbid(monkeypatch)
    assert memory._embed("你好", "query") is None


def test_显式清key重载后不带旧后台key(cfg, monkeypatch):
    settings.update_memory_vector("model-a", "https://a.example/v1", "sk-a", 8)
    settings.update_memory_vector("", "", "", 0, clear_key=True)

    monkeypatch.setattr(settings, "_cache", None)
    assert memory._vector_config()["key"] == ""
    assert settings.memory_vector_key_source() == ""


@pytest.mark.parametrize(
    "base",
    [
        "http://127.0.0.1:9999/v1",       # 别的回环端口
        "http://127.0.0.1:18765/v2",      # 同端口不同路径
        "https://127.0.0.1:18765/v1",     # 改了协议
        "http://localhost:18765/v1",      # 同机但主机名不同
        "http://127.0.0.2:18765/v1",      # 宽泛 host 前缀陷阱
        "http://127.0.0.1:18765/v1/other",
    ],
)
def test_BGE_TOKEN只给原默认本机服务(cfg, monkeypatch, base):
    monkeypatch.setenv("BGE_TOKEN", "test-token")

    conf = memory._vector_config()
    assert conf["key"] == "test-token"      # 默认地址照旧用 BGE_TOKEN
    assert conf["local"] is True

    settings.update_memory_vector("bge-small-zh-v1.5", base, "", 0)
    conf = memory._vector_config()
    assert conf["key"] == ""                # 换了地址就不带 BGE_TOKEN
    assert conf["local"] is False           # 也不再按「本机 BGE」特殊处理
    assert conf["timeout"] == memory.REMOTE_TIMEOUT

    calls = _capture(monkeypatch)
    assert memory._embed("你好", "query") is not None
    assert "Authorization" not in calls[0]["headers"]
    # 普通 OpenAI 兼容服务不收非标准的 input_type
    assert calls[0]["payload"] == {"model": "bge-small-zh-v1.5", "input": ["你好"]}


def test_环境key只给环境配置的地址(cfg, monkeypatch):
    monkeypatch.setattr(settings, "MEMORY_VECTOR_API_KEY", "env-key")
    monkeypatch.setattr(settings, "MEMORY_VECTOR_BASE_URL", "https://env.example/v1")
    assert memory._vector_config()["key"] == "env-key"

    settings.update_memory_vector("model-a", "https://other.example/v1", "", 8)
    assert memory._vector_config()["key"] == ""


def test_后台换地址不把后台key带到环境地址(cfg, monkeypatch):
    monkeypatch.setattr(settings, "MEMORY_VECTOR_API_KEY", "env-key")
    settings.update_memory_vector("model-a", "https://a.example/v1", "sk-a", 8)
    assert memory._vector_config()["key"] == "sk-a"

    settings.update_memory_vector("", "https://b.example/v1", "", 0)
    # 后台旧 key 清了，环境 key 也不是给 b.example 的
    assert memory._vector_config()["key"] == ""


def test_并发换地址不会串出_新地址配旧key(cfg, monkeypatch):
    """并发写的时候读侧只拿一次快照，不能出现「新地址 + 旧 Key」这种混搭。"""
    snapshot_a = {
        "memory_model": "model-a",
        "memory_base": "https://a.example/v1",
        "memory_key": "sk-a",
        "memory_key_base": "https://a.example/v1",
        "memory_key_cleared": False,
        "memory_dim": 8,
        "memory_semantic": True,
    }
    snapshot_b = {
        "memory_model": "model-b",
        "memory_base": "https://b.example/v1",
        "memory_key": "",
        "memory_key_base": "",
        "memory_key_cleared": False,
        "memory_dim": 8,
        "memory_semantic": True,
    }
    snapshots = itertools.cycle((snapshot_a, snapshot_b))
    monkeypatch.setattr(settings, "_load", lambda: next(snapshots))

    conf = memory._vector_config()
    assert (conf["key"] == "") == ("b.example" in conf["url"])


def test_旧后台未绑定地址的key不盲用(cfg, monkeypatch):
    """老 admin.json 的 memory_key 没记录绑定地址：来源不清晰，不能拿来发请求。"""
    (cfg / "admin.json").write_text(
        json.dumps(
            {
                "memory_model": "model-a",
                "memory_base": "https://a.example/v1",
                "memory_key": "legacy-key",
                "memory_dim": 8,
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(settings, "_cache", None)

    assert memory._vector_config()["key"] == ""
    assert settings.memory_vector_key_source() == ""
    calls = _capture(monkeypatch)
    assert memory._embed("你好", "query") is not None
    assert "Authorization" not in calls[0]["headers"]


def test_换地址后旧后台key不复活(cfg):
    settings.update_memory_vector("model-a", "https://a.example/v1", "sk-a", 8)
    settings.update_memory_vector("", "https://b.example/v1", "", 0)
    assert memory._vector_config()["key"] == ""
    # 再换回旧地址但没重新填 Key：旧 Key 已随换地址作废，不能复活
    settings.update_memory_vector("", "https://a.example/v1", "", 0)
    assert memory._vector_config()["key"] == ""
    assert settings.memory_vector_key_source() == ""


# ---------- 2. 仅关键词模式（关语义向量）零请求 ----------


def test_默认启用语义向量(cfg):
    assert settings.memory_vector_enabled() is True
    assert admin_mod._state()["memory"]["semantic_enabled"] is True


def test_仅关键词模式零向量请求(cfg, monkeypatch):
    settings.update_memory_vector("model-a", "https://a.example/v1", "sk-a", 8)
    settings.set_memory_vector_enabled(False)
    _forbid(monkeypatch)

    revision = _enable(1)
    assert memory.remember(1, revision, "我喜欢喝咖啡", "我喜欢喝咖啡") is True
    # 关键词仍能召回，且全程没有请求
    assert memory.recall(1, "咖啡")[1] == ["我喜欢喝咖啡"]

    item_id = memory.snapshot(1)["items"][0]["id"]
    edited = memory.edit(1, item_id, "我喜欢喝美式咖啡")
    assert edited["items"][0]["text"] == "我喜欢喝美式咖啡"
    assert memory._embed("你好", "query") is None

    # 关键词模式不落陈旧向量，避免以后重开语义时混进旧空间
    with sqlite3.connect(str(cfg / "memory.db")) as conn:
        rows = conn.execute(
            "SELECT vector, vector_origin FROM memory_items"
        ).fetchall()
    assert rows and all(row[0] is None and row[1] is None for row in rows)


def test_后台保存仅关键词与清key(cfg, monkeypatch):
    monkeypatch.setattr(admin_mod, "_require", lambda request: None)
    settings.update_memory_vector("model-a", "https://a.example/v1", "sk-secret", 8)

    state = admin_mod.save_memory_config(
        admin_mod.MemoryConfigRequest(memory_semantic_enabled=False), SimpleNamespace()
    )
    info = state["memory"]
    assert info["semantic_enabled"] is False
    assert info["key_source"] == "admin"
    # 状态里永远不回 Key 原文
    assert "sk-secret" not in json.dumps(state, ensure_ascii=False)
    assert "key" not in info

    state = admin_mod.save_memory_config(
        admin_mod.MemoryConfigRequest(memory_key_clear=True), SimpleNamespace()
    )
    info = state["memory"]
    assert info["key_source"] == ""
    assert "sk-secret" not in json.dumps(state, ensure_ascii=False)


def test_后台一次保存只写一次盘且开关与地址同时生效(cfg, monkeypatch):
    monkeypatch.setattr(admin_mod, "_require", lambda request: None)
    writes = []
    original_write = settings._write

    def counting_write(data):
        writes.append(dict(data))
        original_write(data)

    monkeypatch.setattr(settings, "_write", counting_write)
    state = admin_mod.save_memory_config(
        admin_mod.MemoryConfigRequest(
            feature_enabled=False,
            memory_semantic_enabled=False,
            memory_model="model-a",
            memory_base_url="https://a.example/v1",
            memory_key="sk-a",
            memory_dim=8,
        ),
        SimpleNamespace(),
    )
    assert len(writes) == 1
    payload = writes[0]
    assert payload["memory_feature"] is False
    assert payload["memory_semantic"] is False
    assert payload["memory_base"] == "https://a.example/v1"
    assert payload["memory_key_base"] == "https://a.example/v1"
    info = state["memory"]
    assert info["feature_enabled"] is False
    assert info["semantic_enabled"] is False
    assert info["base_url"] == "https://a.example/v1"
    assert info["key_source"] == "admin"


def test_后台清除key与填写新key冲突拒绝且不写盘(cfg, monkeypatch):
    monkeypatch.setattr(admin_mod, "_require", lambda request: None)
    settings.update_memory_vector("model-a", "https://a.example/v1", "sk-a", 8)
    writes = []
    monkeypatch.setattr(settings, "_write", lambda data: writes.append(data))

    with pytest.raises(HTTPException) as excinfo:
        admin_mod.save_memory_config(
            admin_mod.MemoryConfigRequest(memory_key_clear=True, memory_key="sk-b"),
            SimpleNamespace(),
        )
    assert excinfo.value.status_code == 400
    assert writes == []
    # 设置层也不接受「又清又填」的含糊更新
    with pytest.raises(ValueError):
        settings.update_memory_vector("", "", "sk-b", 0, clear_key=True)
    assert writes == []
    assert memory._vector_config()["key"] == "sk-a"


@pytest.mark.parametrize(
    "bad",
    [
        "https://user:secret@a.example/v1",
        "https://a.example/v1?token=secret",
        "https://a.example/v1#frag",
        "https:///v1",
        "http://",
    ],
)
def test_危险或不完整的向量地址被拒绝且不泄露(cfg, monkeypatch, bad):
    monkeypatch.setattr(admin_mod, "_require", lambda request: None)
    with pytest.raises(HTTPException) as excinfo:
        admin_mod.save_memory_config(
            admin_mod.MemoryConfigRequest(memory_base_url=bad), SimpleNamespace()
        )
    assert excinfo.value.status_code == 400
    # 报错信息只说类型，不回显地址里可能混着的凭据
    assert "secret" not in str(excinfo.value.detail)
    with pytest.raises(ValueError):
        settings.update_memory_vector("model-a", bad, "sk-a", 8)

    # 被拒后生效配置必须还是原来的默认地址，坏地址没被写进去
    info = admin_mod._state()["memory"]
    assert info["base_url"] == settings.MEMORY_DEFAULT_BASE_URL
    state_text = json.dumps(info, ensure_ascii=False)
    assert "secret" not in state_text
    assert "sk-a" not in state_text
    assert memory._vector_config()["url"] == memory.BGE_URL


def test_环境里的危险地址不进状态也不发请求(cfg, monkeypatch):
    bad = "https://user:secret@a.example/v1?token=secret"
    monkeypatch.setattr(settings, "MEMORY_VECTOR_BASE_URL", bad)
    assert memory._vector_config()["url"] == ""
    info = admin_mod._state()["memory"]
    assert info["base_url"] == ""
    assert info["configured"] is False
    text = json.dumps(info, ensure_ascii=False)
    assert "secret" not in text
    _forbid(monkeypatch)
    assert memory._embed("你好", "query") is None


# ---------- 3. 旧库升级与向量身份 ----------


def _make_legacy_db(path):
    """按老版本的建表语句造一个库：没有向量身份列，但已经有文本和向量。"""
    vector = _vec(index=1, dim=memory.BGE_DIM)
    conn = sqlite3.connect(str(path))
    try:
        conn.executescript(
            """
            CREATE TABLE memory_owners (
                owner    INTEGER PRIMARY KEY,
                enabled  INTEGER NOT NULL DEFAULT 0,
                revision INTEGER NOT NULL DEFAULT 0
            );
            CREATE TABLE memory_items (
                id         INTEGER PRIMARY KEY AUTOINCREMENT,
                owner      INTEGER NOT NULL,
                text       TEXT    NOT NULL,
                vector     BLOB,
                created_at REAL    NOT NULL
            );
            CREATE INDEX idx_memory_items_owner ON memory_items(owner, id);
            """
        )
        conn.execute("INSERT INTO memory_owners VALUES (1, 1, 7)")
        conn.execute(
            "INSERT INTO memory_items(owner, text, vector, created_at) VALUES (?, ?, ?, ?)",
            (1, "用户住在杭州", vector.tobytes(), 0.0),
        )
        conn.commit()
    finally:
        conn.close()


def test_旧库升级不丢文本_旧向量只按关键词(cfg, monkeypatch):
    monkeypatch.setenv("BGE_TOKEN", "test-token")
    _make_legacy_db(cfg / "memory.db")
    # 查询向量和老条目向量完全一致：旧代码会纯语义命中，新代码必须忽略
    calls = _capture(monkeypatch, vector=_vec(index=1, dim=memory.BGE_DIM))

    snap = memory.snapshot(1)
    assert snap["enabled"] is True
    assert snap["revision"] == 7
    assert [item["text"] for item in snap["items"]] == ["用户住在杭州"]

    assert memory.recall(1, "毫不相干的天气")[1] == []
    # 只向量化这轮的查询，绝不自动重发历史正文去补向量
    assert len(calls) == 1
    assert calls[0]["payload"]["input_type"] == "query"

    assert memory.recall(1, "杭州")[1] == ["用户住在杭州"]


def test_同维换模型时旧向量不误命中_身份匹配才语义命中(cfg, monkeypatch):
    settings.update_memory_vector("model-a", "https://a.example/v1", "sk-a", 8)
    calls = _capture(monkeypatch, vector=_vec(index=0, dim=8))
    revision = _enable(1)
    assert memory.remember(1, revision, "用户住在杭州", "用户住在杭州") is True

    # 同维度、同地址，只换模型名：旧向量不在新模型空间里，不能命中
    settings.update_memory_vector("model-b", "", "", 0)
    assert memory.recall(1, "毫不相干的天气")[1] == []

    # 换回原来的模型：身份重新匹配，纯语义可以命中
    settings.update_memory_vector("model-a", "", "", 0)
    assert memory.recall(1, "毫不相干的天气")[1] == ["用户住在杭州"]
    assert calls                                   # 确实发过向量请求


def test_换地址同维时旧向量不误命中(cfg, monkeypatch):
    settings.update_memory_vector("model-a", "https://a.example/v1", "sk-a", 8)
    _capture(monkeypatch, vector=_vec(index=0, dim=8))
    revision = _enable(1)
    assert memory.remember(1, revision, "用户住在杭州", "用户住在杭州") is True

    # 同模型同维度，只换地址：旧向量不能拿新地址的查询去命中
    settings.update_memory_vector("", "https://b.example/v1", "", 0)
    assert memory.recall(1, "毫不相干的天气")[1] == []

    # 换回原地址并补回 key：身份一致，才允许语义命中
    settings.update_memory_vector("", "https://a.example/v1", "sk-a", 0)
    assert memory.recall(1, "毫不相干的天气")[1] == ["用户住在杭州"]


def test_状态维度不串到别的服务身份(cfg, monkeypatch):
    settings.update_memory_vector("tiny", "https://a.example/v1", "sk-a", 8)
    _capture(monkeypatch, vector=_vec(index=0, dim=8))
    assert memory._embed("你好", "query") is not None
    assert memory.last_vector_dim() == 8

    # 换成另一个服务：表单维度换成新的，上一家返回的维度不能拿来冒充
    settings.update_memory_vector("big", "https://b.example/v1", "sk-b", 512)
    info = admin_mod._state()["memory"]
    assert info["dimension"] == 512
    assert info["last_dim"] == 0


@pytest.mark.parametrize(
    "embedding",
    [
        [[1.0] + [0.0] * 7],        # 二维嵌套数组
        [3e38] * 8,                  # 有限值但范数溢出
        [10 ** 400] + [0.0] * 7,     # 数值转换溢出异常
    ],
)
def test_异常向量安全降级(cfg, monkeypatch, embedding):
    settings.update_memory_vector("model-a", "https://a.example/v1", "sk-a", 8)
    calls = []

    def post(url, headers, payload, timeout):
        calls.append(url)
        return _Resp(200, {"data": [{"index": 0, "embedding": embedding}]})

    monkeypatch.setattr(memory, "_http_post", post)
    assert memory._embed("你好", "query") is None
    assert memory.last_vector_dim() == 0
    assert len(calls) == 1


# ---------- 4. 全站关闭的边界 ----------


def test_全站关闭后编辑被拒且零请求_查看删除清空关闭保留(cfg, monkeypatch):
    settings.update_memory_vector("model-a", "https://a.example/v1", "sk-a", 8)
    _capture(monkeypatch, vector=_vec(index=0, dim=8))
    revision = _enable(1)
    assert memory.remember(1, revision, "我喜欢喝咖啡", "我喜欢喝咖啡") is True
    revision = memory.snapshot(1)["revision"]
    assert memory.remember(1, revision, "我在杭州", "我在杭州") is True
    first_id = memory.snapshot(1)["items"][0]["id"]

    settings.set_memory_feature_enabled(False)
    _forbid(monkeypatch)

    with pytest.raises(ValueError):
        memory.edit(1, first_id, "我喜欢喝美式咖啡")
    assert [item["text"] for item in memory.snapshot(1)["items"]] == [
        "我喜欢喝咖啡",
        "我在杭州",
    ]

    # 查看 / 删除 / 清空 / 关闭仍然可用
    memory.remove(1, first_id)
    assert [item["text"] for item in memory.snapshot(1)["items"]] == ["我在杭州"]
    assert memory.set_enabled(1, False)["enabled"] is False
    assert memory.clear(1)["items"] == []


def test_召回等待期间全站关闭不返回旧内容(cfg, monkeypatch):
    monkeypatch.setenv("BGE_TOKEN", "test-token")
    _capture(monkeypatch, vector=_vec(index=0, dim=memory.BGE_DIM))
    revision = _enable(1)
    assert memory.remember(1, revision, "我喜欢喝咖啡", "我喜欢喝咖啡") is True

    def close_during_query(*args, **kwargs):
        settings.set_memory_feature_enabled(False)
        return _Resp(
            200, {"data": [{"index": 0, "embedding": _vec(index=0, dim=memory.BGE_DIM)}]}
        )

    monkeypatch.setattr(memory, "_http_post", close_during_query)
    assert memory.recall(1, "咖啡") == (None, [])


def test_写入等待期间全站关闭不写回(cfg, monkeypatch):
    settings.update_memory_vector("model-a", "https://a.example/v1", "sk-a", 8)
    _capture(monkeypatch, vector=_vec(index=0, dim=8))
    revision = _enable(1)

    def close_during_embed(*args, **kwargs):
        settings.set_memory_feature_enabled(False)
        return _Resp(200, {"data": [{"index": 0, "embedding": _vec(index=0, dim=8)}]})

    monkeypatch.setattr(memory, "_http_post", close_during_embed)
    assert memory.remember(1, revision, "我喜欢喝咖啡", "我喜欢喝咖啡") is False
    assert memory.snapshot(1)["items"] == []


def test_编辑等待期间全站关闭不写回(cfg, monkeypatch):
    settings.update_memory_vector("model-a", "https://a.example/v1", "sk-a", 8)
    _capture(monkeypatch, vector=_vec(index=0, dim=8))
    revision = _enable(1)
    assert memory.remember(1, revision, "我喜欢喝咖啡", "我喜欢喝咖啡") is True
    item_id = memory.snapshot(1)["items"][0]["id"]

    def close_during_embed(*args, **kwargs):
        settings.set_memory_feature_enabled(False)
        return _Resp(200, {"data": [{"index": 0, "embedding": _vec(index=0, dim=8)}]})

    monkeypatch.setattr(memory, "_http_post", close_during_embed)
    with pytest.raises(ValueError):
        memory.edit(1, item_id, "我喜欢喝美式咖啡")
    assert memory.snapshot(1)["items"][0]["text"] == "我喜欢喝咖啡"


def test_全站关闭后编辑接口返回409且零请求(cfg, monkeypatch):
    settings.update_memory_vector("model-a", "https://a.example/v1", "sk-a", 8)
    _capture(monkeypatch, vector=_vec(index=0, dim=8))
    revision = _enable(1)
    assert memory.remember(1, revision, "我喜欢喝咖啡", "我喜欢喝咖啡") is True
    item_id = memory.snapshot(1)["items"][0]["id"]

    settings.set_memory_feature_enabled(False)
    _forbid(monkeypatch)

    token = "session-token"
    request = SimpleNamespace(
        state=SimpleNamespace(user={"id": 1}),
        cookies={auth.COOKIE_NAME: token},
        headers=Headers(
            {
                "x-memory-action": "1",
                "x-memory-scope": memory_api._scope_for(token),
            }
        ),
    )
    with pytest.raises(HTTPException) as excinfo:
        memory_api.edit_memory_item(
            item_id, memory_api.MemoryEdit(text="我喜欢喝美式咖啡"), request
        )
    assert excinfo.value.status_code == 409
