"""禁用技能后的工具与状态限制：真实 core.ask_stream 的离线集成测试（假流 / 假工具）。

覆盖四件事：
1. 用户明确清除技能后，工具清单里不再下发 4 个技能工具（list_skills / load_skill /
   list_skill_files / read_skill_file），普通工具照常；
2. 模型凭历史伪造这几个调用时，直接返回 blocked 提示、不执行、也不消耗工具预算；
3. 用户明确恢复（source=resume）时写回 disabled=False、active_skills=[]；
4. 旧历史回填只看最近一条用户消息，不再把 assistant 正文拼进去；
5. 技能兜底提示每轮只构建一次（删掉重复的首次构建）。
"""
import types

import pytest

from deck import core, sandbox, skill_policy

SKILL_TOOL_NAMES = ("list_skills", "load_skill", "list_skill_files", "read_skill_file")

# ---------------- 假依赖 ----------------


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
    """按顺序吐出预设回复，并记录每次请求真正收到的 messages / tools。"""

    def __init__(self, replies):
        self.replies = list(replies)
        self.calls = []

    def __call__(self, messages, tools, model="", **_kwargs):
        self.calls.append(
            {
                "messages": [dict(m) if isinstance(m, dict) else m for m in messages],
                "tools": [dict(t) if isinstance(t, dict) else t for t in (tools or ())],
            }
        )
        reply = self.replies.pop(0)

        def stream():
            content = reply.get("content") or ""
            if content:
                yield "content", content
            yield "finish", "stop"
            yield "message", reply

        return stream()


class _Recorder:
    """记录真正被执行到的工具名。"""

    def __init__(self):
        self.executed = []

    def __call__(self, name, arguments):
        self.executed.append(name)
        return {}, f"{name} 回执"


def _spec(name):
    return {"type": "function", "function": {"name": name, "parameters": {}}}


def _tool(name, arguments="{}"):
    return {
        "id": f"c-{name}",
        "type": "function",
        "function": {"name": name, "arguments": arguments},
    }


def _agent(monkeypatch, replies, specs=()):
    llm = _FakeLLM(replies)
    recorder = _Recorder()
    monkeypatch.setattr(core, "stream_chat", llm)
    monkeypatch.setattr(core, "active_specs", lambda extra=(): list(specs))
    monkeypatch.setattr(core, "execute", recorder)
    sandbox.set_owner("skill_disabled_test")
    sandbox.set_session("s")
    return core.DeckAgent(owner="skill_disabled_test", session_id="s"), llm, recorder


# ---------------- 隔离 / 环境 ----------------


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
    return store


def _tool_names(llm, index=0):
    return {spec["function"]["name"] for spec in llm.calls[index]["tools"]}


def _system(llm, index=0):
    return llm.calls[index]["messages"][0]["content"]


def _tool_ends(events):
    return [e for e in events if e["type"] == "tool_end"]


# ---------------- 禁用：工具清单与实际执行 ----------------


def test_禁用时specs里不再下发技能工具(env, monkeypatch):
    env.data[skill_policy.DISABLED_KEY] = True
    specs = [_spec(name) for name in SKILL_TOOL_NAMES] + [_spec("list_files")]
    agent, llm, _rec = _agent(
        monkeypatch, [{"role": "assistant", "content": "好"}], specs
    )
    list(agent.ask_stream("你好"))

    assert _tool_names(llm) == {"list_files"}


def test_启用时技能工具照常下发并执行(env, monkeypatch):
    specs = [_spec("list_skills"), _spec("list_files")]
    replies = [
        {"role": "assistant", "content": "查一下", "tool_calls": [_tool("list_skills")]},
        {"role": "assistant", "content": "好"},
    ]
    agent, llm, rec = _agent(monkeypatch, replies, specs)
    list(agent.ask_stream("你好"))

    assert "list_skills" in _tool_names(llm)
    assert rec.executed == ["list_skills"]


def test_禁用时伪造技能调用被拦且普通工具照常(env, monkeypatch):
    env.data[skill_policy.DISABLED_KEY] = True
    replies = [
        {
            "role": "assistant",
            "content": "试试",
            "tool_calls": [_tool(name) for name in SKILL_TOOL_NAMES]
            + [_tool("list_files")],
        },
        {"role": "assistant", "content": "好"},
    ]
    agent, _llm, rec = _agent(monkeypatch, replies, [_spec("list_files")])
    events = list(agent.ask_stream("你好"))

    assert rec.executed == ["list_files"]  # 伪造的技能调用没有真的执行
    results = {e["name"]: e["result"] for e in _tool_ends(events)}
    for name in SKILL_TOOL_NAMES:
        assert "禁用" in results[name]  # 给模型一段 blocked 回执
    assert "禁用" not in results["list_files"]


def test_被拦的技能调用不消耗工具预算(env, monkeypatch):
    monkeypatch.setattr(core, "TURN_TOOL_BUDGET", 1)
    env.data[skill_policy.DISABLED_KEY] = True
    replies = [
        {
            "role": "assistant",
            "content": "试试",
            "tool_calls": [_tool("list_skills"), _tool("read_file")],
        },
        {"role": "assistant", "content": "好了"},
    ]
    agent, _llm, rec = _agent(monkeypatch, replies, [_spec("read_file")])
    events = list(agent.ask_stream("你好"))

    # 预算 1：被拦的技能调用不计数，普通工具照常拿到那 1 次预算
    assert rec.executed == ["read_file"]
    results = {e["name"]: e["result"] for e in _tool_ends(events)}
    assert "禁用" in results["list_skills"]
    assert "熔断" not in results["read_file"]


# ---------------- 恢复：状态写回 ----------------


def test_恢复技能写回禁用状态与粘滞(env, monkeypatch):
    env.data[skill_policy.DISABLED_KEY] = True
    env.data[skill_policy.ACTIVE_KEY] = ["旧技能"]
    agent, _llm, _rec = _agent(
        monkeypatch, [{"role": "assistant", "content": "好"}]
    )
    events = list(agent.ask_stream("恢复技能自动加载"))

    assert any("恢复" in e.get("text", "") for e in events if e["type"] == "notice")
    assert env.data[skill_policy.DISABLED_KEY] is False
    assert env.data[skill_policy.ACTIVE_KEY] == []


# ---------------- 旧历史回填：只看最近一条用户消息 ----------------


def _history_route(text):
    if "历史" in str(text):
        return {
            "name": "demo",
            "text": "演示技能正文",
            "hits": ["历史"],
            "clipped": False,
        }
    return None


def test_历史回填不看assistant消息(env, monkeypatch):
    monkeypatch.setattr(core.skill_router, "route", _history_route)
    agent, llm, _rec = _agent(monkeypatch, [{"role": "assistant", "content": "好"}])
    agent.messages.append({"role": "user", "content": "你好"})
    agent.messages.append({"role": "assistant", "content": "历史里画过活动图"})
    list(agent.ask_stream("继续"))

    # assistant 正文里的「历史」不能把技能带回来
    assert "演示技能正文" not in _system(llm)


def test_历史回填能用最近一条用户消息(env, monkeypatch):
    monkeypatch.setattr(core.skill_router, "route", _history_route)
    agent, llm, _rec = _agent(monkeypatch, [{"role": "assistant", "content": "好"}])
    agent.messages.append({"role": "user", "content": "历史里画过活动图"})
    agent.messages.append({"role": "assistant", "content": "画好了"})
    list(agent.ask_stream("继续"))

    assert "演示技能正文" in _system(llm)


# ---------------- 兜底提示：每轮只构建一次 ----------------


def test_技能兜底提示每轮只构建一次(env, monkeypatch):
    calls = []
    real = core._skill_fallback_note

    def counted():
        calls.append(True)
        return real()

    monkeypatch.setattr(core, "_skill_fallback_note", counted)
    agent, llm, _rec = _agent(monkeypatch, [{"role": "assistant", "content": "好"}])
    list(agent.ask_stream("帮我画个流程图"))

    assert len(calls) == 1
    # 不是漏掉：兜底提示确实注入了，只是不再构建两份
    assert "【技能自主加载兜底】" in _system(llm)
