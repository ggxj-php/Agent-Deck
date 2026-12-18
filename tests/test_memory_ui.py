"""手机端「我的记忆」真实浏览器回归（无头 Chromium + 本机假后端）。

用 Playwright 打开仓库里真实的 deck/web/static/index.html（假域名
http://memory.test）：页面资源全部从磁盘读，/api/* 全部由测试里的 FakeDeck
拦截，所以既不访问线上、也不起端口、不加装任何东西。

覆盖计划 Task 3 的验收点：侧栏入口在「我的视频」之后且资源带版本参数；默认关闭；
开启后按服务端快照刷新；写请求带 X-Memory-Action: 1；重复点击只写一次；失败有
提示且可重试；关停时可查看/删除/清空但不能编辑；编辑、删除、清空都有二次确认；
列表文本按纯文本渲染（不执行 HTML）；Esc 能关弹窗；360px 不横向溢出；换账号后
重新打开不残留旧内容；写请求带回当前打开 GET 响应头里的 X-Memory-Scope，换账号
后旧窗口拿旧 scope 写会被 412 拒绝并清掉旧内容关弹窗；切后台 / 卸载时清空并关闭；
旧代次迟到的 412 不能误关新弹窗；原生 confirm 引起的失焦不会打断正常编辑；
memory.css 作用域只落在弹窗和侧栏入口上。
"""
import json
import mimetypes
import re
from pathlib import Path
from urllib.parse import urlsplit

import pytest

pytest.importorskip("playwright.sync_api", reason="浏览器回归需要已安装 playwright 和 Chromium")

from playwright.sync_api import expect, sync_playwright  # noqa: E402

REPO_ROOT = Path(__file__).resolve().parents[1]
STATIC_DIR = (REPO_ROOT / "deck" / "web" / "static").resolve()
INDEX_HTML = STATIC_DIR / "index.html"
FAKE_ORIGIN = "http://memory.test"
MEMORY_PATH = re.compile(r"^/api/memory(?:/\d+)?$")
VIEWPORT = {"width": 360, "height": 740}


class FakeDeck:
    """一个 route 同时当静态文件服务 + /api/memory 假后端。

    只记录记忆接口的请求，页面本身（app.js）启动时那些 /api/* 一律回 {}，
    它们跟本面板无关，也不去猜它们的数据结构。
    """

    def __init__(self):
        self.enabled = False
        self.revision = 0
        self.items = []            # [{"id": int, "text": str}]
        self.auto_save = []        # 开启时「服务端自动记下」的文本，验证成功刷新
        self.requests = []         # 记忆接口的请求：方法 / 路径 / 请求头 / JSON 体
        self.fail_next = set()     # 命中一次的 "METHOD path" 返回 500，验证可重试
        self.fail_next_status = 500
        self.hold = set()          # 命中时先扣住不响应，验证旧代次响应迟到的情况
        self.held = []             # 扣住的 route，由用例稍后自己 fulfill
        # 登录会话的 scope：GET 时随响应头下发，写请求必须原样带回，换了账号就变
        self.session_scope = "scope-session-a"

    # ---------- 路由 ----------

    def handle(self, route):
        path = urlsplit(route.request.url).path
        if path.startswith("/api/"):
            self._api(route, path)
        else:
            self._asset(route, path)

    def _asset(self, route, path):
        if path in ("", "/", "/index.html"):
            target = INDEX_HTML
        elif path == "/login":
            # app.js 对 401 会全局 location.replace('/login')，这里给个够用的登录页
            route.fulfill(
                status=200,
                content_type="text/html; charset=utf-8",
                body="<!doctype html><title>登录</title><p id='login'>请登录</p>",
            )
            return
        elif path.startswith("/static/"):
            target = (STATIC_DIR / path[len("/static/"):]).resolve()
            if not target.is_relative_to(STATIC_DIR):
                route.fulfill(status=404, body="not found")
                return
        else:
            route.fulfill(status=404, body="not found")
            return
        try:
            body = target.read_bytes()
        except OSError:
            route.fulfill(status=404, body="not found")
            return
        content_type = mimetypes.guess_type(target.name)[0] or "application/octet-stream"
        if content_type.startswith("text/") or content_type.endswith("javascript"):
            content_type += "; charset=utf-8"
        route.fulfill(status=200, headers={"Content-Type": content_type}, body=body)

    def _api(self, route, path):
        if not MEMORY_PATH.match(path):
            route.fulfill(status=200, content_type="application/json", body="{}")
            return
        request = route.request
        method = request.method
        body = None
        if request.post_data:
            try:
                body = json.loads(request.post_data)
            except ValueError:
                body = None
        record = {
            "method": method,
            "path": path,
            "action": request.headers.get("x-memory-action", ""),
            "scope": request.headers.get("x-memory-scope", ""),
            "body": body,
            "status": None,
        }
        self.requests.append(record)
        key = method + " " + path
        if key in self.fail_next:
            self.fail_next.discard(key)
            record["status"] = self.fail_next_status
            route.fulfill(
                status=self.fail_next_status,
                content_type="application/json",
                body=json.dumps({"detail": "服务器开小差了"}),
            )
            return
        if key in self.hold:
            self.held.append(route)
            return
        if method != "GET" and request.headers.get("x-memory-scope", "") != self.session_scope:
            # 登录会话已经变了（换账号 / 旧标签页）：旧 scope 的写一律 412，数据不动
            record["status"] = 412
            route.fulfill(
                status=412,
                content_type="application/json",
                body=json.dumps({"detail": "登录会话已变化，请重新打开"}),
            )
            return
        self._mutate(method, path, body)
        record["status"] = 200
        route.fulfill(
            status=200,
            headers={
                "Content-Type": "application/json",
                "X-Memory-Scope": self.session_scope,
            },
            body=json.dumps(self.snapshot(), ensure_ascii=False),
        )

    def _mutate(self, method, path, body):
        if method == "PUT":
            self.enabled = bool(body and body.get("enabled"))
            self.revision += 1
            if self.enabled:
                for text in self.auto_save:
                    if not any(item["text"] == text for item in self.items):
                        self.items.append({"id": self._next_id(), "text": text})
                self.auto_save = []
        elif method == "PATCH":
            item_id = int(path.rsplit("/", 1)[1])
            for item in self.items:
                if item["id"] == item_id and body:
                    item["text"] = str(body.get("text", ""))
            self.revision += 1
        elif method != "DELETE":
            return                        # GET 只读快照，不能动数据
        elif path == "/api/memory":       # DELETE 清空
            self.items = []
            self.revision += 1
        else:                             # DELETE 单条
            item_id = int(path.rsplit("/", 1)[1])
            self.items = [item for item in self.items if item["id"] != item_id]
            self.revision += 1

    def _next_id(self):
        return max((item["id"] for item in self.items), default=0) + 1

    def snapshot(self):
        return {
            "enabled": self.enabled,
            "revision": self.revision,
            "items": [{"id": item["id"], "text": item["text"]} for item in self.items],
        }

    def calls(self, method):
        return [call for call in self.requests if call["method"] == method]


# ---------- fixtures ----------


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


@pytest.fixture()
def deck(browser):
    """打开真实聊天页（360px 手机宽度），返回 (page, FakeDeck)。"""
    context = browser.new_context(viewport=VIEWPORT, locale="zh-CN")
    page = context.new_page()
    fake = FakeDeck()
    page.route(re.compile(r".*"), fake.handle)
    page.goto(FAKE_ORIGIN + "/", wait_until="domcontentloaded")
    # 等 app.js 的首屏流程在假后端上收尾（它会去 focus 输入框），免得稍后抢焦点。
    page.wait_for_function(
        "() => document.getElementById('status').textContent !== '在线喵'",
        timeout=5000,
    )
    try:
        yield page, fake
    finally:
        context.close()


# ---------- 小工具 ----------


def _open_memory(page):
    """从手机端侧栏入口打开「我的记忆」，等首次快照加载完。"""
    sidebar_open = page.evaluate(
        "() => document.getElementById('sidebar').classList.contains('open')"
    )
    if not sidebar_open:
        page.click("#side-toggle")
    page.click("#side-memory")
    expect(page.locator("#memory-dialog")).to_be_visible()
    page.wait_for_selector("#memory-dialog[data-state='ready']", timeout=5000)
    return page.locator("#memory-dialog")


def _accept_dialogs(page):
    """自动接受二次确认，并把确认文案记下来。"""
    messages = []

    def on_dialog(dialog):
        messages.append(dialog.message)
        dialog.accept()

    page.on("dialog", on_dialog)
    return messages


# ---------- 用例 ----------


def test_sidebar_entry_after_videos_and_versioned_assets(deck):
    page, _ = deck
    order = page.evaluate(
        "() => [...document.querySelectorAll('#sidebar > a, #sidebar > button')]"
        ".map((node) => node.id)"
    )
    assert "side-videos" in order and "side-memory" in order
    assert order.index("side-memory") == order.index("side-videos") + 1
    assert "我的记忆" in page.inner_text("#side-memory")

    assets = page.evaluate(
        "() => [...document.querySelectorAll('script[src], link[rel=\"stylesheet\"]')]"
        ".map((node) => node.getAttribute('src') || node.getAttribute('href'))"
        ".filter((url) => /memory\\.(js|css)/.test(url))"
    )
    kinds = {url.rsplit("/", 1)[-1].split("?")[0] for url in assets}
    assert kinds == {"memory.js", "memory.css"}
    assert all("?v=" in url for url in assets), assets


def test_open_uses_native_dialog_and_explains_data_use(deck):
    page, fake = deck
    _open_memory(page)
    assert page.evaluate("() => document.getElementById('memory-dialog').tagName") == "DIALOG"

    hint = page.inner_text("#memory-hint")
    for needle in ("自动", "160", "200", "向量", "关闭后", "保留", "不再用于对话", "清空"):
        assert needle in hint, (needle, hint)

    # 默认关闭，且只 GET 了一次快照
    expect(page.locator("#memory-toggle")).to_have_attribute("aria-checked", "false")
    assert page.inner_text("#memory-toggle-text") == "已关闭"
    expect(page.locator("#memory-empty")).to_be_visible()
    assert [call["path"] for call in fake.calls("GET")] == ["/api/memory"]
    assert fake.calls("PUT") + fake.calls("PATCH") + fake.calls("DELETE") == []


def test_toggle_on_sends_action_header_and_renders_snapshot(deck):
    page, fake = deck
    fake.auto_save = ["我喜欢喝冰美式"]
    _open_memory(page)

    page.click("#memory-toggle")
    expect(page.locator("#memory-toggle")).to_have_attribute("aria-checked", "true")
    expect(page.locator("#memory-list")).to_contain_text("我喜欢喝冰美式")

    puts = fake.calls("PUT")
    assert len(puts) == 1
    assert puts[0]["action"] == "1"
    assert puts[0]["body"] == {"enabled": True}
    # 开关成功之后用服务端返回的快照刷新了列表和计数
    assert "1 / 200" in page.inner_text("#memory-count")
    assert "已开启" in page.inner_text("#memory-toggle-text")


def test_toggle_failure_is_reported_and_retry_succeeds(deck):
    page, fake = deck
    fake.fail_next = {"PUT /api/memory"}
    _open_memory(page)

    page.click("#memory-toggle")
    status = page.locator("#memory-status")
    expect(status).to_be_visible()
    expect(status).to_contain_text("重试")
    # 失败不假装成功：开关还是关着
    expect(page.locator("#memory-toggle")).to_have_attribute("aria-checked", "false")

    page.click("#memory-toggle")
    expect(page.locator("#memory-toggle")).to_have_attribute("aria-checked", "true")
    assert len(fake.calls("PUT")) == 2


def test_duplicate_toggle_clicks_send_only_one_write(deck):
    page, fake = deck
    _open_memory(page)
    page.evaluate(
        "() => { const btn = document.getElementById('memory-toggle'); btn.click(); btn.click(); }"
    )
    expect(page.locator("#memory-status")).to_contain_text("已开启")
    assert len(fake.calls("PUT")) == 1


def test_disabled_memories_view_delete_but_not_edit(deck):
    page, fake = deck
    fake.enabled = False
    fake.items = [{"id": 3, "text": "猫叫糯米"}, {"id": 4, "text": "周末去跑步"}]
    _open_memory(page)

    expect(page.locator("#memory-toggle")).to_have_attribute("aria-checked", "false")
    assert page.get_by_role("button", name="编辑").count() == 0
    assert page.get_by_role("button", name="删除").count() == 2
    expect(page.get_by_role("button", name="清空全部")).to_be_enabled()

    dialogs = _accept_dialogs(page)
    page.get_by_role("button", name="删除").first.click()
    expect(page.locator("#memory-list")).to_contain_text("周末去跑步")
    expect(page.locator("#memory-list")).not_to_contain_text("猫叫糯米")
    assert dialogs and "删除" in dialogs[0]

    deletes = fake.calls("DELETE")
    assert [call["path"] for call in deletes] == ["/api/memory/3"]
    assert deletes[0]["action"] == "1"


def test_edit_asks_confirmation_and_sends_patch(deck):
    page, fake = deck
    fake.enabled = True
    fake.items = [{"id": 5, "text": "喜欢猫"}]
    _open_memory(page)

    page.get_by_role("button", name="编辑").click()
    editor = page.locator("#memory-list textarea")
    expect(editor).to_be_visible()
    assert editor.get_attribute("maxlength") == "160"
    editor.fill("喜欢在下午写代码")

    dialogs = _accept_dialogs(page)
    page.get_by_role("button", name="保存").click()
    expect(page.locator("#memory-list")).to_contain_text("喜欢在下午写代码")
    expect(page.locator("#memory-list textarea")).to_have_count(0)
    assert dialogs and "保存" in dialogs[0]

    patches = fake.calls("PATCH")
    assert len(patches) == 1
    assert patches[0]["action"] == "1"
    assert patches[0]["body"] == {"text": "喜欢在下午写代码"}


def test_delete_and_clear_use_distinct_confirmations(deck):
    page, fake = deck
    fake.enabled = True
    fake.items = [{"id": 7, "text": "偏好一"}, {"id": 8, "text": "偏好二"}]
    _open_memory(page)

    dialogs = _accept_dialogs(page)
    page.get_by_role("button", name="删除").first.click()
    expect(page.locator("#memory-list")).to_contain_text("偏好二")
    expect(page.locator("#memory-list")).not_to_contain_text("偏好一")

    page.get_by_role("button", name="清空全部").click()
    expect(page.locator("#memory-empty")).to_be_visible()
    expect(page.locator("#memory-clear")).to_be_hidden()

    deletes = fake.calls("DELETE")
    assert [call["path"] for call in deletes] == ["/api/memory/7", "/api/memory"]
    assert all(call["action"] == "1" for call in deletes)
    assert len(dialogs) == 2
    assert "删除" in dialogs[0] and "清空" in dialogs[1]
    # 清空不动开关
    assert fake.enabled is True
    expect(page.locator("#memory-toggle")).to_have_attribute("aria-checked", "true")


def test_text_is_escaped_and_escape_key_closes_dialog(deck):
    page, fake = deck
    fake.enabled = True
    fake.items = [{
        "id": 9,
        "text": '<img src=x onerror="window.__memoryPwned=1">喜欢猫',
    }]
    _open_memory(page)

    expect(page.locator("#memory-list")).to_contain_text("<img")
    assert page.locator("#memory-list img").count() == 0
    assert page.evaluate("() => window.__memoryPwned") is None

    # 键盘可用：打开后焦点落在弹窗里，Esc 能关
    assert page.evaluate(
        "() => document.getElementById('memory-dialog').contains(document.activeElement)"
    )
    page.keyboard.press("Escape")
    expect(page.locator("#memory-dialog")).to_be_hidden()


def test_account_switch_reopen_has_no_stale_items(deck):
    page, fake = deck
    fake.enabled = True
    fake.items = [{"id": 11, "text": "甲账号的偏好"}]
    _open_memory(page)
    expect(page.locator("#memory-list")).to_contain_text("甲账号的偏好")

    page.keyboard.press("Escape")
    expect(page.locator("#memory-dialog")).to_be_hidden()

    # 不刷新页面，直接换成另一个账号的服务端数据再打开
    fake.enabled = False
    fake.items = [{"id": 21, "text": "乙账号的事实"}]
    fake.session_scope = "scope-session-b"
    _open_memory(page)
    expect(page.locator("#memory-list")).to_contain_text("乙账号的事实")
    assert "甲账号的偏好" not in page.inner_text("#memory-list")
    assert len(fake.calls("GET")) == 2


def test_writes_carry_scope_from_current_open(deck):
    """写入必须带本次打开 GET 响应头里的 X-Memory-Scope（服务端据此绑定登录会话）。"""
    page, fake = deck
    fake.enabled = True
    fake.items = [{"id": 3, "text": "猫叫糯米"}]
    _open_memory(page)

    dialogs = _accept_dialogs(page)
    page.get_by_role("button", name="删除").first.click()
    expect(page.locator("#memory-list")).not_to_contain_text("猫叫糯米")

    writes = [call for call in fake.requests if call["method"] != "GET"]
    assert writes, fake.requests
    assert all(call["scope"] == fake.session_scope for call in writes)
    assert all(call["action"] == "1" for call in writes)
    assert len(dialogs) == 1


def test_stale_scope_write_after_account_switch_is_rejected(deck):
    """甲标签还开着弹窗时另一个标签换登录成乙：甲点清空不能删乙的数据。"""
    page, fake = deck
    fake.enabled = True
    fake.items = [{"id": 11, "text": "甲账号的偏好"}]
    _open_memory(page)
    expect(page.locator("#memory-list")).to_contain_text("甲账号的偏好")

    dialogs = _accept_dialogs(page)
    # 服务端会话已经变成乙，旧弹窗手里还是甲打开时拿到的 scope
    fake.session_scope = "scope-session-b"
    fake.items = [{"id": 21, "text": "乙账号的事实"}]

    page.get_by_role("button", name="清空全部").click()

    # 旧窗口确实发了这一次 DELETE，但没有落到乙账号上；旧内容清掉、弹窗关掉、给出提示
    expect(page.locator("#memory-dialog")).to_be_hidden()
    assert fake.items == [{"id": 21, "text": "乙账号的事实"}]
    deletes = fake.calls("DELETE")
    assert [call["path"] for call in deletes] == ["/api/memory"]
    assert deletes[0]["status"] == 412
    assert page.evaluate("() => document.getElementById('memory-list').textContent") == ""
    assert len(dialogs) == 2
    assert "账号" in dialogs[1] or "登录" in dialogs[1]


def test_401_on_open_redirects_to_login(deck):
    """打开时登录已失效：app.js 的全局 fetch 拦截会直接跳 /login，不残留旧内容。"""
    page, fake = deck
    fake.items = [{"id": 31, "text": "过期会话的旧内容"}]
    fake.fail_next = {"GET /api/memory"}
    fake.fail_next_status = 401

    if not page.evaluate(
        "() => document.getElementById('sidebar').classList.contains('open')"
    ):
        page.click("#side-toggle")
    page.click("#side-memory")

    page.wait_for_url("**/login")
    assert page.evaluate("() => document.getElementById('memory-dialog')") is None
    assert "过期会话的旧内容" not in page.inner_text("body")


def test_visibility_hidden_clears_and_closes(deck):
    """切到别的标签页时主动清空并关闭，别把上一个账号的内容留在屏幕上。"""
    page, fake = deck
    fake.enabled = True
    fake.items = [{"id": 5, "text": "甲账号的偏好"}]
    _open_memory(page)
    expect(page.locator("#memory-list")).to_contain_text("甲账号的偏好")

    page.evaluate(
        "() => {"
        " Object.defineProperty(document, 'visibilityState',"
        "   { configurable: true, get: () => 'hidden' });"
        " document.dispatchEvent(new Event('visibilitychange'));"
        " }"
    )
    expect(page.locator("#memory-dialog")).to_be_hidden()
    assert page.evaluate("() => document.getElementById('memory-list').textContent") == ""


def test_pagehide_clears_and_closes(deck):
    page, fake = deck
    fake.enabled = True
    fake.items = [{"id": 7, "text": "甲账号的偏好"}]
    _open_memory(page)

    page.evaluate("() => window.dispatchEvent(new Event('pagehide'))")
    expect(page.locator("#memory-dialog")).to_be_hidden()
    assert page.evaluate("() => document.getElementById('memory-list').textContent") == ""


def test_stale_412_does_not_close_the_reopened_dialog(deck):
    """旧代次迟到的 412 只能作废自己：不能关掉 / 清掉重新打开后的新弹窗。"""
    page, fake = deck
    fake.enabled = True
    fake.items = [{"id": 11, "text": "甲账号的偏好"}]
    _open_memory(page)
    _accept_dialogs(page)

    fake.hold = {"DELETE /api/memory"}          # 扣住甲的清空请求，先不响应
    page.get_by_role("button", name="清空全部").click()
    expect(page.locator("#memory-dialog")).to_have_attribute("data-state", "saving")

    # 关掉再打开：新一次打开有自己的代次；服务端已经是乙账号的数据
    fake.enabled = False
    fake.items = [{"id": 21, "text": "乙账号的事实"}]
    fake.session_scope = "scope-session-b"
    page.keyboard.press("Escape")
    expect(page.locator("#memory-dialog")).to_be_hidden()
    _open_memory(page)
    expect(page.locator("#memory-list")).to_contain_text("乙账号的事实")

    # 旧请求的 412 现在才到：新弹窗必须原样开着
    fake.held.pop(0).fulfill(
        status=412,
        content_type="application/json",
        body=json.dumps({"detail": "登录会话已变化，请重新打开"}),
    )
    page.wait_for_timeout(200)
    expect(page.locator("#memory-dialog")).to_be_visible()
    assert "乙账号的事实" in page.inner_text("#memory-list")
    assert fake.items == [{"id": 21, "text": "乙账号的事实"}]


def test_confirm_blur_does_not_cancel_edit(deck):
    """原生 confirm 弹起时可能顺带一个 blur：不能因此打断正常编辑。"""
    page, fake = deck
    fake.enabled = True
    fake.items = [{"id": 5, "text": "喜欢猫"}]
    _open_memory(page)
    _accept_dialogs(page)

    page.evaluate(
        "() => {"
        " const real = window.confirm;"
        " window.confirm = function (message) {"
        "   window.dispatchEvent(new Event('blur'));"
        "   return real.call(window, message);"
        " };"
        " }"
    )
    page.get_by_role("button", name="编辑").click()
    page.locator("#memory-list textarea").fill("喜欢在下午写代码")
    page.get_by_role("button", name="保存").click()

    expect(page.locator("#memory-list")).to_contain_text("喜欢在下午写代码")
    expect(page.locator("#memory-dialog")).to_be_visible()
    assert len(fake.calls("PATCH")) == 1


def test_mobile_360_layout_does_not_overflow(deck):
    page, fake = deck
    fake.enabled = True
    fake.items = [{"id": 1, "text": "很长的记忆" * 30}]
    _open_memory(page)

    metrics = page.evaluate(
        "() => ({"
        " scroll: document.documentElement.scrollWidth,"
        " width: window.innerWidth,"
        " dialog: document.getElementById('memory-dialog').getBoundingClientRect().width,"
        " })"
    )
    assert page.viewport_size["width"] == 360
    assert metrics["scroll"] <= metrics["width"] + 1
    assert metrics["dialog"] <= metrics["width"]


def test_memory_css_is_scoped_and_reuses_theme_vars():
    css = (STATIC_DIR / "memory.css").read_text(encoding="utf-8")
    assert css.endswith("\n")
    clean = re.sub(r"/\*.*?\*/", "", css, flags=re.S)
    selectors = []
    for chunk in re.findall(r"([^{}]+)\{", clean):
        chunk = chunk.strip()
        if not chunk or chunk.startswith("@"):
            continue
        selectors.extend(part.strip() for part in chunk.split(","))
    assert selectors
    for selector in selectors:
        assert selector.startswith(("#memory-dialog", "#side-memory")), selector
    # 复用主题 CSS 变量（蓝色系跟着身份卡走），不写死一套新配色
    assert "var(--" in clean
