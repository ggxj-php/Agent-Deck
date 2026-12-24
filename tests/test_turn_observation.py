"""观测接线：真实 core.ask_stream 的离线集成测试（假流 / 假工具，不联网、不碰数据库）。

和 tests/test_skill_policy.py 一样用假流跑完整一轮，只通过 observability.snapshot()
断言口径：用量、请求次数、工具计数、技能名与来源、done 后 close。
另外补三条采集器边界：没有请求时 token 全未知、内层 close 异常上抛但统计仍落。
统计坏了不能影响聊天本身，所以专门有一条故障注入。
"""
import types

import pytest

from deck import core, observability, sandbox, turn_metrics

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
    """按顺序吐出预设回复；usage 单独走 "usage" 事件，不混进 message。"""

    def __init__(self, replies):
        self.replies = list(replies)
        self.calls = []

    def __call__(self, messages, tools, model="", **_kwargs):
        self.calls.append([dict(m) if isinstance(m, dict) else m for m in messages])
        reply = self.replies.pop(0)

        def stream():
            if reply.get("usage") is not None:
                yield "usage", reply["usage"]
            content = reply.get("content") or ""
            if content:
                yield "content", content
            yield "finish", "stop"
            yield "message", {k: v for k, v in reply.items() if k != "usage"}

        return stream()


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
    monkeypatch.setattr(core, "stream_chat", llm)
    monkeypatch.setattr(core, "active_specs", lambda extra=(): list(specs))
    monkeypatch.setattr(core, "execute", lambda name, arguments: ({}, f"{name} 回执"))
    sandbox.set_owner("turn_observation_test")
    sandbox.set_session("s")
    return core.DeckAgent(owner="turn_observation_test", session_id="s"), llm


# ---------------- 隔离 / 环境 ----------------


@pytest.fixture(autouse=True)
def _clean_observability():
    observability.reset()
    yield
    observability.reset()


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


def _last_turn():
    snap = observability.snapshot()
    assert snap["scope"]["turns"] == 1, "这一轮没有被观测到"
    return snap["recent"][0]


def _answer(events):
    return "".join(e["text"] for e in events if e["type"] == "content")


# ---------------- 真实 ask_stream 集成 ----------------


def test_真实一轮记录用量与请求次数(env, monkeypatch):
    agent, llm = _agent(
        monkeypatch,
        [
            {
                "role": "assistant",
                "content": "你好呀",
                "usage": {
                    "prompt_tokens": 120,
                    "completion_tokens": 8,
                    "prompt_cache_hit_tokens": 30,
                },
            }
        ],
    )
    events = list(agent.ask_stream("你好"))

    assert _answer(events) == "你好呀"
    assert agent.messages[-1]["content"] == "你好呀"  # 历史照旧落库
    assert any(e["type"] == "done" for e in events)
    turn = _last_turn()
    assert turn["status"] == "ok"
    assert turn["rounds"] == 1
    assert turn["prompt_tokens"] == 120
    assert turn["completion_tokens"] == 8
    assert turn["cached_tokens"] == 30       # prompt_cache_hit_tokens 也认
    assert turn["prompt_chars"] == len(llm.calls[0][0]["content"])
    assert turn["skill"] is None and turn["skill_source"] == "unknown"
    assert turn["tools"] == {}
    assert turn["first_token_ms"] is not None


def test_自动技能名与来源进入观测(env, monkeypatch):
    monkeypatch.setattr(
        core.skill_router,
        "route",
        lambda text: {
            "name": "demo",
            "text": "演示技能正文",
            "hits": ["画"],
            "clipped": False,
        },
    )
    agent, _llm = _agent(
        monkeypatch,
        [{"role": "assistant", "content": "好", "usage": {"prompt_tokens": 3}}],
    )
    list(agent.ask_stream("画个活动图"))

    turn = _last_turn()
    assert turn["skill"] == "demo"
    assert turn["skill_source"] == "route"
    assert turn["rounds"] == 1


def test_工具轮次只统计合法specs里的工具(env, monkeypatch):
    specs = [_spec("list_files"), _spec("read_file")]
    replies = [
        {
            "role": "assistant",
            "content": "先查",
            "tool_calls": [
                _tool("list_files"),
                _tool("read_file"),
                _tool("不在specs_tool"),
            ],
            "usage": {"prompt_tokens": 10, "completion_tokens": 2, "cached_tokens": 1},
        },
        {
            "role": "assistant",
            "content": "好了",
            "usage": {"prompt_tokens": 20, "completion_tokens": 3, "cached_tokens": 4},
        },
    ]
    agent, llm = _agent(monkeypatch, replies, specs)
    list(agent.ask_stream("列一下文件"))

    assert len(llm.calls) == 2  # 确实进了工具往返
    turn = _last_turn()
    assert turn["rounds"] == 2
    # 只按真实存在的 specs 计数，模型瞎编的工具名不进统计
    assert turn["tools"] == {"list_files": 1, "read_file": 1}
    assert turn["prompt_tokens"] == 30
    assert turn["completion_tokens"] == 5
    assert turn["cached_tokens"] == 5


def test_done后调用者直接close记为ok(env, monkeypatch):
    agent, _llm = _agent(
        monkeypatch,
        [
            {
                "role": "assistant",
                "content": "完",
                "usage": {"prompt_tokens": 12, "completion_tokens": 1},
            }
        ],
    )
    gen = agent.ask_stream("你好")
    kinds = []
    for event in gen:
        kinds.append(event["type"])
        if event["type"] == "done":
            break
    gen.close()

    assert kinds[-1] == "done"
    turn = _last_turn()
    assert turn["status"] == "ok"           # 收到 done 后 close 不算取消
    assert turn["prompt_tokens"] == 12


def test_统计故障不影响聊天(env, monkeypatch):
    def boom(*args, **kwargs):
        raise RuntimeError("stats down")

    monkeypatch.setattr(observability, "record_turn", boom)

    agent, _llm = _agent(
        monkeypatch,
        [
            {
                "role": "assistant",
                "content": "照样回答",
                "usage": {"prompt_tokens": 5, "completion_tokens": 2},
            }
        ],
    )
    events = list(agent.ask_stream("你好"))   # 统计炸了也不能把聊天带崩

    assert _answer(events) == "照样回答"
    assert any(e["type"] == "done" for e in events)
    assert agent.messages[-1]["content"] == "照样回答"
    assert observability.snapshot()["scope"]["turns"] == 0


# ---------------- 采集器边界 ----------------


def test_没有请求的轮次token全未知():
    @turn_metrics.observe_turn
    def stream():
        yield {"type": "content", "text": "hi"}
        yield {"type": "done"}

    assert list(stream()) == [{"type": "content", "text": "hi"}, {"type": "done"}]
    turn = _last_turn()
    assert turn["rounds"] == 0
    for key in ("prompt_tokens", "completion_tokens", "cached_tokens"):
        assert turn[key] is None, key        # 没请求 ≠ 用了 0 个 token


def test_内层close异常上抛但统计仍落():
    @turn_metrics.observe_turn
    def stream():
        try:
            turn_metrics.request_started(
                [{"role": "system", "content": "s"}], None, None
            )
            yield {"type": "content", "text": "a"}
        finally:
            raise RuntimeError("close boom")

    gen = stream()
    assert next(gen) == {"type": "content", "text": "a"}
    with pytest.raises(RuntimeError, match="close boom"):
        gen.close()

    turn = _last_turn()
    assert turn["status"] == "cancelled"
    assert turn["rounds"] == 1
