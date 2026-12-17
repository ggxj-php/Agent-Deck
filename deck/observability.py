"""调用观测：最近 100 轮主模型调用的耗时 / token / 工具 / 技能汇总（只放内存）。

**统计口径**
- `rounds`：本轮**主模型请求次数**（一次工具往返后再请求一次主模型就 +1）。
- `prompt_chars`：**首次**主模型请求里**系统提示的字符数**。
- 只统计主模型调用，工具执行本身不计；token 来自接口 usage，是观测值，
  **不是真实账单**，对账以服务商账单为准。
- `skill_source` 只认 route / sticky / history / image，其余记 unknown。

**隐私边界**：只记数值和受限标识（记录时间、耗时、首字耗时、token 数、rounds、
prompt_chars、工具名×次数、技能名、技能来源、状态）；**不记**用户 / 会话 / IP、
对话内容、工具参数与结果、报错原文、密钥。字符串过安全字符集，不合法整条丢掉；
数值拿不到记 `None`，统计里单列「未知」，**不按 0 假装已知**。

**生命周期**：`deque(maxlen=100)` 只留最近 100 轮，线程安全，进程重启清零；
不落盘、不写数据库、不写日志。接入方录音轮用 `record_turn(...)`，
后台面板取 `snapshot()`，测试 / 手动归零用 `reset()`。
"""

import collections
import math
import re
import threading
import time

MAX_TURNS = 100
MAX_RECENT = 20
MAX_TOOLS = 40
MAX_MS = 24 * 60 * 60 * 1000
MAX_TOKENS = 1_000_000_000
MAX_ROUNDS = 10_000
MAX_CHARS = 10_000_000
MAX_CALLS = 1_000_000

STATUSES = ("ok", "error", "cancelled")
SKILL_SOURCES = ("route", "sticky", "history", "image")
UNKNOWN_SOURCE = "unknown"

# 技能名 / 工具名：英文、数字、点、下划线、连字符、中日韩汉字（同 deck/skills.py 的思路）
_IDENT_RE = re.compile(r"^[A-Za-z0-9\u4e00-\u9fff][A-Za-z0-9._\-\u4e00-\u9fff]{0,63}$")

_lock = threading.Lock()
_turns = collections.deque(maxlen=MAX_TURNS)


# ---------------- 字段清洗（白名单） ----------------


def _ident(value):
    """技能名 / 工具名：不合法整条丢掉（不截断、不落原文）。"""
    text = value.strip() if isinstance(value, str) else ""
    return text if text and _IDENT_RE.match(text) else None


def _source(value):
    text = value.strip().lower() if isinstance(value, str) else ""
    return text if text in SKILL_SOURCES else UNKNOWN_SOURCE


def _number(value, cap):
    """收一个非负数值；bool / 负数 / NaN / inf 一律当未知（None）。"""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    number = float(value)
    if math.isnan(number) or math.isinf(number) or number < 0 or number > cap:
        return None
    return number


def _count(value, cap):
    number = _number(value, cap)
    return int(number) if number is not None and number == int(number) else None


def _tools(value):
    """工具名 → 次数：只收安全名字和非负整数，最多 MAX_TOOLS 种。"""
    out = {}
    if not isinstance(value, dict):
        return out
    for raw_name, raw_count in value.items():
        name = _ident(raw_name)
        count = _count(raw_count, MAX_CALLS)
        if not name or not count:
            continue
        if name in out or len(out) < MAX_TOOLS:
            out[name] = min(out.get(name, 0) + count, MAX_CALLS)
    return out


# ---------------- 记录 ----------------


def record_turn(
    *,
    elapsed_ms,
    first_token_ms,
    prompt_tokens,
    completion_tokens,
    cached_tokens,
    rounds,
    skill,
    skill_source,
    prompt_chars,
    tools,
    status,
):
    """记一轮主模型调用。参数全必填（拿不到传 None），不收集任何对话内容。"""
    status = status.strip().lower() if isinstance(status, str) else ""
    record = {
        "at": time.time(),
        "elapsed_ms": _number(elapsed_ms, MAX_MS),
        "first_token_ms": _number(first_token_ms, MAX_MS),
        "prompt_tokens": _count(prompt_tokens, MAX_TOKENS),
        "completion_tokens": _count(completion_tokens, MAX_TOKENS),
        "cached_tokens": _count(cached_tokens, MAX_TOKENS),
        "rounds": _count(rounds, MAX_ROUNDS),
        "skill": _ident(skill),
        "skill_source": _source(skill_source),
        "prompt_chars": _count(prompt_chars, MAX_CHARS),
        "tools": _tools(tools),
        "status": status if status in STATUSES else "error",
    }
    with _lock:
        _turns.append(record)


def reset():
    """清空最近记录（测试 / 手动归零用）。"""
    with _lock:
        _turns.clear()


# ---------------- 汇总 ----------------


def _percentile(ordered, pct):
    """最近秩法：值太少时 p95 就等于最大值，不外推。"""
    if not ordered:
        return None
    rank = min(len(ordered), max(1, int(math.ceil(pct / 100.0 * len(ordered)))))
    return round(float(ordered[rank - 1]), 1)


def _block(values, missing):
    return {
        "known": len(values),
        "unknown": missing,
        "avg": round(sum(values) / len(values), 1) if values else None,
        "p50": _percentile(sorted(values), 50),
        "p95": _percentile(sorted(values), 95),
        "max": round(float(max(values)), 1) if values else None,
    }


def snapshot():
    """给后台面板的汇总（JSON 可序列化）。不改任何内部状态。"""
    with _lock:
        records = list(_turns)

    turns = len(records)
    status_counts = dict.fromkeys(STATUSES, 0)
    elapsed, first = [], []
    elapsed_missing = first_missing = 0
    token_sum = dict.fromkeys(("prompt", "completion", "cached"), 0)
    token_known = dict.fromkeys(("prompt", "completion", "cached"), 0)
    token_missing = dict.fromkeys(("prompt", "completion", "cached"), 0)
    total_sum = total_known = total_missing = 0
    rounds_sum = rounds_known = rounds_missing = rounds_max = 0
    chars_sum = chars_known = chars_missing = 0
    skills, tools = {}, {}
    no_skill_turns = tool_turns = 0

    for item in records:
        status_counts[item["status"]] += 1

        if item["elapsed_ms"] is None:
            elapsed_missing += 1
        else:
            elapsed.append(item["elapsed_ms"])
        if item["first_token_ms"] is None:
            first_missing += 1
        else:
            first.append(item["first_token_ms"])

        for short, key in (
            ("prompt", "prompt_tokens"),
            ("completion", "completion_tokens"),
            ("cached", "cached_tokens"),
        ):
            value = item[key]
            if value is None:
                token_missing[short] += 1
            else:
                token_sum[short] += value
                token_known[short] += 1
        # total 只算 prompt + completion；cached 是 prompt 的一部分，不重复加
        if item["prompt_tokens"] is None or item["completion_tokens"] is None:
            total_missing += 1
        else:
            total_sum += item["prompt_tokens"] + item["completion_tokens"]
            total_known += 1

        value = item["rounds"]
        if value is None:
            rounds_missing += 1
        else:
            rounds_sum += value
            rounds_known += 1
            rounds_max = max(rounds_max, value)

        value = item["prompt_chars"]
        if value is None:
            chars_missing += 1
        else:
            chars_sum += value
            chars_known += 1

        if item["skill"] is None:
            no_skill_turns += 1
        else:
            key = (item["skill"], item["skill_source"])
            skills[key] = skills.get(key, 0) + 1

        if item["tools"]:
            tool_turns += 1
            for name, calls in item["tools"].items():
                tools[name] = tools.get(name, 0) + calls

    def rate(count):
        return round(count / turns, 4) if turns else None

    return {
        "ok": True,
        "generated_at": round(time.time(), 3),
        "scope": {
            "turns": turns,
            "capacity": MAX_TURNS,
            "recent_limit": MAX_RECENT,
            "oldest_at": round(records[0]["at"], 3) if turns else None,
            "newest_at": round(records[-1]["at"], 3) if turns else None,
        },
        "status": {
            "ok": status_counts["ok"],
            "error": status_counts["error"],
            "cancelled": status_counts["cancelled"],
            "success_rate": rate(status_counts["ok"]),
            "error_rate": rate(status_counts["error"]),
            "cancel_rate": rate(status_counts["cancelled"]),
        },
        "latency_ms": {
            "elapsed": _block(elapsed, elapsed_missing),
            "first_token": _block(first, first_missing),
        },
        "tokens": {
            "prompt": {
                "sum": token_sum["prompt"],
                "known": token_known["prompt"],
                "unknown": token_missing["prompt"],
            },
            "completion": {
                "sum": token_sum["completion"],
                "known": token_known["completion"],
                "unknown": token_missing["completion"],
            },
            "cached": {
                "sum": token_sum["cached"],
                "known": token_known["cached"],
                "unknown": token_missing["cached"],
            },
            "total": {"sum": total_sum, "known": total_known, "unknown": total_missing},
        },
        "rounds": {
            "sum": rounds_sum,
            "known": rounds_known,
            "unknown": rounds_missing,
            "avg": round(rounds_sum / rounds_known, 2) if rounds_known else None,
            "max": rounds_max if rounds_known else None,
        },
        "prompt_chars": {
            "sum": chars_sum,
            "known": chars_known,
            "unknown": chars_missing,
            "avg": round(chars_sum / chars_known, 1) if chars_known else None,
        },
        "skills": {
            "counts": [
                {"skill": skill, "source": source, "turns": count}
                for (skill, source), count in sorted(
                    skills.items(), key=lambda pair: (-pair[1], pair[0][0], pair[0][1])
                )
            ],
            "no_skill_turns": no_skill_turns,
        },
        "tools": {
            "counts": [
                {"tool": name, "calls": calls}
                for name, calls in sorted(tools.items(), key=lambda pair: (-pair[1], pair[0]))
            ],
            "total_calls": sum(tools.values()),
            "turns_with_tools": tool_turns,
        },
        "recent": [
            {
                "at": round(item["at"], 3),
                "elapsed_ms": item["elapsed_ms"],
                "first_token_ms": item["first_token_ms"],
                "prompt_tokens": item["prompt_tokens"],
                "completion_tokens": item["completion_tokens"],
                "cached_tokens": item["cached_tokens"],
                "rounds": item["rounds"],
                "skill": item["skill"],
                "skill_source": item["skill_source"],
                "prompt_chars": item["prompt_chars"],
                "tools": dict(item["tools"]),
                "status": item["status"],
            }
            for item in reversed(records[-MAX_RECENT:])
        ],
    }
