"""Git 工具参数在进入计划 / tool_start / 历史之前就必须被协议严格校验。

用真实 ask_stream 循环 + 假模型 + 假 execute：不调真实接口、不执行真实 Git。
验证模型伪造的带凭据 URL / 额外参数 / 坏 JSON / 重复键不会出现在事件、历史
或下一次模型请求里，也不会被错误执行；合法 Git 与其他工具的原文和
tool_call_id 保持原样。
"""
import json
import threading
import types

import pytest

from deck import core, git_protocol, sandbox
from deck.tools import git_tool


class _Store:
    """内存版 state_store，避免集成测试碰 SQLite。"""

    def __init__(self):
        self.data = {}

    def get(self, kind, default=None):
        return self.data.get(kind, default)

    def set(self, kind, value):
        self.data[kind] = value
        return value

    def delete(self, kind):
        self.data.pop(kind, None)


class _FakeLLM:
    """按顺序吐出预设回复，并记录每次请求实际收到的 messages。"""

    def __init__(self, replies):
        self.replies = list(replies)
        self.calls = []

    def __call__(self, messages, tools, model="", **_kwargs):
        self.calls.append([dict(m) if isinstance(m, dict) else m for m in messages])
        reply = self.replies.pop(0)

        def stream():
            content = reply.get("content") or ""
            if content:
                yield "content", content
            yield "finish", "stop"
            yield "message", reply

        return stream()


class _ToolRecorder:
    """假 execute：记录哪些工具真的被执行了。"""

    def __init__(self):
        self.executed = []
        self._lock = threading.Lock()

    def __call__(self, name, arguments):
        with self._lock:
            self.executed.append(name)
        return {}, f"{name} 结果"


def _tool(name, arguments="{}", call_id=""):
    return {
        "id": call_id or f"call_{name}",
        "type": "function",
        "function": {"name": name, "arguments": arguments},
    }


def _round(content, *tools):
    message = {"role": "assistant", "content": content}
    if tools:
        message["tool_calls"] = list(tools)
    return message


def _agent(monkeypatch, replies):
    llm = _FakeLLM(replies)
    monkeypatch.setattr(core, "stream_chat", llm)
    monkeypatch.setattr(core, "active_specs", lambda extra=(): [git_protocol.SPECS[0]])
    sandbox.set_owner("git_redact_test")
    sandbox.set_session("s")
    return core.DeckAgent(owner="git_redact_test", session_id="s"), llm


@pytest.fixture(autouse=True)
def _restore_sandbox():
    old_owner = sandbox.current_owner()
    old_session = sandbox.current_session()
    yield
    sandbox.set_owner(old_owner)
    sandbox.set_session(old_session)


@pytest.fixture
def env(monkeypatch):
    store = _Store()
    monkeypatch.setattr(core, "state_store", store)
    monkeypatch.setattr(
        core,
        "settings",
        types.SimpleNamespace(
            system_prompt=lambda: "系统提示",
            model_for=lambda vision=False: "fake-model",
            key_for=lambda vision=False: "fake-key",
            base_url_for=lambda vision=False: "",
            context_limit=lambda: 100000,
        ),
    )
    monkeypatch.setattr(
        core,
        "context",
        types.SimpleNamespace(
            estimate=lambda messages: 10,
            usage=lambda messages, limit, compress_at=None: {},
            compress_if_needed=lambda messages, limit=None, keep_recent=None, force=False: None,
            offload_images_before_today=lambda messages, cutoff=None: 0,
            apply_image_budget=lambda messages: (messages, 0),
        ),
    )
    monkeypatch.setattr(
        core,
        "ratelimit",
        types.SimpleNamespace(
            plan=lambda tokens, budget=None: 0.0,
            acquire=lambda tokens, budget=None, max_wait=15.0: 0.0,
            record=lambda tokens: None,
            used=lambda: 0.0,
        ),
    )
    monkeypatch.setattr(core, "usage_mod", types.SimpleNamespace(record=lambda **kwargs: None))
    monkeypatch.setattr(
        core,
        "browser_mod",
        types.SimpleNamespace(
            manager=lambda: types.SimpleNamespace(reset_steps=lambda *a, **k: None)
        ),
    )
    monkeypatch.setattr(core, "kb_router", types.SimpleNamespace(route=lambda text: None))
    monkeypatch.setattr(
        core,
        "skill_router",
        types.SimpleNamespace(
            route=lambda text: None,
            match=lambda text: None,
            MAX_SKILL_CHARS=14000,
        ),
    )
    monkeypatch.setattr(core.download_tool, "set_owner", lambda *a, **k: None)
    monkeypatch.setattr(core.video_mod, "set_owner", lambda *a, **k: None)
    monkeypatch.setattr(core.skills, "enabled_skills", lambda: [])
    monkeypatch.setattr(
        core.skills,
        "load",
        lambda name: (_ for _ in ()).throw(ValueError(f"没有这个技能：{name}")),
    )
    recorder = _ToolRecorder()
    monkeypatch.setattr(core, "execute", recorder)
    # 给足预算 / 轮数，避免治理逻辑干扰本文件要测的拦截。
    monkeypatch.setattr(core, "TURN_TOOL_BUDGET", 99)
    monkeypatch.setattr(core, "TURN_TRIAL_ROUNDS", 99)
    monkeypatch.setattr(core, "SAME_RESULT_LIMIT", 99)
    return types.SimpleNamespace(store=store, recorder=recorder)


def _of_kind(events, kind):
    return [event for event in events if event["type"] == kind]


def _assistant_with_calls(agent):
    return next(
        message
        for message in agent.messages
        if message.get("role") == "assistant" and message.get("tool_calls")
    )


def _tool_message(agent, call_id):
    return next(
        message
        for message in agent.messages
        if message.get("role") == "tool" and message.get("tool_call_id") == call_id
    )


def _assert_not_leaked(events, agent, llm, needle):
    """原文不能出现在任何前端事件、历史消息或后续模型请求里。"""
    for event in events:
        assert needle not in json.dumps(event, ensure_ascii=False)
    assert needle not in json.dumps(agent.messages, ensure_ascii=False)
    for request in llm.calls:
        assert needle not in json.dumps(request, ensure_ascii=False)


SECRET = "leak-secret"
CREDENTIAL_URL = f"https://leak:{SECRET}@github.com/owner/repo.git"


def test_带凭据URL的git调用不进tool_start与历史且不执行(env, monkeypatch):
    invalid = json.dumps({"action": "clone", "path": "proj", "url": CREDENTIAL_URL})
    replies = [
        _round("先克隆", _tool("git", invalid, call_id="call_git_bad")),
        _round("好的"),
    ]
    agent, llm = _agent(monkeypatch, replies)

    events = list(agent.ask_stream("克隆这个仓库"))

    # 1) 不能错误执行
    assert env.recorder.executed == []
    # 2) tool_start 只看到必然被协议拒绝的占位参数 {}，原文不回显
    starts = _of_kind(events, "tool_start")
    assert [event["name"] for event in starts] == ["git"]
    assert starts[0]["arguments"] == "{}"
    _safe_args, rejected = git_tool.sanitize_arguments(json.loads(starts[0]["arguments"]))
    assert rejected is not None  # 占位参数本身也会被协议拒绝
    # 3) tool_end 的参数同样是占位符，回执说明已拒绝
    ends = _of_kind(events, "tool_end")
    assert ends[0]["args"] == {}
    assert "不合法" in ends[0]["result"]
    # 4) 历史里 assistant 参数与 tool 回执都不带原文，tool_call_id 保留
    assistant = _assistant_with_calls(agent)
    assert assistant["tool_calls"][0]["function"]["arguments"] == "{}"
    tool_message = _tool_message(agent, "call_git_bad")
    assert "不合法" in tool_message["content"]
    # 5) 凭据不出现在任何事件 / 历史 / 下一轮请求
    _assert_not_leaked(events, agent, llm, SECRET)
    _assert_not_leaked(events, agent, llm, CREDENTIAL_URL)


_BAD_GIT_ARGUMENTS = [
    pytest.param(
        '{"action": "status", "path": "proj", "token": "leak-me"}',
        id="额外参数",
    ),
    pytest.param(
        '{"action": "status", "path": "proj", "url": "https://leak-me:pw@github.com/o/r.git"}',
        id="动作不允许的url",
    ),
    pytest.param(
        '{"action": "status", "path": "proj", "token": "leak-me"',
        id="非法JSON",
    ),
    pytest.param(
        # 丢掉重复键后本身是合法请求：必须靠重复键检测拒绝，而不能照单执行
        '{"action": "status", "path": "leak-me", "path": "proj"}',
        id="重复键",
    ),
    pytest.param('["leak-me"]', id="非对象"),
    pytest.param('{"action": "status", "path": "proj"} leak-me', id="尾随垃圾"),
]


@pytest.mark.parametrize("bad_arguments", _BAD_GIT_ARGUMENTS)
def test_非法git参数一律拒绝且原文不回显(env, monkeypatch, bad_arguments):
    replies = [
        _round("试试", _tool("git", bad_arguments, call_id="call_git_bad")),
        _round("好吧"),
    ]
    agent, llm = _agent(monkeypatch, replies)

    events = list(agent.ask_stream("操作 git"))

    assert env.recorder.executed == []
    starts = _of_kind(events, "tool_start")
    assert starts[0]["arguments"] == "{}"
    assert _of_kind(events, "tool_end")[0]["args"] == {}
    assert _assistant_with_calls(agent)["tool_calls"][0]["function"]["arguments"] == "{}"
    assert _tool_message(agent, "call_git_bad")["tool_call_id"] == "call_git_bad"
    _assert_not_leaked(events, agent, llm, "leak-me")
    _assert_not_leaked(events, agent, llm, bad_arguments)


def test_合法git调用原样保留并正常执行(env, monkeypatch):
    legal = '{"action": "status", "path": "proj"}'
    replies = [
        _round("看看状态", _tool("git", legal, call_id="call_git_ok")),
        _round("好了"),
    ]
    agent, _llm = _agent(monkeypatch, replies)

    events = list(agent.ask_stream("看看 Git 状态"))

    assert env.recorder.executed == ["git"]
    starts = _of_kind(events, "tool_start")
    assert starts[0]["arguments"] == legal  # 合法参数不被重写 / 规范化
    assistant = _assistant_with_calls(agent)
    assert assistant["tool_calls"][0]["function"]["arguments"] == legal
    assert _tool_message(agent, "call_git_ok")["content"] == "git 结果"
    assert not any("不合法" in str(event.get("result") or "") for event in events)


@pytest.mark.skipif("remote" not in git_protocol.ACTIONS, reason="协议还没启用 remote")
def test_协议新增动作的合法参数不被误拦(env, monkeypatch):
    legal = '{"action": "remote", "path": "proj", "url": "https://github.com/owner/repo.git"}'
    replies = [
        _round("绑定远端", _tool("git", legal, call_id="call_git_remote")),
        _round("好了"),
    ]
    agent, _llm = _agent(monkeypatch, replies)

    events = list(agent.ask_stream("绑定远端仓库"))

    assert env.recorder.executed == ["git"]
    assert _of_kind(events, "tool_start")[0]["arguments"] == legal
    assert _tool_message(agent, "call_git_remote")["content"] == "git 结果"


def test_其他工具参数完全不受影响(env, monkeypatch):
    raw = '{"path": "a:b", "content": "x"}'
    replies = [
        _round("写一下", _tool("write_file", raw, call_id="call_write")),
        _round("好了"),
    ]
    agent, _llm = _agent(monkeypatch, replies)

    events = list(agent.ask_stream("写个文件"))

    assert env.recorder.executed == ["write_file"]
    assert _of_kind(events, "tool_start")[0]["arguments"] == raw
    assert _assistant_with_calls(agent)["tool_calls"][0]["function"]["arguments"] == raw
    assert _tool_message(agent, "call_write")["content"] == "write_file 结果"


def test_同轮混合调用只拦非法git(env, monkeypatch):
    legal = '{"action": "diff", "path": "proj"}'
    bad = json.dumps(
        {
            "action": "clone",
            "path": "proj",
            "url": "https://leak-me:pw@github.com/o/r.git",
        }
    )
    replies = [
        _round(
            "一起",
            _tool("git", legal, call_id="call_ok"),
            _tool("git", bad, call_id="call_bad"),
            _tool("list_files", '{"path": "."}', call_id="call_ls"),
        ),
        _round("完成"),
    ]
    agent, llm = _agent(monkeypatch, replies)

    events = list(agent.ask_stream("一起操作"))

    assert sorted(env.recorder.executed) == ["git", "list_files"]
    git_args = [event["arguments"] for event in _of_kind(events, "tool_start") if event["name"] == "git"]
    assert sorted(git_args) == sorted([legal, "{}"])
    # 三个 tool_call_id 都一一对应回填
    assert _tool_message(agent, "call_ok")["content"] == "git 结果"
    assert "不合法" in _tool_message(agent, "call_bad")["content"]
    assert _tool_message(agent, "call_ls")["content"] == "list_files 结果"
    _assert_not_leaked(events, agent, llm, "leak-me")
