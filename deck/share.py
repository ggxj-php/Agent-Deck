"""公网直链：把 workspace 里的一个文件临时挂到 `/s/<token>` 上，**不需要登录**。

为什么不用 `make_download_link`：那个要登录态（cookie），而机器之间拉文件（比如视频
渲染服务下载背景音乐）没有 cookie，只能走这种匿名直链。

安全上是这几个约束一起兜的：
  1. token 32 位随机十六进制，不可枚举；
  2. 只服务**显式分享过**的文件——复制进 `.cache/shares/`，不直接暴露 workspace 路径，
     所以就算猜不到 token 也摸不到别的文件；
  3. 72 小时过期 + 最多 40 条同时在线，过期文件由后台线程删掉；
  4. 响应强制 `nosniff` / `no-store`，文本类一律当附件下发，别被当网页执行。
"""
import json
import os
import re
import secrets
import shutil
import threading
import time

from . import sandbox
from .config import PROJECT_ROOT, PUBLIC_BASE_URL, SITE_API, SITE_WWW
from .sandbox import safe_path

DIR = os.path.join(PROJECT_ROOT, ".cache", "shares")
INDEX = os.path.join(PROJECT_ROOT, ".cache", "public_links.json")
TTL_SECONDS = 72 * 3600
MAX_ENTRIES = 40
MAX_BYTES = 30 * 1024 * 1024        # 单条直链的文件上限

# 只给这些类型开放直链：音频 / 视频 / 图片 / PDF。别的一律让走登录态下载，
# 免得有人拿它当免费图床或者把自己的笔记挂到公网上。
MIME = {
    ".mp3": "audio/mpeg",
    ".wav": "audio/wav",
    ".m4a": "audio/mp4",
    ".aac": "audio/aac",
    ".ogg": "audio/ogg",
    ".opus": "audio/ogg",
    ".flac": "audio/flac",
    ".mp4": "video/mp4",
    ".webm": "video/webm",
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".gif": "image/gif",
    ".webp": "image/webp",
    ".pdf": "application/pdf",
}

_LOCK = threading.Lock()
_LINKS = {}          # token -> {"file": 文件名, "name": 原名, "mime": ..., "expires": ts, "size": 字节}
_ORDER = []
_loaded = False

_SAFE = re.compile(r"[^\w.\-\u4e00-\u9fff]+")


def base_url():
    """公网地址前缀（不带结尾斜杠）。

    优先用 PUBLIC_BASE_URL；没配就按站点域名（SITE_WWW）拼——api 域名上一般只开 /api，
    别的路径会被 nginx 直接掐掉连接。
    """
    if PUBLIC_BASE_URL:
        return PUBLIC_BASE_URL
    host = SITE_WWW if not SITE_WWW.endswith("example.com") else SITE_API
    if not host or host.endswith("example.com"):
        return ""
    return f"https://{host}"


def _read_index():
    """把磁盘上的索引读成一个干净的 dict（坏文件当空的，过期条目丢掉）。"""
    try:
        with open(INDEX, "r", encoding="utf-8") as fp:
            data = json.load(fp)
    except (OSError, ValueError):
        return {}
    if not isinstance(data, dict):
        return {}
    now = time.time()
    return {
        token: item for token, item in data.items()
        if isinstance(item, dict) and float(item.get("expires") or 0) > now
    }


def _ensure_loaded():
    """第一次用到时把索引从磁盘读回来：服务重启后老链接还能继续用（72 小时内）。"""
    global _loaded
    if _loaded:
        return
    _loaded = True
    for token, item in _read_index().items():
        _LINKS[token] = item
        _ORDER.append(token)


def _reload():
    """lookup 没命中时从磁盘补一次。

    单进程跑的时候用不上（工具建链接和接口查链接是同一份内存），但只要哪天上了多
    worker 或者中途重启，别的进程刚写的链接这里才有机会认出来。
    """
    for token, item in _read_index().items():
        if token in _LINKS:
            continue
        _LINKS[token] = item
        _ORDER.append(token)


def _save():
    try:
        os.makedirs(os.path.dirname(INDEX), exist_ok=True)
        tmp = INDEX + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fp:
            json.dump(_LINKS, fp, ensure_ascii=False)
        os.replace(tmp, INDEX)
    except OSError:
        pass


def _clean(name):
    name = os.path.basename(str(name or "")).strip()
    return (_SAFE.sub("_", name).strip("._") or "file")[:80]


def _inside(path, root):
    target = os.path.normcase(os.path.realpath(path))
    base = os.path.normcase(os.path.realpath(root))
    return target != base and target.startswith(base.rstrip(os.sep) + os.sep)


def sweep(now=None):
    """删掉过期条目和过期文件。返回删了几个。"""
    now = time.time() if now is None else now
    removed = 0
    _ensure_loaded()
    with _LOCK:
        for token, item in list(_LINKS.items()):
            if item["expires"] <= now:
                _LINKS.pop(token, None)
                removed += 1
        while _ORDER:
            if _ORDER[0] in _LINKS:
                break
            _ORDER.pop(0)
        live = {item["file"] for item in _LINKS.values()}
    # 磁盘上没登记的残留（重启过 / 手工删过记录）按 mtime 兜底清
    try:
        for entry in os.listdir(DIR):
            path = os.path.join(DIR, entry)
            if entry in live or not os.path.isfile(path):
                continue
            if now - os.path.getmtime(path) > TTL_SECONDS:
                try:
                    os.remove(path)
                except OSError:
                    pass
    except OSError:
        pass
    if removed:
        _save()
    return removed


def make(path, owner=None):
    """把当前用户当前会话里的文件复制成一条公网直链。返回 (info, error)。

    分享源文件只能来自生成链接时的会话根；复制完成后匿名令牌独立有效。
    源文件按当前线程的用户/会话身份解析，不接受调用方指定别的会话根。
    """
    raw = str(path or "").strip()
    if not raw:
        return None, "要传文件路径（相对 workspace）"
    if owner is None:
        owner = sandbox.current_owner()
    try:
        full = safe_path(raw)
    except Exception as exc:                     # noqa: BLE001
        return None, f"路径不合法：{exc}"
    root = sandbox.user_workspace()
    if not _inside(full, root) or not os.path.isfile(full):
        return None, "这个文件不存在（只能给 workspace 里的文件做直链）"
    ext = os.path.splitext(full)[1].lower()
    mime = MIME.get(ext)
    if not mime:
        return None, (f"{ext or '这种类型'}不支持做成公网直链，"
                      f"能直链的只有音频 / 视频 / 图片 / PDF")
    size = os.path.getsize(full)
    if size > MAX_BYTES:
        return None, f"文件太大（{size // 1024 // 1024}MB，直链上限 {MAX_BYTES // 1024 // 1024}MB）"
    if not base_url():
        return None, "服务器还没配公网地址（.env 里的 TAFFY_SITE_WWW 或 PUBLIC_BASE_URL），拼不出直链"

    sweep()
    os.makedirs(DIR, exist_ok=True)
    token = secrets.token_hex(16)
    stored = token + ext
    target = os.path.join(DIR, stored)
    try:
        shutil.copyfile(full, target)
    except OSError as exc:
        return None, f"复制文件失败：{exc}"

    name = _clean(os.path.basename(full))
    item = {"file": stored, "name": name, "mime": mime, "owner": owner,
            "session": "" if sandbox.current_session() is None else str(sandbox.current_session()),
            "expires": time.time() + TTL_SECONDS, "size": size}
    with _LOCK:
        _LINKS[token] = item
        _ORDER.append(token)
        while len(_ORDER) > MAX_ENTRIES:
            old = _ORDER.pop(0)
            gone = _LINKS.pop(old, None)
            if gone:
                try:
                    os.remove(os.path.join(DIR, gone["file"]))
                except OSError:
                    pass
        _save()
    return {
        "token": token,
        "url": f"{base_url()}/s/{token}",
        "path": f"/s/{token}",
        "name": name,
        "mime": mime,
        "size": size,
        "expires_in_hours": TTL_SECONDS // 3600,
    }, ""


def lookup(token):
    """按 token 取一条直链；不存在 / 过期返回 None。"""
    token = str(token or "")
    if not token or len(token) > 64:
        return None
    _ensure_loaded()
    with _LOCK:
        item = _LINKS.get(token)
    if not item:
        _reload()
        with _LOCK:
            item = _LINKS.get(token)
    if not item:
        return None
    if item["expires"] <= time.time():
        with _LOCK:
            _LINKS.pop(token, None)
        return None
    item = dict(item)
    path = os.path.join(DIR, item["file"])
    if not os.path.isfile(path):
        return None
    item["path"] = path
    return item
