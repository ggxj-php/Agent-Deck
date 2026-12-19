"""知识库预路由：先判断问题是否该查知识库，命中就直接检索并注入上下文。

目录和触发词都从 knowledge/ 实时扫描，新增文件不用改代码；模型只负责在
给定资料上回答，资料不够时再显式调用 search_knowledge。
"""

import os
import re

from . import kb
from .config import KNOWLEDGE_DIR

# 强主题词：命中任一类就认为值得先查知识库。
DOMAIN_HINTS = {
    "算法/数据结构": (
        "算法",
        "数据结构",
        "复杂度",
        "排序",
        "二叉树",
        "链表",
        "图论",
        "动态规划",
        "贪心",
        "回溯",
        "并查集",
        "堆",
        "栈",
        "队列",
        "leetcode",
        "洛谷",
        "acm",
        "oi",
        "题解",
    ),
    "软件工程/UML": (
        "软件工程",
        "uml",
        "用例",
        "活动图",
        "需求分析",
        "设计模式",
        "类图",
        "时序图",
        "数据流图",
        "er图",
        "系统建模",
        "业务流程",
    ),
    "数字取证": (
        "取证",
        "哈希",
        "文件头",
        "内存取证",
        "手机取证",
        "电子数据",
        "数字取证",
        "carve",
        "extract_strings",
        "exif",
        "时间线",
    ),
    "嵌入式/计算机组成": (
        "嵌入式",
        "单片机",
        "stm32",
        "51单片机",
        "物联网",
        "计算机组成",
        "汇编",
        "寄存器",
        "中断",
        "adc",
        "pwm",
        "i2c",
        "uart",
        "串口",
    ),
    "情感心理学": ("心理学", "情感", "情绪", "情绪心理学"),
}

# 情感/心理类口语问题，通常不会出现“心理学”这个词；用于检索扩展。
EMOTION_HINTS = (
    "焦虑",
    "抑郁",
    "难过",
    "伤心",
    "失落",
    "孤独",
    "压力",
    "内耗",
    "喜欢",
    "爱上",
    "暗恋",
    "失恋",
    "分手",
    "感情",
    "爱情",
    "婚姻",
    "愤怒",
    "生气",
    "嫉妒",
    "害怕",
    "恐惧",
    "自卑",
    "讨好",
    "依恋",
    "情绪",
    "心情",
    "心理",
    "烦躁",
    "崩溃",
    "委屈",
)
PSYCH_QUERY = " psychology emotion feeling"

# 这些词只是“提到”资料，不等于用户要求查库；是否强制要看有没有真正的查询语气。
EXPLICIT_HINTS = ("知识库", "教材", "课本", "书里", "第几章", "这本书", "资料库", "书库")
# 只有「查一下知识库 / 知识库里有没有 / 根据教材讲解」这类明确指向资料的请求才强制。
_EXPLICIT_REQUEST_HINTS = (
    "查一下",
    "查查",
    "查下",
    "查询",
    "帮我查",
    "搜一下",
    "搜搜",
    "搜索知识库",
    "检索",
    "翻一下",
    "翻翻",
    "找一下",
    "找找",
    "有没有",
    "哪一章",
    "第几章",
    "哪一页",
    "第几页",
    "根据教材",
    "按教材",
    "照着教材",
    "根据课本",
    "按课本",
    "照着课本",
    "看教材",
    "翻教材",
    "教材里",
    "课本里",
    "讲解一下",
)
_EXPLICIT_QUERY_RE = re.compile(
    r"(?:查|搜|搜索|检索|翻|调|找|看)(?:一下|一查|查|搜|下)?(?:知识库|资料库|书库|教材|课本)"
)

# 只是让助手「记住」信息 / 自我介绍 / 寒暄：不是知识型问题。这类话必须在
# kb.relevant 之前拦截，否则「我是计算机专业的学生」也可能被当成知识库命中，
# 触发预检索、误导提示和强制 search_knowledge（线上截图里就搜出了无关的 LeetCode）。
MEMORY_REQUEST_HINTS = (
    "帮我记住",
    "帮我记一下",
    "帮我记下",
    "请记住",
    "请记一下",
    "请记下",
    "记住",
    "记一下",
    "记下",
    "帮我记",
    "存到记忆",
    "保存到记忆",
    "写入记忆",
    "记到记忆",
)
SELF_INTRO_HINTS = (
    "我是",
    "我叫",
    "我学",
    "我在读",
    "我读",
    "我的专业",
    "我来自",
    "我从事",
)
CHITCHAT_HINTS = (
    "你好",
    "您好",
    "哈喽",
    "嗨",
    "在吗",
    "谢谢",
    "感谢",
    "辛苦",
    "哈哈",
    "早安",
    "午安",
    "晚安",
    "拜拜",
    "再见",
    "好的",
    "收到",
)
# 明确说别查知识库 / 教材：否定优先于「知识库」这个显式提示词。
_NO_KB_NOUNS = ("知识库", "资料库", "书库", "教材", "课本", "这本书", "书里")
_NO_KB_NEGATION = re.compile(r"(?:别|不要|不用|无需|不必|先别)(?:再)?(?:查|搜|检索|翻|调|用|看)")
_NO_KB_STANDALONE = (
    "别搜了",
    "不用搜了",
    "不要搜了",
    "别检索了",
    "不用检索了",
    "不要检索了",
)

# 网页聊天会在用户原话后面拼附件清单 / 上一轮中断检查点；这些都不是用户这轮
# 说的话，判断意图前先按第一个标记截断（和 kb/index.py 的本地检索保持一致）。
_NOISE_MARKERS = ("[附件 #", "【上一轮中断检查点】")

# 带这些问法时，即使主题词没命中，也先试着检索；新加的文件可能没写进关键词。
QUESTION_HINTS = (
    "是什么",
    "为什么",
    "怎么",
    "如何",
    "原理",
    "区别",
    "作用",
    "优缺点",
    "定义",
    "介绍",
    "解释",
    "哪个",
    "多少",
    "是否",
    "能否",
    "举例",
)

# 这些是“做东西”的任务，优先交给技能/画图工具，不自动灌知识库资料。
TASK_HINTS = (
    "ppt",
    "幻灯片",
    "海报",
    "落地页",
    "宣传页",
    "画个",
    "画一张",
    "画图",
    "渲染",
    "word",
    "excel",
    "xlsx",
    "docx",
    "pdf",
    "写代码",
    "写个脚本",
    "实现一个",
    "做个网站",
    "做个页面",
)

_STOP_TERMS = {
    "chapter",
    "readme",
    "index",
    "intro",
    "introduction",
    "preface",
    "appendix",
    "reference",
    "notes",
    "note",
    "data",
    "test",
    "main",
}


def _scan_knowledge():
    """实时扫 knowledge/：返回 (目录名列表, 文件名列表)。"""
    dirs = []
    files = []
    try:
        with os.scandir(KNOWLEDGE_DIR) as it:
            for entry in it:
                if entry.is_dir():
                    dirs.append(entry.name)
                    try:
                        with os.scandir(entry.path) as sub:
                            files.extend(os.path.splitext(e.name)[0] for e in sub if e.is_file())
                    except OSError:
                        pass
                elif entry.is_file():
                    files.append(os.path.splitext(entry.name)[0])
    except OSError:
        pass
    return sorted(dirs), sorted(files)


def _dynamic_terms(dirs, files):
    terms = set()
    for name in list(dirs) + list(files):
        low = str(name or "").casefold().strip()
        if len(low) < 2 or low in _STOP_TERMS:
            continue
        for part in low.replace("-", " ").replace("_", " ").replace(".", " ").split():
            if len(part) >= 3 and part.isascii() and part not in _STOP_TERMS:
                terms.add(part)
        # 中文文件名整段保留，避免把“情感心理学”拆碎
        if any("\u4e00" <= ch <= "\u9fff" for ch in low) and len(low) >= 2:
            terms.add(low)
    return terms


def _catalog(dirs, files):
    known = {
        "hello-algo": "算法/数据结构",
        "leetcode": "算法题解",
        "luogu": "洛谷题解",
        "oi-wiki": "OI/算法竞赛",
        "books": "教材/书籍",
    }
    lines = ["知识库可用范围（自动扫描）："]
    grouped = []
    for d in dirs:
        if d in known:
            grouped.append(f"{known[d]}（{d}）")
    if grouped:
        lines.append("- " + "、".join(grouped))
    book_dir = "books"
    if os.path.isdir(os.path.join(KNOWLEDGE_DIR, book_dir)):
        try:
            with os.scandir(os.path.join(KNOWLEDGE_DIR, book_dir)) as it:
                titles = [os.path.splitext(e.name)[0] for e in it if e.is_file()]
        except OSError:
            titles = []
        if titles:
            shown = "、".join(titles[:10])
            more = f" 等 {len(titles)} 本" if len(titles) > 10 else ""
            lines.append(f"- 书籍：{shown}{more}")
    extra = [d for d in dirs if d not in known]
    if extra:
        lines.append("- 其他目录：" + "、".join(extra))
    lines.append("涉及这些主题时优先使用知识库原文，不要凭记忆编造。")
    return "\n".join(lines)


def catalog_text():
    """紧凑目录，让模型知道知识库里有什么；随文件实时变化。"""
    if not os.path.isdir(KNOWLEDGE_DIR):
        return ""
    dirs, files = _scan_knowledge()
    return _catalog(dirs, files)


def should_retrieve(text):
    text = str(text or "").strip()
    if len(text) < 2:
        return False
    low = text.casefold()
    if any(word.casefold() in low for word in EXPLICIT_HINTS):
        return True
    if any(word.casefold() in low for words in DOMAIN_HINTS.values() for word in words):
        return True
    dirs, files = _scan_knowledge()
    if any(term in low for term in _dynamic_terms(dirs, files)):
        return True
    return any(word in low for word in QUESTION_HINTS) and len(low) >= 6


def _search(text, top_k=4):
    try:
        return str(kb.search(text, top_k=top_k) or "").strip()
    except Exception as exc:  # noqa: BLE001
        print(f"[kb-router] search failed: {type(exc).__name__}: {exc}", flush=True)
        return ""


def is_substantive(text):
    """是否值得先查一次知识库：排除短句/寒暄/纯任务。"""
    text = str(text or "").strip()
    low = text.casefold()
    if len(low) < 4:
        return False
    if low in {"你好", "您好", "谢谢", "好的", "在吗", "继续", "嗯", "哦", "哈", "ok"}:
        return False
    if should_retrieve(text):
        return True
    if any(word in low for word in TASK_HINTS):
        return False
    return len(low) >= 6


def prefetch_context(text):
    """返回要注入的知识库上下文；不相关返回目录或空。"""
    text = str(text or "").strip()
    catalog = catalog_text()
    if not text:
        return catalog
    if not is_substantive(text):
        return catalog
    search_text = text
    low = text.casefold()
    if any(word in low for word in EMOTION_HINTS):
        search_text = text + PSYCH_QUERY
    result = _search(search_text, top_k=4)
    if not result or result.startswith("知识库索引正在") or result.startswith("知识库里没找到"):
        return (
            catalog + "\n\n【知识库路由】知识库里没有检索到与这个问题相关的内容；"
            "不要硬套知识库，直接按通用知识回答即可。"
        )
    print(f"[kb-router] auto retrieved {len(result)} chars", flush=True)
    return (
        f"{catalog}\n\n【服务端知识库预检索】已针对本轮问题自动检索知识库。"
        "以下是检索到的片段，可能不完全相关：先判断是否真能回答本轮问题；"
        "相关就用并注明出处，不相关就忽略，不要硬套；资料不够就直接按通用知识补充说明。\n\n"
        + result
    )


def _is_high_confidence(text):
    low = text.casefold()
    if any(word.casefold() in low for word in EXPLICIT_HINTS):
        return True
    if any(word.casefold() in low for words in DOMAIN_HINTS.values() for word in words):
        return True
    dirs, files = _scan_knowledge()
    if any(term in low for term in _dynamic_terms(dirs, files)):
        return True
    return any(word in low for word in EMOTION_HINTS)


def _is_forceable(text):
    """只有能提炼出具体检索词的知识型问题才强制调用，别逼模型硬凑关键词。"""
    low = str(text or "").casefold()
    if any(word.casefold() in low for word in EXPLICIT_HINTS):
        return True
    if any(word.casefold() in low for words in DOMAIN_HINTS.values() for word in words):
        return True
    dirs, files = _scan_knowledge()
    return any(term in low for term in _dynamic_terms(dirs, files))


def _is_no_kb_request(low):
    """用户是否明确说「别查知识库」：否定优先于 EXPLICIT_HINTS。"""
    if any(phrase in low for phrase in _NO_KB_STANDALONE):
        return True
    for noun in _NO_KB_NOUNS:
        start = 0
        while True:
            idx = low.find(noun, start)
            if idx < 0:
                break
            before = low[max(0, idx - 10) : idx]
            match = _NO_KB_NEGATION.search(before)
            if match and len(before) - match.end() <= 3:
                return True
            after = low[idx + len(noun) : idx + len(noun) + 6]
            if _NO_KB_NEGATION.match(after):
                return True
            start = idx + len(noun)
    return False


def _strip_noise(text):
    """忽略服务端拼进来的附件清单 / 中断检查点及其后文，只看用户这轮说的话。"""
    if not isinstance(text, str):
        return ""
    for marker in _NOISE_MARKERS:
        cut = text.find(marker)
        if cut >= 0:
            text = text[:cut]
    return text.strip()


# 「记住我最喜欢数据结构」「记住我的教材是操作系统」只是个人事实，不能因为出现
# 专业词 / 教材名就放行；只有真正的提问语气或任务请求才算混合请求。
_QUESTION_TONE_HINTS = QUESTION_HINTS + (
    "第几章",
    "哪一章",
    "第几页",
    "哪一页",
    "什么意思",
    "说的是什么",
    "怎么讲",
)
_TASK_TONE_HINTS = (
    "帮我",
    "帮忙",
    "请帮",
    "请你",
    "请问",
    "请教",
    "麻烦",
    "替我",
    "给我",
    "写个",
    "写一个",
    "写一份",
    "实现一个",
    "实现一下",
    "生成",
    "画个",
    "画一张",
    "做个",
    "做一份",
    "设计一",
    "列一下",
    "列出",
    "总结一下",
    "翻译",
    "解释一下",
    "分析一下",
    "计算一下",
    "比较一下",
    "对比一下",
    "推荐",
    "优化",
    "改成",
    "检查",
    "审查",
    "讲一下",
    "讲讲",
    "说说",
    "看一下",
    "看看",
    "教我",
)


def _has_question_or_task_tone(low):
    """有没有真正的提问 / 任务语气（不是只出现专业词或资料名）。"""
    if "?" in low or "？" in low:
        return True
    if any(word in low for word in _QUESTION_TONE_HINTS):
        return True
    return any(word in low for word in _TASK_TONE_HINTS)


def _is_explicit_kb_request(low):
    """是否明确要求查知识库 / 按教材讲解；只提到「教材 / 知识库」不算。"""
    if _EXPLICIT_QUERY_RE.search(low):
        return True
    if not any(noun in low for noun in EXPLICIT_HINTS):
        return False
    return any(hint in low for hint in _EXPLICIT_REQUEST_HINTS)


def _starts_with_self_intro(low):
    head = low.lstrip(" \t\r\n，,。.!！?？~～、:：;；\"'“”‘’")
    for word in SELF_INTRO_HINTS:
        if not head.startswith(word):
            continue
        if word == "我是" and head[len(word) : len(word) + 1] in ("不", "否"):
            continue
        return True
    return False


def _is_pure_conversational(low):
    """纯记忆 / 自我介绍 / 闲聊，没有真正的问题或任务。"""
    # 「帮我记住…」里的「帮我」是记忆请求的前缀，不是任务请求；先换成「记住」
    # 再看任务语气，免得「帮我记住我喜欢咖啡」被当成任务而不拦截。
    rest = low
    for phrase in ("帮我记住", "帮我记下", "帮我记一下", "帮我记"):
        rest = rest.replace(phrase, "记住")
    marked = (
        any(word in rest for word in MEMORY_REQUEST_HINTS)
        or _starts_with_self_intro(rest)
        or any(word in rest for word in CHITCHAT_HINTS)
    )
    return marked and not _has_question_or_task_tone(rest)


def _suppressed(reason):
    """拦截本轮知识库路径：core 据此不预检索、不提示、不下发 search_knowledge。"""
    print(f"[kb-router] suppressed intent ({reason})", flush=True)
    return {
        "level": "none",
        "force": False,
        "fallback": False,
        "hint": "",
        "suppress": True,
    }


def route(text):
    """混合路由：high=明确要求查库，强制调用；medium=主题相关，只给可选提示；
    None=不相关；带 suppress=True 的表示拦截本轮知识库路径（纯记忆 / 自我介绍 /
    闲聊 / 明确拒绝查库）。

    关键：**不在关键词命中的瞬间就断定「知识库覆盖」**。先排除非知识型意图，再问
    知识库本身（一次轻量检索 + 相关性门槛）。只有用户明确要求查知识库时才强制调用
    工具；其它情况都给模型选择权，避免它拿到一堆 leetcode / oi-wiki 片段后反复换词
    重搜，或把「我是计算机专业的学生」这种话也拿去检索。
    """
    # 先剥掉服务端拼进来的附件清单 / 中断检查点，只看用户这轮真正说的话；
    # 纯记忆判断必须在任何查库动作之前完成。
    text = _strip_noise(str(text or ""))
    if not text:
        return None
    low = text.casefold()
    # 顺序很重要：明确拒绝查库 > 明确要求查库 > 纯记忆 / 自我介绍 / 闲聊。
    # 明确查库不能被「你好，查一下知识库里的…」这种寒暄误拦；纯记忆判断仍在
    # 任何 kb.relevant 之前完成，避免预检索。
    if _is_no_kb_request(low):
        return _suppressed("explicit_no_kb")
    explicit = _is_explicit_kb_request(low)
    if not explicit:
        if _is_pure_conversational(low):
            return _suppressed("memory_or_chitchat")
        if not is_substantive(text):
            return None
    corpus_hit = None
    emotion = any(word in low for word in EMOTION_HINTS)
    catalog = catalog_text()
    query_rule = (
        "调用 search_knowledge 时，query 必须是根据用户问题提炼的具体检索词，"
        "不能写 x、query、test 这类占位符。"
    )
    if explicit:
        # 只有用户明确要求查知识库时才强制；没内容也让模型得到「没找到」。
        force = True
        level = "high"
        hint = (
            f"{catalog}\n\n【知识库路由】用户明确要求查知识库。"
            f"请先调用 search_knowledge 检索；{query_rule}"
            "如果返回没有相关内容，就直接说明知识库没有，不要反复换词重搜。"
        )
    else:
        keyword_hit = _is_high_confidence(text)
        if not keyword_hit:
            # 普通问题 / 无主题词：工具照常可选，但不 force、也不注入引导提示。
            return None
        corpus_hit = kb.relevant(text)  # True/False；索引建索引中返回 None（不确定）
        force = False
        level = "medium"
        if corpus_hit is True:
            hint = (
                f"{catalog}\n\n【知识库路由】知识库里可能有相关内容，但本轮不强制检索。"
                "需要时再用具体检索词调用一次 search_knowledge；不相关就按通用知识回答，"
                "不要硬套，也不要换词反复搜。"
            )
        else:
            # 弱命中：不要求检索、不预注入；模型愿意查也只能自己决定。
            why = "知识库里没有检索到相关内容" if corpus_hit is False else "知识库索引暂未就绪"
            hint = (
                f"{catalog}\n\n【知识库路由】{why}；直接按通用知识回答即可，"
                "不要硬套知识库资料，也不要反复换词重搜。"
            )
    # 情感预注入只在知识库确有相关内容时兜底；弱命中不预注入（避免先注入再搜）。
    fallback = bool(emotion and not force and corpus_hit is True)
    print(
        f"[kb-router] route level={level} force={force} keyword={bool(_is_high_confidence(text))} "
        f"fallback={fallback}",
        flush=True,
    )
    return {"level": level, "force": force, "fallback": fallback, "hint": hint}
