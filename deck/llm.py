"""模型接入层：只负责发请求，不掺业务逻辑。"""
import os
import random
import threading
import time

from openai import OpenAI

from . import image_safe, ratelimit, settings
from . import usage as usage_mod
from .config import (
    LLM_MAX_RETRIES,
    LLM_RETRY_BASE_MS,
    LLM_RETRY_JITTER,
    LLM_RETRY_MAX_MS,
    MAX_TOKENS,
    THINKING_PARAM,
)
from .llm_errors import INVALID, RETRYABLE, LLMError, QuotaExceeded, classify

_clients = {}
_clients_lock = threading.Lock()
LLM_TIMEOUT_SECONDS = float(os.environ.get("LLM_TIMEOUT_SECONDS", "300"))

# 没读到 key 时统一报这一句：光靠 OpenAI 客户端自己抛的错，用户看不出要去哪配。
_NO_KEY = ("没读到聊天用的 API Key：请在本项目的 .env 里配 DEEPSEEK_API_KEY，"
           "或者打开网页后台把 key 填上，然后再试一次。")


def _client(api_key, base_url):
    """按 (key, 接口地址) 建客户端。

    key 和地址都能在后台改，所以不能像以前那样在 import 时建一次就完事；
    这里缓存起来，换 key / 换地址之后的第一次请求就会自动用新的。

    聊天和图片可能是两家服务商（比如聊天 GLM、图片 DeepSeek），所以缓存键要带上
    地址——两个客户端各留着，不用每轮来回重建。
    """
    slot = (api_key, base_url)
    with _clients_lock:
        client = _clients.get(slot)
        if client is None:
            # 上游偶尔会「握手成功但一直不吐数据」：不设超时就会挂到 SDK 默认的 10 分钟，
            # 前端等不住先断了，用户看到的就是「一直思考中 / 断在半路」。
            # 与 DSH 对齐：长推理/多模态请求给 300 秒空闲上限，兜住卡死连接。
            client = OpenAI(
                api_key=api_key, base_url=base_url,
                timeout=LLM_TIMEOUT_SECONDS,  # 长任务/慢上游：300 秒收不到新数据才断
                max_retries=0,
            )
            _clients[slot] = client
        return client


def _think_extra(thinking):
    """要「关思考」时带的额外参数；开着就返回 None。

    只在明确要关、且配置里指定了参数名时才发。开着就什么都不发——各家默认就是
    思考，少发一个参数就少一分跟别的服务商不兼容的风险。
    """
    if thinking or not THINKING_PARAM:
        return None
    return {THINKING_PARAM: False}



def _input_token_estimate(messages):
    """给本地 TPM 桶估算输入 tokens；图片按一张 800 算，绝不把 base64 当文本。"""
    try:
        from . import context
        return max(1, int(context.estimate(messages)))
    except Exception:
        total = 0
        for message in messages:
            content = message.get("content")
            if isinstance(content, str):
                total += len(content) // 2
            elif isinstance(content, list):
                for part in content:
                    if not isinstance(part, dict):
                        continue
                    if part.get("type") == "text":
                        total += len(str(part.get("text") or "")) // 2
                    elif part.get("type") == "image_url":
                        total += 800
        return max(1, total)


def complete(messages: list, model: str = "", api_key: str = "", base_url: str = "",
             max_tokens: int = 1024, thinking: bool = True):
    """一次性把回答收完，给内部的小任务用（比如检索前把问题翻成英文关键词）。

    max_tokens 不能太小：带思考的模型思维链也吃这个额度，给几百的话正文一个字都
    轮不到，返回空字符串（这个坑在对话那边踩过一次，见 stream_chat）。
    """
    model = (model or "").strip() or settings.chat_model()
    key = (api_key or "").strip() or settings.chat_key()
    base = (base_url or "").strip() or settings.chat_base_url()
    if not key:
        raise RuntimeError(_NO_KEY)
    extra = _think_extra(thinking)
    try:
        ratelimit.acquire(_input_token_estimate(messages))
    except Exception:                         # noqa: BLE001
        pass
    # 先按要求的带参数发；要是不认这个参数（400），去掉它再试一次——
    # 一个小任务不该因为参数不兼容就整条路废掉。
    attempts = ([{"extra_body": extra}, {}] if extra else [{}])
    reply = None
    last_error = None
    for kwargs in attempts:
        try:
            reply = _client(key, base).chat.completions.create(
                model=model,
                messages=messages,
                max_tokens=max_tokens,
                temperature=0,     # 这类任务要的是稳定，不要发挥
                **kwargs,
            )
            break
        except Exception as exc:      # noqa: BLE001
            last_error = exc
    if reply is None:
        raise last_error
    try:
        usage_obj = getattr(reply, "usage", None)
        if usage_obj:
            ratelimit.record(getattr(usage_obj, "prompt_tokens", 0) or 0)
    except Exception:                         # noqa: BLE001
        pass
    if not reply.choices:
        return ""
    return (reply.choices[0].message.content or "").strip()


def _backoff_seconds(attempt, retry_after=0.0):
    """退避：有 Retry-After 就听服务端的，否则 500ms 起步指数退避 + 10% 抖动。"""
    if retry_after and retry_after > 0:
        return min(float(retry_after), LLM_RETRY_MAX_MS / 1000.0)
    delay = min(LLM_RETRY_BASE_MS / 1000.0 * (2 ** attempt), LLM_RETRY_MAX_MS / 1000.0)
    return delay * (1 + random.uniform(-LLM_RETRY_JITTER, LLM_RETRY_JITTER))


def _log_retry(code, attempt, delay, detail=""):
    print(f"[llm] {code} 第 {attempt + 1} 次重试，等 {delay:.1f}s"
          f"{(' | ' + str(detail)[:160]) if detail else ''}", flush=True)


def _record_usage(usage_obj, model):
    """把 provider 返回的 usage 记到用量统计里（拿不到就算了）。"""
    if not usage_obj:
        return
    try:
        usage_mod.record(
            prompt_tokens=getattr(usage_obj, "prompt_tokens", 0) or 0,
            completion_tokens=getattr(usage_obj, "completion_tokens", 0) or 0,
            model=model,
        )
    except Exception:                     # noqa: BLE001
        pass


def _has_image_content(messages):
    """消息里有没有多模态图片；用于空流/内容审核后的重试判断。"""
    for message in messages:
        content = message.get("content")
        if isinstance(content, list):
            for part in content:
                if isinstance(part, dict) and part.get("type") == "image_url":
                    return True
    return False


def _usage_field(obj, name):
    """从对象或字典里取一个字段；取不到返回 None。"""
    if isinstance(obj, dict):
        return obj.get(name)
    return getattr(obj, name, None)


def _cached_tokens(usage_obj):
    """缓存命中的 prompt tokens：DeepSeek 在 prompt_cache_hit_tokens，
    OpenAI 在 prompt_tokens_details.cached_tokens。没上报返回 None，显式 0 原样保留。"""
    hit = _usage_field(usage_obj, "prompt_cache_hit_tokens")
    if hit is None:
        details = _usage_field(usage_obj, "prompt_tokens_details")
        hit = _usage_field(details, "cached_tokens")
    return hit


def _consume_stream(stream, model):
    """把一次流的增量翻译成事件；顺带把 usage 记下来。"""
    text_parts = []
    calls = {}  # index -> {"id", "name", "arguments"}，流式下 tool_call 是分片下发的
    pending_sent = set()   # 已经发过「正在准备工具」事件的下标
    finish = None

    iterator = iter(stream)
    while True:
        try:
            chunk = next(iterator)
        except StopIteration:
            break
        usage_obj = getattr(chunk, "usage", None)
        if usage_obj is not None:
            yield "usage", {
                "prompt_tokens": _usage_field(usage_obj, "prompt_tokens"),
                "completion_tokens": _usage_field(usage_obj, "completion_tokens"),
                "cached_tokens": _cached_tokens(usage_obj),
            }
        if not chunk.choices:
            continue
        choice = chunk.choices[0]
        if choice.finish_reason:
            finish = choice.finish_reason
        delta = choice.delta
        if delta is None:
            continue

        # 推理模型会先把思考过程放在 reasoning_content 里
        thought = getattr(delta, "reasoning_content", None)
        if thought:
            yield "thinking", thought

        if delta.content:
            text_parts.append(delta.content)
            yield "content", delta.content

        for piece in delta.tool_calls or []:
            slot = calls.setdefault(piece.index, {"id": "", "name": "", "arguments": ""})
            if piece.id:
                slot["id"] = piece.id
            if piece.function:
                if piece.function.name:
                    slot["name"] = piece.function.name
                    # 模型开始生成这个工具的参数了（画图时那一大段 HTML 可能要十几秒），
                    # 先告诉前端「正在准备 —— 别让气泡空着像卡死」
                    if piece.index not in pending_sent:
                        pending_sent.add(piece.index)
                        yield "tool_pending", piece.function.name
                if piece.function.arguments:
                    slot["arguments"] += piece.function.arguments
    text = "".join(text_parts)
    message = {"role": "assistant", "content": text or None}
    if calls:
        message["tool_calls"] = [
            {
                "id": slot["id"] or f"call_{index}",
                "type": "function",
                "function": {"name": slot["name"], "arguments": slot["arguments"]},
            }
            for index, slot in sorted(calls.items())
        ]
    if not message["content"] and not message.get("tool_calls"):
        # 一个字都没吐出来。stream 正常结束的情况下，多半是思考把 max_tokens 吃光了；
        # 要是 finish 也不是 length，那就是流被中途掐断的（网络/代理），报个清楚的错。
        if finish == "length":
            raise LLMError(
                "EMPTY_RESPONSE",
                "模型光思考没吐正文就结束了（输出被 max_tokens 截断，可以在 config.py 里调大 MAX_TOKENS）",
            )
        raise LLMError("EMPTY_RESPONSE", f"模型没返回任何内容（finish_reason={finish}）")

    yield "finish", finish
    yield "message", message


def stream_chat(messages: list, tools: list, model: str = "",
                api_key: str = "", base_url: str = "", thinking: bool = True,
                tool_choice=None, *, child=False):
    """流式发一次请求，边收边吐增量；出错按分类决定「重试 / 放弃 / 让上层压缩」。

    依次产出 ("thinking", 片段) / ("content", 片段) / ("tool_pending", 名字)，
    最后产出 ("finish", reason) 和 ("message", 拼好的 assistant 消息)。

    重试规则（照 DSH dsh-llm-retry）：
      - 只重试 RATE_LIMIT / SERVER / TIMEOUT / TRANSPORT / EMPTY_RESPONSE
      - 指数退避 500ms→10s，10% 抖动，尊重服务端 Retry-After，最多 5 次
      - 已经开始往外吐内容的不重试（重试会把半截话重复一遍）
      - QUOTA（额度没了）不重试，直接把话说明白
      - CONTEXT_OVERFLOW 抛给 core，让它压缩历史后重试一次
    """
    model = (model or "").strip() or settings.chat_model()
    settings.remember_model(model)
    key = (api_key or "").strip() or settings.chat_key()
    base = (base_url or "").strip() or settings.chat_base_url()
    if not key:
        raise RuntimeError(_NO_KEY)

    extra = _think_extra(thinking)
    kwargs = {"extra_body": extra} if extra else {}
    if tool_choice:
        kwargs["tool_choice"] = tool_choice
    attempt = 0
    dropped_extra = False
    dropped_tool_choice = False
    image_sanitized = False
    while True:
        emitted = False
        try:
            stream = _client(key, base).chat.completions.create(
                model=model,
                messages=messages,
                tools=tools,
                max_tokens=min(MAX_TOKENS, 1800) if child else MAX_TOKENS,
                stream=True,
                stream_options={"include_usage": True},
                **({"timeout": 60} if child else {}),
                **kwargs,
            )
            for event in _consume_stream(stream, model):
                emitted = True
                yield event
            return
        except Exception as exc:                  # noqa: BLE001
            if isinstance(exc, QuotaExceeded):
                usage_mod.record(ok=False)
            err = classify(exc)
            if child and err.code in RETRYABLE:
                # 小鱼有共享的限流退避，禁止再叠加主对话的重试。
                raise err
            # 图片审核误判/空流：先降级成黑白高对比图再重试，避免原图一直被拦。
            image_problem = (_has_image_content(messages) and not emitted
                             and attempt < LLM_MAX_RETRIES
                             and (err.code == "EMPTY_RESPONSE"
                                  or image_safe.looks_like_image_filter(err.detail)))
            if image_problem:
                if not image_sanitized:
                    image_sanitized = image_safe.sanitize_messages(messages) or image_sanitized
                delay = min(2.0, 0.6 * (attempt + 1))
                attempt += 1
                yield "notice", f"图片审核/空流，等 {delay:.1f} 秒换黑白图重试（第 {attempt} 次）…"
                time.sleep(delay)
                continue
            # 有些代理不认 extra_body：参数不合法就把它去掉再试一次（只试一次）
            if (err.code == INVALID and extra and not dropped_extra and not emitted):
                dropped_extra = True
                kwargs = {}
                continue
            # 有些代理/模型不认 tool_choice：去掉后重试一次，别让强制检索把整轮打挂。
            if (err.code == INVALID and tool_choice and not dropped_tool_choice and not emitted):
                dropped_tool_choice = True
                tool_choice = None
                kwargs.pop("tool_choice", None)
                continue
            # 图片请求被上游审核/空流掐断：同图换一次请求可能就过了（审核误判有随机性）。
            if (err.code == "EMPTY_RESPONSE" and _has_image_content(messages)
                    and not emitted and attempt < LLM_MAX_RETRIES):
                delay = min(2.0, 0.6 * (attempt + 1))
                attempt += 1
                yield "notice", f"图片请求返回空流，等 {delay:.1f} 秒自动重试（第 {attempt} 次）…"
                time.sleep(delay)
                continue
            if err.code in RETRYABLE and not emitted and attempt < LLM_MAX_RETRIES:
                delay = _backoff_seconds(attempt, err.retry_after)
                _log_retry(err.code, attempt, delay, err.detail)
                attempt += 1
                if delay >= 5:
                    yield "notice", f"模型额度限流，等 {delay:.0f} 秒再自动重试（第 {attempt} 次）…"
                remaining = float(delay)
                while remaining > 0:
                    step = min(10.0, remaining)
                    time.sleep(step)
                    remaining -= step
                    if remaining > 0:
                        yield "notice", f"还在等额度恢复，剩余 {remaining:.0f} 秒…"
                continue
            if (_has_image_content(messages)
                    and (err.code == "EMPTY_RESPONSE"
                         or image_safe.looks_like_image_filter(err.detail))):
                raise LLMError(
                    "EMPTY_RESPONSE",
                    "图片请求被上游审核拦了（常见于内容审核误判）。"
                    "已自动换黑白图重试仍未通过；把题目裁剪成只有文字区域、换个角度重拍，或稍后再试一次。",
                )
            raise err
