import json
import os

from deck import sandbox, state_store
from deck.tools import tasknote


def _reset():
    sandbox.set_owner("tasknote_test")
    sandbox.set_session("s")
    for kind in ("task_manifest", "todo"):
        try:
            state_store.delete(kind)
        except Exception:  # noqa: BLE001
            pass


def _touch(rel):
    root = sandbox.user_workspace()
    path = os.path.join(root, rel)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        f.write("x")
    return rel


def _call(**kw):
    return json.loads(tasknote.task_note(**kw))


def test_manifest_and_finalize():
    _reset()
    q1 = _touch("figs/q1.png")
    out = _touch("out/final.docx")
    res = _call(action="set", manifest={
        "task": "t",
        "questions": [
            {"id": "Q1", "source": "PDF p1", "status": "done", "final": q1},
            {"id": "Q2", "source": "PDF p2", "status": "todo"},
        ],
        "deliverables": [{"type": "docx", "path": out}],
    })
    assert res["ok"] is True
    failed = _call(action="finalize")
    assert failed["ok"] is False and "Q2" in failed["error"]

    res = _call(action="set", manifest={
        "task": "t",
        "questions": [
            {"id": "Q1", "source": "PDF p1", "status": "done", "final": q1},
            {"id": "Q2", "source": "PDF p2", "status": "done", "final": _touch("figs/q2.png")},
        ],
        "deliverables": [{"type": "docx", "path": out}],
    })
    assert res["ok"] is True
    ok = _call(action="finalize")
    assert ok["ok"] is True


def test_duplicate_final_and_missing_file():
    _reset()
    q1 = _touch("figs/q1.png")
    bad = _call(action="set", manifest={"questions": [
        {"id": "Q1", "source": "p1", "status": "done", "final": q1},
        {"id": "Q2", "source": "p2", "status": "done", "final": q1},
    ]})
    assert "error" in bad
    missing = _call(action="set", manifest={"questions": [
        {"id": "Q1", "source": "p1", "status": "done", "final": "figs/nope.png"},
    ]})
    assert "error" in missing


def test_task_note_syncs_todo_status():
    _reset()
    from deck.tools import todo as todo_tool
    todo_tool.todo_write([
        {"content": "draw q1", "status": "pending"},
        {"content": "draw q2", "status": "pending"},
    ])
    q1 = _touch("figs/q1.png")
    res = _call(action="set", manifest={
        "questions": [
            {"id": "Q1", "source": "p1", "status": "done", "final": q1, "todo": "draw q1"},
            {"id": "Q2", "source": "p2", "status": "in_progress", "todo": "draw q2"},
        ],
    })
    assert res["ok"] is True and res["todo_synced"] == 2
    from deck import state_store
    todos = state_store.get("todo")
    assert todos[0]["status"] == "completed"
    assert todos[1]["status"] == "in_progress"


def test_generic_item_without_file():
    _reset()
    res = _call(action="set", manifest={
        "task": "调研",
        "items": [{"id": "research", "title": "查资料", "source": "需求文档",
                   "status": "done"}],
    })
    assert res["ok"] is True
    assert _call(action="finalize")["ok"] is True
