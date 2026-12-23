"""用实际聊天页与随包 MathJax 渲染，不调用模型或读取用户消息。"""
import pytest

pytest.importorskip('playwright.sync_api')
from test_sidebar_ui import browser, make_page  # noqa: E402,F401


def _chat(factory, chunks, missing=False):
    page, fake = factory()
    page.wait_for_load_state('networkidle')
    if missing:
        page.route('**/color.js', lambda route: route.fulfill(status=404))
    page.evaluate('''() => {
        const el = document.createElement('div'); el.id = 'math-chat';
        document.body.append(el); window.testBlock = {el, raw: ''};
    }''')
    for chunk in chunks:
        page.evaluate('s => {testBlock.raw += s; renderBlockIncremental(testBlock)}', chunk)
    return page.locator('#math-chat'), fake


def test_color_and_neighbors(make_page):  # noqa: F811
    root, fake = _chat(make_page, [
        r'$X$ 与 $x$，$$\color{green}{X\sim U(1,10)}\qquad\color{green}{X\sim U[1,10]}$$ 以及 $a^2$'
    ])
    root.locator('mjx-container svg').nth(3).wait_for(state='attached', timeout=5000)
    assert root.locator('svg [fill="green"], svg [fill="#008000"]').count() >= 1
    # 只生成 svg 不够：全局字形必须已挂载，否则屏幕上只剩辅助 MathML。
    assert root.locator('mjx-container svg use').evaluate_all('''uses =>
        uses.length > 0 && uses.every(u => document.getElementById(u.href.baseVal.slice(1)))''')
    assert root.locator('mjx-assistive-mml').first.evaluate(
        'el => getComputedStyle(el).position') == 'absolute'
    assert not root.locator('[data-mjx-error], [data-mml-node=merror]').count()
    assert any(path.endswith('/color.js') for _, path in fake.calls)


def test_stream_and_code(make_page):  # noqa: F811
    root, _ = _chat(make_page, [
        '正文 \\(\\frac{1}{2}\\)\n\n\\[x^2', '\n\n', '+y^2\\]\n\n',
        '```tex\n$z$\n```\n\n' + r'$\cancel{a}$ 和 $\textcolor{blue}{b}$',
    ])
    root.locator('mjx-container svg').nth(3).wait_for(state='attached', timeout=5000)
    assert root.locator('mjx-container[display="true"]').count() == 1
    assert root.locator('code').inner_text().strip() == '$z$'
    assert not root.locator('[data-mjx-error], [data-mml-node=merror]').count()


def test_missing_extension_does_not_break_neighbors(make_page):  # noqa: F811
    root, _ = _chat(make_page, [r'$x^2$ 与 $\color{green}{X}$ 和 $y^2$'], missing=True)
    root.locator('mjx-container svg').nth(1).wait_for(state='attached', timeout=5000)
    assert root.locator('mjx-container svg').count() == 2
    assert r'\color{green}{X}' in root.text_content()


def test_simple_math_currency_and_unicode(make_page):  # noqa: F811
    root, _ = _chat(make_page, [
        r'价格 \$5 和 \$8。$π$、$a+b$、$x-y$、$a/b$、$x → y$ 和 $\ce{H2O}$',
    ])
    root.locator('mjx-container svg').nth(5).wait_for(state='attached', timeout=5000)
    assert root.locator('mjx-container svg').count() == 6
    assert '价格 $5 和 $8。' in root.text_content()
