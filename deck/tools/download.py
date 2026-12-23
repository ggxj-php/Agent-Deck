"""临时下载链接：Agent 把 workspace 里的文件做成一条带时效的下载地址给用户。

安全设计：
  1. token 32 位随机十六进制（不可枚举）；
  2. 文件路径必须落在 workspace 内（用 sandbox.safe_path 校验，防 ../ 与符号链接越界）；
  3. 绑定上传者/会话所属用户：只有本人登录态能下载，别人拿到链接也打不开；
  4. 72 小时过期，过期即失效，同时有后台定期清理；
  5. 响应强制 attachment + nosniff + no-store + 严格 CSP，避免被当网页执行。
"""
import json
import os
import secrets
import threading
import time

from .. import sandbox, share
from ..sandbox import safe_path

TTL_SECONDS = 72 * 3600        # 72 小时后失效
MAX_ENTRIES = 500              # 内存里最多留这么多条，超出按最早丢

_LOCK = threading.Lock()
_LINKS = {}                    # token -> {"path": 相对路径, "name": 文件名, "owner": 用户 id, "expires": 时间戳}
_ORDER = []                    # 按创建顺序，便于按上限淘汰

_OWNER = threading.local()     # 当前请求的用户 id（core 在跑工具前 set_owner）
_SESSION = threading.local()   # 当前请求的会话 id（没有设置时跟随 sandbox 线程身份）
_UNSET = object()


def set_owner(user_id):
    """core 每次提问前设置，保证生成的链接只属于当前用户。"""
    _OWNER.value = user_id


def set_session(session_id):
    """显式设置当前会话；缺省时读取 sandbox 线程里的会话身份。"""
    if session_id is None:
        try:
            del _SESSION.value
        except AttributeError:
            pass
        return
    _SESSION.value = session_id


def current_owner():
    value = getattr(_OWNER, "value", _UNSET)
    if value is not _UNSET:
        return value
    return sandbox.current_owner()


def current_session():
    value = getattr(_SESSION, "value", _UNSET)
    if value is not _UNSET:
        return value
    return sandbox.current_session()


def _session_key(session_id):
    """记录/回查时使用的会话段：无会话使用独立 standalone 根。"""
    return "" if session_id is None else str(session_id)


def _under(path, root):
    target = os.path.normcase(os.path.realpath(path))
    base = os.path.normcase(os.path.realpath(root))
    return target == base or target.startswith(base.rstrip(os.sep) + os.sep)


def sweep(now=None):
    """清掉过期条目（后台线程 + 每次访问都会顺手调）。"""
    now = time.time() if now is None else now
    removed = 0
    with _LOCK:
        for token, item in list(_LINKS.items()):
            if item["expires"] <= now:
                _LINKS.pop(token, None)
                removed += 1
        while _ORDER:
            token = _ORDER[0]
            if token in _LINKS:
                break
            _ORDER.pop(0)
    return removed


def _looks_inside(rel_path, full, owner=None, session_id=_UNSET):
    """确认解析后的真实路径还在该用户该会话的 workspace 里（防符号链接跳出）。"""
    sid = current_session() if session_id is _UNSET else session_id
    try:
        root = os.path.realpath(
            sandbox.user_workspace(owner, session_id=_session_key(sid)))
    except (TypeError, ValueError):
        return False
    return os.path.realpath(full) != root and _under(full, root)


def lookup(token, user_id):
    """按 token 取下载信息；过期 / 不存在 / 不是本人一律返回 None。"""
    sweep()
    token = str(token or "")
    if not token or len(token) > 64:
        return None
    with _LOCK:
        item = _LINKS.get(token)
        if not item:
            return None
        if item["expires"] <= time.time():
            _LINKS.pop(token, None)
            return None
        if (item["owner"] is not None and user_id is not None
                and str(item["owner"]) != str(user_id)):
            return None
        return dict(item)


def make_download_link(path: str) -> str:
    """把 workspace 里的文件做成 72 小时有效的下载链接（返回 JSON 回执给模型）。"""
    raw = str(path or "").strip()
    if not raw:
        return json.dumps({"error": "要传文件路径（相对 workspace）"}, ensure_ascii=False)
    owner = current_owner()
    session = _session_key(current_session())
    try:
        # 路径按文件工具同一套线程身份解析；owner 只记录链接归属。
        full = safe_path(raw, session_id=session)
    except Exception as exc:                   # noqa: BLE001
        return json.dumps({"error": f"路径不合法：{exc}"}, ensure_ascii=False)
    if not _looks_inside(raw, full, session_id=session) or not os.path.isfile(full):
        return json.dumps({"error": "这个文件不存在（只能给 workspace 里的文件生成下载链接）"},
                          ensure_ascii=False)
    size = os.path.getsize(full)
    if size > 50 * 1024 * 1024:
        return json.dumps({"error": "文件超过 50MB，不方便走临时链接"}, ensure_ascii=False)

    root = os.path.realpath(sandbox.user_workspace(session_id=session))
    rel = os.path.relpath(full, root).replace(os.sep, "/")
    name = os.path.basename(full)
    token = secrets.token_hex(16)
    # 令牌绑定创建时的原路径、用户和会话；HTTP 回查没有线程身份时也只认这份记录。
    item = {"path": rel, "name": name, "owner": owner, "session": session,
            "expires": time.time() + TTL_SECONDS, "size": size}
    with _LOCK:
        _LINKS[token] = item
        _ORDER.append(token)
        while len(_ORDER) > MAX_ENTRIES:
            old = _ORDER.pop(0)
            _LINKS.pop(old, None)
    return json.dumps({
        "ok": True,
        "url": f"/d/{token}",
        "full_url": f"/d/{token}/{name}",
        "filename": name,
        "expires_in_minutes": TTL_SECONDS // 60,
        "note": ("下载链接 %d 分钟内有效、只有当前用户能打开，别把它当成长期地址；"
                 "把链接原样发给用户就行。" % (TTL_SECONDS // 60)),
    }, ensure_ascii=False)


def make_public_link(path: str) -> str:
    """把 workspace 里的音频/视频/图片/PDF 做成一条公网直链（不需要登录）。

    和 make_download_link 的区别：那条要登录态，只能给人点；这条是给**机器**拉的——
    典型用法是给视频生成那边当背景音乐地址（`bgm_url`）。
    """
    info, error = share.make(str(path or "").strip(), owner=current_owner())
    if not info:
        return json.dumps({"ok": False, "error": error}, ensure_ascii=False)
    return json.dumps({
        "ok": True,
        "url": info["url"],
        "filename": info["name"],
        "size_kb": info["size"] // 1024,
        "expires_in_hours": info["expires_in_hours"],
        "note": (f"公网直链，{info['expires_in_hours']} 小时内有效、谁拿到都能下载；"
                 "要当视频背景音乐就把这个 url 原样填进 generate_video 的 bgm_url。"
                 "别把它当长期地址发给用户。"),
    }, ensure_ascii=False)


def file_path(item):
    """给下载接口用：按链接 owner 解析真实绝对路径，不能依赖 Web 线程的 owner。"""
    owner = item.get("owner")
    session = _session_key(item.get("session", item.get("session_id")))
    try:
        # 记录的是相对会话根的路径；browser/ 在 safe_path 里有单独映射，先把
        # 会话根拼成绝对路径再校验，能同时正确回查浏览器文件和普通文件。
        root = sandbox.user_workspace(owner, session_id=session)
        full = safe_path(os.path.join(root, item["path"]), owner=owner, session_id=session)
    except (TypeError, ValueError):
        return ""
    if not _looks_inside(item["path"], full, owner=owner, session_id=session):
        return ""
    return full


SPECS = [
    {
        "type": "function",
        "function": {
            "name": "make_download_link",
            "description": (
                "把 workspace 里的文件做成一条有时效的下载链接发给用户（72 小时有效，只有当前用户能打开）。"
                "用户要「下载 / 保存 / 导出」某个你生成或改好的文件时用它；"
                "路径写相对 workspace 的相对路径（比如 notes/report.md）。"
                "返回里带 url，把它原样写进回答给用户即可。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "相对 workspace 的文件路径"},
                },
                "required": ["path"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "make_public_link",
            "description": (
                "把 workspace 里的**音频 / 视频 / 图片 / PDF** 做成一条公网直链（72 小时有效，"
                "不需要登录，任何机器都能直接下载）。\n"
                "主要用于「给视频配背景音乐」：用户上传音频后，先用它拿到直链，"
                "再把这个 url 填进 generate_video 的 bgm_url。\n"
                "给用户发文件下载请用 make_download_link（那条要登录才安全）；"
                "这条只给机器拉，别当长期地址发出去。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "相对 workspace 的文件路径（上传的音频在 uploads/ 下）"},
                },
                "required": ["path"],
            },
        },
    },
]
