"""知识库工具：让模型自己去 knowledge/ 里查资料。"""

import threading
import time

from .. import kb as kb_state
from .. import sandbox
from ..config import KB_TOP_K
from ..kb import search

# 同一会话里同一个问题（query 完全相同）短时间内重复检索 → 直接回上次结果。
# 模型批量发同一批 query、或者一轮里换词狂搜时，别让它把上下文塞满重复片段。
_CACHE = {}
_CACHE_LOCK = threading.Lock()
_CACHE_TTL = 600
_CACHE_MAX = 200

# 建索引期间 search() 返回的提示（见 kb/__init__.py 的 BUILDING_PROMPT）。这句只对
# 「当时」有效：索引还没好，缓存下来会让建好之后同一个问题继续吃旧提示，所以识别出来
# 就不写缓存。用前缀判断，免得两个模块之间再多一个常量依赖。
_BUILDING_HINT = "知识库索引正在"

# 空值 / 测试词这类占位 query：一律不查库。模型偷懒拿「test」「测试」来检索时，
# 真实检索只会带出一堆无关片段（线上截图里就是这样搜出无关 LeetCode 的）。
PLACEHOLDER_QUERIES = frozenset(
    {
        "x",
        "a",
        "q",
        "query",
        "search",
        "test",
        "null",
        "none",
        "...",
        "。",
        "，",
        "测试",
        "测试查询",
        "测试占位符勿用",
        "测试占位符",
        "测试占位词",
        "测试占位",
        "占位符勿用",
        "placeholder",
        "keyword",
        "检索词",
        "关键词",
        "demo",
        "sample",
    }
)


def is_placeholder_query(query):
    """query 是不是空值 / 占位符（精确匹配，避免误伤「Python 占位符语法」这类正题）。"""
    text = str(query or "").strip().casefold()
    return len(text) < 2 or text in PLACEHOLDER_QUERIES


def _cache_key(query, top_k):
    try:
        owner = sandbox.current_owner()
        session = sandbox.current_session()
    except Exception:  # noqa: BLE001
        owner = session = ""
    # 带上进程内索引代次：索引一旦重建完成，旧索引下查到的结果就作废，同题会重新检索
    # （否则会把过期片段缓存到 TTL 到期，跟新索引对不上）。
    return (
        owner,
        session,
        str(query or "").strip().casefold(),
        int(top_k or 0),
        kb_state.generation(),
    )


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
    if is_placeholder_query(query):
        return (
            "没有检索：query 不能是空值或 test / 测试这类占位符。"
            "请用用户问题里的具体技术词重新调用一次；问题与知识库无关时不要调用。"
        )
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
    if result.startswith(_BUILDING_HINT):
        # 索引还没就绪：这条提示只是一次性的状态，不能进缓存（见 _BUILDING_HINT）。
        return result
    with _CACHE_LOCK:
        if len(_CACHE) >= _CACHE_MAX:
            for old in sorted(_CACHE, key=lambda k: _CACHE[k][0])[: _CACHE_MAX // 4]:
                _CACHE.pop(old, None)
        _CACHE[key] = (now, result)
    return result
