import asyncio
import json
import time
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import pytest

from deck.web import app as web
from deck.web.live import KEEP_DONE, Hub, Turn, stream_turn


def test_followup_targets_one_turn_only():
    hub = Hub()
    t = Turn("s", 3)
    hub._turns["s"] = t
    assert hub.start("s", 3, lambda _: None, after_turn_id=t.id) is None
    t.cancel()
    t.finish()
    assert hub.start("s", 3, lambda _: None, after_turn_id=t.id) is None
    t.stopped_saved = True
    assert hub.start("s", 4, lambda _: None, after_turn_id=t.id) is None
    assert hub.start("s", 3, lambda _: None, after_turn_id="old") is None
    with ThreadPoolExecutor(max_workers=2) as pool:
        replies = list(
            pool.map(lambda _: hub.start("s", 3, lambda _: None, after_turn_id=t.id), range(2))
        )
    assert replies.count(None) == 1


def test_expired_stop_cannot_trigger_another_message():
    hub = Hub()
    t = Turn("s", 3)
    hub._turns["s"] = t
    t.cancel()
    t.stopped_saved = True
    t.finish()
    t.finished = time.time() - KEEP_DONE - 1
    assert hub.start("s", 3, lambda _: None, after_turn_id=t.id) is None


def test_stop_cannot_win_after_normal_completion():
    turn = Turn("s", 3)
    assert not turn.seal()
    assert not turn.cancel()


@pytest.mark.parametrize(
    "mode", ["partial", "early", "save_failed", "tool", "resume", "cleanup_failed"]
)
def test_worker_stop(monkeypatch, mode):
    hub = Hub()
    saved = []
    old = [{"role": "user", "content": "旧问题", "_ts": 1}]
    user = {"role": "user", "content": "画个鱼"}
    if mode == "resume":
        user = {"role": "user", "content": "从断点继续", "internal": True}
    request = SimpleNamespace(headers={}, state=SimpleNamespace(user={"id": 3}))

    async def is_disconnected():
        return False

    request.is_disconnected = is_disconnected

    def save(sid, messages, cut_off, **kwargs):
        if mode == "save_failed" and cut_off:
            raise OSError("disk")
        saved.append((messages, cut_off))

    class Agent:
        cut_off = False

        def __init__(self, messages, **kwargs):
            self.messages = [{"role": "system", "content": "私有提示"}, *messages]

        def ask_stream(self, *args):
            turn = hub.live("s")
            if mode == "early":
                turn.cancel()
                yield {"type": "notice", "text": "预检索"}
                return
            self.messages.append(user)
            try:
                yield {"type": "thinking", "text": "内部内容"}
                if mode == "tool":
                    self.messages.append({"role": "assistant", "tool_calls": [{"id": "a"}]})
                    yield {"type": "tool_start", "name": "read_file"}
                else:
                    yield {"type": "content", "text": "半"}
                    yield {"type": "content", "text": "句话"}
                assert web.chat_stop(web.ChatStop(session_id="s", turn_id=turn.id), request)["ok"]
                yield {"type": "content", "text": "不应发出"}
            finally:
                self.messages.append({"role": "assistant", "content": "未公开原稿"})
                if mode == "cleanup_failed":
                    raise RuntimeError("清理失败")

    monkeypatch.setattr(web, "hub", hub)
    monkeypatch.setattr(web, "DeckAgent", Agent)
    monkeypatch.setattr(
        web,
        "store",
        SimpleNamespace(
            get=lambda *args: {"cut_off": False},
            save_messages=save,
            load_messages=lambda *args, **kwargs: list(old),
        ),
    )
    monkeypatch.setattr(
        web, "state_store", SimpleNamespace(get_for=lambda *a: None, set_for=lambda *a: None)
    )
    monkeypatch.setattr(web, "settings", SimpleNamespace(system_prompt=lambda: "系统"))
    monkeypatch.setattr(web.auth, "touch_active", lambda *a: None)
    monkeypatch.setattr(web.memory_growth, "ticket", lambda *a: None)
    monkeypatch.setattr(web.shoal, "stop_session", lambda *a: None)
    monkeypatch.setattr(web, "_load_checkpoint", lambda *a: {})
    monkeypatch.setattr(web, "_save_checkpoint", lambda *a: None)
    response = web.chat(
        web.ChatRequest(session_id="s", message="继续" if mode == "resume" else "画个鱼"), request
    )
    turn = hub.live("s")
    assert response.headers["x-turn-id"] == turn.id

    async def collect(stream):
        return [chunk async for chunk in stream]

    chunks = asyncio.run(asyncio.wait_for(collect(response.body_iterator), 3))
    assert turn.ok == (mode != "cleanup_failed"), turn.error
    assert chunks[-1] == "data: [DONE]\n\n"
    event = json.loads(chunks[-2].split("data: ")[1])
    assert event == {
        "type": "stopped",
        "turn_id": turn.id,
        "saved": mode not in ("save_failed", "cleanup_failed"),
    }
    assert "不应发出" not in "".join(chunks)
    state = web.chat_live("s", request)
    assert state["turn_id"] == turn.id and state["cancelled"] and not state["running"]
    replay = asyncio.run(web.chat_live_stream("s", request, len(chunks) - 2))
    assert replay.headers["x-turn-id"] == turn.id
    assert asyncio.run(collect(replay.body_iterator)) == chunks[-2:]
    assert asyncio.run(collect(stream_turn(turn, len(chunks) - 2, request))) == chunks[-2:]
    if mode == "save_failed":
        assert not turn.stopped_saved
        return
    messages, cut_off = saved[-1]
    assert cut_off and messages[:2] == [*old, user]
    if mode == "tool":
        assert messages[-1]["tool_call_id"] == "a"
    else:
        assert messages[2:] == (
            [] if mode == "early" else [{"role": "assistant", "content": "半句话"}]
        )


def test_guarded_stop(monkeypatch):
    t = Turn("s", 3)
    calls = []
    monkeypatch.setattr(web, "hub", SimpleNamespace(live=lambda sid: t))
    monkeypatch.setattr(web, "_user_of", lambda req: {"id": req})
    monkeypatch.setattr(web.shoal, "stop_session", lambda *a: calls.append(a))

    def stop(key, owner=3):
        return web.chat_stop(web.ChatStop(session_id="s", turn_id=key), owner)["ok"]

    assert not stop("old") and not stop(t.id, 4) and not t.cancelled
    assert stop(t.id) and t.cancelled and calls == [(3, "s")]
    assert not stop(t.id)
    t.finish()
    assert not stop(t.id)


def test_partial_history():
    user = {"role": "user", "content": "写代码"}
    part = {"role": "assistant", "content": "半句话"}
    assert web._stopped_history([user, part], 1, "半句话") == [user, part]
    call = {"role": "assistant", "tool_calls": [{"id": "a"}, {"id": "b"}]}
    result = {"role": "tool", "tool_call_id": "a", "content": "ok"}
    saved = web._stopped_history([user, call, result], None, "")
    assert saved[:3] == [user, call, result] and saved[-1]["tool_call_id"] == "b"
