import pytest

pytest.importorskip("playwright.sync_api")
from playwright.sync_api import expect  # noqa: E402
from test_memory_growth_ui import center  # noqa: E402,F401
from test_memory_ui import _open_memory, browser, deck  # noqa: E402,F401


def test_ocean(center):  # noqa: F811
    p, _, state, writes = center
    p.set_viewport_size({"width": 340, "height": 645})
    mem = _open_memory(p)
    expect(mem.locator("#memory-ocean")).to_be_visible(timeout=1500)
    mem.locator("#memory-ocean").click()
    sky = p.locator("#ocean")
    expect(sky).to_contain_text("鱼鱼眼中的你")
    expect(sky).to_contain_text("待确认")
    expect(sky.locator("img")).to_have_count(0)
    sky.locator("[data-orbit=task]").click()
    expect(sky.locator(".tide-focus")).to_contain_text("周五还书")
    sky.get_by_role("button", name="2026-12-24", exact=True).click()
    expect(sky.locator(".tide-log")).to_contain_text("旧日记")
    expect(sky.locator(".tide-log")).not_to_contain_text("新日记")
    assert sky.evaluate("el=>el.scrollWidth<=el.clientWidth+1") and not writes
    p.evaluate("window.dispatchEvent(new Event('pagehide'))")
    expect(sky).to_be_hidden()
    assert "旧日记" not in sky.text_content()


def test_watch_fish(deck):  # noqa: F811
    p, _ = deck
    p.wait_for_load_state("networkidle")
    p.set_viewport_size({"width": 320, "height": 530})
    row = dict(
        id="f",
        batch="b",
        slot=1,
        session_id="a",
        title="查资料",
        state="running",
        created=1798233600,
        events=[
            dict(role="task", text="查找对照资料"),
            dict(role="tool", name="web_search", text="检索结果"),
            dict(role="assistant", text="<img src=x>整理中"),
        ],
    )
    stops = []

    def route(r):
        if r.request.method == "POST":
            stops.append(r.request.post_data_json)
            row.update(state="stopped")
            r.fulfill(json={"ok": True})
            return
        r.fulfill(json={"items": [row]})

    p.route("**/api/shoal**", route)
    p.evaluate("sessionId='a'; handleEvent(addAgent(),{type:'shoal',session_id:'a',batch:'b'})")
    card = p.locator(".shoal-card")
    expect(card).to_contain_text("查资料", timeout=2000)
    card.get_by_role("button").first.click()
    d = p.locator("#fish-dialog")
    expect(d).to_contain_text("检索结果")
    expect(d).to_contain_text("<img src=x>")
    expect(d.locator("img")).to_have_count(0)
    d.get_by_role("button", name="停止小鱼").click()
    expect(d).to_contain_text("已停止")
    assert stops == [{"session_id": "a", "id": "f"}]
    p.keyboard.press("Escape")
    p.evaluate("document.getElementById('fish-history').click()")
    expect(d).to_contain_text("查资料")
    p.evaluate("window.dispatchEvent(new Event('pagehide'))")
    expect(d).to_be_hidden()
