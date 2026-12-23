"""备用机上的远程抓取/浏览器工具，以及网关自身的健康管理。

工具只负责调用网关接口，不自动回退；模型自行按顺序选择：
  open_url → browser_open → remote_fetch → remote_browser → ultra_fetch

健康管理（本模块下半部分）负责回答一件事：**这台备用网关现在到底能不能用**。
答不上来时，remote_fetch / remote_browser 这两层要从工具清单、系统提示、open_url
的失败提示、兜底链路里一起退场——留着它们只会让模型把时间浪费在连不上的网关上。

判定规则（都是被真实故障逼出来的）：

- 有 token 时初始先当作可用，交给体检说了算；没 token 就既不体检也不发请求；
- 体检是自带鉴权的 GET /health，超时 2 秒，禁止跟随重定向；
- 只有 **HTTP 200 且 JSON 里 ok is True** 才算成功；
- 健康探测失败（含连接异常）连续两次才摘；单个目标网站失败不计入探测；
- 只有真实工具的 POST 发生连接异常时才立即摘除；
- 体检成功立即复位；
- 探测期间真实调用断线了，这次探针结果直接作废——旧的成功不能把断线改回来；
- 网络请求一律在锁外做，锁只用来读写状态；
- 状态切换只打一行不带地址、不带凭据的短日志。
"""
import json
import os
import re
import threading

import requests

_URL = os.environ.get("REMOTE_GATEWAY_URL", "").strip() or "http://127.0.0.1:7110"
TIMEOUT = 45

# 备用网关提供的两层：网关不可用时它们要整体退场（别拆开，少一层兜底更误导）。
REMOTE_TOOLS = ("remote_fetch", "remote_browser")

# 本地错误前缀：tools 给「外部内容」套数据边界时只跳过「错误：」开头的结果。
# 前缀不对的话 core 就认不出这是失败，兜底链路会断在这一层。
ERROR_HEAD = "错误：备用机"

HEALTH_PATH = "/health"
HEALTH_TIMEOUT = 2.0        # 体检请求超时（秒）
HEALTH_INTERVAL = 30.0      # 体检间隔（秒）
FAIL_LIMIT = 2              # 连续失败到第几次才摘掉整层

SPECS = [
    {
        "type": "function",
        "function": {
            "name": "remote_fetch",
            "description": (
                "用备用机的干净网络抓取网页正文。使用顺序：先 open_url；"
                "打不开 / 被风控 / 正文为空时用 browser_open；本机浏览器也不行时，"
                "再用 remote_fetch；remote_fetch 也失败才用 remote_browser；"
                "remote_browser 也失败后，最后才用 ultra_fetch。"
                "只负责抓取正文，不能点击页面。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "url": {"type": "string", "description": "完整的 http/https 网址"},
                    "timeout": {"type": "integer", "description": "超时秒数，默认 20，最大 40"},
                },
                "required": ["url"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "remote_browser",
            "description": (
                "用备用机的无头 Chromium 打开网页，适合 JS 渲染、需要浏览器环境、"
                "本机浏览器起不来的页面。只有 remote_fetch 也失败时才用；"
                "本工具也失败后，最后才用 ultra_fetch。"
                "返回页面标题和可见正文，不做点击/输入。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "url": {"type": "string", "description": "完整的 http/https 网址"},
                    "wait_ms": {"type": "integer", "description": "等待渲染毫秒数，默认 3000，最大 12000"},
                },
                "required": ["url"],
            },
        },
    },
]


# ---------------- 健康状态 ----------------


_lock = threading.Lock()
_state = {"available": None, "fails": 0, "gen": 0}
_monitor = {"thread": None, "stop": None}


def token():
    """网关 token：每次现读，测试和运行期改配置都能立刻生效。"""
    return os.environ.get("REMOTE_GATEWAY_TOKEN", "").strip()


def _base():
    return (_URL or "").rstrip("/")


def _log(text):
    """状态切换的日志：只说「备用网关怎么了」，不写地址、不写凭据。"""
    print(f"[gateway] {text}", flush=True)


def reset_health():
    """回到「刚启动」的状态：有 token 就先当作可用，等体检说了算。

    在途的探针结果一并作废（gen 变化），避免拿旧结论覆盖新状态。
    """
    with _lock:
        _state["available"] = bool(token())
        _state["fails"] = 0
        _state["gen"] += 1


def available():
    """备用网关现在能不能用。没有 token 就是不能用（不体检、不发请求）。"""
    with _lock:
        if not token():
            _state["available"] = False
            return False
        if _state["available"] is None:
            _state["available"] = True
        return bool(_state["available"])


def tool_available(name):
    """这个工具现在能不能真的用。只有备用网关那两层看体检结果。"""
    if name in REMOTE_TOOLS:
        return available()
    return True


def unavailable_tools():
    """现在必须从清单里拿掉的那些工具名。"""
    return frozenset() if available() else frozenset(REMOTE_TOOLS)


def mark_unavailable():
    """真实调用发现连不上：立刻摘掉，并作废所有在途的体检结果。"""
    with _lock:
        before = bool(_state["available"])
        _state["available"] = False
        _state["fails"] = FAIL_LIMIT
        _state["gen"] += 1
    if before:
        _log("备用网关连接失败，立即摘掉远程抓取层")


def _health_ok(status, body):
    """只有 200 且 JSON 里 ok is True 才算体检通过。"""
    if status != 200:
        return False
    try:
        data = json.loads(body or "")
    except Exception:                    # noqa: BLE001
        return False
    return isinstance(data, dict) and data.get("ok") is True


def _probe_health():
    """跑一次体检，只回 ok / fail。

    体检自己失败的一律只算「这一次没查通」——连不上、连接超时、HTTP 不对、
    空正文、正文不是合规 JSON、读超时全算一类：连续两次才摘。真正的「网关断了」
    由业务 POST 自己撞出来，那时候才立即摘除。
    """
    url = _base() + HEALTH_PATH
    try:
        resp = requests.get(
            url,
            headers={"Authorization": "Bearer " + token()},
            timeout=HEALTH_TIMEOUT,
            allow_redirects=False,
        )
    except Exception:                    # noqa: BLE001
        return "fail"
    status = getattr(resp, "status_code", 0)
    body = getattr(resp, "text", "") or ""
    return "ok" if _health_ok(status, body) else "fail"


def probe_once():
    """体检一次并更新状态，返回 ok / fail / stale / skip。

    网络请求在锁外做：锁只在读写状态时持有，绝不在锁里等网络。
    stale 表示探测期间真实调用已经断线（或状态被重置），这次结果作废。
    skip 表示没配 token：一次请求都不发。
    """
    if not token():
        with _lock:
            _state["available"] = False
        return "skip"
    with _lock:
        gen = _state["gen"]
    outcome = _probe_health()
    with _lock:
        if gen != _state["gen"]:
            return "stale"
        before = bool(_state["available"])
        if outcome == "ok":
            _state["available"] = True
            _state["fails"] = 0
        else:
            _state["fails"] += 1
            if _state["fails"] >= FAIL_LIMIT:
                _state["available"] = False
        after = bool(_state["available"])
        _state["gen"] += 1
    if before != after:
        _log("备用网关体检恢复，远程抓取层回来了" if after
             else "备用网关连续体检失败，先摘掉远程抓取层")
    return outcome


def _monitor_loop(interval, stop):
    """体检循环：第一次的结果额外打一行（只有布尔，没有地址和凭据），
    上线后一眼就能看出这台机器的备用网关到底通没通。"""
    first = True
    while not stop.is_set():
        try:
            outcome = probe_once()
        except Exception:                # noqa: BLE001 - 体检线程不能把进程带下去
            outcome = "fail"
        if first:
            _log("首次健康检查：" + ("通过，远程抓取层可用" if outcome == "ok" else "未通过"))
            first = False
        if stop.wait(max(0.01, interval)):
            break


def start_monitor(interval=HEALTH_INTERVAL):
    """起后台体检线程：启动后立刻体检一次，之后每 interval 秒一次。

    没配 token 就什么都不做（连线程都不起），返回 None。
    """
    if not token():
        return None
    with _lock:
        current = _monitor["thread"]
        if current is not None and current.is_alive():
            return current
        stop = threading.Event()
        thread = threading.Thread(
            target=_monitor_loop,
            args=(float(interval), stop),
            name="gateway-health",
            daemon=True,
        )
        _monitor["thread"] = thread
        _monitor["stop"] = stop
    thread.start()
    return thread


def stop_monitor():
    """停掉后台体检线程（Web lifespan 收尾用）。"""
    with _lock:
        stop = _monitor["stop"]
        thread = _monitor["thread"]
        _monitor["stop"] = None
        _monitor["thread"] = None
    if stop is not None:
        stop.set()
    if thread is not None and thread.is_alive() and thread is not threading.current_thread():
        thread.join(2.0)


# ---------------- 把不可用的层从文字里去掉 ----------------


def filter_text(text):
    """去掉已经摘掉的那两层的名字（系统提示、工具说明、兜底提示共用）。

    只做两件事：把链路里的「→ 名字」整段删掉，把清单里的「名字、」删掉。
    网关可用时原样返回，一个字都不动。
    """
    if not text or available():
        return text
    out = text
    for name in REMOTE_TOOLS:
        out = re.sub(r"\s*(?:→|->)\s*" + re.escape(name), "", out)
    for name in REMOTE_TOOLS:
        out = re.sub(re.escape(name) + r"\s*[、,，/]\s*", "", out)
        out = re.sub(r"\s*[、,，/]\s*" + re.escape(name), "", out)
        out = out.replace(name, "")
    return out


# ---------------- 工具本身 ----------------


def _headers():
    return {"Authorization": "Bearer " + token(), "Content-Type": "application/json"}


def _as_text(value):
    """把网关返回的字段安全转成文字：不是字符串、None、数字都不许抛异常。"""
    if isinstance(value, str):
        return value.strip()
    if value is None:
        return ""
    return str(value).strip()


def _format(data, label):
    """把网关返回的 JSON 拼成正文；结构不对就返回空串（调用方当作没抓到）。"""
    if not isinstance(data, dict):
        return ""
    text = _as_text(data.get("text"))
    if not text:
        return ""
    head = f"（{label}）" + _as_text(data.get("title"))
    return f"{head}\nURL: {_as_text(data.get('url'))}\n\n{text}"


def _blocked_result():
    return f"{ERROR_HEAD}网关现在不可用（连不上或没通过体检），这一层先跳过"


def remote_fetch(url: str, timeout: int = 20) -> str:
    if not token():
        return f"{ERROR_HEAD}网关未配置 token"
    if not available():
        return _blocked_result()
    timeout = max(5, min(int(timeout or 20), 40))
    try:
        r = requests.post(_base() + "/fetch", headers=_headers(),
                          json={"url": url, "timeout": timeout}, timeout=TIMEOUT,
                          allow_redirects=False)
    except requests.exceptions.ConnectionError:
        mark_unavailable()
        return f"{ERROR_HEAD}fetch 连接失败，这一层已经摘掉"
    except Exception as exc:                 # noqa: BLE001
        # 异常原文里常常带着完整 URL 和凭据，只回类型名。
        return f"{ERROR_HEAD}fetch 调用失败：{type(exc).__name__}"
    status = getattr(r, "status_code", 0)
    if status != 200:
        # 不把响应体回给模型：里面可能有内部地址、凭据或者被注入的指令。
        return f"{ERROR_HEAD}fetch 失败：HTTP {status}"
    try:
        data = r.json()
    except Exception:                        # noqa: BLE001
        return f"{ERROR_HEAD}fetch 返回的不是 JSON"
    return _format(data, "备用机 fetch") or f"{ERROR_HEAD}fetch 没抓到正文"


def remote_browser(url: str, wait_ms: int = 3000) -> str:
    if not token():
        return f"{ERROR_HEAD}网关未配置 token"
    if not available():
        return _blocked_result()
    wait_ms = max(500, min(int(wait_ms or 3000), 12000))
    try:
        r = requests.post(_base() + "/browser", headers=_headers(),
                          json={"url": url, "wait_ms": wait_ms, "screenshot": False},
                          timeout=TIMEOUT, allow_redirects=False)
    except requests.exceptions.ConnectionError:
        mark_unavailable()
        return f"{ERROR_HEAD}browser 连接失败，这一层已经摘掉"
    except Exception as exc:                 # noqa: BLE001
        return f"{ERROR_HEAD}browser 调用失败：{type(exc).__name__}"
    status = getattr(r, "status_code", 0)
    if status != 200:
        return f"{ERROR_HEAD}browser 失败：HTTP {status}"
    try:
        data = r.json()
    except Exception:                        # noqa: BLE001
        return f"{ERROR_HEAD}browser 返回的不是 JSON"
    return _format(data, "备用机 browser") or f"{ERROR_HEAD}browser 没抓到正文"
