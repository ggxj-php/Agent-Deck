import json
import threading

import pytest

from deck import db
from deck import shoal as s


@pytest.fixture
def pool(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "DB_PATH", str(tmp_path / "fish.db"))
    monkeypatch.setattr(db, "_ready", False)
    with db.cursor() as c:
        for i in (1, 2):
            c.execute(
                "INSERT INTO users(id,name,password_hash,invite_code,created_at) VALUES(?,?,?,?,1)",
                (i, str(i), "x", str(i)),
            )
            for suffix in "ab":
                c.execute(
                    "INSERT INTO sessions(id,user_id,created_at,updated_at) VALUES(?,?,1,1)",
                    (str(i) + suffix, i),
                )
    monkeypatch.setattr(s.ratelimit, "acquire", lambda *a, **k: 0)
    monkeypatch.setattr(s.ratelimit, "record", lambda *a: None)
    monkeypatch.setattr(s.usage, "record", lambda **k: None)
    monkeypatch.setattr(s.llm, "stream_chat", reply)
    return monkeypatch


def reply(messages, *args, **kwargs):
    yield "thinking", "隐藏推理"
    yield "content", "结论"
    yield "message", {"role": "assistant", "content": "结论", "reasoning_content": "隐藏推理"}


def batch(n=2, sid="1a"):
    return s.School(1, sid, lambda: False), json.dumps(
        {"tasks": [{"title": f"任务{i}", "prompt": f"子问题{i}"} for i in range(n)]}
    )


def run(school, args, specs=()):
    return school.run(args, specs)


def test_capacity_and_stop(pool):
    gate = threading.Event()
    ready = threading.Barrier(3, timeout=6)

    def waiting(*a, **kw):
        ready.wait()
        gate.wait(6)
        yield from reply(*a, **kw)

    pool.setattr(s.llm, "stream_chat", waiting)
    school, args = batch()
    t = threading.Thread(target=run, args=(school, args))
    t.start()
    try:
        ready.wait()
        rows = s.history(1, "1a")
        assert len(rows) == 2
        assert "上限" in run(*batch(1, "1b")) and not s.history(1, "1b")
        assert not s.history(2, "1a")
        assert not s.stop(2, "1a", rows[0]["id"])
        assert s.stop(1, "1a", rows[0]["id"])
    finally:
        gate.set()
        t.join(8)
    assert {r["state"] for r in s.history(1, "1a")} == {"stopped", "done"}
    assert "隐藏推理" not in str(s.history(1, "1a"))
    with db.cursor() as c:
        c.execute("DELETE FROM sessions WHERE id='1a'")
    with db.cursor() as c:
        assert c.execute("SELECT count(*) FROM fish_runs").fetchone()[0] == 0


def test_denied_tools_and_recording(pool):
    def tool(messages, tools, *a, **kw):
        assert [t["function"]["name"] for t in tools] == ["list_files"]
        if len(messages) == 2:
            yield (
                "message",
                {
                    "role": "assistant",
                    "content": "",
                    "tool_calls": [
                        {"id": str(i), "function": {"name": n, "arguments": "{}"}}
                        for i, n in enumerate(["delegate_fish", "write_file", "list_files"])
                    ],
                },
            )
        else:
            yield from reply(messages)

    pool.setattr(s.llm, "stream_chat", tool)
    calls = []
    pool.setattr(s, "invoke", lambda name, *a: calls.append(name) or "文件目录")
    specs = [{"function": {"name": n}} for n in ["list_files", "delegate_fish", "write_file"]]
    assert "结论" in run(*batch(1), specs)
    assert calls == ["list_files"] and "文件目录" in str(s.history(1, "1a"))
    assert not s.history(1, "1b")


def test_bad_args_and_turn_cap(pool):
    assert "任务" in run(*batch(3)) and not s.history(1, "1a")
    a, b = batch(1)
    run(a, b)
    run(a, b)
    assert len(s.history(1, "1a")) == 1


def test_retry(pool):
    calls = []

    def once(*a, **kw):
        calls.append(1)
        if len(calls) == 1:
            raise s.llm.LLMError("RATE_LIMIT", "429")
        yield from reply(*a, **kw)

    pool.setattr(s.llm, "stream_chat", once)
    assert "结论" in run(*batch(1)) and len(calls) == 2


def test_chat_handoff_and_api(pool):
    from types import SimpleNamespace

    import test_memory_flow as flow
    from fastapi import HTTPException

    flow.env.__wrapped__(pool)
    assert (
        s.eligible("派两条小鱼查资料") and not s.eligible("你好") and not s.eligible("不要派小鱼")
    )
    school, args = batch()
    agent, llm, rec = flow._agent(
        pool,
        [
            {"role": "assistant", "content": "", "tool_calls": [flow._tool(s.NAME, args)]},
            {"role": "assistant", "content": "汇总完成"},
        ],
        session_id="1a",
    )
    agent.school = school
    events = list(agent.ask_stream("派两条小鱼"))
    assert [e.get("finished", False) for e in events if e["type"] == "shoal"] == [False, True]
    assert s.NAME in flow._tool_names(llm, 0) and s.NAME not in flow._tool_names(llm, 1)
    assert not rec.executed and "结论" in str(llm.calls[1]["messages"])
    app = flow.web_app
    result = app.fish_history(flow._http_request(1), "1a")
    assert (
        result.headers["cache-control"] == "private, no-store"
        and len(json.loads(result.body)["items"]) == 2
    )
    with pytest.raises(HTTPException) as exc:
        app.fish_history(flow._http_request(2), "1a")
    assert exc.value.status_code == 404
    with pytest.raises(HTTPException) as exc:
        app.fish_stop(SimpleNamespace(session_id="1a", id="x"), flow._http_request(1))
    assert exc.value.status_code == 400
