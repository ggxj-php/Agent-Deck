"""熔断必须在工具真正执行前生效（core 调用阶段），不能只回一句话还照跑。

tests/test_fuse.py / test_fuse_scope.py 只测 TurnFuse 自身的判定；这里用真实的
ask_stream 循环 + 假模型 + 假工具，验证：

- 局部熔断的工具不会被执行（不会产生重复副作用）；
- 预算跨线时只拦后面的，批内没超额的照常执行；
- 局部熔断后其他工具仍要计预算，跨线升级成整轮停；
- 已经整轮熔断后不再执行任何工具，也不会被重复结果收窄回局部。
"""
import threading
import types

import pytest

from deck import core, sandbox
from deck.fuse import TurnFuse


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
    monkeypatch.setattr(core, "active_specs", lambda extra=(): [])
    sandbox.set_owner("fuse_exec_test")
    sandbox.set_session("s")
    return core.DeckAgent(owner="fuse_exec_test", session_id="s"), llm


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
    # 默认给足预算/轮数，单独用例再改小；避免误拦正常任务。
    monkeypatch.setattr(core, "TURN_TOOL_BUDGET", 99)
    monkeypatch.setattr(core, "TURN_TRIAL_ROUNDS", 99)
    monkeypatch.setattr(core, "SAME_RESULT_LIMIT", 99)
    return types.SimpleNamespace(store=store, recorder=recorder)


def _blocked_ends(events, name):
    return [
        event
        for event in events
        if event["type"] == "tool_end"
        and event["name"] == name
        and "已熔断" in str(event.get("result") or "")
    ]


# ---------------- TurnFuse 自身 ----------------


def test_全局熔断不会被重复结果收窄回局部():
    fuse = TurnFuse(tool_budget=1, trial_rounds=99, same_result_limit=2)
    fuse.observe_call()
    fuse.observe_call()  # 2 > 1，整轮停
    assert fuse.active and fuse.global_stop
    for _ in range(3):
        fuse.observe_result("run_code", "一模一样的结果")
    # 不能因为某个工具重复就把全局收窄成「只拦 run_code」
    assert fuse.global_stop is True
    assert fuse.blocked_tools == set()
    assert fuse.is_blocked("run_code")
    assert fuse.is_blocked("write_file")


def test_局部熔断后预算跨线升级为全局():
    fuse = TurnFuse(tool_budget=2, trial_rounds=99, same_result_limit=2)
    fuse.observe_result("run_code", "一样的结果")
    fuse.observe_result("run_code", "一样的结果")
    assert fuse.active and not fuse.global_stop  # 先局部
    fuse.observe_call()
    fuse.observe_call()
    assert not fuse.global_stop
    fuse.observe_call()  # 第 3 次 > 预算 2
    assert fuse.global_stop is True
    assert fuse.is_blocked("write_file")


# ---------------- 真实 ask_stream 循环 ----------------


def test_正常工具照常执行(env, monkeypatch):
    replies = [
        _round("先看一下", _tool("list_files", '{"path": "."}')),
        _round("完成"),
    ]
    agent, _llm = _agent(monkeypatch, replies)
    events = list(agent.ask_stream("列一下文件"))

    assert env.recorder.executed == ["list_files"]
    assert not _blocked_ends(events, "list_files")
    assert not any("工具熔断" in str(e.get("text") or "") for e in events)


def test_局部熔断后该工具不再真正执行(env, monkeypatch):
    monkeypatch.setattr(core, "SAME_RESULT_LIMIT", 3)
    replies = [
        _round("第1次", _tool("run_code", '{"code": "print(1)"}')),
        _round("第2次", _tool("run_code", '{"code": "print(1)"}')),
        _round("第3次", _tool("run_code", '{"code": "print(1)"}')),
        _round(
            "第4次",
            _tool("run_code", '{"code": "print(1)"}'),
            _tool("write_file", '{"path": "a.txt", "content": "x"}'),
        ),
        _round("完成"),
    ]
    agent, _llm = _agent(monkeypatch, replies)
    events = list(agent.ask_stream("跑一下代码"))

    # 前 3 次正常执行；第 4 次 run_code 已被熔断，不能再有副作用
    assert env.recorder.executed == ["run_code", "run_code", "run_code", "write_file"]
    assert len(_blocked_ends(events, "run_code")) == 1


def test_预算跨线只拦后续保留批内未超额(env, monkeypatch):
    monkeypatch.setattr(core, "TURN_TOOL_BUDGET", 2)
    replies = [
        _round(
            "批量",
            _tool("tool_a"),
            _tool("tool_b"),
            _tool("tool_c"),
        ),
        _round("完成"),
    ]
    agent, _llm = _agent(monkeypatch, replies)
    events = list(agent.ask_stream("批量跑"))

    # 预算 2：a、b 照跑，c 跨线被拦
    assert sorted(env.recorder.executed) == ["tool_a", "tool_b"]
    assert len(_blocked_ends(events, "tool_c")) == 1
    assert not _blocked_ends(events, "tool_a")
    assert not _blocked_ends(events, "tool_b")


def test_已经整轮熔断后不再执行任何工具(env, monkeypatch):
    monkeypatch.setattr(core, "TURN_TOOL_BUDGET", 1)
    replies = [
        _round("批量", _tool("tool_a"), _tool("tool_b")),
        _round("再试", _tool("tool_c")),
        _round("完成"),
    ]
    agent, _llm = _agent(monkeypatch, replies)
    events = list(agent.ask_stream("批量跑"))

    # 预算 1：只有 a 执行；b 跨线被拦，下一轮 c 也不再执行
    assert env.recorder.executed == ["tool_a"]
    assert len(_blocked_ends(events, "tool_b")) == 1
    assert len(_blocked_ends(events, "tool_c")) == 1


def test_局部熔断后其他工具仍受总预算约束(env, monkeypatch):
    monkeypatch.setattr(core, "TURN_TOOL_BUDGET", 2)  # 前两轮 run_code 已用完
    monkeypatch.setattr(core, "SAME_RESULT_LIMIT", 2)  # 第 2 次重复即局部熔断
    replies = [
        _round("1", _tool("run_code", '{"code": "x"}')),
        _round("2", _tool("run_code", '{"code": "x"}')),
        _round("3", _tool("write_file", '{"path": "a.txt", "content": "x"}'), _tool("tool_z")),
        _round("完成"),
    ]
    agent, _llm = _agent(monkeypatch, replies)
    events = list(agent.ask_stream("跑一下"))

    # 局部熔断只拦 run_code；但预算已满，其他工具跨线同样要拦
    assert env.recorder.executed == ["run_code", "run_code"]
    assert len(_blocked_ends(events, "write_file")) == 1
    assert len(_blocked_ends(events, "tool_z")) == 1
