"""浏览器操控：Playwright + Chromium（patchright 隐身版），单实例多 Context。

设计要点（照大厂 agent 的浏览器层做的）：
- 一个 Chromium 实例、每个用户一个 BrowserContext（登录态隔离，省内存）；
- 所有 Playwright 操作跑在**单独的线程**里（Playwright 的 sync API 要求单线程），
  其它线程通过队列提交任务，避免 greenlet 跨线程报错；
- 默认加载图片、字体，仅限制音视频；本人接管期间允许媒体请求；
- 每个用户一个步骤预算（BROWSER_MAX_STEPS），超了直接拒绝，配合 core 的熔断；
- 空闲自动关 Context / 关浏览器，避免 2~4G 小机器被吃满。
"""
import asyncio
import os
import re
import threading
import time
import zipfile
from contextlib import contextmanager
from functools import partial
from urllib.parse import urlparse

from . import sandbox
from .config import (
    BROWSER_BLOCK_ASSETS,
    BROWSER_IDLE_MINUTES,
    BROWSER_MAX_CONTEXTS,
    BROWSER_MAX_LIFETIME_MINUTES,
    BROWSER_MAX_STEPS,
    BROWSER_PROXY,
    BROWSER_TIMEOUT_MS,
    PROJECT_ROOT,
)

WORKSPACE = os.path.join(PROJECT_ROOT, "workspace")
BROWSER_DIR = os.path.join(WORKSPACE, "browser")
MAX_IMAGES = 40

# noVNC 连接在 Web 线程，路由在浏览器线程。接管入口只提供账号，没有会话 ID。
_takeovers = {}
_takeover_lock = threading.Lock()


@contextmanager
def takeover_media(uid):
    """同一账号多窗口/重连时，最后一个连接断开才恢复省流。"""
    with _takeover_lock:
        _takeovers[uid] = _takeovers.get(uid, 0) + 1
    try:
        yield
    finally:
        with _takeover_lock:
            _takeovers[uid] -= 1
            if not _takeovers[uid]:
                del _takeovers[uid]


def session_key(owner):
    # 在工具线程捕获身份，Playwright 事件循环不继承线程局部变量。
    sid = sandbox.current_session()
    return (owner, sid) if owner and sid else owner


def _output_dir(key):
    if isinstance(key, tuple):
        return sandbox.browser_workspace(key[0], session_id=key[1])
    return sandbox.browser_workspace(key)


MAX_TEXT = 6000
LAUNCH_ARGS = [
    "--no-sandbox",
    "--start-maximized",
    "--window-size=1280,800",
    "--disable-dev-shm-usage",
    "--disable-gpu",
    "--disable-extensions",
    "--disable-background-networking",
    "--disable-sync",
    "--mute-audio",
    "--js-flags=--max-old-space-size=160",
]

_SNAPSHOT_JS = r"""
() => {
  const roots = [document];
  for (let i = 0; i < roots.length && i < 12; i++) {
    for (const el of roots[i].querySelectorAll('*')) {
      if (el.shadowRoot) roots.push(el.shadowRoot);
    }
  }
  const sel = 'a,button,input,textarea,select,[role],[onclick],[tabindex],[aria-label],'
    + '[class*=btn],[class*=button],img,canvas';
  const items = [], seen = new Set();
  const vis = (el) => {
    const r = el.getBoundingClientRect();
    if (r.width < 2 || r.height < 2) return false;
    const st = getComputedStyle(el);
    return st.display !== 'none' && st.visibility !== 'hidden' && Number(st.opacity) > 0.05;
  };
  const textOf = (el) => String(el.innerText || el.value || el.getAttribute('aria-label')
    || el.getAttribute('title') || el.getAttribute('alt') || '')
    .replace(/\s+/g, ' ').trim().slice(0, 80);
  let n = 0;
  for (const root of roots) {
    for (const el of root.querySelectorAll(sel)) {
      if (n >= 240) break;
      if (!vis(el)) continue;
      const st = getComputedStyle(el);
      const pointer = st.cursor === 'pointer';
      const text = textOf(el);
      const tag = el.tagName.toLowerCase();
      if (!text && !pointer && !['input','textarea','select','canvas'].includes(tag)) continue;
      const key = tag + '|' + text + '|' + Math.round(el.getBoundingClientRect().top / 24);
      if (seen.has(key)) continue;
      seen.add(key); n += 1;
      el.setAttribute('data-dsh-ref', String(n));
      items.push({ref: n, tag: tag, role: el.getAttribute('role') || '', text: text,
        href: tag === 'a' ? (el.getAttribute('href') || '').slice(0, 120) : '',
        input_type: tag === 'input' ? (el.getAttribute('type') || 'text') : '',
        value: ['input','textarea','select'].includes(tag) ? String(el.value || '').slice(0, 40) : '',
        pointer: pointer ? 1 : 0});
    }
  }
  return {url: location.href, title: document.title || '', items: items,
    text: (document.body ? document.body.innerText : '').replace(/\n{3,}/g, '\n\n').slice(0, 6000)};
}
"""

_COLLECT_IMAGES_JS = r"""
() => {
  const urls = [];
  const push = (u, w, h, alt) => { if (u) urls.push({url: u, w: w || 0, h: h || 0, alt: (alt || '').slice(0, 60)}); };
  for (const img of document.querySelectorAll('img')) {
    push(img.currentSrc || img.src, img.naturalWidth, img.naturalHeight, img.alt);
    const srcset = img.getAttribute('srcset') || '';
    const parts = srcset.split(',').map(s => s.trim().split(/\s+/)[0]).filter(Boolean);
    if (parts.length) push(parts[parts.length - 1], img.naturalWidth, img.naturalHeight, img.alt);
  }
  for (const el of document.querySelectorAll('*')) {
    const bg = getComputedStyle(el).backgroundImage || '';
    const m = bg.match(/url\(["']?(.+?)["']?\)/);
    if (m) push(m[1], el.clientWidth, el.clientHeight, '');
  }
  for (const v of document.querySelectorAll('video')) {
    if (v.poster) push(v.poster, v.videoWidth, v.videoHeight, 'video-poster');
  }
  for (const el of document.querySelectorAll('[data-src],[data-original],[data-lazy]')) {
    push(el.getAttribute('data-src') || el.getAttribute('data-original')
         || el.getAttribute('data-lazy'), 0, 0, '');
  }
  const og = document.querySelector('meta[property="og:image"], meta[name="twitter:image"]');
  if (og) push(og.getAttribute('content'), 0, 0, 'og:image');
  const seen = new Set();
  return urls.filter(x => {
    if (!/^https?:\/\//i.test(x.url) || seen.has(x.url)) return false;
    seen.add(x.url);
    return true;
  });
}
"""

_CLICK_JS = r"""
(ref) => {
  const el = document.querySelector(`[data-dsh-ref="${ref}"]`);
  if (!el) return false;
  el.scrollIntoView({block: 'center', inline: 'center'});
  el.click();
  return true;
}
"""

_TYPE_JS = r"""
([ref, text]) => {
  const el = document.querySelector(`[data-dsh-ref="${ref}"]`);
  if (!el) return false;
  el.scrollIntoView({block: 'center'});
  el.focus();
  if ('value' in el) {
    const proto = el.tagName === 'TEXTAREA' ? HTMLTextAreaElement.prototype : HTMLInputElement.prototype;
    const setter = Object.getOwnPropertyDescriptor(proto, 'value') && Object.getOwnPropertyDescriptor(proto, 'value').set;
    if (setter) setter.call(el, text); else el.value = text;
    el.dispatchEvent(new Event('input', {bubbles: true}));
    el.dispatchEvent(new Event('change', {bubbles: true}));
    return true;
  }
  if (el.isContentEditable) { el.innerText = text; el.dispatchEvent(new InputEvent('input', {bubbles: true})); return true; }
  return false;
}
"""


_VIDEO_JS = r"""
() => {
  const urls = [];
  const push = (u) => { if (u) urls.push(u); };
  for (const v of document.querySelectorAll('video')) { push(v.currentSrc || v.src); }
  for (const s of document.querySelectorAll('video source, source[src]')) { push(s.src || s.getAttribute('src')); }
  for (const m of document.querySelectorAll('meta[property="og:video"], meta[property="og:video:url"], meta[property="og:video:secure_url"]')) { push(m.getAttribute('content')); }
  for (const a of document.querySelectorAll('a[href]')) {
    if (/\.(mp4|m3u8|webm|flv)(\?|$)/i.test(a.href)) push(a.href);
  }
  const html = document.documentElement ? document.documentElement.innerHTML : '';
  const re = /https?:[^"'\\\s]+\.(?:mp4|m3u8|webm|flv)(?:\?[^"'\\\s]*)?/gi;
  let m; while ((m = re.exec(html)) && urls.length < 30) { push(m[0]); }
  return urls;
}
"""


class _Session:
    __slots__ = ("ctx", "page", "last", "steps", "media")

    def __init__(self, ctx):
        self.ctx = ctx
        self.page = None
        self.last = time.time()
        self.steps = 0
        self.media = []

    async def close(self):
        try:
            await self.ctx.close()
        except Exception:                      # noqa: BLE001
            pass


class BrowserManager:
    """全局单例：一个 Chromium + 每用户一个 Context + 独立 asyncio 事件循环线程。

    用 async API 是因为 FastAPI/uvicorn 环境里可能存在 asyncio loop，
    sync API 会被拒绝（"Playwright Sync API inside the asyncio loop"）。
    """

    def __init__(self):
        self._sessions = {}
        self._loop = asyncio.new_event_loop()
        self._pw = None
        self._browser = None
        self._started = 0.0
        self._thread = threading.Thread(target=self._run_loop, daemon=True,
                                        name="browser-loop")
        self._thread.start()
        self._sweeper = threading.Thread(target=self._sweep, daemon=True,
                                         name="browser-sweeper")
        self._sweeper.start()

    # ---------- 线程基础设施 ----------
    def _run_loop(self):
        asyncio.set_event_loop(self._loop)
        self._loop.run_forever()

    def _call(self, coro_fn, *args, timeout=180):
        future = asyncio.run_coroutine_threadsafe(coro_fn(*args), self._loop)
        return future.result(timeout)

    async def _ensure(self):
        if self._browser is not None:
            return
        from patchright.async_api import async_playwright
        self._pw = await async_playwright().start()
        kwargs = {"headless": not os.environ.get("DISPLAY"), "args": LAUNCH_ARGS}
        if BROWSER_PROXY:
            kwargs["proxy"] = {"server": BROWSER_PROXY}
        self._browser = await self._pw.chromium.launch(**kwargs)
        self._started = time.time()

    async def _route(self, route, owner=None):
        try:
            if BROWSER_BLOCK_ASSETS and route.request.resource_type == 'media':
                uid = owner[0] if isinstance(owner, tuple) else owner
                with _takeover_lock:
                    taking_over = uid in _takeovers
                if not taking_over:
                    await route.abort()
                    return
            await route.continue_()
        except Exception:                       # noqa: BLE001
            try:
                await route.continue_()
            except Exception:                   # noqa: BLE001
                pass

    async def _session(self, owner):
        await self._ensure()
        sess = self._sessions.get(owner)
        if sess is not None:
            sess.last = time.time()
            return sess
        if len(self._sessions) >= BROWSER_MAX_CONTEXTS:
            victim_key = min(self._sessions, key=lambda k: self._sessions[k].last)
            await self._sessions.pop(victim_key).close()
        ctx = await self._browser.new_context(
            viewport={"width": 1280, "height": 800},
            locale="zh-CN",
            timezone_id="Asia/Shanghai",
        )
        ctx.set_default_timeout(BROWSER_TIMEOUT_MS)
        ctx.set_default_navigation_timeout(BROWSER_TIMEOUT_MS)
        await ctx.route("**/*", partial(self._route, owner=owner))
        sess = _Session(ctx)
        sess.page = await ctx.new_page()

        async def _capture(resp):
            try:
                ctype = str((resp.headers or {}).get("content-type", "")).lower()
                url = resp.url
                if "video" in ctype or re.search(r"\.(mp4|m3u8|webm|flv)(\?|$)", url, re.I):
                    if len(sess.media) < 20 and url not in sess.media:
                        sess.media.append(url)
            except Exception:               # noqa: BLE001
                pass

        sess.page.on("response", _capture)
        self._sessions[owner] = sess
        return sess

    def _step(self, sess):
        sess.steps += 1
        if sess.steps > BROWSER_MAX_STEPS:
            raise RuntimeError(f"浏览器步骤预算用完了（{BROWSER_MAX_STEPS} 步）。"
                               "现在应该停下来，告诉用户已经做到哪一步、还差什么。")
        sess.last = time.time()

    def _sweep(self):
        while True:
            time.sleep(60)
            try:
                self._call(self._sweep_once, timeout=60)
            except Exception:                   # noqa: BLE001
                pass

    async def _sweep_once(self):
        now = time.time()
        idle = BROWSER_IDLE_MINUTES * 60
        if (self._browser is not None and self._started
                and now - self._started > BROWSER_MAX_LIFETIME_MINUTES * 60):
            for owner in list(self._sessions):
                try:
                    await self._sessions.pop(owner).close()
                except Exception:               # noqa: BLE001
                    pass
            try:
                await self._browser.close()
            finally:
                self._browser = None
                self._started = 0.0
            return
        for owner in list(self._sessions):
            sess = self._sessions[owner]
            if now - sess.last > idle:
                await self._sessions.pop(owner).close()
        if not self._sessions and self._browser is not None:
            try:
                await self._browser.close()
            finally:
                self._browser = None

    # ---------- 对外动作（同步，内部提交到 loop 线程） ----------
    def reset_steps(self, owner):
        async def _do():
            sess = self._sessions.get(owner)
            if sess is not None:
                sess.steps = 0
                sess.last = time.time()
        try:
            self._call(_do, timeout=10)
        except Exception:                       # noqa: BLE001
            pass

    def close(self, owner):
        async def _do():
            sess = self._sessions.pop(owner, None)
            if sess is not None:
                await sess.close()
            return True
        return self._call(_do, timeout=30)

    def open(self, owner, url):
        return self._call(self._open, owner, url)

    def snapshot(self, owner):
        return self._call(self._snapshot, owner)

    def click(self, owner, ref=0, text=""):
        return self._call(self._click, owner, ref, text)

    def click_at(self, owner, x, y):
        return self._call(self._click_at, owner, x, y)

    def type(self, owner, ref, text):
        return self._call(self._type, owner, ref, text)

    def key(self, owner, key):
        return self._call(self._key, owner, key)

    def scroll(self, owner, dy):
        return self._call(self._scroll, owner, dy)

    def extract(self, owner):
        return self._call(self._extract, owner)

    def images(self, owner):
        return self._call(self._images, owner, timeout=240)

    def videos(self, owner):
        return self._call(self._videos, owner, timeout=180)

    def screenshot(self, owner):
        return self._call(self._screenshot, owner, timeout=120)

    # ---------- 具体实现（只在 worker 线程里跑） ----------
    @staticmethod
    def _check_url(url):
        url = str(url or "").strip()
        parsed = urlparse(url)
        if parsed.scheme not in ("http", "https") or not parsed.netloc:
            raise RuntimeError("只支持 http/https 网址")
        host = (parsed.hostname or "").lower()
        if host in ("localhost", "127.0.0.1", "0.0.0.0", "::1") or host.endswith(".local"):
            raise RuntimeError("不允许访问本机/内网地址")
        return url

    async def _open(self, owner, url):
        url = self._check_url(url)
        sess = await self._session(owner)
        self._step(sess)
        resp = None
        try:
            resp = await sess.page.goto(url, wait_until="domcontentloaded",
                                  timeout=BROWSER_TIMEOUT_MS)
        except Exception as exc:                # noqa: BLE001
            # 有些站点（百度这类）一直有后台请求，domcontentloaded 迟迟不触发，
            # 但页面其实已经有内容了：能读到标题/正文就继续，不白等 30 秒。
            try:
                title = await sess.page.title()
                body = await sess.page.evaluate("() => document.body ? document.body.innerText.length : 0")
            except Exception:                   # noqa: BLE001
                title, body = "", 0
            if not title and not body:
                raise RuntimeError(f"打开页面失败（{exc}）。如果一直超时，可能是这个网站"
                                   "在服务器所在地区访问不了，或者被风控拦截。") from exc
        try:
            await sess.page.wait_for_load_state("networkidle", timeout=8000)
        except Exception:                       # noqa: BLE001
            pass
        if sess.page.url.startswith("chrome-error://"):
            raise RuntimeError("页面加载失败（浏览器错误页）。可能是网址打不开、"
                               "被墙、或者被网站风控拦截。")
        data = await self._snapshot_data(sess)
        data["status"] = resp.status if resp else 0
        return data

    @staticmethod
    def _frame_ref(ref):
        ref = int(ref or 0)
        return ref // 1000, ref % 1000

    async def _snapshot_data(self, sess):
        items, text = [], ""
        for fi, frame in enumerate(sess.page.frames):
            try:
                raw = await frame.evaluate(_SNAPSHOT_JS) or {}
            except Exception:                   # noqa: BLE001
                continue
            for item in raw.get("items") or []:
                row = {"ref": fi * 1000 + int(item.get("ref") or 0),
                       "tag": item.get("tag"), "text": str(item.get("text") or "")[:80]}
                if item.get("role"):
                    row["role"] = item["role"]
                if item.get("href"):
                    row["href"] = item["href"]
                if item.get("input_type") and item["input_type"] != "text":
                    row["type"] = item["input_type"]
                if item.get("value"):
                    row["value"] = item["value"]
                if fi:
                    row["frame"] = fi
                items.append(row)
            if fi == 0:
                text = str(raw.get("text") or "")
        try:
            title = await sess.page.title()
        except Exception:                       # noqa: BLE001
            title = ""
        return {"url": sess.page.url, "title": title, "elements": items[:200],
                "text_head": text[:1500]}

    async def _page_sig(self, sess):
        parts = [sess.page.url]
        for frame in sess.page.frames[:3]:
            try:
                parts.append(str(await frame.evaluate(
                    "() => document.title + '|' + document.querySelectorAll('*').length"
                    " + '|' + (document.body ? document.body.innerText.length : 0)")))
            except Exception:                   # noqa: BLE001
                continue
        return "|".join(parts)

    async def _snapshot(self, owner):
        sess = await self._session(owner)
        self._step(sess)
        return await self._snapshot_data(sess)

    async def _click(self, owner, ref=0, text=""):
        sess = await self._session(owner)
        self._step(sess)
        before_pages = len(sess.ctx.pages)
        before_url = sess.page.url
        before_sig = await self._page_sig(sess)
        frames = sess.page.frames
        loc, frame = None, sess.page.main_frame
        if ref:
            fi, local = self._frame_ref(ref)
            frame = frames[fi] if fi < len(frames) else sess.page.main_frame
            loc = frame.locator(f'[data-dsh-ref="{local}"]')
        elif text:
            locate_js = r'''(text) => {
              const all = [...document.querySelectorAll(
                'button,a,[role],input[type=submit],input[type=button],div,span,img')];
              const vis = (el) => {
                const r = el.getBoundingClientRect();
                if (r.width < 2 || r.height < 2) return false;
                const st = getComputedStyle(el);
                return st.display !== 'none' && st.visibility !== 'hidden';
              };
              let best = null, bestScore = -1;
              for (const el of all) {
                if (!vis(el)) continue;
                const t = String(el.innerText || el.value
                  || el.getAttribute('aria-label') || el.getAttribute('title')
                  || el.getAttribute('alt') || '').replace(/\s+/g, ' ').trim();
                if (!t || !t.includes(text)) continue;
                const tag = el.tagName.toLowerCase();
                let score = 1;
                if (tag === 'button' || tag === 'a') score = 10;
                else if (tag === 'input' && ['submit', 'button'].includes(el.type)) score = 9;
                else if (el.getAttribute('role') === 'button') score = 8;
                else if (getComputedStyle(el).cursor === 'pointer') score = 6;
                if (score > bestScore) { bestScore = score; best = el; }
              }
              if (!best) return false;
              document.querySelectorAll('[data-dsh-click]').forEach(
                (el) => el.removeAttribute('data-dsh-click'));
              best.setAttribute('data-dsh-click', '1');
              return true;
            }'''
            for fr in frames:
                try:
                    found = await fr.evaluate(locate_js, text)
                    if found:
                        frame = fr
                        loc = fr.locator('[data-dsh-click="1"]').first
                        break
                except Exception:               # noqa: BLE001
                    continue
            if loc is None:
                for fr in frames:
                    try:
                        cand = fr.get_by_text(text, exact=False).first
                        if await cand.count():
                            frame, loc = fr, cand
                            break
                    except Exception:           # noqa: BLE001
                        continue
        if loc is None:
            return {"ok": False, "error": "没找到要点的元素：给 ref 或按钮文字（先 browser_snapshot）"}
        errs = []
        for strategy in ("mouse", "force", "js", "at"):
            try:
                if strategy != "js":
                    try:
                        await loc.scroll_into_view_if_needed(timeout=5000)
                    except Exception:           # noqa: BLE001
                        pass
                if strategy == "mouse":
                    await loc.hover(timeout=3000)
                    await loc.click(timeout=8000)
                elif strategy == "force":
                    await loc.click(timeout=8000, force=True)
                elif strategy == "js":
                    await loc.evaluate("el => el.click()")
                else:
                    box = await loc.bounding_box()
                    if not box:
                        raise RuntimeError("拿不到元素坐标")
                    await sess.page.mouse.click(box["x"] + box["width"] / 2,
                                                box["y"] + box["height"] / 2)
                errs = []
                break
            except Exception as exc:            # noqa: BLE001
                errs.append(f"{strategy}: {str(exc)[:60]}")
                continue
        try:
            await sess.page.wait_for_load_state("networkidle", timeout=6000)
        except Exception:                       # noqa: BLE001
            pass
        if len(sess.ctx.pages) > before_pages:
            sess.page = sess.ctx.pages[-1]
            try:
                await sess.page.wait_for_load_state("domcontentloaded", timeout=10000)
            except Exception:                   # noqa: BLE001
                pass
        after_sig = await self._page_sig(sess)
        changed = (sess.page.url != before_url or after_sig != before_sig
                   or len(sess.ctx.pages) > before_pages)
        data = await self._snapshot_data(sess)
        data["ok"] = changed
        data["changed"] = changed
        if not changed:
            detail = "；".join(errs[:3]) if errs else "页面无变化（可能需要登录/被遮挡/点了没反应）"
            data["error"] = f"点击后页面没有变化：{detail}"
        return data

    async def _click_at(self, owner, x, y):
        sess = await self._session(owner)
        self._step(sess)
        before = sess.page.url
        await sess.page.mouse.click(float(x), float(y))
        try:
            await sess.page.wait_for_load_state("networkidle", timeout=6000)
        except Exception:                       # noqa: BLE001
            pass
        if len(sess.ctx.pages) > 1:
            sess.page = sess.ctx.pages[-1]
        data = await self._snapshot_data(sess)
        data["ok"] = True
        data["changed"] = sess.page.url != before
        return data

    async def _type(self, owner, ref, text):
        sess = await self._session(owner)
        self._step(sess)
        text = str(text)
        fi, local = self._frame_ref(ref)
        frames = sess.page.frames
        frame = frames[fi] if fi < len(frames) else sess.page.main_frame
        loc = frame.locator(f'[data-dsh-ref="{local}"]')
        try:
            await loc.fill(text, timeout=8000)
            return {"ok": True, "ref": int(ref), "error": "", "mode": "fill"}
        except Exception:                       # noqa: BLE001
            pass
        try:
            await loc.click(timeout=5000)
            await sess.page.keyboard.type(text)
            return {"ok": True, "ref": int(ref), "error": "", "mode": "type"}
        except Exception as exc:                # noqa: BLE001
            return {"ok": False, "ref": int(ref), "error": f"这个元素填不进去：{exc}"}

    async def _key(self, owner, key):
        sess = await self._session(owner)
        self._step(sess)
        await sess.page.keyboard.press(str(key))
        try:
            await sess.page.wait_for_load_state("networkidle", timeout=6000)
        except Exception:                       # noqa: BLE001
            pass
        data = await self._snapshot_data(sess)
        data["ok"] = True
        return data

    async def _scroll(self, owner, dy):
        sess = await self._session(owner)
        self._step(sess)
        await sess.page.mouse.wheel(0, int(dy))
        time.sleep(0.4)
        data = await self._snapshot_data(sess)
        data["ok"] = True
        return data

    async def _extract(self, owner):
        sess = await self._session(owner)
        self._step(sess)
        text = await sess.page.evaluate("() => document.body ? document.body.innerText : ''")
        text = str(text or "")
        text = "\n".join(line.rstrip() for line in text.splitlines() if line.strip())
        truncated = len(text) > MAX_TEXT
        return {"url": sess.page.url, "title": await sess.page.title(),
                "text": text[:MAX_TEXT], "truncated": truncated,
                "length": len(text)}

    async def _images(self, owner):
        sess = await self._session(owner)
        self._step(sess)
        page = sess.page
        raw = await page.evaluate(_COLLECT_IMAGES_JS) or []
        seen = set()
        urls = []
        for item in raw:
            url = str(item.get("url") or "").strip()
            if not url or url in seen:
                continue
            seen.add(url)
            urls.append(url)
            if len(urls) >= MAX_IMAGES:
                break
        outdir = os.path.join(_output_dir(owner), time.strftime("%Y%m%d-%H%M%S"))
        os.makedirs(outdir, exist_ok=True)
        saved = []
        headers = {"referer": page.url,
                   "user-agent": await page.evaluate("() => navigator.userAgent")}
        for index, url in enumerate(urls, start=1):
            try:
                resp = await page.context.request.get(url, headers=headers, timeout=20000)
                if not resp.ok:
                    continue
                body = await resp.body()
                if len(body) < 1024:
                    continue
                ctype = (resp.headers or {}).get("content-type", "")
                ext = ".jpg" if "jpeg" in ctype or "jpg" in ctype else (
                    ".png" if "png" in ctype else (
                        ".webp" if "webp" in ctype else (
                            ".gif" if "gif" in ctype else ".jpg")))
                path = os.path.join(outdir, f"{index:03d}{ext}")
                with open(path, "wb") as fp:
                    fp.write(body)
                saved.append(path)
            except Exception:                   # noqa: BLE001
                continue
        if not saved:
            return {"ok": False, "error": "这个页面上没抓到可下载的图片（可能是懒加载，先 browser_scroll 再试）",
                    "url": page.url}
        zip_path = outdir + ".zip"
        with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_STORED) as zf:
            for path in saved:
                zf.write(path, os.path.basename(path))
        return {"ok": True, "count": len(saved), "dir": outdir,
                "files": [os.path.basename(p) for p in saved],
                "zip_path": zip_path, "page_url": page.url}


    async def _videos(self, owner):
        sess = await self._session(owner)
        self._step(sess)
        try:
            raw = await sess.page.evaluate(_VIDEO_JS) or []
        except Exception:                       # noqa: BLE001
            raw = []
        urls, seen = [], set()
        for url in list(raw) + list(sess.media):
            url = str(url or "").strip()
            if not re.match(r"^https?://", url) or url in seen:
                continue
            seen.add(url)
            urls.append(url)
            if len(urls) >= 12:
                break
        saved = ""
        mp4 = next((u for u in urls if ".mp4" in u.lower()), "")
        if mp4:
            try:
                resp = await sess.page.context.request.get(
                    mp4, headers={"referer": sess.page.url}, timeout=90000)
                if resp.ok:
                    body = await resp.body()
                    if len(body) > 50 * 1024:
                        outdir = os.path.join(_output_dir(owner), "video")
                        os.makedirs(outdir, exist_ok=True)
                        path = os.path.join(outdir, time.strftime("video-%Y%m%d-%H%M%S.mp4"))
                        with open(path, "wb") as fp:
                            fp.write(body)
                        saved = path
            except Exception:                   # noqa: BLE001
                pass
        return {"ok": bool(urls or saved), "urls": urls, "saved": saved,
                "page_url": sess.page.url, "title": await sess.page.title()}

    async def _screenshot(self, owner):
        sess = await self._session(owner)
        self._step(sess)
        outdir = _output_dir(owner)
        os.makedirs(outdir, exist_ok=True)
        # 同一会话的大鱼、小鱼可能在一秒内各截一次，不能互相覆盖。
        path = os.path.join(outdir, f"shot-{time.time_ns()}.png")
        await sess.page.screenshot(path=path, full_page=False)
        return {"ok": True, "path": path, "url": sess.page.url, "title": await sess.page.title()}


_MANAGER = None
_MANAGER_LOCK = threading.Lock()


def manager():
    global _MANAGER
    if _MANAGER is None:
        with _MANAGER_LOCK:
            if _MANAGER is None:
                _MANAGER = BrowserManager()
    return _MANAGER


def status(owner=None):
    """给后台/测试看的运行状态（不启动浏览器）。"""
    mgr = manager()
    return {
        "running": mgr._browser is not None,
        "sessions": len(mgr._sessions),
        "owner_session": bool(owner and owner in mgr._sessions),
        "max_contexts": BROWSER_MAX_CONTEXTS,
        "max_steps": BROWSER_MAX_STEPS,
        "block_assets": BROWSER_BLOCK_ASSETS,
    }
