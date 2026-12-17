"""知识库工具：让模型自己去 knowledge/ 里查资料。"""

import threading
import time

from .. import sandbox
from ..config import KB_TOP_K
from ..kb import search

# 同一会话里同一个问题（query 完全相同）短时间内重复检索 → 直接回上次结果。
# 模型批量发同一批 query、或者一轮里换词狂搜时，别让它把上下文塞满重复片段。
_CACHE = {}
_CACHE_LOCK = threading.Lock()
_CACHE_TTL = 600
_CACHE_MAX = 200


def _cache_key(query, top_k):
    try:
        owner = sandbox.current_owner()
        session = sandbox.current_session()
    except Exception:  # noqa: BLE001
        owner = session = ""
    return (owner, session, str(query or "").strip().casefold(), int(top_k or 0))


SPECS = [
    {
        "type": "function",
        "function": {
            "name": "search_knowledge",
            "description": (
                "在本地知识库 knowledge/ 目录里检索资料，返回最相关的原文片段（带文件名和页码）。"
                "只查一次：query 用具体题目关键词（如「红黑树 插入 旋转」），不要用整段题干；"
                "同一问题不要重复调用。如果返回没有相关内容，说明知识库没覆盖这个主题，"
                "直接按通用知识回答，不要换词反复硬搜。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {
                        "type": "string",
                        "minLength": 2,
                        "description": (
                            "根据用户问题提炼的具体检索词或短句；不能写 x、query、test 这类占位符"
                        ),
                    },
                    "top_k": {
                        "type": "integer",
                        "description": f"返回几段原文，默认 {KB_TOP_K}",
                    },
                },
                "required": ["query"],
            },
        },
    },
]


def search_knowledge(query: str, top_k: int = KB_TOP_K) -> str:
    """在知识库里检索，返回拼好的原文片段（同一问题重复调用走缓存）。"""
    key = _cache_key(query, top_k)
    now = time.time()
    with _CACHE_LOCK:
        hit = _CACHE.get(key)
        if hit and now - hit[0] <= _CACHE_TTL:
            return (
                hit[1] + "\n\n（这是重复检索：同一个问题刚才已经查过，直接用上面的结果；"
                "不要再换词反复搜，也不要把不相关片段硬套。）"
            )
    result = search(query, top_k)
    with _CACHE_LOCK:
        if len(_CACHE) >= _CACHE_MAX:
            for old in sorted(_CACHE, key=lambda k: _CACHE[k][0])[: _CACHE_MAX // 4]:
                _CACHE.pop(old, None)
        _CACHE[key] = (now, result)
    return result
