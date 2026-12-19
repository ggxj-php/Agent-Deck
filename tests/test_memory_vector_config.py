"""长期记忆的向量接口配置：后台可改成任何 OpenAI 兼容 /embeddings，本地只是其中一种。

覆盖：
1. 默认值等价于老的本机 BGE 行为（回环 + BGE_TOKEN + 512 维）；
2. 后台配置覆盖默认值，地址归一化不会重复拼 /embeddings；
3. 本机没有 key 不发请求（老约定），远程 / 内网自建允许不带 key；
4. input_type 只在本机发，云端接口不认这个非标准字段；
5. 全站关闭后：用户开不了、不召回、不写入，但已有数据仍可管理；
6. 换模型 / 维度后旧条目只按关键词算，不报错也不算错分；
7. 后台保存接口的校验与状态字段。
"""
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from deck import memory, settings
from deck.web import admin as admin_mod


class _Resp:
    def __init__(self, status, body):
        self.status_code = status
        self._body = body

    def json(self):
        return self._body


@pytest.fixture
def cfg(monkeypatch, tmp_path):
    """独立 admin.json + 独立记忆库；不读生产配置、不联网。"""
    monkeypatch.setattr(settings, "SETTINGS_PATH", str(tmp_path / "admin.json"))
    monkeypatch.setattr(settings, "_cache", None)
    monkeypatch.setenv("TAFFY_MEMORY_DB", str(tmp_path / "memory.db"))
    monkeypatch.delenv("MEMORY_VECTOR_MODEL", raising=False)
    monkeypatch.delenv("MEMORY_VECTOR_BASE_URL", raising=False)
    monkeypatch.delenv("MEMORY_VECTOR_API_KEY", raising=False)
    monkeypatch.delenv("MEMORY_VECTOR_DIM", raising=False)
    monkeypatch.delenv("BGE_TOKEN", raising=False)
    return tmp_path


def _capture(monkeypatch, vector=None):
    calls = []

    def post(url, headers, payload, timeout):
        calls.append({"url": url, "headers": dict(headers),
                      "payload": dict(payload), "timeout": timeout})
        dim = len(vector) if vector is not None else 3
        rows = [{"index": 0, "embedding": list(vector) if vector is not None else [1.0] + [0.0] * (dim - 1)}]
        return _Resp(200, {"data": rows})

    monkeypatch.setattr(memory, "_http_post", post)
    return calls


def test_默认配置等价于本机_BGE(cfg, monkeypatch):
    monkeypatch.setenv("BGE_TOKEN", "test-token")
    conf = memory._vector_config()

    assert conf["model"] == memory.BGE_MODEL
    assert conf["url"] == memory.BGE_URL
    assert conf["key"] == "test-token"
    assert conf["dim"] == memory.BGE_DIM
    assert conf["local"] is True
    assert conf["timeout"] == memory.BGE_TIMEOUT


def test_后台配置可接云端且地址只补一次_embeddings(cfg):
    settings.update_memory_vector(
        "text-embedding-v4", "https://dashscope.aliyuncs.com/compatible-mode/v1", "sk-test", 1024
    )

    conf = memory._vector_config()

    assert conf["model"] == "text-embedding-v4"
    assert conf["url"] == "https://dashscope.aliyuncs.com/compatible-mode/v1/embeddings"
    assert conf["key"] == "sk-test"
    assert conf["dim"] == 1024
    assert conf["local"] is False
    assert conf["timeout"] == memory.REMOTE_TIMEOUT

    # 已经带 /embeddings 或者末尾多一个斜杠，都不能拼成两条
    settings.update_memory_vector("m", "https://x.example/v1/embeddings/", "", 0)
    assert memory._vector_config()["url"] == "https://x.example/v1/embeddings"


def test_本机没有_key_不发请求(cfg, monkeypatch):
    monkeypatch.setattr(memory, "_http_post", lambda *a, **k: pytest.fail("没有 key 不该打本机服务"))
    assert memory._embed("你好", "query") is None


def test_远程自建不带_key_也能发(cfg, monkeypatch):
    settings.update_memory_vector("local-model", "http://192.168.1.9:8080/v1", "", 8)
    calls = _capture(monkeypatch, vector=[1.0] + [0.0] * 7)

    vector = memory._embed("你好", "query")

    assert vector is not None and vector.shape == (8,)
    assert calls[0]["url"] == "http://192.168.1.9:8080/v1/embeddings"
    assert "Authorization" not in calls[0]["headers"]
    assert calls[0]["payload"] == {"model": "local-model", "input": ["你好"]}
    assert calls[0]["timeout"] == memory.REMOTE_TIMEOUT


def test_本机请求带_input_type_和_Bearer(cfg, monkeypatch):
    monkeypatch.setenv("BGE_TOKEN", "test-token")
    calls = _capture(monkeypatch, vector=[1.0] + [0.0] * 7)

    assert memory._embed("你好", "passage") is not None
    assert calls[0]["payload"]["input_type"] == "passage"
    assert calls[0]["headers"]["Authorization"] == "Bearer test-token"


def test_全站关闭后不能开启_不召回_不写入(cfg):
    settings.set_memory_feature_enabled(True)
    memory.set_enabled(1, True)
    assert memory.remember(1, memory.snapshot(1)["revision"], "我喜欢喝咖啡", "我喜欢喝咖啡") is True

    settings.set_memory_feature_enabled(False)

    with pytest.raises(ValueError):
        memory.set_enabled(2, True)
    assert memory.recall(1, "咖啡") == (None, [])
    assert memory.remember(1, memory.snapshot(1)["revision"], "我喜欢喝茶", "我喜欢喝茶") is False
    # 已有数据仍然可以管理（查看 / 删除 / 关闭）
    assert [item["text"] for item in memory.snapshot(1)["items"]] == ["我喜欢喝咖啡"]
    assert memory.set_enabled(1, False)["enabled"] is False


def test_同地址换模型不同实际维度后旧条目只按关键词(cfg, monkeypatch):
    """同地址换模型、接口实际返回的维度也变了：旧向量身份对不上，只按关键词。

    生产召回走完整的向量请求路径（不会经过 ``memory._embed`` 这个兼容入口），
    所以这里替换的是 HTTP 出口，顺带证明用例全程走假传输、不会误连外网。
    """
    settings.update_memory_vector("small-model", "https://api.example.com/v1", "sk-test", 8)

    calls = []

    def post(url, headers, payload, timeout):
        calls.append({"url": url, "payload": dict(payload)})
        dim = 8 if payload["model"] == "small-model" else 512
        vector = [0.0] * dim
        vector[0] = 1.0
        return _Resp(200, {"data": [{"index": 0, "embedding": vector}]})

    monkeypatch.setattr(memory, "_http_post", post)

    memory.set_enabled(1, True)
    revision = memory.snapshot(1)["revision"]
    assert memory.remember(1, revision, "用户住在杭州", "用户住在杭州") is True
    assert [call["payload"]["model"] for call in calls] == ["small-model"]
    assert memory.last_vector_dim() == 8

    # 同一个地址只换模型和维度：旧条目向量身份对不上，只按关键词参与
    settings.update_memory_vector("big-model", "", "", 512)
    revision, texts = memory.recall(1, "杭州")
    assert texts == ["用户住在杭州"]

    revision, texts = memory.recall(1, "毫不相干的天气")
    assert texts == []

    # 两次查询确实发给了新模型（假传输），维度也按新接口实际返回的算
    assert [call["payload"]["model"] for call in calls[1:]] == ["big-model", "big-model"]
    assert all(call["url"].startswith("https://api.example.com/") for call in calls)
    assert memory.last_vector_dim() == 512


def test_保存接口校验与状态字段(cfg, monkeypatch):
    monkeypatch.setattr(admin_mod, "_require", lambda request: None)

    with pytest.raises(HTTPException) as exc:
        admin_mod.save_memory_config(admin_mod.MemoryConfigRequest(), SimpleNamespace())
    assert exc.value.status_code == 400

    with pytest.raises(HTTPException) as exc:
        admin_mod.save_memory_config(
            admin_mod.MemoryConfigRequest(memory_dim=3), SimpleNamespace()
        )
    assert exc.value.status_code == 400

    with pytest.raises(HTTPException) as exc:
        admin_mod.save_memory_config(
            admin_mod.MemoryConfigRequest(memory_base_url="ftp://x"), SimpleNamespace()
        )
    assert exc.value.status_code == 400

    state = admin_mod.save_memory_config(
        admin_mod.MemoryConfigRequest(
            feature_enabled=False,
            memory_model="text-embedding-3-small",
            memory_base_url="https://api.openai.com/v1",
            memory_key="sk-test",
            memory_dim=1536,
        ),
        SimpleNamespace(),
    )
    info = state["memory"]
    assert info["feature_enabled"] is False
    assert info["model"] == "text-embedding-3-small"
    assert info["base_url"] == "https://api.openai.com/v1"
    assert info["dimension"] == 1536
    assert info["key_source"] == "admin"
    assert info["configured"] is True
    assert "last_dim" in info


def test_后台状态包含记忆配置(cfg):
    state = admin_mod._state()
    info = state["memory"]
    assert info["feature_enabled"] is True
    assert info["model"] == memory.BGE_MODEL
    assert info["base_url"].startswith("http")
    assert info["dimension"] == memory.BGE_DIM
    assert info["semantic_enabled"] is True
    # 默认本机 BGE 服务没有 Key 就不会真的发请求，状态不能谎称已就绪
    assert info["key_source"] == ""
    assert info["configured"] is False


def test_默认本机配好Key后状态就绪(cfg, monkeypatch):
    monkeypatch.setenv("BGE_TOKEN", "test-token")
    info = admin_mod._state()["memory"]
    assert info["key_source"] == "env"
    assert info["configured"] is True
