"""对话上下文的用量估算 + 自动压缩。

网页版聊天是「一个会话一个 DeckAgent，历史全留在内存里、每轮都整段发给模型」，
聊久了会出两个问题：内存一直涨，而且迟早把模型的上下文窗口撑爆——超了模型直接 400，
那一轮就废了，之后每轮都废。这里管两件事：

  usage()              估算当前用了多少 token，给聊天页显示「上下文 xx%」用；
  compress_if_needed() 用到窗口的八成（config.CONTEXT_COMPRESS_AT）时，把较早的那段
                       历史交给模型压成一段摘要，只留最近的若干条原文。

估算只是「估」——不装 tokenizer（那要拉一堆依赖，2G 的服务器不划算）：中文按 1 字
1 token，其它字符按 4 个 1 token，每条消息再加一点固定开销。宁可估多、宁可早压，
也不能估少了让请求 400。

压缩失败（网络挂了、模型抽风）就当没压过，原样放行——绝不能因为压缩把聊天搞挂。
"""
import hashlib
import re
import threading
from datetime import datetime

from . import llm, settings
from .config import (
    CONTEXT_COMPRESS_AT,
    CONTEXT_HEADROOM_TOKENS,
    CONTEXT_RETAIN_RATIO,
    IMAGE_OFFLOAD_BYTE_QUANTUM,
    IMAGE_OFFLOAD_COUNT_QUANTUM,
    IMAGE_OFFLOAD_MAX,
    IMAGE_OFFLOAD_MAX_BYTES,
    MAX_TOKENS,
)

# 摘要请求本身最多吐多少 token。摘要不该长，给太多了反而把成本顶上去。
SUMMARY_MAX_TOKENS = 1024

# 送给模型做摘要的原文上限（字符）。超了就从两头掐：前面的留着（早期约定在这里），
# 后面的也留着（最近的事），中间用省略号接上。
MAX_SOURCE_CHARS = 40000

# 单条工具结果的截断长度。工具输出动辄几千行，全塞给摘要模型纯属浪费。
TOOL_SNIPPET_CHARS = 400

# 同一时刻只让一个会话压（压缩要调模型，慢；并发压缩会把内存和费用顶上去）。
_compress_lock = threading.Lock()

SUMMARY_SYSTEM = """你在帮一个中文聊天机器人整理对话历史。下面是你之前和用户聊的内容，
现在要把前面这部分压成一段摘要，好腾出上下文空间继续聊。

要求：
- 用中文，第三人称陈述，不要寒暄、不要复述要求。
- 务必留住：聊过的事实和结论、代码/命令的最终结果、知识库回答的出处文件名、
  用户的偏好和明确要求、还没做完的事。
- 丢掉：寒暄、重复的来回、思考过程、工具的中间输出（只留结论）。
- 按时间顺序写，可以用短条目。控制在 400 字以内。
- 只输出摘要本身，不要加「摘要：」这类前缀。"""


_CJK_RE = re.compile("[\u3040-\u30ff\u3400-\u9fff\uac00-\ud7af]")


def text_tokens(text):
    """按「中文 1 字 1 token、其它 4 字符 1 token」估。

    知识库那边也用它：按向量模型的输入上限反推「一块能有多少字」时，
    用的就是同一个估法——宁可估多，也不能让块超了模型的限度被截断。
    """
    # 用正则把 CJK 全替掉、量剩下的长度，比逐字符的 Python 循环快得多（估算要频繁调用）
    other = len(_CJK_RE.sub("", text))
    cjk = len(text) - other
    return cjk + (other + 3) // 4


def _message_tokens(message):
    """一条消息的估算值。带图的按一张图固定几百 token 算（图片那一轮跑完就被抹掉了）。"""
    content = message.get("content")
    total = 4  # 每条消息的角色、分隔符那点固定开销
    def _is_data_image(text):
        return isinstance(text, str) and "data:image/" in text and ";base64," in text
    if isinstance(content, str):
        total += 800 if _is_data_image(content) else text_tokens(content)
    elif isinstance(content, list):
        for part in content:
            if not isinstance(part, dict):
                continue
            if part.get("type") == "text":
                _t = part.get("text") or ""
                total += 800 if _is_data_image(_t) else text_tokens(_t)
            elif part.get("type") == "image_url":
                total += 800
    for call in message.get("tool_calls") or []:
        function = call.get("function") or {}
        total += text_tokens(str(function.get("name") or ""))
        total += text_tokens(str(function.get("arguments") or ""))
    return total


def estimate(messages):
    """估算整段历史用了多少 token。"""
    return sum(_message_tokens(item) for item in messages)


def count_images(messages):
    """数当前请求投影里的 image_url 数量（与 DSH 的 depth-first 计数一致）。"""
    total = 0
    for message in messages:
        content = message.get("content")
        if isinstance(content, list):
            total += sum(1 for part in content
                         if isinstance(part, dict) and part.get("type") == "image_url")
    return total


def offload_images_before_today(messages, cutoff=None):
    """只卸载今天零点之前的图片；今天产生的图片全部保留。

    时间取消息上的 _ts（store.load_messages 从 SQLite 的 ts 带出来）。
    当前回合新追加的消息可能没有 _ts，视为今天，保留。
    只改请求投影，不写回历史。
    """
    if cutoff is None:
        cutoff = datetime.now().astimezone().replace(
            hour=0, minute=0, second=0, microsecond=0).timestamp()
    removed = 0
    for index, message in enumerate(messages):
        if not isinstance(message, dict):
            continue
        if message.get("role") in ("system", "assistant"):
            continue
        content = message.get("content")
        if not isinstance(content, list):
            continue
        ts = message.get("_ts")
        if ts is None:
            continue
        try:
            if float(ts) >= float(cutoff):
                continue
        except (TypeError, ValueError):
            continue
        new_content = []
        changed = False
        paths = _aligned_image_paths(message)
        image_index = 0
        for part in content:
            if isinstance(part, dict) and part.get("type") == "image_url":
                url = str((part.get("image_url") or {}).get("url") or "")
                path = paths[image_index] if image_index < len(paths) else ""
                image_index += 1
                if float(ts) < float(cutoff):
                    digest = hashlib.sha256(url.encode("utf-8")).hexdigest()[:8]
                    new_content.append({
                        "type": "text",
                        "text": _omitted_image_text(
                            digest, path,
                            prefix="[image omitted; created before today",
                        ),
                    })
                    removed += 1
                    changed = True
                else:
                    new_content.append(part)
            else:
                new_content.append(part)
        if changed:
            messages[index] = {**message, "content": new_content}
    return removed


def offload_oldest_images(messages, count):
    """照 DSH compaction-image-offload：把最老的 count 个输入图片换成文本占位。

    - 跳过 assistant 输出，只改 user/tool 输入；
    - 每个消息内按 depth-first 顺序计数；
    - 返回实际替换的数量；只改请求投影，不改会话历史。
    """
    if count <= 0:
        return 0
    removed = 0
    for index, message in enumerate(messages):
        if removed >= count:
            break
        if message.get("role") == "assistant":
            continue
        content = message.get("content")
        if not isinstance(content, list):
            continue
        new_content = []
        changed = False
        paths = _aligned_image_paths(message)
        image_index = 0
        for part in content:
            if (removed < count and isinstance(part, dict)
                    and part.get("type") == "image_url"):
                url = str((part.get("image_url") or {}).get("url") or "")
                digest = hashlib.sha256(url.encode("utf-8")).hexdigest()[:8]
                path = paths[image_index] if image_index < len(paths) else ""
                image_index += 1
                new_content.append({
                    "type": "text",
                    "text": _omitted_image_text(digest, path),
                })
                removed += 1
                changed = True
            else:
                if isinstance(part, dict) and part.get("type") == "image_url":
                    image_index += 1
                new_content.append(part)
        if changed:
            messages[index] = {**message, "content": new_content}
    return removed


def _image_path_hints(message):
    """从大肥鱼已有的内部文字里取原图路径，适配 DSH 的可回读占位语义。"""
    content = message.get("content")
    if not isinstance(content, list):
        return []
    text = "\n".join(
        str(part.get("text") or "")
        for part in content
        if isinstance(part, dict) and part.get("type") == "text"
    )
    paths = re.findall(r"\[系统自动附加图片\]\s*(.+?)。这是工具读取的资料图片", text)
    if not paths:
        paths = re.findall(r"\[图片 #[0-9a-fA-F]{6,32}\s+([^：\]]+?)\s*(?=：|\])", text)
    return [path.strip() for path in paths if path.strip()]


def _aligned_image_paths(message):
    """只有提示路径数恰好等于该消息图片数时才按序对齐，避免缺图时路径错配。"""
    content = message.get("content")
    if not isinstance(content, list):
        return []
    image_count = sum(
        1 for part in content
        if isinstance(part, dict) and part.get("type") == "image_url"
    )
    paths = _image_path_hints(message)
    return paths if image_count and len(paths) == image_count else []


def _omitted_image_text(digest, path, prefix="[image omitted to fit request image limits"):
    if not path:
        return (
            f"{prefix}; attachment sha256:{digest}. No local normalized image path "
            "is available; ask the user to attach it again if needed.]"
        )
    return (
        f"{prefix}; attachment sha256:{digest}. 原图仍保存在工作区：{path}；"
        f"需要时可重新调用 read_img(path=\"{path}\")。]"
    )


def _image_request_lengths(messages):
    """按 DSH 口径取每个保留图片出现位置的 base64 载荷长度（最深优先顺序）。"""
    lengths = []
    for message in messages:
        if not isinstance(message, dict):
            continue
        content = message.get("content")
        if not isinstance(content, list):
            continue
        for part in content:
            if not isinstance(part, dict) or part.get("type") != "image_url":
                continue
            url = str((part.get("image_url") or {}).get("url") or "")
            payload = url.split(",", 1)[1] if url.startswith("data:") and "," in url else url
            lengths.append(len(payload))
    return lengths


def offload_count_for_image_budget(
    messages, *, max_images, max_bytes, count_quantum=1, byte_quantum=1
):
    """照 DSH requiredImageOffload：按数量和载荷双预算算出卸载最老几张。"""
    lengths = _image_request_lengths(messages)
    total = sum(lengths)
    excess_count = max(0, len(lengths) - max_images)
    excess_bytes = max(0, total - max_bytes)
    if excess_count == 0 and excess_bytes == 0:
        return 0
    count_quantum = max(1, int(count_quantum))
    byte_quantum = max(1, int(byte_quantum))
    remove_count = (
        0 if excess_count == 0
        else int((excess_count + count_quantum - 1) // count_quantum) * count_quantum
    )
    remove_bytes = (
        0 if excess_bytes == 0
        else int((excess_bytes + byte_quantum - 1) // byte_quantum) * byte_quantum
    )
    count = removed_bytes = 0
    for length in lengths:
        byte_target_met = remove_bytes == 0 or (
            removed_bytes >= remove_bytes if byte_quantum == 1
            else removed_bytes > remove_bytes
        )
        if count >= remove_count and byte_target_met:
            break
        removed_bytes += length
        count += 1
    return count


def apply_image_budget(
    messages, *, max_images=None, max_bytes=None,
    count_quantum=None, byte_quantum=None,
):
    """返回 (请求投影, 卸载张数)；不修改传入消息，完整历史仍由调用方保存。"""
    max_images = IMAGE_OFFLOAD_MAX if max_images is None else max_images
    max_bytes = IMAGE_OFFLOAD_MAX_BYTES if max_bytes is None else max_bytes
    count_quantum = IMAGE_OFFLOAD_COUNT_QUANTUM if count_quantum is None else count_quantum
    byte_quantum = IMAGE_OFFLOAD_BYTE_QUANTUM if byte_quantum is None else byte_quantum
    count = offload_count_for_image_budget(
        messages, max_images=max_images, max_bytes=max_bytes,
        count_quantum=count_quantum, byte_quantum=byte_quantum,
    )
    if count <= 0:
        return messages, 0
    projected = list(messages)
    removed = offload_oldest_images(projected, count)
    return projected, removed


def compaction_policy(window=None, output_reserve=None):
    """算「什么时候压、压完留多少原文」（照 DSH dsh-compaction-basic 的公式）。

    trigger = floor(min(W × 0.8, W − 输出预留 − 65536))
    retain  = (W − 输出预留) × 0.16

    留 64k 头寸是 DSH 的默认值：下一轮请求、工具定义、模型输出都要占地方，
    贴着窗口上限发请求必输。W 是模型真实窗口（后台「上下文窗口」配），不是拍脑袋的数。
    """
    window = int(window or settings.context_limit() or 0)
    output_reserve = int(MAX_TOKENS if output_reserve is None else output_reserve)
    trigger = min(int(window * CONTEXT_COMPRESS_AT),
                  window - output_reserve - CONTEXT_HEADROOM_TOKENS)
    trigger = max(1024, trigger)
    retain = max(512, int(max(0, window - output_reserve) * CONTEXT_RETAIN_RATIO))
    return {"window": window, "output_reserve": output_reserve,
            "trigger": trigger, "retain_tokens": retain}


def _keep_recent_for(messages, retain_tokens):
    """按「保留多少个 token 的最近原文」反推保留几条消息（至少 2 条）。"""
    kept = 0
    count = 0
    for message in reversed(messages[1:]):
        kept += _message_tokens(message)
        count += 1
        if kept >= retain_tokens:
            break
    return max(2, min(count, max(2, len(messages) - 2)))


def usage(messages, limit, compress_at=None):
    """给前端看的用量：用了多少、占窗口百分之多少、到了几成就自动压。

    读不到的时候（还没接过话）tokens 是 0，前端照常显示 0%。
    """
    tokens = estimate(messages)
    limit = max(1, int(limit or 0))
    policy = compaction_policy(limit)
    trigger = int(compress_at if compress_at is not None else policy["trigger"])
    percent = round(tokens * 100.0 / limit, 1)
    return {
        "tokens": tokens,
        "limit": limit,
        "percent": min(percent, 100.0),
        "compress_at": trigger,
        "compress_percent": round(min(trigger * 100.0 / limit, 100.0), 1),
        "messages": len(messages),
    }


def _cut_index(messages, keep_recent):
    """找压缩的切点：切点之前的压成摘要，之后的保留原文。

    API 要求 tool 消息必须紧跟在带 tool_calls 的那条 assistant 后面，所以断点只能落在
    「用户消息」上——从 keep_recent 往前（往更早处）退，退到第一条用户消息为止。
    找不到就返回 None（比如整段历史里一条用户消息都没有），那就别压。
    """
    start = max(1, len(messages) - keep_recent)
    for index in range(start, 0, -1):
        message = messages[index]
        if message.get("role") == "user":
            return index
    return None


def _render(messages):
    """把要压缩的这段历史写成给摘要模型看的纯文本。"""
    lines = []
    for message in messages:
        role = message.get("role")
        content = message.get("content")
        if isinstance(content, list):
            content = " ".join(
                part.get("text") or "" for part in content
                if isinstance(part, dict) and part.get("type") == "text"
            )
        text = (content or "").strip()
        if role == "user":
            if text:
                lines.append(f"用户：{text}")
        elif role == "assistant":
            if text:
                lines.append(f"助手：{text}")
            names = [
                (call.get("function") or {}).get("name") or "?"
                for call in message.get("tool_calls") or []
            ]
            if names:
                lines.append(f"（助手调用了工具：{'、'.join(names)}）")
        elif role == "tool":
            snippet = text[:TOOL_SNIPPET_CHARS]
            if len(text) > TOOL_SNIPPET_CHARS:
                snippet += "…（后面截掉了）"
            lines.append(f"（工具结果：{snippet}）")
    return "\n".join(lines)


def _tighten(text):
    """原文太长就掐两头：开头（早期约定）和结尾（最近的事）都留一点。"""
    if len(text) <= MAX_SOURCE_CHARS:
        return text
    head = int(MAX_SOURCE_CHARS * 0.6)
    tail = MAX_SOURCE_CHARS - head
    return text[:head] + "\n……（中间省略）……\n" + text[-tail:]


def _summarize(text):
    """让模型把这段历史压成一段摘要。失败抛异常，由调用方接住。"""
    reply = llm.complete(
        [
            {"role": "system", "content": SUMMARY_SYSTEM},
            {"role": "user", "content": _tighten(text)},
        ],
        model=settings.chat_model(),
        api_key=settings.chat_key(),
        base_url=settings.chat_base_url(),
        max_tokens=SUMMARY_MAX_TOKENS,
    )
    return (reply or "").strip()


def compress_if_needed(messages, limit=None, keep_recent=None, force=False):
    """到压缩线就把旧历史压成摘要，返回压缩信息；没压返回 None。

    force=True 用于「模型说上下文溢出了」之后的兜底压缩：这时不管到没到阈值，
    只要还能压就压，然后把请求重试一次。

    直接改 messages（就地替换成压缩后的列表），因为会话历史是 DeckAgent 实例持有的。
    摘要那一步失败就原样留着不动，返回 None，让这一轮照常发出去。
    """
    limit = int(limit or settings.context_limit() or 0)
    if limit <= 0 or len(messages) < 3:
        return None
    policy = compaction_policy(limit)
    if keep_recent is None:
        keep_recent = _keep_recent_for(messages, policy["retain_tokens"])
    tokens = estimate(messages)
    if not force and tokens < policy["trigger"]:
        return None

    cut = _cut_index(messages, keep_recent)
    # 切点太靠前（等于没保住最近的东西）或者压根找不到，就别压了：
    # 宁可这一轮撑过去，也不能把历史压得只剩摘要。
    if cut is None or cut < 2:
        return None

    head = messages[1:cut]
    source = _render(head)
    if len(source) < 200:      # 没什么好压的
        return None

    with _compress_lock:
        # 拿锁的时候可能已经有人压过了，再量一次，别重复压
        if not force and estimate(messages) < policy["trigger"]:
            return None
        try:
            summary = _summarize(source)
        except Exception as exc:                      # 压缩失败不能影响聊天
            return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
        if not summary:
            return {"ok": False, "error": "摘要模型没返回内容"}

        tail = messages[cut:]
        note = {
            "role": "user",
            "content": "【之前聊过的内容已经压成摘要了，接着聊就好】\n" + summary,
        }
        messages[:] = [messages[0], note] + list(tail)

    after = estimate(messages)
    return {
        "ok": True,
        "dropped": len(head),
        "kept": len(tail),
        "before_tokens": tokens,
        "after_tokens": after,
        "trigger": policy["trigger"],
        "forced": bool(force),
    }
