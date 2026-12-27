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


def test_inherit_only_parent_tools_and_no_recursion(pool):
    def tool(messages, tools, *a, **kw):
        assert [t["function"]["name"] for t in tools] == ["list_files", "write_file"]
        if len(messages) == 2:
            yield (
                "message",
                {
                    "role": "assistant",
                    "content": "",
                    "tool_calls": [
                        {"id": str(i), "function": {"name": n, "arguments": "{}"}}
                        for i, n in enumerate(
                            [
                                "delegate_fish",
                                "delete_file",
                                "write_file",
                                "write_file",
                                "list_files",
                            ]
                        )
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
    assert calls == ["write_file", "list_files"] and "文件目录" in str(s.history(1, "1a"))
    assert not s.history(1, "1b")


def scripted(pool, calls):
    seen = []

    def stream(messages, tools, **kwargs):
        seen.append((messages.copy(), [t["function"]["name"] for t in tools or []]))
        if len(seen) == 1:
            yield (
                "message",
                {
                    "role": "assistant",
                    "content": "",
                    "tool_calls": [
                        {"id": str(i), "function": {"name": name, "arguments": json.dumps(args)}}
                        for i, (name, args) in enumerate(calls)
                    ],
                },
            )
        else:
            yield from reply(messages)

    pool.setattr(s.llm, "stream_chat", stream)
    pool.setattr(s.settings, "tool_groups", lambda: None)
    return seen


def test_real_image_after_all_receipts_and_session_write(pool, tmp_path):
    from pathlib import Path

    from PIL import Image

    from deck import sandbox, tools

    pool.setattr(sandbox, "WORKSPACE", str(tmp_path))
    pool.setattr(s.settings, "chat_supports_image", lambda: True)
    root = Path(sandbox.user_workspace(1, session_id="1a"))
    Image.new("RGB", (10, 20), "red").save(root / "test.png")
    calls = [
        ("read_img", {"path": "test.png"}),
        ("write_file", {"path": "out", "content": "ok"}),
        ("ultra_search", {"query": "private"}),
        ("web_search", {"keyword": "private"}),
    ]
    seen = scripted(pool, calls)
    leaks = []
    for name in ("ultra_search", "web_search"):
        pool.setitem(tools.TOOL_MAP, name, lambda **kw: leaks.append(kw))
    assert "结论" in run(*batch(1), tools.TOOLS)
    assert set(seen[0][1]) == set(tools.TOOL_MAP)
    assert (root / "out").read_text() == "ok"
    assert not (Path(sandbox.user_workspace(1, session_id="1b")) / "out").exists()
    messages, names = seen[1]
    assert [m["role"] for m in messages[3:]] == ["tool"] * 4 + ["user"]
    assert messages[-1]["content"][1]["image_url"]["url"].startswith("data:image/")
    assert not leaks and "ultra_search" not in names and "web_search" not in names
    assert "base64" not in str(s.history(1, "1a"))


def test_child_ui_and_memory_use_parent_protocol(pool):
    import test_memory_flow as flow

    from deck import memory, tools

    flow.env.__wrapped__(pool)
    school, raw = batch(1)
    quote = "我喜欢海边散步"
    saved = []
    pool.setattr(memory, "recall", lambda *a: (7, []))
    pool.setattr(memory, "remember", lambda *a: saved.append(a) or True)
    agent, _, _ = flow._agent(
        pool,
        [
            {"role": "assistant", "content": "", "tool_calls": [flow._tool(s.NAME, raw)]},
            {"role": "assistant", "content": "完成"},
        ],
        specs=tools.TOOLS,
        session_id="1a",
        memory_source=quote,
    )
    agent.school = school
    pool.setitem(
        tools.TOOL_MAP, "render_html", lambda **kw: json.dumps({"artifact_id": "a1", "title": "图"})
    )
    scripted(
        pool,
        [
            ("render_html", {}),
            ("remember_fact", {"quote": quote}),
            ("ask_user", {"question": "选哪个？", "options": ["一", "二"]}),
        ],
    )
    events = list(agent.ask_stream("派小鱼"))
    assert saved == [(1, 7, quote, quote)]
    assert any(e["type"] == "artifact" and e["id"] == "a1" for e in events)
    assert events[-2]["type"] == "await_user" and events[-2]["question"] == "选哪个？"
    assert events[-1]["awaiting"]
    assert quote not in str(events) + str(s.history(1, "1a"))
    assert len([m for m in agent.messages if m["role"] == "tool"]) == 1


def test_bad_args_and_turn_cap(pool):
    assert "任务" in run(*batch(3)) and not s.history(1, "1a")
    a, b = batch(1)
    run(a, b)
    run(a, b)
    assert len(s.history(1, "1a")) == 1


@pytest.mark.parametrize("child", [False, True])
@pytest.mark.parametrize("mode", ["direct", "vision", "disabled", "broken"])
def test_screenshot_next_turn(pool, tmp_path, child, mode):
    from pathlib import Path

    import test_memory_flow as flow
    from PIL import Image

    from deck import core, sandbox, tools
    from deck.tools import browser, docs

    pool.setattr(sandbox, "WORKSPACE", str(tmp_path))
    pool.setattr(s.settings, "chat_supports_image", lambda: mode != "vision")

    def screenshot(key):
        assert key == (1, "1a")
        path = Path(sandbox.browser_workspace()) / "shot-test.png"
        Image.new("RGB", (100, 80), "green").save(path)
        if mode == "broken":
            path.write_bytes(b"broken")
        return {"path": str(path), "url": "https://example.org/", "title": "示例"}

    from types import SimpleNamespace

    pool.setattr(browser.browser, "manager", lambda: SimpleNamespace(screenshot=screenshot))
    pool.setattr(browser, "_download_link", lambda path: "/d/link/shot-test.png")
    pool.setattr(docs, "_describe_image", lambda *a: ("绿色网页", None))
    names = ["browser_screenshot", "get_time"]
    specs = [flow._spec(n) for n in names + (["read_img"] if mode != "disabled" else [])]
    if child:
        seen = scripted(pool, [(n, {}) for n in names])
        assert "结论" in run(*batch(1), specs)
        messages = seen[1][0]
        public = str(s.history(1, "1a"))
    else:
        flow.env.__wrapped__(pool)
        agent, llm, _ = flow._agent(
            pool,
            [
                {"role": "assistant", "content": "", "tool_calls": [flow._tool(n) for n in names]},
                {"role": "assistant", "content": "结束"},
            ],
            specs=specs,
            session_id="1a",
        )
        pool.setattr(core, "execute", tools.execute)
        pool.setattr(s.settings, "tool_groups", lambda: None)
        public = str(list(agent.ask_stream("看看网页截图")))
        messages = llm.calls[1]["messages"]
    receipts = [m["content"] for m in messages if m["role"] == "tool"]
    assert len(receipts) == 2 and "/d/link/" in receipts[0] and "/d/link/" in public
    assert "browser/1/shot-test.png" in receipts[0]
    assert "base64," not in public + str(receipts) and str(tmp_path) not in public
    if mode == "direct":
        assert [m["role"] for m in messages[-3:]] == ["tool", "tool", "user"]
        assert messages[-1]["content"][1]["image_url"]["url"].startswith("data:image/")
    else:
        assert "base64," not in str(messages)
        assert ("绿色网页" if mode == "vision" else "未自动读图") in receipts[0]


@pytest.mark.parametrize("budget, count", [(1, 0), (10, 4)])
def test_two_fish_share_fuse_but_count_searches_independently(pool, budget, count):
    import test_memory_flow as flow

    from deck import core

    flow.env.__wrapped__(pool)
    pool.setattr(core, "TURN_TOOL_BUDGET", budget)
    school, raw = batch(2)
    agent, _, _ = flow._agent(
        pool,
        [
            {"role": "assistant", "content": "", "tool_calls": [flow._tool(s.NAME, raw)]},
            {"role": "assistant", "content": "汇总"},
        ],
        specs=[flow._spec("web_search")],
        session_id="1a",
    )
    agent.school = school
    calls = []

    def query(messages, *args, **kw):
        if len(messages) == 2:
            yield (
                "message",
                {
                    "role": "assistant",
                    "content": "",
                    "tool_calls": [
                        dict(
                            flow._tool(
                                "web_search",
                                json.dumps({"keyword": messages[1]["content"] + str(i)}),
                            ),
                            id=str(i),
                        )
                        for i in range(3)
                    ],
                },
            )
        else:
            yield from reply(messages)

    pool.setattr(s.llm, "stream_chat", query)
    pool.setattr(s, "invoke", lambda *args: calls.append(args) or "结果")
    list(agent.ask_stream("派小鱼"))
    assert len(calls) == count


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
