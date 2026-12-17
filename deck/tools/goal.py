"""隐藏 goal 工具：照 DSH tool-goal 的 id/revision/phase 语义做最小持久状态。

不接 APP 面板，也不启动自主 Goal Round；只让模型在长任务里显式记录目标、
阶段和完成/阻塞，避免“说收尾了还在查”。状态按 owner 隔离。
"""
import json
import threading
import time

from .. import sandbox

_LOCK = threading.Lock()
_GOALS = {}
_MAX = 128


def _owner():
    return str(sandbox.current_owner() if sandbox.current_owner() is not None else "shared")


def _snapshot(goal):
    if goal is None:
        return {"goal": None}
    return {"goal": {
        "id": goal["id"],
        "revision": goal["revision"],
        "objective": goal["objective"],
        "phase": goal["phase"],
        "rounds_started": goal["rounds_started"],
        "max_goal_rounds": goal["max_goal_rounds"],
        "blocked_reason": goal.get("blocked_reason"),
        "continuation_enabled": goal["phase"] == "active",
    }}


def get_goal():
    with _LOCK:
        return json.dumps(_snapshot(_GOALS.get(_owner())), ensure_ascii=False)


def create_goal(objective, max_goal_rounds=None):
    objective = str(objective or "").strip()
    if not objective:
        return json.dumps({"error": "objective 不能为空"}, ensure_ascii=False)
    try:
        rounds = int(max_goal_rounds) if max_goal_rounds is not None else None
    except (TypeError, ValueError):
        return json.dumps({"error": "max_goal_rounds 必须是整数"}, ensure_ascii=False)
    if rounds is not None and rounds <= 0:
        return json.dumps({"error": "max_goal_rounds 必须大于 0"}, ensure_ascii=False)
    with _LOCK:
        owner = _owner()
        if owner in _GOALS:
            return json.dumps({"error": "当前已有 goal；先 get_goal 再更新"}, ensure_ascii=False)
        goal = {
            "id": "goal_" + str(int(time.time() * 1000)),
            "revision": 1,
            "objective": objective,
            "phase": "active",
            "rounds_started": 0,
            "max_goal_rounds": rounds,
            "blocked_reason": None,
        }
        _GOALS[owner] = goal
        if len(_GOALS) > _MAX:
            for old in list(_GOALS)[:-_MAX]:
                _GOALS.pop(old, None)
        return json.dumps(_snapshot(goal), ensure_ascii=False)


def update_goal(goal_id, revision, action, objective="", max_goal_rounds=None,
                blocked_reason=""):
    action = str(action or "").strip()
    if action not in ("edit", "pause", "resume", "complete", "blocked"):
        return json.dumps({"error": f"不认识的 action：{action}"}, ensure_ascii=False)
    if action == "blocked" and not str(blocked_reason or "").strip():
        return json.dumps({"error": "blocked 必须写 blocked_reason"}, ensure_ascii=False)
    with _LOCK:
        goal = _GOALS.get(_owner())
        if goal is None:
            return json.dumps({"error": "当前没有 goal"}, ensure_ascii=False)
        if str(goal_id) != goal["id"]:
            return json.dumps({"error": "goal_id 不匹配，先 get_goal"}, ensure_ascii=False)
        try:
            rev = int(revision)
        except (TypeError, ValueError):
            return json.dumps({"error": "revision 必须是整数"}, ensure_ascii=False)
        if rev != goal["revision"]:
            return json.dumps({"error": "revision 已过期，先 get_goal"}, ensure_ascii=False)
        if action == "edit":
            text = str(objective or "").strip()
            if text:
                goal["objective"] = text
            if max_goal_rounds is not None:
                try:
                    rounds = int(max_goal_rounds)
                except (TypeError, ValueError):
                    return json.dumps({"error": "max_goal_rounds 必须是整数"}, ensure_ascii=False)
                if rounds <= 0:
                    return json.dumps({"error": "max_goal_rounds 必须大于 0"}, ensure_ascii=False)
                goal["max_goal_rounds"] = rounds
        elif action == "pause":
            goal["phase"] = "paused"
        elif action == "resume":
            if goal["phase"] not in ("paused", "blocked"):
                return json.dumps({"error": "只有 paused / blocked 的 goal 能 resume"}, ensure_ascii=False)
            goal["phase"] = "active"
            goal["blocked_reason"] = None
        elif action == "complete":
            goal["phase"] = "completed"
        elif action == "blocked":
            goal["phase"] = "blocked"
            goal["blocked_reason"] = str(blocked_reason).strip()
        goal["revision"] += 1
        return json.dumps(_snapshot(goal), ensure_ascii=False)


SPECS = [
    {
        "type": "function",
        "function": {
            "name": "get_goal",
            "description": "读取当前持久 goal；没有则返回 null。更新前先读，拿准确 id/revision。",
            "parameters": {"type": "object", "properties": {}},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "create_goal",
            "description": "为长任务创建持久 goal。只在用户明确要求长期目标/多轮完成时用；"
                           "简单单轮任务不要用。",
            "parameters": {
                "type": "object",
                "properties": {
                    "objective": {"type": "string", "description": "要达成的具体目标"},
                    "max_goal_rounds": {"type": "integer",
                                        "description": "可选，最多自动续行轮数"},
                },
                "required": ["objective"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "update_goal",
            "description": "用精确 id/revision 更新 goal；动作 edit / pause / resume / complete / blocked。",
            "parameters": {
                "type": "object",
                "properties": {
                    "goal_id": {"type": "string"},
                    "revision": {"type": "integer"},
                    "action": {"type": "string",
                               "enum": ["edit", "pause", "resume", "complete", "blocked"]},
                    "objective": {"type": "string"},
                    "max_goal_rounds": {"type": "integer"},
                    "blocked_reason": {"type": "string"},
                },
                "required": ["goal_id", "revision", "action"],
            },
        },
    },
]
