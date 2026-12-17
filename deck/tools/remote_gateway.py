"""备用机上的远程抓取/浏览器工具。

只负责调用网关接口，不自动回退；模型自行按顺序选择：
  open_url → browser_open → remote_fetch → remote_browser
"""
import os

import requests

_URL = os.environ.get("REMOTE_GATEWAY_URL", "").strip() or "http://127.0.0.1:7110"
_TOKEN = os.environ.get("REMOTE_GATEWAY_TOKEN", "").strip()
TIMEOUT = 45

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


def _headers():
    return {"Authorization": "Bearer " + _TOKEN, "Content-Type": "application/json"}


def _format(data, label):
    if not data or not data.get("text"):
        return ""
    title = (data.get("title") or "").strip()
    head = f"（{label}）" + title
    return f"{head}\nURL: {data.get('url', '')}\n\n{data.get('text', '')}"


def remote_fetch(url: str, timeout: int = 20) -> str:
    if not _TOKEN:
        return "错误：备用机网关未配置 token"
    timeout = max(5, min(int(timeout or 20), 40))
    try:
        r = requests.post(_URL.rstrip("/") + "/fetch", headers=_headers(),
                          json={"url": url, "timeout": timeout}, timeout=TIMEOUT)
        if r.status_code != 200:
            return f"备用机 fetch 失败：HTTP {r.status_code} {r.text[:200]}"
        return _format(r.json(), "备用机 fetch") or "备用机 fetch 没抓到正文"
    except Exception as exc:
        return f"备用机 fetch 调用失败：{type(exc).__name__}: {exc}"


def remote_browser(url: str, wait_ms: int = 3000) -> str:
    if not _TOKEN:
        return "错误：备用机网关未配置 token"
    wait_ms = max(500, min(int(wait_ms or 3000), 12000))
    try:
        r = requests.post(_URL.rstrip("/") + "/browser", headers=_headers(),
                          json={"url": url, "wait_ms": wait_ms, "screenshot": False},
                          timeout=TIMEOUT)
        if r.status_code != 200:
            return f"备用机 browser 失败：HTTP {r.status_code} {r.text[:200]}"
        return _format(r.json(), "备用机 browser") or "备用机 browser 没抓到正文"
    except Exception as exc:
        return f"备用机 browser 调用失败：{type(exc).__name__}: {exc}"
