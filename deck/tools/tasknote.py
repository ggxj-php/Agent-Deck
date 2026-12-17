"""task_note：任意长任务的唯一权威清单。

用于多步骤、多文件、多子任务、会中断续传的任务：记录每个子项做什么、
产出/最终文件是什么、交付物是什么。多题试卷只是其中一种用法。

状态按 owner+session 隔离，落 SQLite；后端每轮注入，finalize 校验。
"""
import json
import os

from .. import sandbox, state_store

_STATUSES = ("todo", "in_progress", "done")
_KIND = "task_manifest"
_TODO_STATUS = {"todo": "pending", "in_progress": "in_progress", "done": "completed"}


def _err(text):
    return json.dumps({"error": text}, ensure_ascii=False)


def _items(manifest):
    """兼容旧版 questions 字段，新清单统一用 items。"""
    if not isinstance(manifest, dict):
        return []
    items = manifest.get("items")
    if items is None:
        items = manifest.get("questions")
    return items if isinstance(items, list) else []


def _exists(rel):
    try:
        full = sandbox.safe_path(str(rel))
    except ValueError as exc:
        raise ValueError(str(exc)) from exc
    return os.path.isfile(full)


def _canonical(manifest):
    if not isinstance(manifest, dict):
        raise ValueError("manifest 必须是对象")
    items = _items(manifest)
    if not items:
        raise ValueError("items 必须是非空数组（旧字段 questions 也兼容）")

    out = []
    ids = set()
    finals = set()
    for i, item in enumerate(items):
        if not isinstance(item, dict):
            raise ValueError(f"items[{i}] 必须是对象")
        oid = str(item.get("id") or "").strip()
        title = str(item.get("title") or item.get("source") or oid).strip()
        source = str(item.get("source") or "").strip()
        status = str(item.get("status") or "").strip()
        final = str(item.get("final") or "").strip()
        if not oid:
            raise ValueError(f"items[{i}].id 不能为空")
        if oid in ids:
            raise ValueError(f"子任务 id 重复：{oid}")
        if not title:
            raise ValueError(f"{oid}.title 不能为空")
        if status not in _STATUSES:
            raise ValueError(f"{oid}.status 必须是 {'/'.join(_STATUSES)}")
        if final:
            if not _exists(final):
                raise ValueError(f"{oid} 的 final 文件不存在：{final}")
            if final in finals:
                raise ValueError(f"多个子任务共用同一个 final 文件：{final}")
            finals.add(final)
        drafts = item.get("drafts") or []
        if not isinstance(drafts, list) or any(not isinstance(x, str) for x in drafts):
            raise ValueError(f"{oid}.drafts 必须是字符串数组")
        out.append({
            "id": oid,
            "title": title,
            "source": source,
            "status": status,
            "final": final,
            "drafts": [x.strip() for x in drafts if x.strip()],
            "notes": str(item.get("notes") or "").strip(),
            "todo": str(item.get("todo") or "").strip(),
        })

    deliverables = manifest.get("deliverables") or []
    if not isinstance(deliverables, list):
        raise ValueError("deliverables 必须是数组")
    out_d = []
    for i, d in enumerate(deliverables):
        if not isinstance(d, dict):
            raise ValueError(f"deliverables[{i}] 必须是对象")
        path = str(d.get("path") or "").strip()
        if not path:
            raise ValueError(f"deliverables[{i}].path 不能为空")
        out_d.append({
            "type": str(d.get("type") or "").strip(),
            "path": path,
            "note": str(d.get("note") or "").strip(),
        })

    return {
        "task": str(manifest.get("task") or "").strip(),
        "items": out,
        "deliverables": out_d,
        "notes": str(manifest.get("notes") or "").strip(),
    }


def _sync_todo(manifest):
    linked = [x for x in _items(manifest) if x.get("todo")]
    if not linked:
        return 0
    todos = state_store.get("todo") or []
    if not isinstance(todos, list) or not todos:
        raise ValueError("manifest 里有 todo 关联，但当前 Todo 清单为空；先 todo_write")
    by_content = {str(t.get("content") or ""): t for t in todos if isinstance(t, dict)}
    missing = [f"{x['id']} -> {x['todo']!r}" for x in linked if x["todo"] not in by_content]
    if missing:
        raise ValueError("Todo 清单里找不到关联项：" + "；".join(missing))
    for x in linked:
        by_content[x["todo"]]["status"] = _TODO_STATUS[x["status"]]
    state_store.set("todo", todos)
    return len(linked)


def _text(manifest):
    lines = []
    if manifest.get("task"):
        lines.append(f"任务：{manifest['task']}")
    for x in _items(manifest):
        final = f" final={x['final']}" if x.get("final") else ""
        src = f" ({x['source']})" if x.get("source") else ""
        lines.append(f"- [{x['status']}] {x['id']} {x['title']}{src}{final}")
    if manifest.get("deliverables"):
        lines.append("交付物：")
        for d in manifest["deliverables"]:
            lines.append(f"- {d.get('type') or 'file'}: {d['path']}")
    if manifest.get("notes"):
        lines.append(f"备注：{manifest['notes']}")
    return "\n".join(lines)


def task_note(action: str, manifest: dict | None = None):
    """维护任意长任务的 manifest。action=set/get/finalize。"""
    action = str(action or "").strip()

    if action == "get":
        current = state_store.get(_KIND)
        if not current:
            return json.dumps({"ok": False, "manifest": None,
                               "text": "还没有 task_note 清单"}, ensure_ascii=False)
        return json.dumps({"ok": True, "manifest": current,
                           "text": _text(current)}, ensure_ascii=False)

    current = state_store.get(_KIND)

    if action == "finalize":
        if not current:
            return _err("还没有 task_note 清单，先 action=set 建立清单")
        todo = [x for x in _items(current) if x.get("status") != "done"]
        bad_files = []
        for x in _items(current):
            final = x.get("final") or ""
            if final and not _exists(final):
                bad_files.append(f"{x.get('id')} -> {final}")
        missing_files = []
        for d in current.get("deliverables", []):
            path = d.get("path") or ""
            if not _exists(path):
                missing_files.append(path or "(空)")
        if todo or bad_files or missing_files:
            parts = []
            if todo:
                parts.append("未完成子任务：" + "、".join(x.get("id") or "?" for x in todo))
            if bad_files:
                parts.append("final 文件缺失：" + "、".join(bad_files))
            if missing_files:
                parts.append("交付物缺失：" + "、".join(missing_files))
            return json.dumps({"ok": False, "error": "；".join(parts),
                               "manifest": current}, ensure_ascii=False)
        return json.dumps({"ok": True, "manifest": current,
                           "text": "清单校验通过，所有子任务和交付物齐全。"},
                          ensure_ascii=False)

    if action != "set":
        return _err("action 只能是 set / get / finalize")
    try:
        parsed = _canonical(manifest or {})
        todo_synced = _sync_todo(parsed)
    except ValueError as exc:
        return _err(f"invalid manifest: {exc}")
    state_store.set(_KIND, parsed)
    return json.dumps({"ok": True, "manifest": parsed,
                       "todo_synced": todo_synced,
                       "text": _text(parsed)}, ensure_ascii=False)


SPECS = [
    {
        "type": "function",
        "function": {
            "name": "task_note",
            "description": (
                "维护任意长任务的唯一权威清单：每个子任务的 id、来源、状态、"
                "最终文件，以及整体交付物。适合多步骤/多文件/多子任务/会中断续传的任务；"
                "多题试卷只是其中一种用法。任务开始先 set，完成一项更新 status/final；"
                "同一子任务只能有一个 final。交付前必须 finalize 校验。简单单步任务不要用。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "action": {"type": "string", "enum": ["set", "get", "finalize"],
                               "description": "set=整表保存；get=读取；finalize=交付前校验"},
                    "manifest": {
                        "type": "object",
                        "description": "action=set 时传完整清单；set 是整表替换",
                        "properties": {
                            "task": {"type": "string", "description": "任务标题"},
                            "items": {
                                "type": "array",
                                "description": "子任务清单；所有要交付的题目/步骤/模块都要登记",
                                "items": {
                                    "type": "object",
                                    "properties": {
                                        "id": {"type": "string", "description": "唯一 id，如 Q1 / 数据清洗"},
                                        "title": {"type": "string", "description": "子任务名称"},
                                        "source": {"type": "string",
                                                   "description": "可选：原始来源（PDF p1 / 图片 / 需求文档）"},
                                        "status": {"type": "string", "enum": list(_STATUSES)},
                                        "final": {"type": "string",
                                                  "description": "可选：最终文件路径；有文件产出时必须登记，且同一文件不能给两项"},
                                        "drafts": {"type": "array", "items": {"type": "string"},
                                                   "description": "草稿/中间版本；最终交付不要用这些"},
                                        "notes": {"type": "string"},
                                        "todo": {"type": "string",
                                                 "description": "可选：对应 Todo 项完整原文，task_note 会同步其状态"},
                                    },
                                    "required": ["id", "title", "status"],
                                },
                            },
                            "deliverables": {
                                "type": "array",
                                "description": "最终交付物，如 docx/pdf/代码包/报告",
                                "items": {
                                    "type": "object",
                                    "properties": {
                                        "type": {"type": "string"},
                                        "path": {"type": "string"},
                                        "note": {"type": "string"},
                                    },
                                    "required": ["path"],
                                },
                            },
                            "notes": {"type": "string"},
                        },
                        "required": ["items"],
                    },
                },
                "required": ["action"],
            },
        },
    },
]
