"""/static 静态资源守卫：备份 / 隐藏 / 编辑器临时文件一律不发，正常资源和缓存头不变。

这些用例全部按 ASGI 协议真跑一遍（不依赖 TestClient / httpx）：
- 迷你 app 挂上真实的 `_GuardedStaticFiles`，目录里放**真实存在**的正常文件和备份文件，
  这样「被拦住」不会和「文件本来就不存在」混为一谈；
- 再拿线上那个 `app` 走一遍，确认挂载点换成了守卫版，备份路径 404、
  正常静态文件 200 且 Cache-Control 仍是 no-cache，其他公开接口不受影响。
"""
import asyncio
import importlib.util
import os
import sys
import types

import pytest
from fastapi import FastAPI


def _import_app():
    """只为 import 期扫清两个与本任务无关的环境缺口，运行行为一点不改：

    - app.py 顶层 `import websockets`（语音代理的 WS 用），测试环境没装时补个空模块；
    - `app.mount("/novnc", StaticFiles("/usr/share/novnc"))` 在目录不存在时 import
      期就抛 RuntimeError（本机没装 noVNC），这里让那一次存在性检查通过——测试
      不会请求 /novnc。
    """
    stubbed_ws = None
    if importlib.util.find_spec("websockets") is None:
        stubbed_ws = types.ModuleType("websockets")
        sys.modules["websockets"] = stubbed_ws
    real_isdir = os.path.isdir

    def _isdir(path):
        if str(path) == "/usr/share/novnc":
            return True
        return real_isdir(path)

    os.path.isdir = _isdir
    try:
        from deck.web import app as app_module     # noqa: F401
    finally:
        os.path.isdir = real_isdir
        if stubbed_ws is not None:                  # 别把桩留给别的测试
            sys.modules.pop("websockets", None)
    return app_module


web_app = _import_app()


# ---------------- ASGI 小工具 ----------------

def _http_scope(path):
    return {
        "type": "http",
        "asgi": {"version": "3.0", "spec_version": "2.3"},
        "http_version": "1.1",
        "method": "GET",
        "scheme": "http",
        "path": path,
        "raw_path": path.encode("utf-8"),
        "query_string": b"",
        "root_path": "",
        "headers": [(b"host", b"testserver")],
        "client": ("127.0.0.1", 51234),
        "server": ("testserver", 80),
    }


def _get(app, path):
    """按 ASGI 协议发一次 GET，返回 (状态码, 小写头字典, 响应体)。

    receive 的行为要和 httpx.ASGITransport 对齐：GET 没有 body，第一次给
    http.request（more_body=False），之后挂住，等响应整体发完才回 http.disconnect。
    一直重复返回 http.request 会让新版 Starlette 的中间件抛
    「Unexpected message received: http.request」并把测试挂死。

    这里不用 httpx 客户端，是为了让 /static/../app.js 这类路径原样到达 ASGI
    应用（客户端会把 .. 规范化掉，就测不到目录穿越了）。
    """
    messages = []

    async def run():
        response_complete = asyncio.Event()
        request_delivered = False

        async def receive():
            nonlocal request_delivered
            if request_delivered:
                await response_complete.wait()
                return {"type": "http.disconnect"}
            request_delivered = True
            return {"type": "http.request", "body": b"", "more_body": False}

        async def send(message):
            messages.append(message)
            if message["type"] == "http.response.body" and not message.get("more_body", False):
                response_complete.set()

        try:
            # 真挂住时宁可失败也别把 CI 卡死
            await asyncio.wait_for(app(_http_scope(path), receive, send), timeout=15)
        finally:
            response_complete.set()

    asyncio.run(run())
    start = next(m for m in messages if m["type"] == "http.response.start")
    body = b"".join(
        m.get("body", b"") for m in messages if m["type"] == "http.response.body"
    )
    headers = {
        key.decode("latin-1").lower(): value.decode("latin-1")
        for key, value in start.get("headers", [])
    }
    return start["status"], headers, body


def _static_mount(app):
    for route in app.routes:
        if getattr(route, "name", None) == "static" and hasattr(route, "app"):
            return route
    raise AssertionError("找不到 /static 挂载点")


# 备份 / 隐藏文件清单：都要真实写在磁盘上，没被拦住会 200 吐出 SECRET
_BACKUP_FILES = (
    "style.css.bak",
    "style.css.bak-20240101",
    "style.css.old",
    "style.css.old.1",
    "app.js~",
    "notes.txt.swp",
    "app.js.orig",
    "patch.rej",
    "unused.tmp",
    "Thumbs.db",
    ".env",
    ".git",
    ".hidden/x.js",
    "sub/app.js.bak",
    "#index.html#",
    "style.css%2Ebak",        # URL 解码之后才露出 .bak
)


@pytest.fixture
def static_app(tmp_path):
    """迷你 ASGI app：/static 指向一个既放正常资源、又放备份文件的临时目录。"""
    files = {
        "style.css": "body { color: pink; }",
        "app.js": "console.log(1);",
        "app-version.json": '{"version": "1.2.3"}',
        "sub/logo.svg": "<svg/>",
        "sub/app.js": "console.log(2);",
        "app/taffy-1.2.3.apk": "APKDATA",
    }
    for rel, text in files.items():
        target = tmp_path / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")
    for rel in _BACKUP_FILES:
        target = tmp_path / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("SECRET", encoding="utf-8")

    app = FastAPI()
    app.mount("/static", web_app._GuardedStaticFiles(directory=str(tmp_path)), name="static")
    return app


# ---------------- 真实 app 的挂载与集成 ----------------

def test_static挂载已换成守卫版():
    mount = _static_mount(web_app.app)
    assert isinstance(mount.app, web_app._GuardedStaticFiles)


def test_正常静态资源照常返回且缓存头不变():
    status, headers, body = _get(web_app.app, "/static/style.css")
    assert status == 200
    assert b":root" in body
    # no_stale_frontend 中间件统一给 /static/ 压 no-cache；按包含判断，不锁死
    # 成只有这一个值（中间件以后加了 no-store 之类也不该让守卫测试变红）
    assert "no-cache" in headers.get("cache-control", "")


def test_公开接口不受影响():
    status, headers, body = _get(web_app.app, "/api/ping")
    assert status == 200
    assert body == b'{"ok":true}'


@pytest.mark.parametrize("path", [
    "/static/style.css.bak",       # 线上根本不存在这些文件，同样按「不存在」回 404
    "/static/APP.JS.BAK",
    "/static/style.css~",
    "/static/index.html.old",
    "/static/.env",
    "/static/.git/config",
    "/static/app/index.js.swp",
    "/static/sub/../app.js",
])
def test_真实app上备份和隐藏路径返回404(path):
    status, _headers, body = _get(web_app.app, path)
    assert status == 404
    assert b"SECRET" not in body


def test_真实app上普通的不存在资源照旧404():
    status, _headers, body = _get(web_app.app, "/static/no-such-file.css")
    assert status == 404
    assert b"SECRET" not in body


# ---------------- 真实文件上的行为（拦住 ≠ 本来就不存在） ----------------

@pytest.mark.parametrize("path", [
    "/static/style.css.bak",
    "/static/style.css.BAK",                 # 大小写
    "/static/Style.Css.Bak-20240101",
    "/static/style.css.old",
    "/static/app.js~",
    "/static/notes.txt.swp",
    "/static/app.js.orig",
    "/static/patch.rej",
    "/static/unused.tmp",
    "/static/Thumbs.db",
    "/static/.env",
    "/static/.git",
    "/static/.hidden/x.js",                  # 嵌套的隐藏目录
    "/static/sub/app.js.bak",                # 嵌套的备份文件
    "/static/#index.html#",
    "/static/style.css%2Ebak",               # URL 编码（磁盘上就是这个文件名）
])
def test_磁盘上真实存在的备份和隐藏文件不发出去(static_app, path):
    status, _headers, body = _get(static_app, path)
    assert status == 404
    assert b"SECRET" not in body


@pytest.mark.parametrize("path,expected", [
    ("/static/style.css", b"body { color: pink; }"),
    ("/static/app.js", b"console.log(1);"),
    ("/static/sub/logo.svg", b"<svg/>"),
    ("/static/sub/app.js", b"console.log(2);"),
    ("/static/app-version.json", b'{"version": "1.2.3"}'),
    ("/static/app/taffy-1.2.3.apk", b"APKDATA"),   # APK 下载是正常资源，别误伤
])
def test_正常资源仍有200(static_app, path, expected):
    status, _headers, body = _get(static_app, path)
    assert status == 200
    assert body == expected


# ---------------- 判定函数本身：解码 / 大小写 / 嵌套 ----------------

@pytest.mark.parametrize("path", [
    "/static/style.css%2ebak",
    "/static/style.css%2Ebak",
    "/static/style.css%252ebak",             # 二次编码
    "/static/style.css%25252ebak",           # 三次编码
    "/static/app.js%7e",                     # ~
    "/static/%2eenv",
    "/static/.git%2fconfig",
    "/static/sub%2Fapp.js.bak",
    "/static/app.js.bak%00.txt",
    "/static/style.css.bak%20",              # 结尾空格：Windows 会当同一个文件
    "/static/Thumbs.db.",
    "/static/APP.JS.OLD",
    "/static/.hidden/x.js",
    "/static/sub/app.js.bak",
    "/static/../app.py",
    "/static/sub/..",
])
def test_备份和隐藏路径判定为禁止(path):
    assert web_app._static_path_forbidden(path) is True


@pytest.mark.parametrize("path", [
    "/static/style.css",
    "/static/app.js",
    "/static/admin.html",
    "/static/videos.js",
    "/static/app-version.json",
    "/static/app/taffy-1.2.3.apk",
    "/static/sub/logo.svg",
    "/static/style.css.map",
    "/static/old.js",              # 名字里有 old，但不是 .old 备份
    "/static/folders.css",         # "folders" 里含 old，同样不该误伤
    "/static/backup.js",           # backup 前缀不是 .bak 备份
    "/static/",
    "",
])
def test_正常路径不误伤(path):
    assert web_app._static_path_forbidden(path) is False
