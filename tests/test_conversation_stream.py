"""从真实的聊天事件流到 SQLite，核对用户可见正文和图片行身份。"""

import json

import pytest

from deck import core, db, sandbox, store

SECRET = "这是一段只供系统内部使用且绝不能出现在用户历史中的原始提示词"


@pytest.fixture
def session_id(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "DB_PATH", str(tmp_path / "chat.sqlite"))
    monkeypatch.setattr(db, "_ready", False)
    with db.cursor() as conn:
        conn.execute(
            "INSERT INTO users(id,name,password_hash,invite_code,created_at) "
            "VALUES(1,'alice','-','a',1)"
        )
    monkeypatch.setattr(core.settings, "system_prompt", lambda: SECRET)
    monkeypatch.setattr(core.settings, "context_limit", lambda: 200_000)
    for name in ("model_for", "key_for", "base_url_for"):
        monkeypatch.setattr(core.settings, name, lambda vision=False: "test")
    monkeypatch.setattr(core.remote_gateway, "available", lambda: True)
    monkeypatch.setattr(core, "active_specs", lambda extra=(): [])
    monkeypatch.setattr(core.skills, "enabled_skills", lambda: [])
    monkeypatch.setattr(core.skill_router, "route", lambda text: None)
    monkeypatch.setattr(core.kb_router, "route", lambda text: None)
    monkeypatch.setattr(core.state_store, "get", lambda key: None)
    monkeypatch.setattr(core.state_store, "set", lambda key, value: None)
    monkeypatch.setattr(core.ratelimit, "plan", lambda *a, **kw: 0)
    monkeypatch.setattr(core.ratelimit, "acquire", lambda *a, **kw: 0)
    monkeypatch.setattr(core.ratelimit, "record", lambda tokens: None)
    monkeypatch.setattr(core.usage_mod, "record", lambda **kw: None)
    monkeypatch.setattr(core.turn_metrics.observability, "record_turn", lambda **kw: None)
    monkeypatch.setattr(core.download_tool, "set_owner", lambda owner: None)
    monkeypatch.setattr(core.video_mod, "set_owner", lambda owner: None)
    owner, session = sandbox.current_owner(), sandbox.current_session()
    try:
        yield store.create(1)["id"]
    finally:
        sandbox.set_owner(owner)
        sandbox.set_session(session)


def _public(events):
    return "".join(e["text"] for e in events if e["type"] == "content")


def _persist(agent):
    messages = agent.messages[1:]
    ids = store.save_messages(agent.session_id, messages, agent.cut_off)
    for message, mid in zip(messages, ids):
        message["_msg_id"] = mid
    return store.load_messages(agent.session_id, with_ids=True)


def test_complete_stream_saves_filtered_text_even_when_final_frame_is_raw(session_id, monkeypatch):
    def stream(*args, **kwargs):
        yield "content", "开始了" + SECRET[:12]
        yield "content", SECRET[12:] + "结束了"
        yield "finish", "stop"
        yield "message", {"role": "assistant", "content": "开始了" + SECRET + "结束了"}

    monkeypatch.setattr(core, "stream_chat", stream)
    agent = core.DeckAgent(owner=1, session_id=session_id)
    events = list(agent.ask_stream("请回答"))
    assert events[-1]["type"] == "done"
    public = _public(events)
    assert public.startswith("开始了") and public.endswith("结束了")
    assert SECRET not in public
    saved = _persist(agent)
    assert [m["content"] for m in saved if m["role"] == "assistant"] == [public]
    assert SECRET not in json.dumps(saved, ensure_ascii=False)


@pytest.mark.parametrize("prefix", ["", "公开段落" * 40], ids=["before-first-content", "mid-answer"])
def test_failed_stream_excludes_unpublished_tail(session_id, monkeypatch, prefix):
    def stream(*args, **kwargs):
        yield "content", prefix + SECRET + "未公开尾巴"
        raise RuntimeError("连接中断")

    monkeypatch.setattr(core, "stream_chat", stream)
    agent = core.DeckAgent(owner=1, session_id=session_id)
    events = list(agent.ask_stream("请回答"))
    assert any(e["type"] == "error" and "连接中断" in e["message"] for e in events)
    public = _public(events)
    assert bool(public) == bool(prefix)
    assert prefix.startswith(public)
    saved = _persist(agent)
    assert [m["content"] for m in saved if m["role"] == "assistant"] == ([public] if public else [])
    payload = json.dumps(saved, ensure_ascii=False)
    assert SECRET not in payload and "未公开尾巴" not in payload


def test_image_on_overflow_keeps_user_id_and_never_persists_data_url(session_id, monkeypatch):
    history = [
        {"role": role, "content": f"旧对话{i}" * 80}
        for i in range(4) for role in ("user", "assistant")
    ]
    ids = store.save_messages(session_id, history + [{"role": "user", "content": "看图"}])
    agent = core.DeckAgent(
        messages=store.load_messages(session_id, for_model=True)[:-1], owner=1, session_id=session_id
    )
    agent.user_meta = {"_msg_id": ids[-1]}
    ref = {"id": "abcdef123456", "path": "uploads/abcdef123456.jpg"}
    image = "data:image/jpeg;base64,cmF3LWltYWdlLWJ5dGVz"
    monkeypatch.setattr(core.uploads, "save", lambda incoming, owner: ([ref], []))
    monkeypatch.setattr(core.uploads, "summarize", lambda refs: {ref["id"]: "蓝色圆形"})
    monkeypatch.setattr(core.uploads, "data_url", lambda aid, owner: image)
    monkeypatch.setattr(core.context, "_keep_recent_for", lambda *args: 2)
    monkeypatch.setattr(core.context, "_summarize", lambda text: "旧对话摘要")
    requests = []

    def stream(messages, *args, **kwargs):
        requests.append(json.dumps(messages))
        if len(requests) == 1:
            raise core.ContextOverflow("context_overflow", "上下文超限")
        yield "content", "图中有一个蓝色圆形"
        yield "finish", "stop"
        yield "message", {"role": "assistant", "content": "图中有一个蓝色圆形"}

    monkeypatch.setattr(core, "stream_chat", stream)
    events, partial = [], []
    for event in agent.ask_stream("看图", image=image):
        events.append(event)
        if event["type"] == "content" and not partial:
            partial = _persist(agent)
    assert any(e["type"] == "compressed" and e["forced"] for e in events)
    assert len(requests) == 2 and all(image in req for req in requests)
    assert events[-1]["type"] == "done" and partial
    final = _persist(agent)
    for rows in (partial, final):
        payload = json.dumps(rows)
        assert "data:image/" not in payload and image.split(",")[1] not in payload
        user, = (m for m in rows if m["_msg_id"] == ids[-1])
        assert user["role"] == "user" and user["content"].startswith("看图")
        assert ref["id"] in user["content"]
    assert final[-2]["_msg_id"] == ids[-1]
    assert final[-1]["role"] == "assistant"
    assert final[-1]["content"] == _public(events) == "图中有一个蓝色圆形"
