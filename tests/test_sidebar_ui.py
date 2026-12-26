"""手机侧栏整理 + 执行过程默认折叠的真实浏览器回归。

用 Playwright 打开仓库里真实的 ``deck/web/static/index.html``（假域名
``http://sidebar.test``）：页面资源全部从磁盘读，``/api/*`` 全部由测试里的
FakeDeck 拦截，所以既不访问线上、也不起端口、不加装任何东西。

覆盖 task-30 的验收点：
- 头像 / 用户名 / 邀请码保留；只有「新会话」用主色，其余入口是同一套淡紫蓝；
- 「我的视频」「我的记忆」原 id 保留、顺序不变、并排两个轻量入口；
- 中间会话历史给足高度、可滚动、选中态轻量；
- 管理员 / 接管浏览器 / 意见反馈 / 下载 App / 技能 / 改密码 / 退出都收进一行
  「更多」可开合菜单；管理员看不到后台入口、管理员能看到的 hidden 不被 CSS 覆盖；
- app.js 动态插进 .side-foot 的技能、接管浏览器入口仍然存在、在「更多」里可用；
- 360 / 320px 手机宽度不横向溢出；
- 执行过程组运行中、结束后都默认折叠成一行（保留工具数和状态），流式正文在
  组外持续可见（未 done 也看得见），用户展开后不被后续事件反复关掉、收起后不被
  强行展开；工具原始 JSON 默认不可见，最终答复 / 交付物 / 需要操作的卡片保持可见。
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
FAKE_ORIGIN = "http://sidebar.test"
VIEWPORT = {"width": 360, "height": 740}
LONG_TITLE = "一个特别长的会话标题" * 8
ASSET_VERSION = "20261226-shoal"


class FakeDeck:
    """静态文件服务 + 聊天页启动需要的假 /api 后端。"""

    def __init__(self, is_admin=False):
        self.is_admin = is_admin
        self.calls = []                    # [(method, path)]
        self.logout_calls = 0
        self.sessions = [
            {"id": f"s{index}",
             "title": (LONG_TITLE if index == 3 else f"会话 {index + 1}")}
            for index in range(24)
        ]
        self.skills = [{"name": "流程图", "description_zh": "按文字画流程图"}]

    # ---------- 路由 ----------

    def handle(self, route):
        parsed = urlsplit(route.request.url)
        path = parsed.path
        method = route.request.method
        self.calls.append((method, path))
        if path.startswith("/api/"):
            self._api(route, path, method)
        else:
            self._asset(route, path)

    def _asset(self, route, path):
        if path in ("", "/", "/index.html"):
            target = INDEX_HTML
        elif path == "/login":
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

    def _api(self, route, path, method):
        if path == "/api/auth/me":
            payload = {
                "user": {
                    "id": 1,
                    "name": "大肥鱼",
                    "invite_code": "FISH-2026",
                    "is_admin": self.is_admin,
                    "created_at": 1700000000,
                },
                "sessions": len(self.sessions),
            }
        elif path == "/api/auth/logout":
            self.logout_calls += 1
            payload = {"ok": True}
        elif path == "/api/sessions" and method == "GET":
            payload = {"sessions": self.sessions}
        elif path == "/api/sessions" and method == "POST":
            payload = {"session": {"id": "s-new"}}
        elif re.match(r"^/api/sessions/[^/]+/messages$", path):
            payload = {"history": [], "oldest_id": 0, "has_more": False}
        elif re.match(r"^/api/sessions/[^/]+/todo$", path):
            payload = {"todos": [], "counts": {}}
        elif path == "/api/persona":
            payload = {
                "name": "大肥鱼",
                "theme": "#5b6b8c",
                "status_online": "在线",
                "status_thinking": "正在思考…",
                "welcome": "你好呀，我是大肥鱼。",
            }
        elif path == "/api/skills":
            payload = {"skills": self.skills}
        elif path == "/api/memory":
            payload = {"enabled": False, "revision": 0, "items": []}
        elif path == "/api/issues/mine":
            payload = {"issues": []}
        else:
            payload = {}
        route.fulfill(
            status=200,
            content_type="application/json",
            body=json.dumps(payload, ensure_ascii=False),
        )

    def called(self, method, path_prefix="/"):
        return [item for item in self.calls
                if item[0] == method and item[1].startswith(path_prefix)]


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
def make_page(browser):
    """返回 (page, fake)。viewport 可按用例传 320 / 360 宽。"""
    contexts = []

    def factory(is_admin=False, viewport=None):
        fake = FakeDeck(is_admin=is_admin)
        context = browser.new_context(viewport=viewport or dict(VIEWPORT), locale="zh-CN")
        page = context.new_page()
        # window.open 是「接管浏览器」的出口，用桩记下来，别真的弹窗口
        page.add_init_script(
            "window.__openedByTest = null;"
            "window.open = function (target) {"
            "  window.__openedByTest = String(target); return null;"
            "};"
        )
        page.route(re.compile(r".*"), fake.handle)
        page.goto(FAKE_ORIGIN + "/", wait_until="domcontentloaded")
        # 等 app.js 首屏在假后端上收尾：状态栏不再是初始文案、用户名已画出来
        page.wait_for_function(
            "() => document.getElementById('status').textContent !== '在线喵'",
            timeout=5000,
        )
        page.wait_for_function(
            "() => document.getElementById('side-name').textContent === '大肥鱼'",
            timeout=5000,
        )
        contexts.append(context)
        return page, fake

    try:
        yield factory
    finally:
        for context in contexts:
            try:
                context.close()
            except Exception:               # noqa: BLE001 - 清理失败不影响用例结论
                pass


# ---------- 小工具 ----------


def _open_sidebar(page):
    if not page.evaluate(
        "() => document.getElementById('sidebar').classList.contains('open')"
    ):
        page.click("#side-toggle")
    assert page.evaluate(
        "() => document.getElementById('sidebar').classList.contains('open')"
    )


def _open_more(page):
    _open_sidebar(page)
    menu = page.locator("#side-more-menu")
    if not menu.is_visible():
        page.click("#side-more-toggle")
    expect(menu).to_be_visible()


def test_切换会话清空待发附件并丢弃迟到的上传(make_page):
    page, _ = make_page()
    page.wait_for_load_state('networkidle')
    page.evaluate(
        """() => {
          pendingImages.push('data:image/png;base64,AA==');
          renderAttachBar();
        }"""
    )
    expect(page.locator('#attach-bar')).to_be_visible()
    _open_sidebar(page)
    with page.expect_response(lambda resp: '/api/sessions/s0/messages' in resp.url):
        page.locator('.side-item-title').nth(0).click()
    page.wait_for_function(
        "() => sessionId === 's0' && pendingImages.length === 0"
    )
    assert page.evaluate('() => pendingImages.length') == 0
    expect(page.locator('#attach-bar')).to_be_hidden()

    page.evaluate(
        """() => {
          const original = window.fetch;
          window.fetch = function(...args) {
            if (String(args[0]) === '/api/uploads/file') {
              return new Promise(resolve => {
                window.__finishOldUpload = () => resolve(new Response(
                  JSON.stringify({file: {id: 'old-session-file', name: 'note.txt', size: 4}}),
                  {status: 200, headers: {'Content-Type': 'application/json'}}
                ));
              });
            }
            return original(...args);
          };
          uploadFileEntry(new File(['data'], 'note.txt', {type: 'text/plain'}));
        }"""
    )
    page.wait_for_function('() => typeof window.__finishOldUpload === "function"')
    _open_sidebar(page)
    with page.expect_response(lambda resp: '/api/sessions/s1/messages' in resp.url):
        page.locator('.side-item-title').nth(1).click()
    page.wait_for_function(
        "() => sessionId === 's1' && pendingImages.length === 0"
    )
    page.wait_for_function('() => typeof window.__finishOldUpload === "function"')
    page.evaluate('() => window.__finishOldUpload()')
    page.wait_for_timeout(50)
    assert page.evaluate('() => pendingFiles.length') == 0


@pytest.mark.parametrize('deleted_elsewhere', [False, True])
def test_唯一会话删除后新会话不继承待发附件(make_page, deleted_elsewhere):
    page, fake = make_page()
    page.wait_for_function("() => sessionId === 's0' && !busy")
    fake.sessions = fake.sessions[:1]
    page.evaluate('loadSessions()')
    page.evaluate("""() => {
        pendingImages.push('data:image/png;base64,AA==');
        pendingFiles.push({id: 'ready', name: 'ready.txt', size: 5});
        renderAttachBar();
        const original = window.fetch;
        window.fetch = (url, ...args) => url !== '/api/uploads/file' ? original(url, ...args)
          : new Promise(resolve => {
              window.finishUpload = () => resolve({ok: true, json: async () => ({
                file: {id: 'late', name: 'late.txt', size: 4}
              })});
            });
        uploadFileEntry(new File(['late'], 'late.txt', {type: 'text/plain'}));
    }""")
    page.wait_for_function("() => typeof window.finishUpload === 'function'")
    expect(page.locator('#attach-bar')).to_be_visible()
    _open_sidebar(page)
    fake.sessions.clear()
    if deleted_elsewhere:
        page.route('**/api/sessions/s0/messages?*', lambda route: route.fulfill(status=404))
        page.locator('.side-item-title').click()
    else:
        page.once('dialog', lambda dialog: dialog.accept())
        page.locator('.side-item-del').click()
    page.wait_for_function("() => sessionId === 's-new'")
    if not deleted_elsewhere:
        assert fake.called('DELETE', '/api/sessions/s0')
    page.evaluate('window.finishUpload()')
    assert page.evaluate('[pendingImages.length, pendingFiles.map(f => f.id)]') == [0, []]
    expect(page.locator('#attach-bar')).to_be_hidden()


def _new_turn(page):
    """清空聊天区，造一条靠 app.js 真实函数驱动的 turn。"""
    page.evaluate(
        "() => {"
        "  const box = document.getElementById('messages');"
        "  box.innerHTML = '';"
        "  window.__turn = addAgent(box);"
        "  return true;"
        "}"
    )


def _process_open(page):
    return page.evaluate("() => document.querySelector('.process').open")


# ---------- 侧栏：身份 / 配色 / 快捷入口 ----------


def test_identity_kept_and_single_primary_action(make_page):
    page, _ = make_page()
    _open_sidebar(page)

    expect(page.locator("#side-avatar")).to_be_visible()
    assert page.locator("#side-avatar").get_attribute("src").endswith("avatar.jpg")
    assert page.inner_text("#side-name") == "大肥鱼"
    assert "FISH-2026" in page.inner_text("#side-invite")

    colors = page.evaluate(
        "() => {"
        "  const bg = (sel) => getComputedStyle(document.querySelector(sel)).backgroundColor;"
        "  const fg = (sel) => getComputedStyle(document.querySelector(sel)).color;"
        "  return {"
        "    newBg: bg('#side-new'), newFg: fg('#side-new'),"
        "    videoBg: bg('#side-videos'), memoryBg: bg('#side-memory'),"
        "  };"
        "}"
    )
    # 两个轻量入口同一套淡紫蓝；新会话是唯一主色块（白字实底）
    assert colors["videoBg"] == colors["memoryBg"]
    assert colors["newBg"] != colors["videoBg"]
    assert colors["newFg"] == "rgb(255, 255, 255)"

    sidebar_text = page.inner_text("#sidebar")
    for emoji in ("🎬", "🧠", "⚙", "✍"):
        assert emoji not in sidebar_text, emoji


def test_quick_entries_side_by_side_and_history_gets_room(make_page):
    page, _ = make_page()
    _open_sidebar(page)

    order = page.evaluate(
        "() => [...document.querySelectorAll('#sidebar > a, #sidebar > button')]"
        ".map((node) => node.id)"
    )
    assert "side-videos" in order and "side-memory" in order
    assert order.index("side-memory") == order.index("side-videos") + 1

    metrics = page.evaluate(
        """() => {
          const rect = (id) => {
            const r = document.getElementById(id).getBoundingClientRect();
            return {x: r.x, y: r.y, w: r.width, h: r.height,
                    top: r.top, bottom: r.bottom, left: r.left, right: r.right};
          };
          const list = document.getElementById('side-list');
          const sidebar = document.getElementById('sidebar');
          return {
            videos: rect('side-videos'),
            memory: rect('side-memory'),
            sidebar: rect('sidebar'),
            foot: rect('side-more'),
            list: rect('side-list'),
            listClient: list.clientHeight,
            listScroll: list.scrollHeight,
            listOverflow: getComputedStyle(list).overflowY,
            sidebarHeight: sidebar.clientHeight,
          };
        }"""
    )
    videos, memory = metrics["videos"], metrics["memory"]
    # 同一行并排、大小一致、都在侧栏里面
    assert abs(videos["top"] - memory["top"]) <= 1
    assert memory["left"] >= videos["right"] - 1
    assert videos["w"] > 60 and memory["w"] > 60
    assert abs(videos["h"] - memory["h"]) <= 2
    assert videos["right"] <= metrics["sidebar"]["right"] + 1

    # 中间历史给足高度，并且自己可滚
    assert metrics["list"]["h"] >= 0.4 * metrics["sidebarHeight"]
    assert metrics["listOverflow"] in ("auto", "scroll")
    assert metrics["listScroll"] > metrics["listClient"]
    assert metrics["list"]["bottom"] <= metrics["foot"]["top"] + 1
    scrolled = page.evaluate(
        "() => { const list = document.getElementById('side-list');"
        " list.scrollTop = 120; return list.scrollTop; }"
    )
    assert scrolled > 0

    # 选中态是轻量高亮：只有一个，底色不是纯透明，文字颜色与未选中不同，字重不加重
    selected = page.evaluate(
        """() => {
          const on = document.querySelector('.side-item.on');
          const off = document.querySelector('.side-item:not(.on)');
          if (!on || !off) return null;
          const onTitle = getComputedStyle(on.querySelector('.side-item-title'));
          const offTitle = getComputedStyle(off.querySelector('.side-item-title'));
          return {
            count: document.querySelectorAll('.side-item.on').length,
            bg: getComputedStyle(on).backgroundColor,
            onColor: onTitle.color,
            offColor: offTitle.color,
            onWeight: onTitle.fontWeight,
          };
        }"""
    )
    assert selected is not None
    assert selected["count"] == 1
    assert selected["bg"] not in ("rgba(0, 0, 0, 0)", "transparent")
    assert selected["onColor"] != selected["offColor"]
    assert int(selected["onWeight"]) <= 500


# ---------- 侧栏：更多菜单 ----------


def test_more_menu_collects_low_frequency_actions(make_page):
    page, _ = make_page(is_admin=True)
    _open_sidebar(page)

    expect(page.locator("#side-more-menu")).to_be_hidden()
    assert page.evaluate("() => document.getElementById('side-more').open") is False

    page.wait_for_selector("#side-skills", state="attached", timeout=5000)
    page.wait_for_selector("#takeover-entry", state="attached", timeout=5000)
    _open_more(page)

    for selector in ("#side-admin", "#side-issue", "#side-pass", "#side-logout",
                     ".side-download", "#side-skills", "#takeover-entry"):
        assert page.locator("#side-more-menu " + selector).count() == 1, selector
    for selector in ("#side-issue", "#side-pass", "#side-logout",
                     ".side-download", "#side-skills", "#takeover-entry"):
        expect(page.locator("#side-more-menu " + selector)).to_be_visible()
    expect(page.locator("#side-more-menu #side-admin")).to_be_visible()

    summary = page.evaluate(
        """() => {
          const node = document.getElementById('side-more-toggle');
          const r = node.getBoundingClientRect();
          const menu = document.getElementById('side-more-menu');
          const menuRect = menu.getBoundingClientRect();
          return {
            text: node.innerText.trim(),
            height: r.height,
            menuBelow: menuRect.top >= r.bottom - 1,
            items: [...menu.children].length,
          };
        }"""
    )
    assert "更多" in summary["text"]
    assert summary["height"] <= 48
    assert summary["menuBelow"]
    assert summary["items"] >= 5

    # 管理员排最上面占满一行，其余入口两列成对摆齐（不再出现半格空位）
    layout = page.evaluate(
        """() => {
          const menu = document.getElementById('side-more-menu');
          const admin = document.getElementById('side-admin');
          const bind = document.getElementById('side-bind-email');
          const items = [...menu.children].filter(
            (node) => node !== admin && node !== bind);
          const adminRect = admin.getBoundingClientRect();
          const bindRect = bind.getBoundingClientRect();
          return {
            order: getComputedStyle(admin).order,
            others: items.length,
            bindVisible: bind.offsetParent !== null,
            bindWidth: bindRect.width,
            adminWidth: adminRect.width,
            menuWidth: menu.getBoundingClientRect().width,
            adminTop: adminRect.top,
            otherTops: items.map((node) => node.getBoundingClientRect().top),
          };
        }"""
    )
    assert layout["order"] == "-1"
    assert layout["others"] % 2 == 0
    assert layout["adminWidth"] >= layout["menuWidth"] - 2
    if layout["bindVisible"]:
        assert layout["bindWidth"] >= layout["menuWidth"] - 2
    assert all(top >= layout["adminTop"] - 1 for top in layout["otherTops"])

    # 可开合：再点一下合上
    page.click("#side-more-toggle")
    expect(page.locator("#side-more-menu")).to_be_hidden()
    assert page.evaluate("() => document.getElementById('side-more').open") is False


@pytest.mark.parametrize("is_admin", [True, False])
def test_admin_entry_follows_permission(make_page, is_admin):
    page, _ = make_page(is_admin=is_admin)
    _open_more(page)

    admin = page.locator("#side-admin")
    assert admin.count() == 1
    hidden = page.evaluate("() => document.getElementById('side-admin').hidden")
    assert hidden is (not is_admin)

    if is_admin:
        expect(admin).to_be_visible()
        assert admin.get_attribute("href") == "/admin"
        assert "管理员" in page.inner_text("#side-admin")
        assert page.evaluate(
            "() => getComputedStyle(document.getElementById('side-admin')).display"
        ) != "none"
    else:
        expect(admin).to_be_hidden()


def test_old_sidebar_controls_still_work(make_page):
    page, fake = make_page()

    # 新会话：仍然 POST /api/sessions，完事关侧栏
    _open_more(page)
    page.click("#side-new")
    page.wait_for_function(
        "() => !document.getElementById('sidebar').classList.contains('open')",
        timeout=5000,
    )
    assert fake.called("POST", "/api/sessions")

    # 邀请码：点一下要么复制成功、要么把邀请码打到状态栏，不能没反应
    _open_sidebar(page)
    page.click("#side-invite")
    page.wait_for_function(
        "() => /FISH-2026|复制|邀请码/.test(document.getElementById('status').textContent)",
        timeout=3000,
    )

    # 意见反馈 / 改密码 / 我的记忆：入口还在，点了还能打开
    _open_more(page)
    page.click("#side-issue")
    expect(page.locator("#issue-modal")).to_be_visible()
    page.click("#issue-close")

    _open_more(page)
    page.click("#side-pass")
    expect(page.locator("#user-modal")).to_be_visible()
    page.click("#user-close")

    _open_sidebar(page)
    page.click("#side-memory")
    expect(page.locator("#memory-dialog")).to_be_visible()
    page.wait_for_selector("#memory-dialog[data-state='ready']", timeout=5000)
    page.keyboard.press("Escape")
    expect(page.locator("#memory-dialog")).to_be_hidden()


def test_dynamic_skill_and_takeover_entries_are_usable(make_page):
    page, _ = make_page()
    # 动态入口插在默认折叠的「更多」里，存在即可（不该要求它默认可见）
    page.wait_for_selector("#side-skills", state="attached", timeout=5000)
    page.wait_for_selector("#takeover-entry", state="attached", timeout=5000)
    # app.js 动态插入的控件也得进「更多」菜单，不能落在 .side-foot 外面散着
    assert page.evaluate("() => !!document.querySelector('#side-more-menu #side-skills')")
    assert page.evaluate("() => !!document.querySelector('#side-more-menu #takeover-entry')")
    assert page.evaluate(
        "() => document.querySelectorAll('#side-foot > .side-link').length"
    ) == 0

    _open_more(page)
    page.click("#side-skills")
    expect(page.locator("#skills-mask")).to_be_visible()
    expect(page.locator("#skills-list")).to_contain_text("流程图")
    page.click("#skills-close")
    expect(page.locator("#skills-mask")).to_have_count(0)

    _open_more(page)
    page.click("#takeover-entry")
    assert page.evaluate("() => window.__openedByTest") == "/takeover"


def test_logout_entry_still_logs_out(make_page):
    page, fake = make_page()
    _open_more(page)
    page.click("#side-logout")
    page.wait_for_url("**/login")
    # 只能登出一次：app.js 里重复绑定的第二个监听器已经删掉
    assert fake.logout_calls == 1


# ---------- 手机宽度 ----------


@pytest.mark.parametrize(
    "viewport",
    [{"width": 360, "height": 740}, {"width": 320, "height": 640}],
    ids=["360px", "320px"],
)
def test_mobile_width_does_not_overflow(make_page, viewport):
    page, _ = make_page(viewport=viewport)
    _open_sidebar(page)

    metrics = page.evaluate(
        """() => {
          const rect = (id) => {
            const r = document.getElementById(id).getBoundingClientRect();
            return {top: r.top, bottom: r.bottom, left: r.left, right: r.right,
                    w: r.width, h: r.height};
          };
          const sidebar = document.getElementById('sidebar');
          const list = document.getElementById('side-list');
          return {
            width: window.innerWidth,
            sidebar: rect('sidebar'),
            sidebarScrollWidth: sidebar.scrollWidth,
            sidebarClientWidth: sidebar.clientWidth,
            sidebarHeight: sidebar.clientHeight,
            listHeight: list.clientHeight,
          };
        }"""
    )
    assert metrics["sidebar"]["right"] <= metrics["width"] + 1
    assert metrics["sidebar"]["w"] <= metrics["width"]
    assert metrics["sidebarScrollWidth"] <= metrics["sidebarClientWidth"] + 1
    assert metrics["listHeight"] >= 0.4 * metrics["sidebarHeight"]

    _open_more(page)
    menu = page.evaluate(
        """() => {
          const menu = document.getElementById('side-more-menu');
          const r = menu.getBoundingClientRect();
          return {
            scrollWidth: menu.scrollWidth,
            clientWidth: menu.clientWidth,
            left: r.left,
            right: r.right,
            items: [...menu.children].map((node) => {
              const box = node.getBoundingClientRect();
              return {w: box.width, left: box.left, right: box.right};
            }),
          };
        }"""
    )
    assert menu["scrollWidth"] <= menu["clientWidth"] + 1
    assert menu["right"] <= metrics["width"] + 1
    assert menu["left"] >= 0
    for item in menu["items"]:
        if item["w"] == 0:
            continue  # 非管理员时「管理员后台」是 hidden，不占位
        assert item["left"] >= -1 and item["right"] <= metrics["width"] + 1


# ---------- 执行过程：默认折叠 / 流式正文可见 / 用户展开不被打扰 ----------


def test_streaming_answer_visible_before_done_and_process_collapsed(make_page):
    page, _ = make_page()
    _new_turn(page)

    # 思考先来：执行组出现，但默认折叠成一行
    page.evaluate(
        "() => {"
        "  handleEvent(window.__turn, {type: 'thinking', text: '先想一下'});"
        "  handleEvent(window.__turn, {type: 'content', text: '流式正文第一段'});"
        "}"
    )
    expect(page.locator(".msg.agent .process")).to_have_count(1)
    assert _process_open(page) is False
    # 关键：还没 done，正文就必须看得见（不能藏在折叠组里）
    direct = page.locator(".msg.agent .bubble > .content")
    expect(direct).to_have_count(1)
    expect(direct.first).to_be_visible()
    expect(direct.first).to_contain_text("流式正文第一段")
    expect(page.locator(".process .tool")).to_have_count(0)

    # 第一个工具开始：上一段流式正文收进组，组保持折叠
    page.evaluate(
        "() => {"
        "  handleEvent(window.__turn, {type: 'tool_start', name: 'search',"
        "    arguments: '{\"query\":\"猫咪\"}'});"
        "  handleEvent(window.__turn, {type: 'tool_end', name: 'search', result: '找到 3 条'});"
        "  handleEvent(window.__turn, {type: 'content', text: '工具跑完后的正文'});"
        "}"
    )
    assert _process_open(page) is False
    expect(page.locator(".msg.agent .process .content")).to_have_count(1)
    expect(page.locator(".msg.agent .process .content")).to_contain_text("流式正文第一段")
    # 工具之后新流出来的正文照样在组外、看得见
    live = page.locator(".msg.agent .bubble > .content")
    expect(live).to_have_count(1)
    expect(live.first).to_be_visible()
    expect(live.first).to_contain_text("工具跑完后的正文")
    # 一行摘要里保留状态和工具数；工具卡片和原始 JSON 默认不展开
    meta = page.inner_text(".process .pmeta")
    assert "执行中" in meta and "1" in meta and "工具" in meta
    expect(page.locator(".tool")).to_have_count(1)
    assert page.evaluate("() => document.querySelector('.tool').open") is False
    expect(page.locator(".tool-args")).to_be_hidden()
    assert page.evaluate(
        "() => document.querySelector('.process > summary').getBoundingClientRect().height"
    ) <= 48

    # 收尾之后：组仍然折叠、保留已完成状态和工具数；最终答复留在组外
    page.evaluate(
        "() => {"
        "  handleEvent(window.__turn, {type: 'answer'});"
        "  finishTurnCleanup(window.__turn);"
        "}"
    )
    assert _process_open(page) is False
    done_meta = page.inner_text(".process .pmeta")
    assert "已完成" in done_meta and "1" in done_meta and "工具" in done_meta
    final = page.locator(".msg.agent .bubble > .content")
    expect(final).to_have_count(1)
    expect(final.first).to_be_visible()
    expect(final.first).to_contain_text("工具跑完后的正文")
    expect(page.locator(".tool-args")).to_be_hidden()


def test_user_expand_and_collapse_are_not_overridden_by_later_events(make_page):
    page, _ = make_page()
    _new_turn(page)
    page.evaluate(
        "() => {"
        "  handleEvent(window.__turn, {type: 'thinking', text: '想想'});"
        "  handleEvent(window.__turn, {type: 'content', text: '中间正文'});"
        "  handleEvent(window.__turn, {type: 'tool_start', name: 'search',"
        "    arguments: '{\"q\":\"x\"}'});"
        "  handleEvent(window.__turn, {type: 'tool_end', name: 'search', result: 'ok'});"
        "  handleEvent(window.__turn, {type: 'content', text: '最终答复'});"
        "  handleEvent(window.__turn, {type: 'answer'});"
        "  finishTurnCleanup(window.__turn);"
        "}"
    )
    expect(page.locator(".process")).to_have_count(1)
    assert _process_open(page) is False

    # 用户展开：能看到工具和原始 JSON
    page.click(".process > summary")
    assert _process_open(page) is True
    expect(page.locator(".tool-body")).to_be_hidden()
    page.click(".tool > summary")
    expect(page.locator(".tool-args")).to_be_visible()
    assert "x" in page.inner_text(".tool-args")

    # 后续事件和生产收尾不能再把它强行关掉
    page.evaluate(
        "() => {"
        "  handleEvent(window.__turn, {type: 'tool_start', name: 'calc',"
        "    arguments: '{\"op\":\"add\"}'});"
        "  handleEvent(window.__turn, {type: 'tool_end', name: 'calc', result: '2'});"
        "  collapseProcess(window.__turn);"
        "}"
    )
    assert _process_open(page) is True

    # 用户自己收起后，再收尾 / 失败也不能反复展开
    page.click(".process > summary")
    assert _process_open(page) is False
    page.evaluate(
        "() => {"
        "  handleEvent(window.__turn, {type: 'error', message: '炸了'});"
        "  window.__turn.failed = true;"
        "  finishTurnCleanup(window.__turn);"
        "}"
    )
    assert _process_open(page) is False
    assert "处理失败" in page.inner_text(".process .pmeta")


def test_deliverable_and_ask_card_stay_visible_outside_process(make_page):
    page, _ = make_page()
    _new_turn(page)
    page.evaluate(
        "() => {"
        "  handleEvent(window.__turn, {type: 'thinking', text: '准备画图'});"
        "  handleEvent(window.__turn, {type: 'tool_start', name: 'draw_diagram',"
        "    arguments: '{\"flow\":{}}'});"
        "  handleEvent(window.__turn, {type: 'tool_end', name: 'draw_diagram', result: 'ok'});"
        "  handleEvent(window.__turn, {type: 'artifact',"
        "    id: 'abcdef12', title: '交付图', deliverable: true});"
        "  handleEvent(window.__turn, {type: 'content', text: '图在下面'});"
        "  handleEvent(window.__turn, {type: 'await_user',"
        "    question: '选哪个方案？', options: ['方案一', '方案二']});"
        "  handleEvent(window.__turn, {type: 'answer'});"
        "  finishTurnCleanup(window.__turn);"
        "}"
    )
    assert _process_open(page) is False
    # 交付物和最终答复都在组外，保持可见
    deliverable = page.locator(".msg.agent .bubble > .artifact.deliverable")
    expect(deliverable).to_have_count(1)
    expect(deliverable.first).to_be_visible()
    final = page.locator(".msg.agent .bubble > .content")
    expect(final.first).to_be_visible()
    expect(final.first).to_contain_text("图在下面")
    # 需要用户操作的卡片也要留在组外、点得到
    ask = page.locator(".ask-card")
    expect(ask).to_have_count(1)
    expect(ask).to_be_visible()
    expect(ask).to_contain_text("选哪个方案？")
    assert page.evaluate("() => !document.querySelector('.ask-card').closest('.process')")


def test_deliverable_between_answer_segments_keeps_all_answer_text_visible(make_page):
    """交付图夹在正文 A / B 中间时，A 不能被收进折叠组里只剩 B。"""
    page, _ = make_page()
    _new_turn(page)
    page.evaluate(
        "() => {"
        "  handleEvent(window.__turn, {type: 'thinking', text: '先想'});"
        "  handleEvent(window.__turn, {type: 'content', text: '正文 A'});"
        "  handleEvent(window.__turn, {type: 'artifact',"
        "    id: 'aaaabbbb', title: '交付图', deliverable: true});"
        "  handleEvent(window.__turn, {type: 'content', text: '正文 B'});"
        "  handleEvent(window.__turn, {type: 'answer'});"
        "  finishTurnCleanup(window.__turn);"
        "}"
    )
    assert _process_open(page) is False
    outside = page.locator(".msg.agent .bubble > .content")
    expect(outside).to_have_count(2)
    expect(outside.nth(0)).to_be_visible()
    expect(outside.nth(0)).to_contain_text("正文 A")
    expect(outside.nth(1)).to_be_visible()
    expect(outside.nth(1)).to_contain_text("正文 B")
    expect(page.locator(".msg.agent .process .content")).to_have_count(0)
    expect(page.locator(".msg.agent .bubble > .artifact.deliverable")).to_have_count(1)


def test_history_fallback_keeps_last_content_visible_when_inside_group(make_page):
    """旧历史 / 异常路径把最终正文留在组里时，仍然兜底把它露到组外。"""
    page, _ = make_page()
    _new_turn(page)
    page.evaluate(
        "() => {"
        "  const turn = window.__turn;"
        "  handleEvent(turn, {type: 'thinking', text: '想'});"
        "  const legacy = document.createElement('div');"
        "  legacy.className = 'content';"
        "  legacy.textContent = '旧历史掉进组里的最终正文';"
        "  turn.process.body.appendChild(legacy);"
        "  collapseProcess(turn);"
        "}"
    )
    outside = page.locator(".msg.agent .bubble > .content")
    expect(outside).to_have_count(1)
    expect(outside.first).to_be_visible()
    expect(outside.first).to_contain_text("旧历史掉进组里的最终正文")


def test_history_render_has_no_expanded_process_and_answer_visible(make_page):
    page, _ = make_page()
    page.evaluate(
        "() => {"
        "  const box = document.getElementById('messages');"
        "  box.innerHTML = '';"
        "  renderHistory(["
        "    {role: 'user', text: '历史提问'},"
        "    {role: 'assistant', text: '历史里的最终回答'},"
        "  ], box);"
        "}"
    )
    assert page.evaluate("() => document.querySelectorAll('.process[open]').length") == 0
    content = page.locator(".msg.agent .bubble > .content")
    expect(content.first).to_be_visible()
    expect(content.first).to_contain_text("历史里的最终回答")


# ---------- 静态文件：作用域 / 版本参数 ----------


def test_sidebar_css_scoped_and_assets_versioned():
    css_path = STATIC_DIR / "sidebar.css"
    assert css_path.is_file(), "缺少 deck/web/static/sidebar.css"
    css = css_path.read_text(encoding="utf-8")
    assert css.endswith("\n")

    clean = re.sub(r"/\*.*?\*/", "", css, flags=re.S)
    assert "!important" not in clean
    selectors = []
    for chunk in re.findall(r"([^{}]+)\{", clean):
        chunk = chunk.strip()
        if not chunk or chunk.startswith("@"):
            continue
        selectors.extend(part.strip() for part in chunk.split(","))
    assert selectors
    for selector in selectors:
        assert selector.startswith("body.chat-page .sidebar"), selector
    # 复用主题变量（淡紫蓝），不自己写死一套配色
    assert "var(--" in clean
    # 管理员入口的 hidden 不能被布局规则盖掉
    assert "side-admin[hidden]" in clean

    html = INDEX_HTML.read_text(encoding="utf-8")
    assert f"/static/sidebar.css?v={ASSET_VERSION}" in html
    preload = re.findall(r'<link rel="preload" href="/static/app\.js\?v=([^"\s]+)"', html)
    script = re.findall(r'<script src="/static/app\.js\?v=([^"\s]+)"', html)
    assert len(preload) == 1 and script == preload
    assert script[0] != '20261226-interrupt'
    order = [
        html.find("/static/style.css?v="),
        html.find("/static/memory.css?v="),
        html.find("/static/sidebar.css?v="),
    ]
    assert all(index >= 0 for index in order), order
    assert order == sorted(order)
