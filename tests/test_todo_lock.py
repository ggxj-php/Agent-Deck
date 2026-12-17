import json

from deck import sandbox, state_store
from deck.tools import todo


def _setup():
    sandbox.set_owner("todo_lock_test")
    sandbox.set_session("s")
    state_store.delete("todo")


def test_todo_lock_allows_status_only_and_requires_replace_for_rewrite():
    _setup()
    first = [
        {"content": "step 1", "status": "in_progress"},
        {"content": "step 2", "status": "pending"},
    ]
    out = json.loads(todo.todo_write(first))
    assert out["counts"]["inProgress"] == 1

    same = [
        {"content": "step 1", "status": "completed"},
        {"content": "step 2", "status": "in_progress"},
    ]
    out = json.loads(todo.todo_write(same))
    assert out["counts"]["completed"] == 1
    assert out["todos"] == same

    changed = [{"content": "renamed", "status": "pending"}]
    out = json.loads(todo.todo_write(changed))
    assert "锁定" in out["error"]
    assert len(out["todos"]) == 2

    out = json.loads(todo.todo_write(changed, replace=True))
    assert out["todos"] == changed


def test_todo_lock_rejects_reordering():
    _setup()
    todo.todo_write([{"content": "a", "status": "pending"},
                     {"content": "b", "status": "pending"}])
    out = json.loads(todo.todo_write([
        {"content": "b", "status": "pending"},
        {"content": "a", "status": "pending"},
    ]))
    assert "锁定" in out["error"]
