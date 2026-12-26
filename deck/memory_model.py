"""独立记忆分析模型调用入口（长期记忆后台任务专用）。

调用约定（Task 2 引擎按此接入）：
    memory_model.generate(system: str, payload: dict) -> dict

  · system 作为 system message；payload 序列化成 JSON 后作为唯一一条 user message，
    不把用户数据混进系统提示；
  · 非流式（stream=False）、限时（MEMORY_MODEL_TIMEOUT，默认 60 秒）、不携带
    tools / tool_choice；
  · 默认关闭思考：关闭时固定发送 THINKING_PARAM（默认 enable_thinking）= false。
    如果接口因此报错，直接抛脱敏异常，**不会**去掉该参数重试（不能自动回退到思考）；
    开启思考时不发送该参数，沿用服务商的默认思考行为（与聊天 / 内部小任务一致）；
  · 只返回 JSON 对象；顶层不是对象、空回复、超时、HTTP 错误、连接异常一律抛
    MemoryModelError，错误消息已脱敏，不含 Key、Authorization 或上游正文；
  · Key 只从 settings.memory_model_state() 的同一份快照里取，自定义地址不会拿到
    聊天 Key；本模块不打印任何请求头 / Key。
"""

import json
import os

import requests

from . import settings
from .config import THINKING_PARAM


class MemoryModelError(RuntimeError):
    """记忆模型调用失败。消息已脱敏，可直接展示或写入日志。"""


def _timeout_from_env():
    """单次调用的读超时上限（秒）。记忆整理是后台任务，失败让任务安全跳过。"""
    try:
        value = float(os.environ.get("MEMORY_MODEL_TIMEOUT_SECONDS", "60"))
    except (TypeError, ValueError):
        return 60.0
    return value if 1.0 <= value <= 300.0 else 60.0


MEMORY_MODEL_TIMEOUT = _timeout_from_env()
MEMORY_MODEL_MAX_TOKENS = 2048
MEMORY_MODEL_TEMPERATURE = 0
MEMORY_MODEL_MAX_RESPONSE = 512 * 1024  # 512 KiB：正常的摘要 / 清单远小于这个

# 回环地址不读系统代理；云端地址允许走系统代理。
_loopback_session = requests.Session()
_loopback_session.trust_env = False
_remote_session = requests.Session()


def _is_loopback(host):
    name = (host or "").strip().strip("[]").casefold()
    return name in {"127.0.0.1", "localhost", "::1"}


def _http_post(url, headers, payload, timeout):
    """发一次非流式请求；单独留出来给测试替换（同 memory._http_post 约定）。

    allow_redirects=False：禁止跳转，Authorization 头不会被带到别的主机。
    """
    host = ""
    try:
        host = requests.utils.urlparse(url).hostname or ""
    except Exception:  # noqa: BLE001
        host = ""
    session = _loopback_session if _is_loopback(host) else _remote_session
    return session.post(url, headers=headers, json=payload, timeout=timeout, allow_redirects=False)


def _chat_url(base):
    base = (base or "").strip().rstrip("/")
    if not base:
        return ""
    if base.casefold().endswith("/chat/completions"):
        return base
    return base + "/chat/completions"


def _reject_constant(value):
    raise ValueError(f"不支持的 JSON 常量：{value}")


def _try_json(text):
    """返回 (是否合法 JSON, 解析结果)；解析时不接受 NaN / Infinity。"""
    try:
        return True, json.loads(text, parse_constant=_reject_constant)
    except (TypeError, ValueError):
        return False, None


def _parse_object(text):
    """从模型正文里取出 JSON 对象；接受纯 JSON、Markdown 围栏或前后少量说明。"""
    text = (text or "").strip()
    candidates = [text]
    if text.startswith("```"):
        rest = text[3:]
        if rest[:4].casefold() == "json":
            rest = rest[4:]
        rest = rest.lstrip("\r\n")
        if rest.rstrip().endswith("```"):
            rest = rest.rstrip()[:-3]
        fenced = rest.strip()
        if fenced and fenced != text:
            candidates.append(fenced)
    for candidate in candidates:
        ok, data = _try_json(candidate)
        if ok:
            if isinstance(data, dict):
                return data
            raise MemoryModelError("记忆模型返回的 JSON 顶层不是对象")
    start = text.find("{")
    end = text.rfind("}")
    if start >= 0 and end > start:
        ok, data = _try_json(text[start : end + 1])
        if ok and isinstance(data, dict):
            return data
    raise MemoryModelError("记忆模型没有返回可解析的 JSON 对象")


def _extract_content(body):
    if not isinstance(body, dict):
        raise MemoryModelError("记忆模型接口返回的数据格式不正确")
    choices = body.get("choices")
    if not isinstance(choices, list) or not choices:
        raise MemoryModelError("记忆模型没有返回任何结果")
    first = choices[0] if isinstance(choices[0], dict) else {}
    message = first.get("message")
    if not isinstance(message, dict):
        raise MemoryModelError("记忆模型没有返回消息内容")
    content = message.get("content")
    if isinstance(content, list):
        pieces = []
        for part in content:
            if isinstance(part, dict) and isinstance(part.get("text"), str):
                pieces.append(part["text"])
        content = "".join(pieces)
    if not isinstance(content, str) or not content.strip():
        reasoning = message.get("reasoning_content")
        if isinstance(reasoning, str) and reasoning.strip():
            # 关闭思考却只拿到思考内容：不能把思考当结果用，更不能据此重试。
            raise MemoryModelError("记忆模型只返回了思考内容，没有可解析的 JSON 对象")
        raise MemoryModelError("记忆模型没有返回文本内容")
    return content


def generate(system: str, payload: dict) -> dict:
    """调用独立记忆分析模型，返回模型输出的 JSON 对象。

    失败一律抛 MemoryModelError（消息脱敏）。调用方不要把用户数据拼进 system；
    用户数据放在 payload 里，由本模块单独序列化成一条 user message。
    """
    if not isinstance(system, str) or not system.strip():
        raise MemoryModelError("记忆模型的 system 提示必须是非空字符串")
    if not isinstance(payload, dict):
        raise MemoryModelError("记忆模型的用户数据必须是 JSON 对象")
    try:
        user_text = json.dumps(payload, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
    except (TypeError, ValueError):
        raise MemoryModelError("记忆模型的用户数据无法序列化为 JSON") from None

    state = settings.memory_model_state()
    model = state["model"]
    base = state["base_url"]
    key = state["key"]
    thinking = state["thinking"]
    if not model or not base:
        raise MemoryModelError("记忆模型未配置：缺少模型名或接口地址")
    if not key and state["base_mode"] != "custom":
        raise MemoryModelError("记忆模型未配置可用的 API Key")
    if not state["configured"]:
        raise MemoryModelError("记忆模型未配置完成")
    if not thinking and not THINKING_PARAM:
        # 没配关闭思考的参数名就不能保证关思考；宁可不调用，也不能悄悄改成思考。
        raise MemoryModelError("未配置关闭思考的参数名，已拒绝调用以避免自动回退到思考")

    headers = {"Content-Type": "application/json"}
    if key:
        headers["Authorization"] = f"Bearer {key}"
    request = {
        "model": model,
        "messages": [
            {"role": "system", "content": system},
            {"role": "user", "content": user_text},
        ],
        "stream": False,
        "max_tokens": MEMORY_MODEL_MAX_TOKENS,
        "temperature": MEMORY_MODEL_TEMPERATURE,
    }
    if not thinking:
        request[THINKING_PARAM] = False

    try:
        response = _http_post(_chat_url(base), headers, request, MEMORY_MODEL_TIMEOUT)
    except MemoryModelError:
        raise
    except requests.Timeout:
        raise MemoryModelError("记忆模型请求超时") from None
    except requests.RequestException as exc:
        raise MemoryModelError(f"记忆模型请求失败（{type(exc).__name__}）") from None
    except Exception as exc:  # noqa: BLE001 - 传输层未知异常同样不能带出 Key / 请求头
        raise MemoryModelError(f"记忆模型请求失败（{type(exc).__name__}）") from None

    status = getattr(response, "status_code", None)
    if not isinstance(status, int) or not 200 <= status < 300:
        raise MemoryModelError(
            f"记忆模型接口返回 HTTP {status if isinstance(status, int) else '异常'}"
        )
    raw = getattr(response, "content", None)
    if isinstance(raw, (bytes, bytearray)) and len(raw) > MEMORY_MODEL_MAX_RESPONSE:
        raise MemoryModelError("记忆模型返回内容过大，已拒绝解析")
    try:
        body = response.json()
    except (TypeError, ValueError):
        raise MemoryModelError("记忆模型接口返回的不是 JSON") from None
    return _parse_object(_extract_content(body))


def available() -> bool:
    """当前配置是否足够发起一次调用（不联网探测；供任务调度前快速判断）。"""
    return bool(settings.memory_model_state()["configured"])
