"""隐藏的 todo_write：照 DSH tool-todo 的整表替换、单 owner/session 校验。

状态落 SQLite（owner + session），不再放进程字典。APP 不需要新卡片。
"""
import json

from .. import state_store

_STATUSES = ("pending", "in_progress", "completed")


def _canonical(raw):
    if not isinstance(raw, list):
        raise ValueError("todos 必须是数组")
    todos = []
    seen = set()
    for item in raw:
        if not isinstance(item, dict):
            raise ValueError("每个 todo 必须是对象")
        if set(item) - {"content", "status"}:
            raise ValueError("todo 只能有 content / status 两个字段")
        content = str(item.get("content") or "").strip()
        status = str(item.get("status") or "").strip()
        if not content:
            raise ValueError("todo content 不能为空")
        if content in seen:
            raise ValueError(f"todo 重复：{content!r}")
        if status not in _STATUSES:
            raise ValueError("todo status 必须是 pending / in_progress / completed")
        seen.add(content)
        todos.append({"content": content, "status": status})
    return todos


def todo_write(todos, replace: bool = False):
    """更新当前 owner+session 的 todo 列表。

    第一次建立后锁定清单内容/顺序：后续只允许改 status。
    如果确实要整体重写，必须显式传 replace=true。
    """
    try:
        parsed = _canonical(todos)
    except ValueError as exc:
        return json.dumps({"error": f"invalid todos: {exc}"}, ensure_ascii=False)
    current = state_store.get("todo") or []
    old_contents = [str(t.get("content") or "") for t in current if isinstance(t, dict)]
    new_contents = [t["content"] for t in parsed]
    if old_contents and new_contents != old_contents and not replace:
        return json.dumps({
            "error": ("Todo 清单已锁定，不能重写或缩减。当前清单内容/顺序是："
                      + json.dumps(old_contents, ensure_ascii=False)
                      + "。请用完全相同的 content 和顺序，只更新 status；"
                      "如果确实要整体替换，显式传 replace=true。"),
            "todos": current,
        }, ensure_ascii=False)
    state_store.set("todo", parsed)
    counts = {s: sum(1 for t in parsed if t["status"] == s) for s in _STATUSES}
    return json.dumps({
        "todos": parsed,
        "counts": {
            "pending": counts["pending"],
            "inProgress": counts["in_progress"],
            "completed": counts["completed"],
        },
        "text": (f"Updated todo list: {counts['pending']} pending, "
                 f"{counts['in_progress']} in progress, "
                 f"{counts['completed']} completed."),
    }, ensure_ascii=False)


SPECS = [
    {
        "type": "function",
        "function": {
            "name": "todo_write",
            "description": "记录/更新任务列表，用于多步工作规划。每次传完整列表，整表替换。"
                           "简单单步任务不要用。工作未尽时把正在做的项标成 in_progress；"
                           "完成一项就标 completed。",
            "parameters": {
                "type": "object",
                "properties": {
                    "replace": {
                        "type": "boolean",
                        "description": "默认 false。清单第一次建立后锁定内容/顺序，只允许更新 status；确实要整体重写时显式传 true。",
                    },
                    "todos": {
                        "type": "array",
                        "description": "完整任务列表，替换旧列表",
                        "items": {
                            "type": "object",
                            "properties": {
                                "content": {"type": "string",
                                            "description": "一句简短的 imperative 任务"},
                                "status": {"type": "string",
                                           "enum": list(_STATUSES),
                                           "description": "pending / in_progress / completed"},
                            },
                            "required": ["content", "status"],
                        },
                    },
                },
                "required": ["todos"],
            },
        },
    },
]
