"""后台「执行与联网权限」的浏览器验收（无头 Chromium，本机假域名 + 真实策略接口）。

和 ``tests/test_memory_ui.py`` 同一套做法：

- 页面是仓库里真实的 ``admin.html`` / ``admin.js`` / ``style.css``，全部从磁盘读；
- 只把 ``GET/PATCH /api/admin/execution-policy`` 转给真实 ASGI app（真实临时库、真实
  管理员登录 token），其余后台接口给合成值，避免跑模型 / 扫知识库 / 真出外网；
- token 只在测试进程里当 cookie 转发，页面、浏览器 cookie 和控制台里都看不到它；
- 覆盖：390px 手机打开用户管理 → 改普通用户默认 → 加个人覆盖 → 恢复继承，
  检查提交的 PATCH 体与实际解析值、普通用户不出现越权选项、无页面异常；
  另验桌面宽屏不横向溢出、管理员个人设置能看到扩展联网 / 远端写选项。
"""
import asyncio
import concurrent.futures
import importlib.util
import json
import mimetypes
import os
import sys
import types
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import urlsplit

import pytest

pytest.importorskip(
    "playwright.sync_api", reason="浏览器验收需要已安装 playwright 和 Chromium"
)

from playwright.sync_api import expect, sync_playwright  # noqa: E402

from deck import auth, db, execution_policy  # noqa: E402

REPO_ROOT = Path(__file__).resolve().parents[1]
STATIC_DIR = (REPO_ROOT / "deck" / "web" / "static").resolve()
ADMIN_HTML = STATIC_DIR / "admin.html"
FAKE_ORIGIN = "http://admin.test"
POLICY_PATH = "/api/admin/execution-policy"
MOBILE_VIEWPORT = {"width": 390, "height": 740}
DESKTOP_VIEWPORT = {"width": 1280, "height": 900}


# ---------------- 现网 app（只为把策略接口真跑一遍） ----------------

def _import_app():
    """只为 import 期补齐 websockets / noVNC 两个与本任务无关的环境缺口。"""
    stubbed_ws = None
    if importlib.util.find_spec("websockets") is None:
        stubbed_ws = types.ModuleType("websockets")
        sys.modules["websockets"] = stubbed_ws
    real_isdir = os.path.isdir

    def _isdir(path):
        return True if str(path) == "/usr/share/novnc" else real_isdir(path)

    os.path.isdir = _isdir
    try:
        from deck.web import app as app_module
    finally:
        os.path.isdir = real_isdir
        if stubbed_ws is not None:
            sys.modules.pop("websockets", None)
    return app_module


web_app = _import_app()


def _asgi_call(method, path, cookie="", body=b""):
    """按 ASGI 协议真跑一次请求，返回 (状态码, 响应体 bytes)。"""
    raw_path, _, query = path.partition("?")
    header_items = [(b"host", b"testserver")]
    if cookie:
        header_items.append((b"cookie", f"{auth.COOKIE_NAME}={cookie}".encode("latin-1")))
    if body:
        header_items.append((b"content-length", str(len(body)).encode("latin-1")))
        header_items.append((b"content-type", b"application/json"))
    scope = {
        "type": "http",
        "asgi": {"version": "3.0", "spec_version": "2.3"},
        "http_version": "1.1",
        "method": method,
        "scheme": "http",
        "path": raw_path,
        "raw_path": raw_path.encode("utf-8"),
        "query_string": query.encode("utf-8"),
        "root_path": "",
        "headers": header_items,
        "client": ("127.0.0.1", 51234),
        "server": ("testserver", 80),
    }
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
            return {"type": "http.request", "body": body, "more_body": False}

        async def send(message):
            messages.append(message)
            if message["type"] == "http.response.body" and not message.get("more_body", False):
                response_complete.set()

        try:
            await asyncio.wait_for(web_app.app(scope, receive, send), timeout=15)
        finally:
            response_complete.set()

    asyncio.run(run())
    start = next(m for m in messages if m["type"] == "http.response.start")
    payload = b"".join(
        m.get("body", b"") for m in messages if m["type"] == "http.response.body"
    )
    return start["status"], payload


# ---------------- 真实临时库 + 真账号 ----------------

@pytest.fixture(autouse=True)
def fresh_db(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "DB_PATH", str(tmp_path / "execution-browser.db"))
    monkeypatch.setattr(db, "_ready", False)
    monkeypatch.setattr(auth, "hash_password", lambda password: "test$" + password)
    db.init()
    yield
    monkeypatch.setattr(db, "_ready", False)


@pytest.fixture()
def backend():
    """后台管理员 + 两个普通账号；token 只留在 Python 侧。"""
    admin, err = auth.create_user("后台管理员", "password123", is_admin=True)
    assert not err, err
    normal, err = auth.create_user("普通乙", "password123")
    assert not err, err
    other, err = auth.create_user("普通丙", "password123")
    assert not err, err
    return SimpleNamespace(
        admin=admin,
        normal=normal,
        other=other,
        token=auth.issue_token(admin["id"]),
    )


@pytest.fixture(scope="module")
def browser():
    with sync_playwright() as pw:
        instance = pw.chromium.launch(
            headless=True,
            args=["--no-sandbox", "--disable-dev-shm-usage"],
        )
        try:
            yield instance
        finally:
            instance.close()


# ---------------- 假域名：真实静态文件 + 合成后台接口 + 真实策略接口 ----------------

_STATE = {
    "model": "test-model",
    "vision_model": "test-vision",
    "translate_model": "",
    "model_history": [],
    "chat_key_source": "env",
    "vision_key_source": "env",
    "chat_base_url": "http://127.0.0.1:1/v1",
    "vision_base_url": "http://127.0.0.1:1/v1",
    "chat_base_source": "env",
    "vision_base_source": "env",
    "premium_base_url": "",
    "premium_key_set": False,
    "video_base_url": "",
    "video_token_set": False,
    "video_token_source": "env",
    "video_ready": False,
    "translate_base_url": "",
    "translate_base_source": "chat",
    "translate_key_source": "chat",
    "embed_model": "",
    "embed_base_url": "",
    "embed_key_source": "env",
    "embed_base_source": "env",
    "embed_switch": False,
    "embed_on": False,
    "embed_dim": 1024,
    "embed_max_tokens": 0,
    "embed_effective": {
        "backend": "remote",
        "active": False,
        "switch": False,
        "selected": "remote",
        "editable": True,
        "local_available": False,
        "preference": "remote",
        "model": "",
        "base_url": "",
        "dimension": 1024,
        "fingerprint": "",
        "key_source": "env",
        "source": "env",
        "local": {"available": False, "model": "", "base_url": "",
                  "dimension": 1024, "fingerprint": ""},
        "remote": {"active": False, "model": "", "base_url": "",
                   "dimension": 1024, "fingerprint": "",
                   "key_source": "env", "source": "env"},
    },
    "memory": {},
    "kb": {},
    "context_limit": 65536,
    "context_compress_at": 0.8,
    "update_remote": "gitee",
    "update_remotes": ["gitee", "github"],
}


def _user_row(user, now=1766000000.0):
    return {
        "id": user["id"],
        "name": user["name"],
        "invite_code": user["invite_code"],
        "invited_by": user.get("invited_by") or "",
        "created_at": now,
        "is_admin": bool(user.get("is_admin")),
        "disabled": False,
        "ban_until": 0.0,
        "note": "",
        "last_login": now,
        "last_active": now,
        "last_ip": "",
        "ip_location": "本机",
        "banned": False,
        "sessions": 0,
    }


class AdminHarness:
    """把假域名上的请求接住：静态文件走磁盘，策略接口走真实 ASGI，其余给合成值。"""

    def __init__(self, backend):
        self.backend = backend
        self.policy_requests = []     # [{"method": ..., "body": ...}]
        self.offsite_requests = []    # 任何非假域名的请求都记下来（必须是空的）
        self._pool = concurrent.futures.ThreadPoolExecutor(max_workers=1)

    def close(self):
        self._pool.shutdown(wait=False)

    # ---- 真实策略接口 ----

    def _policy(self, method, body):
        future = self._pool.submit(
            _asgi_call, method, POLICY_PATH, self.backend.token, body
        )
        status, raw = future.result(timeout=20)
        data = json.loads(raw.decode("utf-8")) if raw else None
        return status, data

    # ---- 合成值 ----

    def _users_payload(self):
        rows = [
            _user_row(self.backend.admin),
            _user_row(self.backend.normal),
            _user_row(self.backend.other),
        ]
        return {
            "users": rows,
            "me": self.backend.admin["id"],
            "total": len(rows),
            "page": 1,
            "size": 10,
            "pages": 1,
        }

    # ---- 路由 ----

    def handle(self, route):
        request = route.request
        parsed = urlsplit(request.url)
        if parsed.netloc != "admin.test":
            self.offsite_requests.append(request.url)
            route.fulfill(status=404, body=b"")
            return
        path = parsed.path
        if path in ("/admin", "/admin/"):
            self._file(route, ADMIN_HTML)
            return
        if path.startswith("/static/"):
            target = (STATIC_DIR / path[len("/static/"):]).resolve()
            if not target.is_relative_to(STATIC_DIR) or not target.is_file():
                route.fulfill(status=404, body=b"")
                return
            self._file(route, target)
            return
        if path == POLICY_PATH:
            # token 只在进程内当 cookie 转发：浏览器自己不带登录态
            if request.headers.get("cookie"):
                route.fulfill(status=400, body=b"unexpected cookie")
                return
            method = request.method
            raw_body = (request.post_data or "").encode("utf-8")
            if method != "GET":
                try:
                    parsed_body = json.loads(raw_body.decode("utf-8"))
                except (UnicodeDecodeError, ValueError):
                    parsed_body = None
                self.policy_requests.append({"method": method, "body": parsed_body})
            try:
                status, data = self._policy(method, raw_body if method != "GET" else b"")
            except Exception as exc:                 # noqa: BLE001
                route.fulfill(
                    status=500,
                    content_type="application/json",
                    body=json.dumps({"detail": type(exc).__name__}).encode("utf-8"),
                )
                return
            self._json(route, status, data)
            return
        if path == "/api/admin/state":
            self._json(route, 200, _STATE)
            return
        if path == "/api/admin/capabilities":
            self._json(route, 200, {"capabilities": {}, "notes": {}})
            return
        if path == "/api/admin/users":
            self._json(route, 200, self._users_payload())
            return
        if path == "/api/admin/issues":
            self._json(route, 200, {
                "counts": {"pending": 0, "accepted": 0, "rejected": 0},
                "issues": [],
            })
            return
        if path == "/api/persona":
            self._json(route, 200, {"name": "测试助手", "theme": "", "avatar": ""})
            return
        if path.startswith("/api/"):
            self._json(route, 200, {})
            return
        if path == "/login":
            route.fulfill(
                status=200,
                content_type="text/html; charset=utf-8",
                body=b"<!doctype html><title>login</title><p>login</p>",
            )
            return
        route.fulfill(status=404, body=b"not found")

    # ---- 工具 ----

    def _file(self, route, target):
        content_type = mimetypes.guess_type(target.name)[0] or "application/octet-stream"
        if content_type.startswith("text/") or content_type.endswith("javascript"):
            content_type += "; charset=utf-8"
        route.fulfill(
            status=200,
            headers={"Content-Type": content_type, "Cache-Control": "no-store"},
            body=target.read_bytes(),
        )

    def _json(self, route, status, data):
        route.fulfill(
            status=status,
            content_type="application/json; charset=utf-8",
            body=json.dumps(data, ensure_ascii=False).encode("utf-8"),
        )

    def last_patch(self):
        patches = [item for item in self.policy_requests if item["method"] == "PATCH"]
        assert patches, "页面没有发出 PATCH"
        return patches[-1]["body"]


def _open(browser, backend, viewport, mobile=False):
    context = browser.new_context(
        viewport=viewport,
        locale="zh-CN",
        is_mobile=mobile,
        has_touch=mobile,
    )
    harness = AdminHarness(backend)
    context.route("**/*", harness.handle)
    page = context.new_page()
    errors = []
    page.on("pageerror", lambda exc: errors.append(str(exc)))
    page.goto(FAKE_ORIGIN + "/admin#/users", wait_until="domcontentloaded")
    try:
        expect(page.locator("#user-rows tr")).to_have_count(3, timeout=10000)
    except Exception:
        context.close()
        harness.close()
        raise
    return context, harness, page, errors


# ---------------- 390px 手机：角色默认 → 个人覆盖 → 恢复继承 ----------------

def test_手机390下角色默认与个人覆盖和恢复继承(browser, backend):
    context, harness, page, errors = _open(
        browser, backend, MOBILE_VIEWPORT, mobile=True
    )
    try:
        # 折叠区默认收起，展开后读到真实快照
        expect(page.locator("#exec-policy-body")).to_be_hidden()
        page.click("#exec-policy-toggle")
        expect(page.locator("#exec-policy-body")).to_be_visible()
        expect(page.locator("#ep-user-network")).to_have_value("basic")

        # 普通用户默认不提供越权选项
        assert page.locator("#ep-user-network option").all_text_contents() == [
            "关闭", "基础域名",
        ]

        # 改普通用户默认：断网 + 禁止运行代码；没动过的 git_local 不能带上
        page.select_option("#ep-user-network", "off")
        page.uncheck("#ep-user-run-code")
        page.click("#ep-save-global")
        expect(page.locator("#ep-global-msg")).to_contain_text("已保存")
        assert harness.last_patch() == {
            "role_defaults": {"user": {"run_code": False, "network": "off"}},
        }
        policy = execution_policy.resolve_policy(backend.normal["id"])
        assert policy.network == "off" and policy.run_code is False

        # 普通用户的个人设置：只有基础三项，没有扩展联网 / 远端写
        normal_row = page.locator("#user-rows tr", has_text="普通乙")
        normal_row.locator("button[data-user-policy-id]").click()
        expect(page.locator("#user-policy-modal")).to_be_visible()
        expect(page.locator("#user-policy-body select")).to_have_count(3)
        body_text = page.locator("#user-policy-body").inner_text()
        assert "远端写" not in body_text
        assert "扩展" not in body_text
        assert page.locator("#user-policy-body option[value='extended']").count() == 0
        expect(page.locator("#user-policy-inherit")).to_contain_text("继承")

        # 加个人覆盖：禁止本地 Git（角色默认允许，能区分继承与覆盖）
        page.locator("select[data-ep-field='git_local']").select_option("deny")
        page.click("#user-policy-save")
        expect(page.locator("#user-policy-modal")).to_be_hidden()
        assert harness.last_patch() == {
            "user_id": backend.normal["id"],
            "override": {"git_local": False},
        }
        assert execution_policy.resolve_policy(backend.normal["id"]).git_local is False

        # 重开：显示继承值、原覆盖值，恢复继承只提交这一项 null
        normal_row.locator("button[data-user-policy-id]").click()
        expect(page.locator("#user-policy-modal")).to_be_visible()
        expect(page.locator("select[data-ep-field='git_local']")).to_have_value("deny")
        expect(page.locator("select[data-ep-field='run_code']")).to_have_value("inherit")
        page.locator(
            ".ep-field:has(select[data-ep-field='git_local']) button.user-op"
        ).click()
        page.click("#user-policy-save")
        expect(page.locator("#user-policy-modal")).to_be_hidden()
        assert harness.last_patch() == {
            "user_id": backend.normal["id"],
            "override": {"git_local": None},
        }
        restored = execution_policy.resolve_policy(backend.normal["id"])
        assert restored.git_local is True
        assert execution_policy.admin_get(backend.admin["id"])["overrides"] == []

        # 刷新后仍是服务端真实值（不是页面内存）
        page.reload(wait_until="domcontentloaded")
        expect(page.locator("#user-rows tr")).to_have_count(3, timeout=10000)
        page.click("#exec-policy-toggle")
        expect(page.locator("#ep-user-network")).to_have_value("off")

        # 手机 390px 不横向溢出；没有页面异常、没有外部请求、页面里没有 token
        assert page.evaluate(
            "() => document.documentElement.scrollWidth <= window.innerWidth + 1"
        )
        assert errors == []
        assert harness.offsite_requests == []
        assert backend.token not in page.content()
    finally:
        context.close()
        harness.close()


# ---------------- 桌面宽屏：布局与管理员选项 ----------------

def test_桌面宽屏布局与管理员个人设置(browser, backend):
    context, harness, page, errors = _open(browser, backend, DESKTOP_VIEWPORT)
    try:
        page.click("#exec-policy-toggle")
        expect(page.locator("#exec-policy-body")).to_be_visible()
        expect(page.locator("#ep-user-network")).to_have_value("basic")
        assert page.evaluate(
            "() => document.documentElement.scrollWidth <= window.innerWidth + 1"
        )

        # 管理员自己的个人设置里能看到扩展联网 / 远端写，并且明确提示仍需审批
        admin_row = page.locator("#user-rows tr", has_text="后台管理员")
        admin_row.locator("button[data-user-policy-id]").click()
        expect(page.locator("#user-policy-modal")).to_be_visible()
        expect(page.locator("#user-policy-body select")).to_have_count(4)
        expect(
            page.locator("#user-policy-body option[value='extended']")
        ).to_have_count(1)
        expect(
            page.locator("select[data-ep-field='git_remote_write']")
        ).to_be_visible()
        assert "审批" in page.locator("#user-policy-body").inner_text()

        page.click("#user-policy-close")
        expect(page.locator("#user-policy-modal")).to_be_hidden()
        assert errors == []
        assert harness.offsite_requests == []
        assert backend.token not in page.content()
    finally:
        context.close()
        harness.close()
