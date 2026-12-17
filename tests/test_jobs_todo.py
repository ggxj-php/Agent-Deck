import json
import time

from deck import context, sandbox, state_store
from deck.tools import goal, jobs, todo


def _owner(name):
    sandbox.set_owner(name)
    sandbox.set_session("test-session")
    state_store.delete("todo")
    state_store.delete("goal")
    return name


def test_job_output_and_list():
    _owner("job_test")
    out = json.loads(jobs.start_job("sleep task", lambda: (time.sleep(0.05), "done")[1]))
    jid = out["job_id"]
    assert "running" in out["status"]
    text = jobs.job_output(jid, wait=True, timeout_ms=3000)
    assert "done" in text and "[status: completed]" in text
    assert jid in jobs.job_list()


def test_todo_whole_list_replace():
    _owner("todo_test")
    out = json.loads(todo.todo_write([
        {"content": "step 1", "status": "completed"},
        {"content": "step 2", "status": "in_progress"},
    ]))
    assert out["counts"] == {"pending": 0, "inProgress": 1, "completed": 1}
    bad = json.loads(todo.todo_write([{"content": " ", "status": "pending"}]))
    assert "error" in bad


def test_goal_revision_and_complete():
    _owner("goal_test")
    created = json.loads(goal.create_goal("finish report", 3))
    gid = created["goal"]["id"]
    rev = created["goal"]["revision"]
    updated = json.loads(goal.update_goal(gid, rev, "complete"))
    assert updated["goal"]["phase"] == "completed"
    assert updated["goal"]["revision"] == rev + 1


def test_tool_result_prune_marker():
    from deck.core import _prune_tool_result
    text = "a" * 10000
    pruned = _prune_tool_result(text)
    assert "tool result middle pruned" in pruned
    assert len(pruned) <= 8192


def test_offload_oldest_images():
    messages = [
        {"role": "system", "content": "s"},
        {"role": "user", "content": [
            {"type": "text", "text": "old"},
            {"type": "image_url", "image_url": {"url": "data:image/jpeg;base64,old"}},
        ]},
        {"role": "assistant", "content": "ok"},
        {"role": "user", "content": [
            {"type": "image_url", "image_url": {"url": "data:image/jpeg;base64,new"}},
        ]},
    ]
    assert context.count_images(messages) == 2
    assert context.offload_oldest_images(messages, 1) == 1
    assert context.count_images(messages) == 1
    assert "image omitted" in messages[1]["content"][1]["text"]
    assert messages[3]["content"][0]["type"] == "image_url"
