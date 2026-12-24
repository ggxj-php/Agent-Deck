"""技能生命周期（清除 / 粘滞 / 续问 / 图片二次路由）与文本保真。

两组测试：
1. 纯策略单测：不碰数据库、不碰模型，只验证「这一轮该不该用技能」的判定。
2. core.ask_stream 集成：用假流 + 假路由跑完整一轮，验证注入的系统提示、
   发给用户的通知、以及落库的 active_skills / skills_disabled 状态。
"""
import types

import pytest

from deck import core, sandbox, skill_policy

# ---------------- 单测辅助 ----------------


def _skill(name):
    return {"name": name, "text": f"{name} 技能正文", "hits": ["x"], "clipped": False}


def _route_map(mapping):
    def route(text):
        name = mapping.get(text)
        return _skill(name) if name else None

    return route


def _load(name):
    return _skill(name)


# ---------------- 清除指令 ----------------


def test_清除指令识别():
    for text in (
        "别用技能",
        "不要用技能了",
        "不用技能，直接做",
        "清除技能",
        "禁用技能",
        "取消技能",
        "别再自动加载技能",
        "以后不用技能了",
    ):
        assert skill_policy.is_clear_request(text), text
    for text in ("直接做吧", "帮我画个活动图", "今天天气怎么样", "继续", "技能挺好用的"):
        assert not skill_policy.is_clear_request(text), text


def test_清除优先级高于路由和粘滞(monkeypatch):
    def _boom(_text):
        raise AssertionError("明确清除的这一轮不允许再走路由")

    decision = skill_policy.start_turn(
        "别用技能，直接回答我",
        sticky=["demo"],
        disabled=False,
        route=_boom,
        load=_load,
    )
    assert decision["skill"] is None
    assert decision["source"] == "clear"
    assert decision["cleared"] is True
    assert decision["disabled"] is True
    assert decision["sticky"] == []
    assert "清除" in decision["notice"]
    assert decision["allow_image_route"] is False


def test_清除后下一轮不从旧历史回填():
    calls = []

    def route(text):
        calls.append(text)
        return _skill("demo") if "历史" in text else None

    decision = skill_policy.start_turn(
        "你好",
        sticky=[],
        disabled=True,
        history_text="历史里是画图任务",
        route=route,
        load=_load,
    )
    assert decision["skill"] is None
    assert decision["source"] == "none"
    # 旧历史根本没有被扫描过
    assert calls == ["你好"]


def test_清除后新明确任务可以重新命中():
    decision = skill_policy.start_turn(
        "画个活动图",
        sticky=[],
        disabled=True,
        route=lambda _text: _skill("diagram"),
        load=_load,
    )
    assert decision["skill"]["name"] == "diagram"
    assert decision["source"] == "route"
    assert decision["disabled"] is False
    assert decision["sticky"] == ["diagram"]
    assert "已自动加载技能：diagram" in decision["notice"]


# ---------------- 粘滞与续问 ----------------


def test_普通新话题不盲目注入旧技能():
    decision = skill_policy.start_turn(
        "今天天气怎么样",
        sticky=["demo"],
        route=_route_map({}),
        load=_load,
    )
    assert decision["skill"] is None
    assert decision["source"] == "release"
    # 新话题要释放 sticky，否则之后一句「继续」会把旧技能复活
    assert decision["sticky"] == []
    assert decision["notice"] == ""


@pytest.mark.parametrize("text", ("第六小问再写一次", "继续", "把上面那段改成英文", "再写一次"))
def test_真正续问保留技能(text):
    decision = skill_policy.start_turn(
        text,
        sticky=["demo"],
        route=_route_map({}),
        load=_load,
    )
    assert decision["skill"]["name"] == "demo"
    assert decision["source"] == "sticky"
    assert "继续使用技能：demo" in decision["notice"]


def test_续问判定不把普通句子算进来():
    assert skill_policy.is_continuation("第六小问再写一次")
    assert skill_policy.is_continuation("继续")
    assert skill_policy.is_continuation("把上面那段改成英文")
    assert not skill_policy.is_continuation("今天天气怎么样")
    assert not skill_policy.is_continuation("帮我写一个快速排序")
    assert not skill_policy.is_continuation("再来个笑话")


def test_粘滞技能加载失败就丢掉():
    decision = skill_policy.start_turn(
        "继续",
        sticky=["gone"],
        route=_route_map({}),
        load=lambda _name: None,
    )
    assert decision["skill"] is None
    assert decision["source"] == "drop"
    assert decision["sticky"] == []


def test_明显续问且最近任务有关时可按旧历史回填():
    def route(text):
        return _skill("demo") if "历史" in text else None

    decision = skill_policy.start_turn(
        "继续",
        sticky=[],
        disabled=False,
        history_text="历史里是画图任务",
        route=route,
        load=_load,
    )
    assert decision["skill"]["name"] == "demo"
    assert decision["source"] == "history"
    assert "已根据本会话内容启用技能：demo" in decision["notice"]


def test_普通新话题不按旧历史回填():
    def route(text):
        return _skill("demo") if "历史" in text else None

    decision = skill_policy.start_turn(
        "今天天气怎么样",
        sticky=[],
        disabled=False,
        history_text="历史里是画图任务",
        route=route,
        load=_load,
    )
    assert decision["skill"] is None
    assert decision["source"] == "none"


# ---------------- 图片二次路由 ----------------


def test_带图轮先等图片摘要再通知():
    decision = skill_policy.start_turn(
        "画个活动图",
        has_image=True,
        route=lambda _text: _skill("demo"),
        load=_load,
    )
    assert decision["skill"]["name"] == "demo"
    assert decision["defer_notice"] is True
    assert decision["notice"]
    assert decision["allow_image_route"] is True


def test_图片摘要命中同一技能只通知一次():
    decision = skill_policy.start_turn(
        "画个活动图",
        has_image=True,
        route=lambda _text: _skill("demo"),
        load=_load,
    )
    notice = skill_policy.apply_image_route(decision, _skill("demo"))
    assert decision["skill"]["name"] == "demo"
    assert decision["defer_notice"] is False
    assert notice == "已自动加载技能：demo，本轮按它来做。"
    assert notice.count("demo") == 1


def test_图片摘要命中不同技能以摘要为准():
    decision = skill_policy.start_turn(
        "画个活动图",
        has_image=True,
        route=lambda _text: _skill("demo"),
        load=_load,
    )
    notice = skill_policy.apply_image_route(decision, _skill("usecase-skill"))
    assert decision["skill"]["name"] == "usecase-skill"
    assert decision["source"] == "image"
    assert decision["sticky"] == ["usecase-skill"]
    assert "usecase-skill" in notice
    assert "demo" not in notice
    assert notice.count("已自动加载技能") == 1


def test_图片摘要没命中也要把延迟通知补上():
    decision = skill_policy.start_turn(
        "画个活动图",
        has_image=True,
        route=lambda _text: _skill("demo"),
        load=_load,
    )
    notice = skill_policy.apply_image_route(decision, None)
    assert notice == decision["notice"]
    assert decision["skill"]["name"] == "demo"


def test_清除轮图片也不能重启技能():
    decision = skill_policy.start_turn(
        "别用技能，直接看图",
        has_image=True,
        route=lambda _text: _skill("demo"),
        load=_load,
    )
    notice = skill_policy.apply_image_route(decision, _skill("usecase-skill"))
    assert notice == ""
    assert decision["skill"] is None
    assert decision["cleared"] is True


# ---------------- 工具读到内容后的补路由 ----------------


def test_禁用和已有技能时工具结果不再补路由():
    clear = skill_policy.start_turn("别用技能", route=_route_map({}), load=_load)
    assert skill_policy.allow_read_reroute(clear) is False
    disabled = skill_policy.start_turn(
        "你好", disabled=True, route=_route_map({}), load=_load
    )
    assert skill_policy.allow_read_reroute(disabled) is False
    has_skill = skill_policy.start_turn(
        "画个图", route=lambda _text: _skill("demo"), load=_load
    )
    assert skill_policy.allow_read_reroute(has_skill) is False
    plain = skill_policy.start_turn("你好", route=_route_map({}), load=_load)
    assert skill_policy.allow_read_reroute(plain) is True
    notice = skill_policy.apply_read_reroute(plain, _skill("diagram"))
    assert "diagram" in notice
    assert plain["skill"]["name"] == "diagram"


# ---------------- core.ask_stream 集成 ----------------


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


def _agent(monkeypatch, replies, owner="skill_policy_test"):
    llm = _FakeLLM(replies)
    monkeypatch.setattr(core, "stream_chat", llm)
    monkeypatch.setattr(core, "active_specs", lambda extra=(): [])
    monkeypatch.setattr(core, "execute", lambda name, arguments: ({}, "工具回执"))
    sandbox.set_owner(owner)
    sandbox.set_session("s")
    return core.DeckAgent(owner=owner, session_id="s"), llm


def _system(llm, index=0):
    return llm.calls[index][0]["content"]


def _notices(events):
    return [e["text"] for e in events if e["type"] == "notice"]


def _answer(events):
    return "".join(e["text"] for e in events if e["type"] == "content")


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


def test_清除后本轮不注入技能且状态落库(env, monkeypatch):
    env.data[skill_policy.ACTIVE_KEY] = ["demo"]
    monkeypatch.setattr(
        core.skills,
        "enabled_skills",
        lambda: [{"name": "demo", "description": "演示技能"}],
    )
    agent, llm = _agent(monkeypatch, [{"role": "assistant", "content": "好的"}])
    events = list(agent.ask_stream("别用技能，直接回答"))

    system = _system(llm)
    assert "【服务端技能预路由】" not in system
    assert "【已安装技能目录】" not in system
    assert "【技能自主加载兜底】" not in system
    assert any("清除" in text for text in _notices(events))
    assert env.data[skill_policy.ACTIVE_KEY] == []
    assert env.data[skill_policy.DISABLED_KEY] is True


def test_清除后后续轮不从旧历史回填(env, monkeypatch):
    env.data[skill_policy.ACTIVE_KEY] = []
    env.data[skill_policy.DISABLED_KEY] = True
    calls = []

    def route(text):
        calls.append(text)
        return _skill("demo") if "历史" in text else None

    monkeypatch.setattr(core.skill_router, "route", route)
    agent, llm = _agent(monkeypatch, [{"role": "assistant", "content": "好"}])
    agent.messages.append({"role": "user", "content": "历史里画了活动图"})
    agent.messages.append({"role": "assistant", "content": "画好了"})
    list(agent.ask_stream("你好"))

    assert "历史里画了活动图" not in calls
    assert "【服务端技能预路由】" not in _system(llm)
    assert env.data[skill_policy.ACTIVE_KEY] == []


def test_清除后新明确任务重新命中(env, monkeypatch):
    env.data[skill_policy.ACTIVE_KEY] = []
    env.data[skill_policy.DISABLED_KEY] = True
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
    agent, llm = _agent(monkeypatch, [{"role": "assistant", "content": "好"}])
    list(agent.ask_stream("画个活动图"))

    system = _system(llm)
    assert "【服务端技能预路由】" in system
    assert "演示技能正文" in system
    assert env.data[skill_policy.ACTIVE_KEY] == ["demo"]
    assert env.data[skill_policy.DISABLED_KEY] is False


def test_普通新话题不注入旧技能(env, monkeypatch):
    env.data[skill_policy.ACTIVE_KEY] = ["demo"]
    env.data[skill_policy.DISABLED_KEY] = False
    monkeypatch.setattr(
        core.skills, "load", lambda name: (name, "演示技能正文", "/tmp/demo/SKILL.md")
    )
    agent, llm = _agent(monkeypatch, [{"role": "assistant", "content": "今天晴"}])
    events = list(agent.ask_stream("今天天气怎么样"))

    system = _system(llm)
    assert "【服务端技能预路由】" not in system
    assert "演示技能正文" not in system
    assert not any("继续使用技能" in text for text in _notices(events))
    # 普通新话题要释放 sticky，避免之后一句「继续」把旧技能复活
    assert env.data[skill_policy.ACTIVE_KEY] == []


def test_话题跳转后继续不会复活旧技能(env, monkeypatch):
    env.data[skill_policy.ACTIVE_KEY] = ["demo"]
    env.data[skill_policy.DISABLED_KEY] = False

    def route(text):
        return _skill("demo") if "数据库" in text else None

    monkeypatch.setattr(core.skill_router, "route", route)
    monkeypatch.setattr(
        core.skills, "load", lambda name: (name, "演示技能正文", "/tmp/demo/SKILL.md")
    )
    replies = [
        {"role": "assistant", "content": "那就吃面"},
        {"role": "assistant", "content": "好"},
    ]
    agent, llm = _agent(monkeypatch, replies)

    # 第一轮：普通新话题（晚饭），释放上一轮数据库任务的 sticky
    list(agent.ask_stream("晚饭吃什么"))
    assert env.data[skill_policy.ACTIVE_KEY] == []

    # 第二轮：只说「继续」，紧邻历史是晚饭，不能把数据库技能复活
    events = list(agent.ask_stream("继续"))
    system = _system(llm, 1)
    assert "【服务端技能预路由】" not in system
    assert "演示技能正文" not in system
    assert not any("继续使用技能" in text for text in _notices(events))
    assert env.data[skill_policy.ACTIVE_KEY] == []


def test_集成_真正续问保留技能(env, monkeypatch):
    env.data[skill_policy.ACTIVE_KEY] = ["demo"]
    env.data[skill_policy.DISABLED_KEY] = False
    monkeypatch.setattr(
        core.skills, "load", lambda name: (name, "第六问的演示技能正文", "/tmp/demo/SKILL.md")
    )
    agent, llm = _agent(monkeypatch, [{"role": "assistant", "content": "写好了"}])
    events = list(agent.ask_stream("第六小问再写一次"))

    assert "第六问的演示技能正文" in _system(llm)
    assert any("继续使用技能：demo" in text for text in _notices(events))
    assert env.data[skill_policy.ACTIVE_KEY] == ["demo"]


def test_技能目录每个请求只构建一次(env, monkeypatch):
    env.data[skill_policy.ACTIVE_KEY] = []
    env.data[skill_policy.DISABLED_KEY] = False
    count = {"n": 0}

    def enabled():
        count["n"] += 1
        return [{"name": "demo", "description": "演示技能"}]

    monkeypatch.setattr(core.skills, "enabled_skills", enabled)
    replies = [
        {
            "role": "assistant",
            "content": "先查一下",
            "tool_calls": [
                {
                    "id": "c1",
                    "type": "function",
                    "function": {"name": "list_skills", "arguments": "{}"},
                }
            ],
        },
        {"role": "assistant", "content": "好了"},
    ]
    agent, llm = _agent(monkeypatch, replies)
    list(agent.ask_stream("帮我看下技能"))

    assert len(llm.calls) == 2  # 确实进了两轮工具循环
    assert count["n"] == 1  # 目录只在用户请求开始时构建一次
    assert "【已安装技能目录】" in _system(llm, 0)
    assert "【已安装技能目录】" in _system(llm, 1)


def _fake_uploads(monkeypatch, summary):
    monkeypatch.setattr(
        core.uploads,
        "save",
        lambda incoming, owner=None: ([{"id": "a1", "path": "uploads/a1.png", "mime": "image/png"}], []),
    )
    monkeypatch.setattr(core.uploads, "summarize", lambda refs: {"a1": summary})
    monkeypatch.setattr(
        core.uploads,
        "marker_text",
        lambda refs, summaries=None, notes=None: "【图片 #a1】",
    )
    monkeypatch.setattr(
        core.uploads, "data_url", lambda aid, owner=None: "data:image/png;base64,AAAA"
    )


def test_带图轮摘要决策后只通知一次(env, monkeypatch):
    env.data[skill_policy.ACTIVE_KEY] = []
    env.data[skill_policy.DISABLED_KEY] = False
    _fake_uploads(monkeypatch, "BCE 边界类")
    monkeypatch.setattr(
        core.skill_router,
        "route",
        lambda text: {
            "name": "usecase-skill" if "BCE" in text else "demo",
            "text": "用例技能正文" if "BCE" in text else "演示技能正文",
            "hits": ["x"],
            "clipped": False,
        },
    )
    agent, llm = _agent(monkeypatch, [{"role": "assistant", "content": "好"}])
    events = list(agent.ask_stream("画个活动图", image="data:image/png;base64,AAAA"))

    notices = [text for text in _notices(events) if "技能" in text]
    assert len(notices) == 1
    assert "usecase-skill" in notices[0]
    assert "demo" not in notices[0]
    system = _system(llm)
    assert "用例技能正文" in system
    assert "演示技能正文" not in system
    assert env.data[skill_policy.ACTIVE_KEY] == ["usecase-skill"]


def test_集成_清除轮图片也不能重启技能(env, monkeypatch):
    calls = []
    _fake_uploads(monkeypatch, "BCE 边界类")

    def route(text):
        calls.append(text)
        return {
            "name": "usecase-skill",
            "text": "用例技能正文",
            "hits": ["bce"],
            "clipped": False,
        }

    monkeypatch.setattr(core.skill_router, "route", route)
    agent, llm = _agent(monkeypatch, [{"role": "assistant", "content": "好"}])
    events = list(agent.ask_stream("别用技能，直接看图", image="data:image/png;base64,AAAA"))

    assert calls == []  # 文字和图片都没有再做技能路由
    system = _system(llm)
    assert "【服务端技能预路由】" not in system
    assert "用例技能正文" not in system
    assert any("清除" in text for text in _notices(events))
    assert env.data[skill_policy.DISABLED_KEY] is True


def test_禁用时不再注入技能兜底和目录(env, monkeypatch):
    env.data[skill_policy.ACTIVE_KEY] = []
    env.data[skill_policy.DISABLED_KEY] = True
    monkeypatch.setattr(
        core.skills,
        "enabled_skills",
        lambda: [{"name": "demo", "description": "演示技能"}],
    )
    agent, llm = _agent(monkeypatch, [{"role": "assistant", "content": "好"}])
    list(agent.ask_stream("帮我画个流程图"))

    system = _system(llm)
    assert "【技能自主加载兜底】" not in system
    assert "【已安装技能目录】" not in system


def test_兜底提示先查目录再决定是否list_skills():
    note = core._skill_fallback_note()
    assert "没有自动匹配到技能" in note
    assert "已安装技能目录" in note
    assert "看不到任何技能目录" in note
    assert "load_skill" in note
    assert "必须先调用 list_skills" not in note


def test_技能自检提示不再无条件list_skills(env, monkeypatch):
    env.data[skill_policy.ACTIVE_KEY] = []
    env.data[skill_policy.DISABLED_KEY] = False
    monkeypatch.setattr(
        core.skill_router,
        "route",
        lambda text: {"name": "demo", "text": "演示技能正文", "hits": ["画"], "clipped": False},
    )
    agent, llm = _agent(monkeypatch, [{"role": "assistant", "content": "好"}])
    list(agent.ask_stream("画个图"))

    system = _system(llm)
    assert "【技能自检】" in system
    assert "不匹配就立即调用 list_skills" not in system
    assert "已安装技能目录" in system


# ---------------- 文本保真：不再改写公式 ----------------


def test_原始输出与保存一致不再改写公式(env, monkeypatch):
    raw = "投影写成 \\pi(x)，圆周率是 2\\pi，原样输出。"
    agent, _llm = _agent(monkeypatch, [{"role": "assistant", "content": raw}])
    events = list(agent.ask_stream("写个公式"))
    assert _answer(events) == raw
    assert agent.messages[-1]["content"] == raw
    assert not hasattr(core, "_PiStreamFix")
    assert not hasattr(core, "_fix_projection_pi")


def test_db技能提示保留():
    messages = core._inject_skill_context(
        [], {"name": "db-calc-solver", "text": "技能正文", "clipped": False}
    )
    content = messages[0]["content"]
    assert "投影符号要求" in content
    assert "\\Pi" in content
