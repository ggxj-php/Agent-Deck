import datetime as dt
import importlib
import json

import pytest

from deck import memory, memory_model, settings


def at(day, hour=12):
    return dt.datetime.fromisoformat(f"2026-12-{day:02d}T{hour:02d}:00:00+08:00").timestamp()


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("TAFFY_MEMORY_DB", str(tmp_path / "mem.db"))
    monkeypatch.setattr(settings, "_cache", {"memory_semantic": False})
    monkeypatch.setattr(memory_model, "available", lambda: True)
    memory.set_enabled(1, True)
    memory.set_enabled(2, True)
    return monkeypatch


def engine():
    assert importlib.util.find_spec("deck.memory_growth"), "missing durable growth engine"
    return importlib.import_module("deck.memory_growth")


def fake(env, g):
    calls = []

    def extract(texts):
        calls.append(texts)
        return {
            "items": [{"kind": "profile", "basis": "explicit", "text": texts[0]}],
            "note": "用户偏好简洁回复",
        }

    def diary(day, notes):
        calls.append((day, notes))
        return "今天讨论了回复长度和蓝莓种植。"

    def reflect(days, entries):
        calls.append((days, entries))
        return {
            "items": [{"kind": "task", "text": "持续跟进种植", "basis": "inferred"}],
            "retire": [x["id"] for x in entries],
        }

    env.setattr(g.analysis, "extract", extract)
    env.setattr(g.analysis, "diary", diary)
    env.setattr(g.analysis, "reflect", reflect)
    return calls


def submit(g, owner=1, text="我偏好简洁回复", now=None):
    return g.enqueue(owner, g.ticket(owner), text, now or at(26))


def test_old_and_new_are_isolated_and_have_bounded_recall(env):
    g = engine()
    calls = fake(env, g)
    assert memory.remember(1, 1, "我的猫叫雪球", "我的猫叫雪球")
    assert submit(g)
    assert not calls
    assert g.step(at(26))
    assert calls == [["我偏好简洁回复"]]
    assert memory.snapshot(1)["items"][0]["text"] == "我的猫叫雪球"
    assert "简洁回复" in str(memory.recall(1, "怎么煮面？")[1])
    assert not memory.recall(2, "简洁回复")[1]
    (e,) = g.snapshot(1)["entries"]
    assert e["basis"] == "explicit" and e["day"] == "2026-12-26"
    with pytest.raises(KeyError):
        g.change(2, e["id"])
    with pytest.raises(ValueError):
        g.change(1, e["id"], "密码是 secret123")
    g.change(1, e["id"], "用户喜欢长回复")
    assert g.snapshot(1)["entries"][0]["basis"] == "edited"
    assert "简洁回复" not in str(memory.recall(1, "你好")[1])
    g.change(1, e["id"])
    assert not g.snapshot(1)["entries"]


@pytest.mark.parametrize("action", ["disable", "clear", "purge"])
def test_cancellation_during_model_call_never_writes_back(env, action):
    g = engine()
    t = g.ticket(1)
    assert submit(g)

    def extract(texts):
        if action == "disable":
            memory.set_enabled(1, False)
        else:
            getattr(memory, action)(1)
        memory.set_enabled(1, True)
        return {
            "items": [{"kind": "profile", "text": texts[0], "basis": "explicit"}],
            "note": "残留",
        }

    env.setattr(g.analysis, "extract", extract)
    g.step(at(26))
    assert not g.enqueue(1, t, "我偏好简洁回复", at(26))
    assert not g.snapshot(1)["entries"] and not g.snapshot(1)["pending"]
    assert not g.step(at(29))


def test_no_secret_or_disabled_queue(env):
    g = engine()
    fake(env, g)
    assert not submit(g, text="我的密码是 abcdefg123456")
    assert not submit(g, owner=3)
    assert submit(g)
    env.setattr(settings, "memory_feature_enabled", lambda: False)
    assert not g.step(at(26))
    assert not submit(g)
    assert not g.snapshot(1)["available"]
    assert memory.recall(1, "偏好") == (None, [])


def test_local_time_catchup_and_no_repeated_reflection(env):
    g = engine()
    calls = fake(env, g)
    assert submit(g) and g.step(at(26))
    assert not g.step(at(27, 2))
    assert g.step(at(27, 3))
    assert not g.step(at(28, 3))
    assert g.step(at(28, 4))
    assert not g.step(at(28, 5))
    assert len(calls) == 3
    assert {x["kind"] for x in g.snapshot(1)["entries"]} == {"diary", "profile", "task"}
    assert "蓝莓" in str(memory.recall(1, "蓝莓")[1])
    memory.set_enabled(1, False)
    assert len(g.snapshot(1)["entries"]) == 3
    assert not memory.recall(1, "蓝莓")[1]
    memory.clear(1)
    assert not g.snapshot(1)["entries"]


def test_history_is_explicit_and_resumes_only_its_cursor(env):
    g = engine()
    calls = fake(env, g)
    pages = []

    def page(owner, days, until, cursor):
        pages.append((owner, days, until, cursor))
        return (
            [{"day": "2026-12-25", "text": "我偏好简洁回复"}],
            [1, "s", 2] if not cursor else None,
        )

    env.setattr(g.history, "page", page)
    assert not g.step(at(26)) and not pages
    with pytest.raises(ValueError):
        g.review(1, 14, at(26))
    g.review(1, 7, at(26))
    with pytest.raises(ValueError):
        g.review(1, 0, at(26))
    assert g.step(at(26)) and g.snapshot(1)["review"] == "running"
    assert g.step(at(26, 13)) and g.snapshot(1)["review"] == "done"
    assert pages == [(1, 7, at(26), None), (1, 7, at(26), [1, "s", 2])]
    assert len(calls) == 2 and len(g.snapshot(1)["entries"]) == 1
    assert not g.snapshot(2)["entries"]


def test_retry_is_bounded_and_private(env):
    g = engine()
    assert submit(g)

    def fail(*a):
        raise RuntimeError("不可回显错误或隐私")

    env.setattr(g.analysis, "extract", fail)
    for i in range(3):
        assert g.step(at(26) + i * 300)
    assert not g.step(at(27))
    state = g.snapshot(1)
    assert state["failed"] == 1 and state["pending"] == 0
    assert "隐私" not in json.dumps(state, ensure_ascii=False)
    memory.clear(1)
    assert g.snapshot(1)["failed"] == 0


def test_confirm_atomic(env):
    g = engine()
    g.ticket(1)
    g.ticket(2)
    items = [dict(kind="profile", text=t, basis="inferred") for t in ("喜欢简洁", "喜欢散步")]
    with memory._connect() as db, memory._transaction(db):
        ids = g._store(db, 1, "2026-12-25", items)
        other = g._store(db, 2, "2026-12-25", items)
    with pytest.raises(KeyError):
        g.confirm(1, ids + other)
    assert all(e["basis"] == "inferred" for e in g.snapshot(1)["entries"])
    assert all(e["basis"] == "confirmed" for e in g.confirm(1, ids)["entries"])
    with memory._connect() as db, memory._transaction(db):
        g._store(db, 1, "2026-12-26", items)
    assert "本人已确认" in str(memory.recall(1, "你好")[1])
    assert all(e["basis"] == "inferred" for e in g.snapshot(2)["entries"])
    memory.set_enabled(2, False)
    with pytest.raises(ValueError):
        g.confirm(2, other)


def test_api_owner_and_scope(env):
    from fastapi import FastAPI, Request
    from fastapi.testclient import TestClient

    from deck import auth
    from deck.web import memory_api

    g = engine()
    fake(env, g)
    assert submit(g) and g.step(at(26))
    app = FastAPI()
    app.include_router(memory_api.router)

    @app.middleware("http")
    async def identity(request: Request, call_next):
        request.state.user = {"id": 1}
        return await call_next(request)

    client = TestClient(app)
    client.cookies.set(auth.COOKIE_NAME, "synthetic")
    base = "/api/memory/growth"
    r = client.get(base)
    assert r.status_code == 200
    assert "no-store" in r.headers["cache-control"]
    eid = r.json()["entries"][0]["id"]
    headers = {"X-Memory-Action": "1", "X-Memory-Scope": r.headers["X-Memory-Scope"]}
    with memory._connect() as db, memory._transaction(db):
        db.execute("UPDATE growth_entries SET basis='inferred' WHERE owner=1 AND id=?", (eid,))
    url = base + "/confirm"
    assert client.post(url, headers=headers, json={"ids": [True]}).status_code == 422
    assert client.post(url, headers=headers, json={"ids": []}).status_code == 400
    assert (
        client.post(
            url, headers={**headers, "X-Memory-Scope": "old"}, json={"ids": [eid]}
        ).status_code
        == 412
    )
    assert (
        client.post(url, headers=headers, json={"ids": [eid]}).json()["entries"][0]["basis"]
        == "confirmed"
    )
    assert client.post(base + "/review", json={"days": 0}).status_code == 400
    assert (
        client.post(
            base + "/review", headers={**headers, "X-Memory-Scope": "old"}, json={"days": 0}
        ).status_code
        == 412
    )
    assert client.post(base + "/review", headers=headers, json={"days": False}).status_code == 422
    assert (
        client.patch(base + f"/{eid}", json={"text": "偏好例子"}, headers=headers).json()[
            "entries"
        ][0]["basis"]
        == "edited"
    )
    assert not client.delete(base + f"/{eid}", headers=headers).json()["entries"]
    assert (
        client.post(base + "/review?owner=2", headers=headers, json={"days": 7}).json()["review"]
        == "running"
    )
    assert g.snapshot(2)["review"] == "idle"
    assert client.delete("/api/memory", headers=headers).json()["enabled"]
    assert client.get(base).json()["pending"] == 0


def test_legacy_capture_still_classifies_and_tracks_edits(env):
    g = engine()
    fake(env, g)
    text = "我偏好简洁回复"
    assert memory.remember(1, 1, text, text)
    assert submit(g) and g.step(at(26))
    assert text in str(memory.recall(1, "你好")[1])
    old = memory.snapshot(1)["items"][0]
    memory.edit(1, old["id"], "我喜欢一行答复")
    assert "一行答复" in str(memory.recall(1, "你好")[1])
    memory.remove(1, old["id"])
    assert not memory.recall(1, "你好")[1]


def test_legacy_tool_cannot_bypass_refusal(env):
    assert not memory.remember(1, 1, "不要记住我喜欢跑步", "我喜欢跑步")


def test_no_missing_notes_on_active_days(env):
    g = engine()
    calls = fake(env, g)
    g.ticket(1)
    with memory._connect() as c:
        c.executemany(
            "INSERT INTO growth_notes(owner,day,text) VALUES(1,?,?)",
            [("2026-12-26", f"第{i}条") for i in range(65)],
        )
    assert g.step(at(27, 3))
    assert g.step(at(27, 4))
    assert not g.step(at(27, 5))
    assert {f"第{i}条" for i in range(65)} <= {x for _, notes in calls for x in notes}
    assert len(g.snapshot(1)["entries"]) == 1


def test_explicit_date_recall(env):
    g = engine()
    g.ticket(1)
    with memory._connect() as c:
        c.execute(
            "INSERT INTO growth_entries(owner,kind,basis,day,text) VALUES(1,'diary','summary','2025-03-22','发布原型。')"
        )
    assert "发布原型" in str(memory.recall(1, "2025年3月22日聊过什么？")[1])


@pytest.mark.parametrize(
    "events,queued", [(["done"], True), (["error", "done"], False), (["cut"], False), ([], False)]
)
def test_real_chat_completion_boundary(env, events, queued):
    import test_memory_flow as flow

    g = engine()
    calls = fake(env, g)
    flow.chat_env.__wrapped__(env)
    env.setattr(
        flow._Agent, "ask_stream", lambda self, *a, **kw: iter({"type": evt} for evt in events)
    )
    req = flow.web_app.ChatRequest(
        session_id="s-test-99", message="我偏好简洁回复", files=[{"id": "f1"}]
    )
    flow.web_app.chat(req, flow._http_request(1))
    assert calls == [] and g.snapshot(1)["pending"] == int(queued)
    if queued:
        assert g.step()
        assert calls == [["我偏好简洁回复"]]


def test_admin_disable_revokes_leases_and_authorizations(env, tmp_path):
    g = engine()
    fake(env, g)
    env.setattr(settings, "SETTINGS_PATH", str(tmp_path / "cfg.json"))
    token = g.ticket(1)
    assert submit(g)
    g.review(2, 30, at(26))
    job = g._claim(at(26))
    settings.update_memory_vector("", "", "", 0, feature_enabled=False)
    settings.set_memory_feature_enabled(True)
    assert not g.snapshot(1)["pending"] and not g.snapshot(2)["pending"]
    assert not g.enqueue(1, token, "我的名字叫花花")
    with memory._connect() as c:
        assert not g._valid(c, job)


def test_legacy_delete_cancels_old_extraction(env):
    g = engine()
    fake(env, g)
    text = "我偏好简洁回复"
    assert memory.remember(1, 1, text, text)
    item = memory.snapshot(1)["items"][0]
    assert submit(g)

    def deleting(texts):
        memory.remove(1, item["id"])
        return {
            "items": [{"kind": "profile", "basis": "explicit", "text": text}],
            "note": "喜欢简洁",
        }

    env.setattr(g.analysis, "extract", deleting)
    g.step(at(26))
    assert not g.snapshot(1)["entries"] and not g.step(at(27))


def test_notes_can_clear_and_unrelated_notes_survive_edit(env):
    g = engine()
    calls = fake(env, g)
    assert submit(g) and g.step(at(26))
    env.setattr(g.analysis, "extract", lambda t: {"items": [], "note": "今天种了西瓜"})
    assert submit(g, text="种了西瓜") and g.step(at(26))
    (e,) = g.snapshot(1)["entries"]
    g.change(1, e["id"])
    assert g.snapshot(1)["drafts"] == 1
    assert g.step(at(27)) and calls[-1][1] == ["今天种了西瓜"]


def test_revoked_context_not_sent_in_tool_loop(env):
    g = engine()
    fake(env, g)
    assert submit(g) and g.step(at(26))
    version, items = memory.recall(1, "你好")
    assert items and memory.current(1, version)
    memory.clear(1)
    assert not memory.current(1, version)


def test_confirmed_image_is_not_retired_or_downgraded(env):
    g = engine()
    g.ticket(1)
    with memory._connect() as db, memory._transaction(db):
        ids = g._store(
            db, 1, "2026-12-25", [dict(kind="profile", text="喜欢简洁", basis="inferred")]
        )
    g.confirm(1, ids)
    with memory._connect() as db, memory._transaction(db):
        g._store(db, 1, "2026-12-26", [dict(kind="profile", text="喜欢简洁", basis="inferred")])
        g._finish(
            db,
            {"owner": 1, "kind": "reflect", "day": "2026-12-25", "id": 0, "payload": "{}"},
            {"day": "2026-12-25", "items": [], "retire": ids},
            0,
        )
    entries = g.snapshot(1)["entries"]
    assert [(e["basis"], e["day"]) for e in entries] == [("confirmed", "2026-12-25")]
    env.setattr(g.memory_model, "generate", lambda *a: {"items": [], "retire": ids})
    retire = g.analysis.reflect([], [dict(e, edited=False) for e in entries])
    assert retire["retire"] == []
