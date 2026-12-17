"""diagram_plan：判断图先写判断表。

通用约束：活动图/流程图里的每个 decision 必须先在表里列出全部出边
（条件 -> 目标节点或 end），draw_diagram 再校验结构，不从自然语言猜。
"""

import json
import secrets

from .. import state_store

_KIND = "diagram_plan"
_DECISION_KINDS = frozenset({"decision", "判断", "条件"})
_END_TARGETS = frozenset({"end", "结束", "终止", "e", "final"})


def _err(text):
    return json.dumps({"error": text}, ensure_ascii=False)


def _canonical(kind, goal, decisions):
    kind = str(kind or "").strip().lower()
    if kind in ("swimlane", "带泳道活动图", "活动图"):
        kind = "activity"
    if kind not in ("activity", "flow"):
        raise ValueError("kind 只能是 activity / flow")
    goal = str(goal or "").strip()
    if not goal:
        raise ValueError("goal 不能为空，先用一句话明确这张图的目标")
    if not isinstance(decisions, list):
        raise ValueError("decisions 必须是数组")
    out = []
    seen = set()
    for i, d in enumerate(decisions):
        if not isinstance(d, dict):
            raise ValueError(f"decisions[{i}] 必须是对象")
        did = str(d.get("id") or "").strip()
        question = str(d.get("question") or "").strip()
        branches = d.get("branches")
        if not did or not question:
            raise ValueError(f"decisions[{i}] 必须有 id 和 question")
        if did in seen:
            raise ValueError(f"判断 id 重复：{did}")
        if not isinstance(branches, list) or len(branches) < 2:
            raise ValueError(f"判断 {did} 至少要有两个分支")
        ob = []
        for j, b in enumerate(branches):
            if not isinstance(b, dict):
                raise ValueError(f"{did}.branches[{j}] 必须是对象")
            cond = str(b.get("condition") or "").strip()
            nxt = str(b.get("next") or "").strip()
            if not cond or not nxt:
                raise ValueError(f"{did}.branches[{j}] 必须有 condition 和 next")
            ob.append({"condition": cond, "next": nxt})
        seen.add(did)
        out.append({"id": did, "question": question, "branches": ob})
    return {"kind": kind, "goal": goal, "decisions": out}


def diagram_plan(kind: str, goal: str, decisions: list):
    """先登记一张图的目标和判断表，返回 plan_id。"""
    try:
        plan = _canonical(kind, goal, decisions)
    except ValueError as exc:
        return _err(f"invalid diagram_plan: {exc}")
    plan_id = secrets.token_hex(8)
    plans = state_store.get(_KIND) or {}
    if not isinstance(plans, dict):
        plans = {}
    plans[plan_id] = plan
    # 只保留最近 30 张图的计划，避免状态无限涨
    for old in list(plans)[:-30]:
        plans.pop(old, None)
    state_store.set(_KIND, plans)
    lines = [f"目标：{plan['goal']}"]
    for d in plan["decisions"]:
        lines.append(f"- {d['id']}：{d['question']}")
        for b in d["branches"]:
            lines.append(f"    {b['condition']} → {b['next']}")
    return json.dumps(
        {"ok": True, "plan_id": plan_id, "plan": plan, "text": "\n".join(lines)}, ensure_ascii=False
    )


def _norm_kind(kind):
    kind = str(kind or "").strip().lower()
    if kind in ("swimlane", "带泳道活动图", "活动图"):
        kind = "activity"
    return kind


def _decision_ids(data):
    nodes = data.get("nodes") if isinstance(data, dict) else None
    if not isinstance(nodes, list):
        return []
    out = []
    for n in nodes:
        if isinstance(n, dict) and str(n.get("kind") or "").strip().lower() in _DECISION_KINDS:
            nid = str(n.get("id") or "")
            if nid:
                out.append(nid)
    return out


def find_matching_plan(kind, data):
    """按 kind + 决策节点 id 精确匹配本会话最近的判断表，返回 plan_id；没有返回 ""。

    模型先调了 diagram_plan、画图时忘了传 plan_id 时也能复用，不必多一轮重试。
    """
    kind = _norm_kind(kind)
    ids = sorted(set(_decision_ids(data)))
    if not ids:
        return ""
    plans = state_store.get(_KIND) or {}
    if not isinstance(plans, dict):
        return ""
    for pid, plan in reversed(list(plans.items())):
        if not isinstance(plan, dict) or plan.get("kind") != kind:
            continue
        cur = sorted(
            str(d.get("id") or "") for d in plan.get("decisions") or [] if isinstance(d, dict)
        )
        if cur == ids:
            return pid
    return ""


def validate_plan(plan, kind, data):
    """用已有的判断表校验 data（不查存储，供 draw_diagram 内联/复用）。"""
    kind = _norm_kind(kind)
    if plan.get("kind") != kind:
        return f"判断表类型是 {plan.get('kind')}，和当前图 {kind} 不一致"
    nodes = data.get("nodes") if isinstance(data, dict) else None
    if not isinstance(nodes, list):
        return "data.nodes 必须是数组"
    decision_nodes = []
    node_ids = set()
    for n in nodes:
        if not isinstance(n, dict):
            continue
        nid = str(n.get("id") or "")
        if nid:
            node_ids.add(nid)
        if str(n.get("kind") or "").strip().lower() in _DECISION_KINDS:
            decision_nodes.append(nid)
    by_id = {d["id"]: d for d in plan.get("decisions", [])}
    for did in decision_nodes:
        if did not in by_id:
            return f"判断节点 {did} 没有写进判断表（decisions）"
        for b in by_id[did]["branches"]:
            nxt = b["next"]
            if nxt not in node_ids and nxt.casefold() not in _END_TARGETS:
                return (
                    f"判断 {did} 的分支「{b['condition']}」目标 {nxt!r} 不存在；"
                    "next 必须是 data.nodes 里的 id，或者 end。"
                    "如果 data 是后写的、节点 id 和判断表对不上，请按 data 里实际的节点 id "
                    "重写判断表再画。"
                )
    for did, d in by_id.items():
        if did not in decision_nodes:
            return f"判断表里的 {did} 在图中没有对应 decision 节点"
        if len(d["branches"]) < 2:
            return f"判断 {did} 至少要有两个分支"
    return ""


def validate_for_draw(plan_id, kind, data):
    """draw_diagram 调用前校验：表必须存在，且覆盖所有 decision 节点。"""
    plan_id = str(plan_id or "").strip()
    kind = _norm_kind(kind)
    plans = state_store.get(_KIND) or {}
    plans = plans if isinstance(plans, dict) else {}
    recent = ""
    for pid, plan in reversed(list(plans.items())):
        if isinstance(plan, dict) and plan.get("kind") == kind:
            recent = pid
            break
    hint = (
        f"（本会话最近一张 {kind} 判断表的 plan_id 是 {recent}；节点 id 对得上就直接传它）"
        if recent
        else ""
    )
    if not plan_id:
        return (
            "这张图含判断节点，需要先有判断表：可以把判断表直接写进 draw_diagram 的 "
            "data.decisions，或先调用 diagram_plan 再把 plan_id 传进来" + hint
        )
    plan = plans.get(plan_id)
    if not isinstance(plan, dict):
        return f"找不到 diagram_plan：{plan_id}，请先重新生成判断表" + hint
    return validate_plan(plan, kind, data)


SPECS = [
    {
        "type": "function",
        "function": {
            "name": "diagram_plan",
            "description": (
                "登记活动图/流程图的判断表。一般**不用单独调用**：draw_diagram 的 data.decisions "
                "可以直接内联判断表，也会自动复用本会话同 kind、同决策节点 id 的最近一张表；"
                "只有想先单独确认判断表时再调这个工具。每个 decision 至少两个分支，"
                "branch 的 next 必须写目标节点 id 或 end；漏写分支、漏 decision 都会被拒绝。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "kind": {
                        "type": "string",
                        "enum": ["activity", "flow"],
                        "description": "activity=泳道活动图，flow=流程图",
                    },
                    "goal": {"type": "string", "description": "用一句话明确这张图要表达什么"},
                    "decisions": {
                        "type": "array",
                        "description": "所有判断点；每个判断至少两个分支",
                        "items": {
                            "type": "object",
                            "properties": {
                                "id": {
                                    "type": "string",
                                    "description": "判断节点 id，必须和 draw_diagram 里的节点 id 一致",
                                },
                                "question": {"type": "string", "description": "判断的问题"},
                                "branches": {
                                    "type": "array",
                                    "description": "全部出边，至少两个",
                                    "items": {
                                        "type": "object",
                                        "properties": {
                                            "condition": {
                                                "type": "string",
                                                "description": "出边条件，如 有空余 / 无空余",
                                            },
                                            "next": {
                                                "type": "string",
                                                "description": "目标节点 id；结束写 end",
                                            },
                                        },
                                        "required": ["condition", "next"],
                                    },
                                },
                            },
                            "required": ["id", "question", "branches"],
                        },
                    },
                },
                "required": ["kind", "goal", "decisions"],
            },
        },
    },
]
