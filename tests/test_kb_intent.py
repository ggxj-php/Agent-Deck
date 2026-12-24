"""知识库意图路由：纯记忆 / 自我介绍 / 闲聊 / 明确拒绝查库不能触发检索。

覆盖截图里的根因：
1. 「大肥鱼，你记住这个:我是计算机专业的学生」这类纯记忆请求在 kb.relevant 之前
   就被拦截：不预检索、不注入提示、不下发 search_knowledge，也没有「知识库可能
   命中」的误导提示；
2. 模型伪造 search_knowledge 调用也不执行，cli 参数打码，用户原话不进参数/日志；
3. 只有明确要求查知识库才强制；普通技术问题给工具但不 force、不显示误导提示；
   弱命中不要求检索、不预注入；
4. 混合请求（「记住我学计算机，再解释二叉树」）不拦；
5. remember_fact 保留；web_search 保留；占位符 / 空 query 不真实查库，
   且不误伤「Python 占位符语法」这种正题。
"""

import json
import types

import pytest

from deck import core, kb_router, memory, sandbox
from deck.tools import kb as kb_tool

# ---------------- 测试替身：假模型 / 工具记录 / 内存 state_store ----------------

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
    """按顺序吐出预设回复，记录每次请求收到的 messages / tools / tool_choice。"""

    def __init__(self, replies):
        self.replies = list(replies)
        self.calls = []

    def __call__(self, messages, tools, model="", **kwargs):
        self.calls.append(
            {
                "messages": [
                    dict(message) if isinstance(message, dict) else message
                    for message in messages
                ],
                "tools": [
                    dict(spec) if isinstance(spec, dict) else spec for spec in (tools or ())
                ],
                "tool_choice": kwargs.get("tool_choice"),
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


_TOOL_SPECS = (_spec("search_knowledge"), _spec("web_search"))


def _agent(monkeypatch, replies, specs=_TOOL_SPECS, owner=1, memory_source="", session_id="s1"):
    llm = _FakeLLM(replies)
    recorder = _Recorder()
    monkeypatch.setattr(core, "stream_chat", llm)
    monkeypatch.setattr(core, "active_specs", lambda extra=(): list(specs))
    monkeypatch.setattr(core, "execute", recorder)
    sandbox.set_owner(owner)
    sandbox.set_session(session_id)
    agent = core.DeckAgent(
        owner=owner, session_id=session_id, memory_source=memory_source
    )
    return agent, llm, recorder


def _tool_names(llm, index=0):
    return {spec["function"]["name"] for spec in llm.calls[index]["tools"]}


def _llm_text(llm, index=0):
    return json.dumps(llm.calls[index]["messages"], ensure_ascii=False)


def _events_text(events):
    return json.dumps(events, ensure_ascii=False)


def _tool_ends(events):
    return [event for event in events if event["type"] == "tool_end"]


def _notices(events):
    return [event.get("text", "") for event in events if event["type"] == "notice"]


@pytest.fixture(autouse=True)
def _restore_sandbox():
    old_owner, old_session = sandbox.current_owner(), sandbox.current_session()
    yield
    sandbox.set_owner(old_owner)
    sandbox.set_session(old_session)


@pytest.fixture
def env(monkeypatch):
    """假掉 core 的网络 / 上下文 / 限流依赖；kb_router 保持真实。"""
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


@pytest.fixture
def memory_db(monkeypatch, tmp_path):
    monkeypatch.setenv("TAFFY_MEMORY_DB", str(tmp_path / "memory.db"))
    monkeypatch.delenv("BGE_TOKEN", raising=False)
    return tmp_path


# ---------------- 路由层：拦截顺序与 force 边界 ----------------

def test_记忆请求在相关性检索前被拦截(monkeypatch):
    calls = []
    monkeypatch.setattr(
        kb_router.kb, "relevant", lambda *a, **k: calls.append(a) or True
    )
    r = kb_router.route("大肥鱼，你记住这个:我是计算机专业的学生")
    assert r is not None
    assert r.get("suppress") is True
    assert r["force"] is False
    assert r["hint"] == ""
    assert calls == []  # kb.relevant 完全没被调用，不存在预检索


@pytest.mark.parametrize(
    "text",
    [
        "我是计算机专业的学生",
        "你好呀，我是大肥鱼",
        "谢谢，辛苦了",
    ],
)
def test_自我介绍和闲聊也拦截(monkeypatch, text):
    calls = []
    monkeypatch.setattr(
        kb_router.kb, "relevant", lambda *a, **k: calls.append(a) or True
    )
    r = kb_router.route(text)
    assert r is not None and r.get("suppress") is True
    assert r["force"] is False
    assert calls == []


def test_明确拒绝查库优先于显式提示词(monkeypatch):
    calls = []
    monkeypatch.setattr(
        kb_router.kb, "relevant", lambda *a, **k: calls.append(a) or True
    )
    r = kb_router.route("不用查知识库，直接按通用知识说说红黑树")
    assert r is not None and r.get("suppress") is True
    assert r["force"] is False
    assert calls == []


def test_混合记忆与真正提问不拦截(monkeypatch):
    monkeypatch.setattr(kb_router.kb, "relevant", lambda *a, **k: True)
    r = kb_router.route("记住我学计算机，再解释二叉树")
    assert r is not None
    assert r.get("suppress") is not True
    assert r["force"] is False  # 没有明确要求查库，不强制
    assert "请先调用 search_knowledge 检索" not in r["hint"]


def test_普通技术问题不强制且不要求检索(monkeypatch):
    monkeypatch.setattr(kb_router.kb, "relevant", lambda *a, **k: True)
    r = kb_router.route("红黑树插入旋转的时间复杂度怎么算")
    assert r is not None
    assert r["force"] is False
    assert r["level"] == "medium"
    assert "请先调用 search_knowledge 检索" not in r["hint"]


def test_弱命中不要求检索(monkeypatch):
    monkeypatch.setattr(kb_router.kb, "relevant", lambda *a, **k: False)
    r = kb_router.route("用带泳道的 UML 活动图画出公车使用流程")
    assert r is not None
    assert r["force"] is False
    assert "请先调用 search_knowledge 检索" not in r["hint"]
    assert "确有必要可以调用" not in r["hint"]


def test_明确要求查库才强制(monkeypatch):
    r = kb_router.route("知识库里有没有讲红黑树的内容")
    assert r is not None
    assert r["force"] is True
    assert r["level"] == "high"


# ---------------- DeckAgent 集成：工具下发 / 伪造调用 / 预检索 ----------------

def test_纯记忆请求不下发搜索工具也无预检索(env, monkeypatch):
    # 真拦截了就不该走到这些函数；直接让它们炸掉来证明没被调用。
    def _boom(*args, **kwargs):
        raise AssertionError("纯记忆请求不应触发知识库相关性检查 / 预检索")

    monkeypatch.setattr(kb_router.kb, "relevant", _boom)
    monkeypatch.setattr(kb_router, "prefetch_context", _boom)

    agent, llm, recorder = _agent(
        monkeypatch, [{"role": "assistant", "content": "记住了"}]
    )
    events = list(agent.ask_stream("大肥鱼，你记住这个:我是计算机专业的学生"))

    names = _tool_names(llm)
    assert "search_knowledge" not in names
    assert "web_search" in names  # 保留原联网行为
    assert llm.calls[0]["tool_choice"] is None
    assert "知识库路由" not in _llm_text(llm)
    assert "服务端知识库预检索" not in _llm_text(llm)
    assert not any("知识库" in text for text in _notices(events))
    assert recorder.executed == []


def test_纯记忆请求伪造search_knowledge不执行(env, monkeypatch):
    replies = [
        {
            "role": "assistant",
            "content": "好",
            "tool_calls": [_tool("search_knowledge", json.dumps({"query": "test"}))],
        },
        {"role": "assistant", "content": "记住了"},
    ]
    agent, llm, recorder = _agent(monkeypatch, replies)
    events = list(agent.ask_stream("你记住这个:我是计算机专业的学生"))

    assert "search_knowledge" not in recorder.executed
    ends = _tool_ends(events)
    assert ends and ends[0]["name"] == "search_knowledge"
    assert "没有要求查知识库" in ends[0]["result"]
    # 用户原话和模型占位 query 都不该出现在事件 / 工具参数里
    assert "我是计算机专业的学生" not in _events_text(events)
    assert "test" not in _events_text(events)
    assert "search_knowledge" not in _tool_names(llm, 1)


def test_记忆请求保留remember_fact(env, memory_db, monkeypatch):
    memory.set_enabled(1, True)
    quote = "我是计算机专业的学生"
    replies = [
        {
            "role": "assistant",
            "content": "好",
            "tool_calls": [_tool("remember_fact", json.dumps({"quote": quote}))],
        },
        {"role": "assistant", "content": "记住了"},
    ]
    agent, llm, _rec = _agent(
        monkeypatch, replies, memory_source=f"大肥鱼，你记住这个:{quote}"
    )
    events = list(agent.ask_stream(f"大肥鱼，你记住这个:{quote}"))

    names = _tool_names(llm)
    assert "remember_fact" in names
    assert "search_knowledge" not in names
    assert [item["text"] for item in memory.snapshot(1)["items"]] == [quote]
    assert not any("知识库" in text for text in _notices(events))


def test_占位符与空query不真实查库(env, monkeypatch):
    monkeypatch.setattr(kb_router.kb, "relevant", lambda *a, **k: True)
    replies = [
        {
            "role": "assistant",
            "content": "好",
            "tool_calls": [_tool("search_knowledge", json.dumps({"query": "test"}))],
        },
        {"role": "assistant", "content": "直接回答"},
    ]
    agent, llm, recorder = _agent(monkeypatch, replies)
    events = list(agent.ask_stream("红黑树插入旋转的时间复杂度怎么算"))

    assert "search_knowledge" not in recorder.executed
    ends = _tool_ends(events)
    assert ends and "占位符" in ends[0]["result"]
    # 没有把用户原话回填进检索参数
    assert "红黑树插入旋转的时间复杂度怎么算" not in _events_text(events)


def test_工具层拒绝占位查询(monkeypatch):
    calls = []
    monkeypatch.setattr(
        kb_tool, "search", lambda query, top_k: calls.append((query, top_k)) or "hit"
    )
    assert "占位符" in kb_tool.search_knowledge("test")
    assert "占位符" in kb_tool.search_knowledge("测试")
    assert "占位符" in kb_tool.search_knowledge("测试占位符勿用")
    assert "占位符" in kb_tool.search_knowledge("")
    assert calls == []


def test_Python占位符语法不被误判(monkeypatch):
    plan = {"name": "search_knowledge", "arguments": json.dumps({"query": "Python 占位符语法"})}
    core._repair_search_arguments(plan, "Python 占位符语法是什么")
    assert not plan.get("_invalid_query")

    monkeypatch.setattr(kb_router.kb, "relevant", lambda *a, **k: True)
    r = kb_router.route("Python 占位符语法是什么")
    assert r is None or r.get("suppress") is not True


def test_明确要求查库时强制tools_choice(env, monkeypatch):
    agent, llm, _rec = _agent(
        monkeypatch, [{"role": "assistant", "content": "知识库里有讲"}]
    )
    list(agent.ask_stream("知识库里有没有讲红黑树的内容"))
    assert llm.calls[0]["tool_choice"] == {
        "type": "function",
        "function": {"name": "search_knowledge"},
    }


def test_普通技术问题不强制且无言知库提示(env, monkeypatch):
    monkeypatch.setattr(kb_router.kb, "relevant", lambda *a, **k: True)
    agent, llm, _rec = _agent(
        monkeypatch, [{"role": "assistant", "content": "按通用知识回答"}]
    )
    events = list(agent.ask_stream("红黑树插入旋转的时间复杂度怎么算"))

    assert "search_knowledge" in _tool_names(llm)  # 工具照常可选
    assert llm.calls[0]["tool_choice"] is None  # 但不强制
    assert not any("知识库可能命中" in text for text in _notices(events))


# ---------------- 回归：寒暄 + 明确查库 / 记忆前缀 / 非动作名词 / 占位词 ----------------

@pytest.mark.parametrize(
    "text",
    [
        "查知识库解释红黑树",
        "搜知识库 红黑树",
        "查一下知识库里的排序算法",
        "你好，查一下知识库里的排序算法",
    ],
)
def test_明确查库动作优先于寒暄(monkeypatch, text):
    r = kb_router.route(text)
    assert r is not None
    assert r["force"] is True
    assert r.get("suppress") is not True


@pytest.mark.parametrize(
    "text",
    [
        "记住我最喜欢数据结构",
        "记住我的教材是操作系统",
        "我是学数据库的",
        "帮我记住我喜欢咖啡",
        "帮我记住我是计算机专业的学生",
    ],
)
def test_个人事实不被专业词或帮我记住带偏(monkeypatch, text):
    calls = []
    monkeypatch.setattr(
        kb_router.kb, "relevant", lambda *a, **k: calls.append(a) or True
    )
    r = kb_router.route(text)
    assert r is not None and r.get("suppress") is True
    assert r["force"] is False
    assert r["fallback"] is False
    assert calls == []  # 纯记忆在 kb.relevant 之前就拦下


def test_带提问语气的记忆请求不拦截(monkeypatch):
    monkeypatch.setattr(kb_router.kb, "relevant", lambda *a, **k: True)
    r = kb_router.route("怎么记住二叉树前序遍历")
    assert r is not None
    assert r.get("suppress") is not True
    assert r["force"] is False


def test_这本书多少钱不强制(monkeypatch):
    monkeypatch.setattr(kb_router.kb, "relevant", lambda *a, **k: False)
    r = kb_router.route("这本书多少钱")
    assert r is None or r["force"] is False


def test_只提到教材或知识库不强制(monkeypatch):
    monkeypatch.setattr(kb_router.kb, "relevant", lambda *a, **k: False)
    for text in ("教材上讲红黑树", "我想做一个知识库系统", "我的教材是操作系统"):
        r = kb_router.route(text)
        assert r is None or r["force"] is False


def test_根据教材讲解算明确查库(monkeypatch):
    r = kb_router.route("根据教材讲解I2C总线")
    assert r is not None
    assert r["force"] is True


def test_忽略附件与检查点标记后的文字(monkeypatch):
    calls = []
    monkeypatch.setattr(
        kb_router.kb, "relevant", lambda *a, **k: calls.append(a) or True
    )
    text = "你记住这个:我是计算机专业的学生[附件 #f1 /tmp/a.png（图.png，10KB）"
    r = kb_router.route(text)
    assert r is not None and r.get("suppress") is True
    # 只有附件 / 检查点、没有用户正文：不查库
    assert kb_router.route("[附件 #f1 /tmp/a.png（图.png）") is None
    assert kb_router.route("【上一轮中断检查点】继续写红黑树代码") is None
    assert calls == []


def test_预注入提示不再要求补搜(monkeypatch):
    monkeypatch.setattr(
        kb_router, "_search", lambda text, top_k=4: "【红黑树.txt】\n红黑树"
    )
    out = kb_router.prefetch_context("红黑树插入旋转的时间复杂度怎么算")
    assert "【服务端知识库预检索】" in out
    assert "search_knowledge" not in out


def test_弱命中不做情感预注入(monkeypatch):
    monkeypatch.setattr(kb_router.kb, "relevant", lambda *a, **k: False)
    r = kb_router.route("我最近很焦虑怎么办")
    assert r is not None and r["fallback"] is False


def test_强命中情感仍可预注入(monkeypatch):
    monkeypatch.setattr(kb_router.kb, "relevant", lambda *a, **k: True)
    r = kb_router.route("我最近很焦虑怎么办")
    assert r is not None and r["fallback"] is True


def test_截图占位词不真实查库(env, monkeypatch):
    monkeypatch.setattr(kb_router.kb, "relevant", lambda *a, **k: True)
    replies = [
        {
            "role": "assistant",
            "content": "好",
            "tool_calls": [
                _tool("search_knowledge", json.dumps({"query": "测试占位符勿用"}))
            ],
        },
        {"role": "assistant", "content": "直接回答"},
    ]
    agent, llm, recorder = _agent(monkeypatch, replies)
    events = list(agent.ask_stream("红黑树插入旋转的时间复杂度怎么算"))

    assert "search_knowledge" not in recorder.executed
    ends = _tool_ends(events)
    assert ends and "占位符" in ends[0]["result"]
    # 占位 query 没有被回填成用户原话
    assert "红黑树插入旋转的时间复杂度怎么算" not in json.dumps(events, ensure_ascii=False)


# 回归结束：纯记忆 / 明确查库 / 占位词三条链路的边界都在上面覆盖。
