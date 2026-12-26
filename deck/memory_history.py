"""主动授权的历史回顾：只读取账号自己的纯文字，按北京日分批。"""

from __future__ import annotations

import json
import math
from datetime import datetime, timedelta, timezone

from . import db, memory
from .config import RESUME_INSTRUCTION

_BEIJING = timezone(timedelta(hours=8))
_SCAN_LIMIT = 128
# 历史压缩、续写和附件也会被存成 user。不能可靠拆分，整条跳过。
_INJECTED = (
    "【之前聊过的内容已经压成摘要",
    "【上一轮中断检查点】",
    "【收尾检查】",
    RESUME_INSTRUCTION,
    "[系统",
    "【系统",
    "[工具",
    "【工具",
    "<<<外部内容",
    "[附件",
    "[图片",
    "[image omitted",
    "uploads/",
    "[[artifact:",
)


def _original(payload: str) -> str | None:
    try:
        item = json.loads(payload)
    except (ValueError, RecursionError):
        return None
    if not isinstance(item, dict) or item.get("role") != "user":
        return None
    # 引用文字单独存放，只提取本人的新正文，不提取分支复制的历史。
    if item.keys() - {"role", "content", "internal", "_reply"} or item.get("internal", False) is not False:
        return None
    text = item.get("content")
    if not isinstance(text, str) or len(text) > memory.MAX_SOURCE or not text.strip():
        return None
    if any(mark in text for mark in _INJECTED) or memory._sensitive(text):
        return None
    return text


def page(
    owner: int, days: int, until: float, cursor: list | None
) -> tuple[list[dict], list | None]:
    """滚动窗口含两端。空页也可能有后续；只有游标为 None 才表示读完。"""
    if type(owner) is not int or owner <= 0 or type(days) is not int or days not in (0, 7, 30):
        raise ValueError("历史授权范围无效")
    if type(until) not in (int, float) or not math.isfinite(until) or until <= 0:
        raise ValueError("历史授权时间无效")
    start = until - days * 86400 if days else 0
    # 沿用原有的时间、会话和序号游标，兼容升级前已经开始的扫描。
    # 即使传入更早的游标，账号和授权时间仍由独立条件限制。
    after = cursor if cursor is not None else [start, "", -1]
    if not isinstance(after, list) or len(after) != 3:
        raise ValueError("历史游标无效")
    with db.cursor() as conn:
        rows = conn.execute(
            """
            SELECT m.ts, m.session_id, m.seq, m.payload
            FROM sessions s JOIN messages m ON m.session_id = s.id
            WHERE s.user_id = ? AND m.ts BETWEEN ? AND ?
              AND (m.ts, m.session_id, m.seq) > (?, ?, ?)
              AND typeof(m.payload) = 'text' AND length(CAST(m.payload AS BLOB)) <= 8192
            ORDER BY m.ts, m.session_id, m.seq LIMIT ?
        """,
            (owner, start, until, *after, _SCAN_LIMIT + 1),
        ).fetchall()

    result = []
    size = 0
    for row in rows[:_SCAN_LIMIT]:
        text = _original(row["payload"])
        if text is not None:
            day = datetime.fromtimestamp(row["ts"], _BEIJING).date().isoformat()
            if result and (day != result[0]["day"] or len(result) >= 12 or size + len(text) > 6000):
                return result, after
            result.append({"day": day, "text": text})
            size += len(text)
        after = [row["ts"], row["session_id"], row["seq"]]
    return result, after if len(rows) > _SCAN_LIMIT else None
