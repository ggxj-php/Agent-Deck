"""独立记忆分析模型：配置状态、Key 归属、后台接口与 generate 调用契约。

覆盖：
1. 默认值：deepseek-v4.1-flash + 复用聊天地址 / Key + 关闭思考，不影响聊天配置；
2. 管理员独立设置模型 / URL / Key / 思考；自定义地址不回退聊天 Key；
3. 改地址旧 Key 作废；设置独立 Key 后聊天地址变动不会把旧 Key 带过去；
4. 清除独立 Key 与恢复默认（复用聊天）的语义；
5. 后台接口权限、校验与状态（不回显 Key）；
6. generate：系统提示 + 用户数据 JSON 单独 user message、非流式、限时、
   不带 tools、关闭思考固定发 enable_thinking=false 且不自动回退重试、
   只返回 JSON 对象、异常脱敏。
"""

import json
from types import SimpleNamespace

import pytest
import requests
from fastapi import HTTPException

from deck import memory_model, settings
from deck.web import admin as admin_mod


class _Resp:
    """假 HTTP 响应：同时提供 status_code / content / json()，和 requests 用法一致。"""

    def __init__(self, status=200, body=None, content=None, json_error=None):
        self.status_code = status
        self._body = body if body is not None else {}
        self._json_error = json_error
        if content is not None:
            self.content = content
        else:
            try:
                self.content = json.dumps(self._body, ensure_ascii=False).encode("utf-8")
            except (TypeError, ValueError):
                self.content = b""

    def json(self):
        if self._json_error is not None:
            raise self._json_error
        return self._body


@pytest.fixture
def cfg(monkeypatch, tmp_path):
    """独立 admin.json + 独立聊天默认值；不读生产配置、不联网。"""
    monkeypatch.setattr(settings, "SETTINGS_PATH", str(tmp_path / "admin.json"))
    monkeypatch.setattr(settings, "_cache", None)
    monkeypatch.setattr(settings, "API_KEY", "sk-chat-env")
    monkeypatch.setattr(settings, "BASE_URL", "https://chat.example/v1")
    monkeypatch.setenv("TAFFY_MEMORY_DB", str(tmp_path / "memory.db"))
    monkeypatch.delenv("MEMORY_VECTOR_MODEL", raising=False)
    monkeypatch.delenv("MEMORY_VECTOR_BASE_URL", raising=False)
    monkeypatch.delenv("MEMORY_VECTOR_API_KEY", raising=False)
    monkeypatch.delenv("MEMORY_VECTOR_DIM", raising=False)
    monkeypatch.delenv("BGE_TOKEN", raising=False)
    # 默认环境里的思考参数名就是 enable_thinking；显式固定，避免 CI 环境变量干扰。
    monkeypatch.setattr(memory_model, "THINKING_PARAM", "enable_thinking")
    monkeypatch.setattr(memory_model, "MEMORY_MODEL_TIMEOUT", 12.5)
    return tmp_path


def _capture(monkeypatch, responses=None, body=None, content=None):
    """替换 memory_model._http_post，记录每次请求并回放给定响应。"""
    calls = []
    queue = list(responses or [])
    default_body = (
        body if body is not None else {"choices": [{"message": {"content": '{"ok": true}'}}]}
    )

    def post(url, headers, payload, timeout):
        calls.append(
            {
                "url": url,
                "headers": dict(headers),
                "payload": json.loads(json.dumps(payload, ensure_ascii=False)),
                "timeout": timeout,
            }
        )
        if queue:
            return queue.pop(0)
        if content is not None:
            return _Resp(200, body={}, content=content)
        return _Resp(200, body=default_body)

    monkeypatch.setattr(memory_model, "_http_post", post)
    return calls


# ---------------- 1. 默认配置与复用 ----------------


def test_默认复用聊天地址与Key并关闭思考(cfg):
    state = settings.memory_model_state()

    assert state["model"] == "deepseek-v4.1-flash"
    assert state["model_override"] == ""
    assert state["default_model"] == settings.MEMORY_MODEL_DEFAULT
    assert state["base_url"] == "https://chat.example/v1"
    assert state["base_mode"] == "reuse"
    assert state["custom_base"] is False
    assert state["key"] == "sk-chat-env"
    assert state["key_source"] == "chat"
    assert state["key_stale"] is False
    assert state["thinking"] is False
    assert state["configured"] is True
    assert settings.memory_model_configured() is True

    view = admin_mod._state()["memory_model"]
    assert view["model"] == "deepseek-v4.1-flash"
    assert view["default_model"] == settings.MEMORY_MODEL_DEFAULT
    assert view["base_url"] == "https://chat.example/v1"
    assert view["base_mode"] == "reuse"
    assert view["key_source"] == "chat"
    assert view["thinking"] is False
    # 状态视图永远不回 Key 原文
    text = json.dumps(view, ensure_ascii=False)
    assert "sk-chat-env" not in text
    assert "key" not in view


def test_复用模式跟随聊天配置变动(cfg):
    settings.update_keys("sk-chat-new", "", "https://new-chat.example/v1", "")

    state = settings.memory_model_state()

    assert state["base_url"] == "https://new-chat.example/v1"
    assert state["key"] == "sk-chat-new"
    assert state["key_source"] == "chat"
    assert state["configured"] is True


# ---------------- 2. 独立设置 ----------------


def test_管理员可独立设置模型地址Key和思考(cfg):
    settings.update_memory_model(
        model="custom-mem-model",
        base_url="https://memory.example/v1/chat/completions/",
        key="sk-mem-only",
        thinking=True,
    )

    state = settings.memory_model_state()

    assert state["model"] == "custom-mem-model"
    assert state["model_override"] == "custom-mem-model"
    assert state["base_url"] == "https://memory.example/v1"
    assert state["base_override"] == "https://memory.example/v1"
    assert state["base_mode"] == "custom"
    assert state["key"] == "sk-mem-only"
    assert state["key_source"] == "dedicated"
    assert state["thinking"] is True
    assert state["configured"] is True
    # 不影响聊天配置
    assert settings.chat_base_url() == "https://chat.example/v1"
    assert settings.chat_key() == "sk-chat-env"


def test_自定义地址不回退聊天Key(cfg):
    settings.update_memory_model(model="m", base_url="https://other.example/v1", thinking=False)

    state = settings.memory_model_state()

    assert state["base_url"] == "https://other.example/v1"
    assert state["key"] == ""
    assert state["key_source"] == "none"
    assert state["configured"] is True  # 自建无鉴权服务允许不带 Key
    view = admin_mod._state()["memory_model"]
    assert view["key_source"] == "none"
    assert "sk-chat-env" not in json.dumps(view, ensure_ascii=False)


def test_清空字段回到默认与复用(cfg):
    settings.update_memory_model(
        model="m", base_url="https://custom.example/v1", key="sk-custom", thinking=True
    )

    state = settings.update_memory_model(model="", base_url="")

    assert state["model"] == settings.MEMORY_MODEL_DEFAULT
    assert state["base_mode"] == "reuse"
    assert state["base_url"] == "https://chat.example/v1"
    # 换回复用接口后旧独立 Key 已作废，回到聊天 Key
    assert state["key"] == "sk-chat-env"
    assert state["key_source"] == "chat"
    # 没改思考就保留
    assert state["thinking"] is True


# ---------------- 3. Key 归属与地址变动 ----------------


def test_同地址留空Key保留_改模型不清Key(cfg):
    settings.update_memory_model(
        model="m", base_url="https://custom.example/v1", key="sk-custom", thinking=False
    )

    state = settings.update_memory_model(model="m2")
    assert state["key"] == "sk-custom"
    assert state["key_source"] == "dedicated"

    # 归一化后仍是同一地址（多了 /chat/completions 后缀），旧 Key 继续有效
    state = settings.update_memory_model(base_url="https://custom.example/v1/chat/completions")
    assert state["base_url"] == "https://custom.example/v1"
    assert state["key"] == "sk-custom"
    assert state["key_source"] == "dedicated"


def test_换地址旧Key作废且换回不复活(cfg):
    settings.update_memory_model(
        model="m", base_url="https://a.example/v1", key="sk-a", thinking=False
    )
    assert settings.memory_model_state()["key_source"] == "dedicated"

    settings.update_memory_model(base_url="https://b.example/v1")
    state = settings.memory_model_state()
    assert state["key"] == ""
    assert state["key_source"] == "none"

    # 再换回旧地址但没重新填 Key：旧 Key 已随换地址作废，不能复活
    settings.update_memory_model(base_url="https://a.example/v1")
    state = settings.memory_model_state()
    assert state["key"] == ""
    assert state["key_source"] == "none"


def test_独立Key不随聊天地址变动泄露(cfg):
    # 复用聊天接口时设置独立 Key，绑定到当前聊天地址
    settings.update_memory_model(key="sk-mem-secret")
    state = settings.memory_model_state()
    assert state["key"] == "sk-mem-secret"
    assert state["key_source"] == "dedicated"

    # 改聊天地址（不改聊天 Key）：旧独立 Key 不会跟去新地址
    settings.update_keys("", "", "https://new-chat.example/v1", "")
    state = settings.memory_model_state()
    assert state["base_url"] == "https://new-chat.example/v1"
    assert state["key"] != "sk-mem-secret"
    assert state["key"] == "sk-chat-env"  # 复用模式回退聊天 Key
    assert state["key_source"] == "chat"
    assert state["key_stale"] is False

    # 旧 Key 已被清除：把聊天地址改回旧地址也不会复活
    settings.update_keys("", "", "https://chat.example/v1", "")
    state = settings.memory_model_state()
    assert state["key"] != "sk-mem-secret"
    assert state["key_source"] == "chat"

    # 后台状态与落盘配置里都不残留旧 Key
    assert "sk-mem-secret" not in json.dumps(admin_mod._state()["memory_model"])
    raw = json.loads((cfg / "admin.json").read_text(encoding="utf-8"))
    assert "sk-mem-secret" not in json.dumps(raw, ensure_ascii=False)


def test_旧绑定Key不会发给新聊天地址(cfg):
    """防御性兜底：就算聊天地址绕过 update_keys 被改了，读取时也不会用旧绑定 Key。"""
    settings.update_memory_model(key="sk-mem-secret")
    data = dict(settings._load())
    data["chat_base"] = "https://new-chat.example/v1"
    settings._write(data)

    state = settings.memory_model_state()

    assert state["key"] == "sk-chat-env"
    assert state["key_source"] == "chat"
    assert state["key_stale"] is True
    assert "sk-mem-secret" not in json.dumps(admin_mod._state()["memory_model"])


def test_自定义地址的独立Key不随聊天地址变动(cfg):
    settings.update_memory_model(
        model="m", base_url="https://custom.example/v1", key="sk-custom", thinking=False
    )
    settings.update_keys("sk-chat-new", "", "https://new-chat.example/v1", "")

    state = settings.memory_model_state()

    assert state["base_url"] == "https://custom.example/v1"
    assert state["key"] == "sk-custom"
    assert state["key_source"] == "dedicated"
    assert state["key_stale"] is False
    assert settings.chat_key() == "sk-chat-new"


# ---------------- 4. 清除与重置 ----------------


def test_清除独立Key的语义(cfg):
    # 复用聊天接口：清除独立 Key 后回到聊天 Key
    settings.update_memory_model(key="sk-mem-secret")
    assert settings.memory_model_state()["key_source"] == "dedicated"
    state = settings.update_memory_model(clear_key=True)
    assert state["key_source"] == "chat"
    assert state["key"] == "sk-chat-env"

    # 自定义接口：清除后无 Key，不回退聊天 Key
    settings.update_memory_model(base_url="https://custom.example/v1")
    settings.update_memory_model(key="sk-custom")
    state = settings.update_memory_model(clear_key=True)
    assert state["key"] == ""
    assert state["key_source"] == "none"
    assert state["configured"] is True
    assert "sk-chat-env" not in json.dumps(admin_mod._state()["memory_model"])


def test_恢复默认(cfg):
    settings.update_memory_model(
        model="m", base_url="https://custom.example/v1", key="sk-custom", thinking=True
    )

    state = settings.reset_memory_model()

    assert state["model"] == "deepseek-v4.1-flash"
    assert state["base_url"] == "https://chat.example/v1"
    assert state["base_mode"] == "reuse"
    assert state["key"] == "sk-chat-env"
    assert state["key_source"] == "chat"
    assert state["thinking"] is False
    raw = json.loads((cfg / "admin.json").read_text(encoding="utf-8"))
    assert "sk-custom" not in json.dumps(raw, ensure_ascii=False)
    assert raw.get("memory_llm_thinking") is None


def test_清除与填写新Key冲突拒绝(cfg, monkeypatch):
    writes = []
    monkeypatch.setattr(settings, "_write", lambda data: writes.append(dict(data)))

    with pytest.raises(ValueError):
        settings.update_memory_model(key="sk-b", clear_key=True)

    assert writes == []


# ---------------- 5. 后台接口 ----------------


def test_后台接口需要管理员权限(cfg, monkeypatch):
    req = admin_mod.MemoryModelConfigRequest(reset=True)

    # 未登录 -> 401
    with pytest.raises(HTTPException) as exc:
        admin_mod.save_memory_model_config(req, SimpleNamespace(cookies={}))
    assert exc.value.status_code == 401

    # 普通用户 -> 403
    monkeypatch.setattr(admin_mod.auth, "resolve_token", lambda token: {"id": 7, "is_admin": 0})
    with pytest.raises(HTTPException) as exc:
        admin_mod.save_memory_model_config(
            req, SimpleNamespace(cookies={admin_mod.auth.COOKIE_NAME: "tok"})
        )
    assert exc.value.status_code == 403


def test_后台保存接口校验(cfg, monkeypatch):
    monkeypatch.setattr(admin_mod, "_require", lambda request: None)

    # 什么都没填 -> 400
    with pytest.raises(HTTPException) as exc:
        admin_mod.save_memory_model_config(admin_mod.MemoryModelConfigRequest(), SimpleNamespace())
    assert exc.value.status_code == 400

    # 清除和填写新 Key 冲突 -> 400
    with pytest.raises(HTTPException) as exc:
        admin_mod.save_memory_model_config(
            admin_mod.MemoryModelConfigRequest(key="sk-new", clear_key=True), SimpleNamespace()
        )
    assert exc.value.status_code == 400

    # 恢复默认不能和修改项一起提交 -> 400
    with pytest.raises(HTTPException) as exc:
        admin_mod.save_memory_model_config(
            admin_mod.MemoryModelConfigRequest(reset=True, model="m"), SimpleNamespace()
        )
    assert exc.value.status_code == 400
    with pytest.raises(HTTPException) as exc:
        admin_mod.save_memory_model_config(
            admin_mod.MemoryModelConfigRequest(reset=True, clear_key=True), SimpleNamespace()
        )
    assert exc.value.status_code == 400

    # 校验失败不写盘、配置保持默认
    info = admin_mod._state()["memory_model"]
    assert info["base_mode"] == "reuse"
    assert info["model"] == settings.MEMORY_MODEL_DEFAULT


def test_后台保存独立生效且只写一次(cfg, monkeypatch):
    monkeypatch.setattr(admin_mod, "_require", lambda request: None)
    writes = []
    original_write = settings._write

    def counting_write(data):
        writes.append(dict(data))
        original_write(data)

    monkeypatch.setattr(settings, "_write", counting_write)

    state = admin_mod.save_memory_model_config(
        admin_mod.MemoryModelConfigRequest(
            model="m",
            base_url="https://custom.example/v1/chat/completions/",
            key="sk-custom",
            thinking=True,
        ),
        SimpleNamespace(),
    )

    assert len(writes) == 1
    payload = writes[0]
    assert payload["memory_llm_model"] == "m"
    assert payload["memory_llm_base"] == "https://custom.example/v1"
    assert payload["memory_llm_key"] == "sk-custom"
    assert payload["memory_llm_key_base"] == "https://custom.example/v1"
    assert payload["memory_llm_thinking"] is True

    info = state["memory_model"]
    assert info["model"] == "m"
    assert info["base_url"] == "https://custom.example/v1"
    assert info["base_mode"] == "custom"
    assert info["thinking"] is True
    assert info["key_source"] == "dedicated"

    # 状态不回显任何 Key；聊天配置与记忆向量配置未受影响
    text = json.dumps(state, ensure_ascii=False)
    assert "sk-custom" not in text
    assert "sk-chat-env" not in text
    assert "key" not in info
    assert settings.chat_key() == "sk-chat-env"
    assert settings.chat_base_url() == "https://chat.example/v1"
    assert settings.memory_vector_model() == settings.MEMORY_DEFAULT_MODEL


@pytest.mark.parametrize(
    "bad",
    [
        "https://user:secret@a.example/v1",
        "https://a.example/v1?token=secret",
        "https://a.example/v1#frag",
        "https:///v1",
        "http://",
        "ftp://a.example/v1",
        "https://a.example/v1 /x",
    ],
)
def test_后台拒绝危险地址且不回显(cfg, monkeypatch, bad):
    monkeypatch.setattr(admin_mod, "_require", lambda request: None)

    with pytest.raises(HTTPException) as exc:
        admin_mod.save_memory_model_config(
            admin_mod.MemoryModelConfigRequest(base_url=bad), SimpleNamespace()
        )
    assert exc.value.status_code == 400
    # 报错信息只说类型，不回显地址里可能混着的凭据
    assert "secret" not in str(exc.value.detail)

    # 被拒后配置仍是默认，坏地址没有被写进去
    info = admin_mod._state()["memory_model"]
    assert info["base_mode"] == "reuse"
    assert info["base_url"] == "https://chat.example/v1"
    assert "secret" not in json.dumps(info, ensure_ascii=False)

    with pytest.raises(ValueError):
        settings.update_memory_model(base_url=bad)


def test_后台清除Key与恢复默认(cfg, monkeypatch):
    monkeypatch.setattr(admin_mod, "_require", lambda request: None)

    state = admin_mod.save_memory_model_config(
        admin_mod.MemoryModelConfigRequest(
            model="m", base_url="https://custom.example/v1", key="sk-custom", thinking=True
        ),
        SimpleNamespace(),
    )
    info = state["memory_model"]
    assert info["base_mode"] == "custom"
    assert info["key_source"] == "dedicated"
    assert info["thinking"] is True

    # 清除独立 Key：自定义地址下变为无 Key，不回退聊天 Key
    state = admin_mod.save_memory_model_config(
        admin_mod.MemoryModelConfigRequest(clear_key=True), SimpleNamespace()
    )
    info = state["memory_model"]
    assert info["key_source"] == "none"
    assert info["configured"] is True
    assert "sk-custom" not in json.dumps(state, ensure_ascii=False)

    # 恢复默认：默认模型 + 复用聊天接口 / 聊天 Key + 关闭思考
    state = admin_mod.save_memory_model_config(
        admin_mod.MemoryModelConfigRequest(reset=True), SimpleNamespace()
    )
    info = state["memory_model"]
    assert info["model"] == settings.MEMORY_MODEL_DEFAULT
    assert info["base_mode"] == "reuse"
    assert info["base_url"] == "https://chat.example/v1"
    assert info["key_source"] == "chat"
    assert info["thinking"] is False
    assert "sk-custom" not in json.dumps(state, ensure_ascii=False)


# ---------------- 6. generate 调用契约 ----------------


def test_generate_默认复用聊天并关闭思考(cfg, monkeypatch):
    calls = _capture(
        monkeypatch,
        body={"choices": [{"message": {"content": '{"items": [], "summary": "ok"}'}}]},
    )
    payload = {"text": "我喜欢喝咖啡", "meta": {"date": "2026-12-26"}}

    result = memory_model.generate("你是记忆分析器", payload)

    assert result == {"items": [], "summary": "ok"}
    assert len(calls) == 1
    call = calls[0]
    assert call["url"] == "https://chat.example/v1/chat/completions"
    assert call["headers"]["Authorization"] == "Bearer sk-chat-env"
    assert call["headers"]["Content-Type"] == "application/json"
    assert call["timeout"] == 12.5
    request = call["payload"]
    assert request["model"] == "deepseek-v4.1-flash"
    assert request["stream"] is False
    assert request["temperature"] == 0
    assert request["max_tokens"] == memory_model.MEMORY_MODEL_MAX_TOKENS
    # 关闭思考时固定发送 false；不携带任何工具
    assert request["enable_thinking"] is False
    assert "tools" not in request
    assert "tool_choice" not in request
    messages = request["messages"]
    assert len(messages) == 2
    assert messages[0] == {"role": "system", "content": "你是记忆分析器"}
    assert messages[1]["role"] == "user"
    # 用户数据是独立一条 user message，内容是纯 JSON；不把数据混进 system
    assert json.loads(messages[1]["content"]) == payload
    assert "我喜欢喝咖啡" in messages[1]["content"]


def test_generate_使用独立配置与思考开关(cfg, monkeypatch):
    settings.update_memory_model(
        model="mem-custom",
        base_url="https://mem.example/v1",
        key="sk-mem",
        thinking=True,
    )
    calls = _capture(monkeypatch)

    memory_model.generate("system", {"x": 1})
    call = calls[0]
    assert call["url"] == "https://mem.example/v1/chat/completions"
    assert call["headers"]["Authorization"] == "Bearer sk-mem"
    assert call["payload"]["model"] == "mem-custom"
    # 开启思考：按既有约定不发送关闭参数，沿用服务商默认思考行为
    assert "enable_thinking" not in call["payload"]

    # 改回关闭后，下一次调用就固定发 enable_thinking=false
    settings.update_memory_model(thinking=False)
    memory_model.generate("system", {"x": 2})
    assert calls[1]["payload"]["enable_thinking"] is False


def test_generate_自定义地址不带聊天Key(cfg, monkeypatch):
    settings.update_memory_model(
        model="m", base_url="https://other.example/v1", key="", thinking=False
    )
    calls = _capture(monkeypatch)

    memory_model.generate("system", {"x": 1})

    call = calls[0]
    assert call["url"] == "https://other.example/v1/chat/completions"
    assert "Authorization" not in call["headers"]
    assert "sk-chat-env" not in json.dumps(call, ensure_ascii=False)


def test_generate_关闭思考参数被拒绝也不自动回退重试(cfg, monkeypatch):
    settings.update_memory_model(
        base_url="https://mem.example/v1", key="sk-mem-secret", thinking=False
    )
    calls = _capture(
        monkeypatch,
        responses=[
            _Resp(
                400,
                {"error": {"message": "unknown parameter enable_thinking; key sk-mem-secret"}},
            )
        ],
    )

    with pytest.raises(memory_model.MemoryModelError) as exc:
        memory_model.generate("system", {"x": 1})

    # 只发一次：绝不能把 enable_thinking 去掉再试一次（那等于自动回退到思考）
    assert len(calls) == 1
    assert calls[0]["payload"]["enable_thinking"] is False
    message = str(exc.value)
    assert "400" in message
    assert "sk-mem-secret" not in message
    assert "enable_thinking" not in message
    assert "unknown parameter" not in message


def test_generate_关闭思考但缺少参数名时拒绝调用(cfg, monkeypatch):
    settings.update_memory_model(base_url="https://mem.example/v1", key="sk-mem")
    monkeypatch.setattr(memory_model, "THINKING_PARAM", "")
    calls = _capture(monkeypatch)

    with pytest.raises(memory_model.MemoryModelError) as exc:
        memory_model.generate("system", {"x": 1})

    assert calls == []
    assert "思考" in str(exc.value)


def test_generate_超时与连接异常都脱敏(cfg, monkeypatch):
    settings.update_memory_model(base_url="https://mem.example/v1", key="sk-mem-secret")

    def timeout(*args, **kwargs):
        raise requests.Timeout("timeout sk-mem-secret")

    monkeypatch.setattr(memory_model, "_http_post", timeout)
    with pytest.raises(memory_model.MemoryModelError) as exc:
        memory_model.generate("system", {"x": 1})
    assert "超时" in str(exc.value)
    assert "sk-mem-secret" not in str(exc.value)

    def broken(*args, **kwargs):
        raise requests.ConnectionError("connection failed sk-mem-secret")

    monkeypatch.setattr(memory_model, "_http_post", broken)
    with pytest.raises(memory_model.MemoryModelError) as exc:
        memory_model.generate("system", {"x": 1})
    assert "请求失败" in str(exc.value)
    assert "sk-mem-secret" not in str(exc.value)


def test_generate_响应JSON解析失败也脱敏(cfg, monkeypatch):
    settings.update_memory_model(base_url="https://mem.example/v1", key="sk-mem-secret")
    _capture(monkeypatch, responses=[_Resp(200, json_error=ValueError("bad sk-mem-secret"))])

    with pytest.raises(memory_model.MemoryModelError) as exc:
        memory_model.generate("system", {"x": 1})

    assert "sk-mem-secret" not in str(exc.value)


@pytest.mark.parametrize(
    "content",
    [
        "not json",
        "[1, 2, 3]",
        '[{"a": 1}]',
        '{"a": NaN}',
        '{"a": Infinity}',
        "123",
        '"just a string"',
        "",
    ],
)
def test_generate_只接受JSON对象(cfg, monkeypatch, content):
    settings.update_memory_model(base_url="https://mem.example/v1", key="sk-mem")
    calls = _capture(monkeypatch, body={"choices": [{"message": {"content": content}}]})

    with pytest.raises(memory_model.MemoryModelError):
        memory_model.generate("system", {"x": 1})

    assert len(calls) == 1


def test_generate_接受代码围栏包裹与前后说明中的JSON对象(cfg, monkeypatch):
    settings.update_memory_model(base_url="https://mem.example/v1", key="sk-mem")
    _capture(
        monkeypatch,
        body={
            "choices": [{"message": {"content": '```json\n{"items": [1], "summary": "好"}\n```'}}]
        },
    )
    assert memory_model.generate("system", {"x": 1}) == {"items": [1], "summary": "好"}

    _capture(
        monkeypatch,
        body={"choices": [{"message": {"content": '结果如下：{"ok": true} 完'}}]},
    )
    assert memory_model.generate("system", {"x": 2}) == {"ok": True}


def test_generate_关闭思考时只回思考内容不算成功(cfg, monkeypatch):
    settings.update_memory_model(base_url="https://mem.example/v1", key="sk-mem")
    calls = _capture(
        monkeypatch,
        body={"choices": [{"message": {"content": "", "reasoning_content": "secret reasoning"}}]},
    )

    with pytest.raises(memory_model.MemoryModelError) as exc:
        memory_model.generate("system", {"x": 1})

    assert len(calls) == 1
    assert "思考" in str(exc.value)
    assert "secret reasoning" not in str(exc.value)


def test_generate_响应过大被拒绝(cfg, monkeypatch):
    settings.update_memory_model(base_url="https://mem.example/v1", key="sk-mem")
    _capture(monkeypatch, content=b"x" * (memory_model.MEMORY_MODEL_MAX_RESPONSE + 1))

    with pytest.raises(memory_model.MemoryModelError) as exc:
        memory_model.generate("system", {"x": 1})

    assert "过大" in str(exc.value)


def test_generate_输入校验与未配置时零请求(cfg, monkeypatch):
    calls = _capture(monkeypatch)

    with pytest.raises(memory_model.MemoryModelError):
        memory_model.generate("", {"x": 1})
    with pytest.raises(memory_model.MemoryModelError):
        memory_model.generate("system", ["not", "dict"])
    with pytest.raises(memory_model.MemoryModelError):
        memory_model.generate("system", {"value": float("nan")})
    assert calls == []

    # 复用聊天但聊天 Key 缺失：不发起请求
    monkeypatch.setattr(settings, "API_KEY", "")
    with pytest.raises(memory_model.MemoryModelError):
        memory_model.generate("system", {"x": 1})
    assert calls == []


def test_generate_缺少接口地址时不发起请求(cfg, monkeypatch):
    settings.memory_model_state()  # 预热缓存，避免误用旧值
    data = dict(settings._load())
    data["chat_base"] = ""
    settings._write(data)
    monkeypatch.setattr(settings, "BASE_URL", "")
    calls = _capture(monkeypatch)

    with pytest.raises(memory_model.MemoryModelError):
        memory_model.generate("system", {"x": 1})

    assert calls == []
    assert settings.memory_model_configured() is False
