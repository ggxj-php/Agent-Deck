"""Playwright + 本地合成数据，沿用原页面和旧 API 的测试驱动。"""

import re
from urllib.parse import urlsplit

import pytest

pytest.importorskip("playwright.sync_api")
from playwright.sync_api import expect  # noqa: E402
from test_memory_ui import _accept_dialogs, _open_memory, browser, deck  # noqa: E402,F401


@pytest.fixture
def center(deck):  # noqa: F811
    page, fake = deck
    fake.enabled = True
    fake.items = [{"id": 1, "text": "旧记忆"}]
    state = dict(
        available=True,
        review="idle",
        pending=0,
        failed=0,
        entries=[
            dict(id=1, kind="fact", text="事实一", day="2026-12-25", basis="explicit"),
            dict(id=2, kind="task", text="周五还书", day="2026-12-25", basis="inferred"),
            dict(
                id=3, kind="profile", text="<img src=x>喜欢海边", day="2026-12-25", basis="inferred"
            ),
            dict(id=4, kind="diary", text="旧日记", day="2026-12-24", basis="summary"),
            dict(id=5, kind="diary", text="新日记", day="2026-12-25", basis="summary"),
        ],
    )
    writes = []

    def handle(route):
        req = route.request
        path = urlsplit(req.url).path
        if path == "/api/memory" and req.method == "DELETE":
            state.update(entries=[], review="idle", pending=0, failed=0)
        if not path.startswith("/api/memory/growth"):
            return route.fallback()
        if req.method != "GET":
            writes.append((req.method, path, req.post_data_json))
            if (req.headers.get("x-memory-action"), req.headers.get("x-memory-scope")) != (
                "1",
                fake.session_scope,
            ):
                return route.fulfill(status=412, json={"detail": "会话变化"})
            if path.endswith("/confirm"):
                for e in state["entries"]:
                    if e["id"] in req.post_data_json["ids"]:
                        e["basis"] = "confirmed"
            elif req.method == "POST":
                state.update(review="running", pending=2)
            else:
                entry_id = int(path.split("/")[-1])
                if req.method == "DELETE":
                    state["entries"] = [e for e in state["entries"] if e["id"] != entry_id]
                elif req.method == "PATCH":
                    entry = next(e for e in state["entries"] if e["id"] == entry_id)
                    entry.update(text=req.post_data_json["text"], basis="edited")
        route.fulfill(
            headers={"X-Memory-Scope": fake.session_scope},
            json=dict(state, enabled=fake.enabled, revision=fake.revision),
        )

    page.route("**/api/memory**", handle)
    page.wait_for_load_state("networkidle")
    return page, fake, state, writes


def test_confirm_visible_inferences_only(center):
    page, _, state, writes = center
    state["entries"].append(dict(state["entries"][2], id=6, text="喜欢散步"))
    page.set_viewport_size({"width": 320, "height": 540})
    dialog = _open_memory(page)
    dialog.get_by_text("用户画像", exact=True).click()
    batch = dialog.get_by_text("全部确认", exact=True)
    page.once("dialog", lambda d: d.dismiss())
    batch.click()
    assert not writes
    _accept_dialogs(page)
    batch.click()
    expect(dialog.get_by_text("本人已确认", exact=False)).to_have_count(2)
    expect(batch).to_be_hidden()
    dialog.get_by_text("长期记忆", exact=True).click()
    dialog.get_by_text("确认", exact=True).click()
    expect(dialog).to_contain_text("本人已确认")
    assert writes == [("POST", "/api/memory/growth/confirm", {"ids": ids}) for ids in ([3, 6], [2])]


def test_separate_ids_and_safe_rendering(center):
    page, fake, _, writes = center
    page.set_viewport_size({"width": 320, "height": 540})
    dialog = _open_memory(page)
    _accept_dialogs(page)
    expect(dialog).to_contain_text("旧记忆")
    expect(dialog).to_contain_text("周五还书")
    row = dialog.locator(".memory-item").filter(has_text="事实一")
    row.get_by_text("编辑").click()
    editor = dialog.locator("textarea")
    expect(editor).to_have_count(1)
    expect(editor).to_have_attribute("maxlength", "160")
    editor.fill("更正事实")
    dialog.get_by_text("保存", exact=True).click()
    expect(dialog).to_contain_text("更正事实")
    assert writes == [("PATCH", "/api/memory/growth/1", {"text": "更正事实"})]
    assert not fake.calls("PATCH")
    dialog.get_by_text("用户画像", exact=True).click()
    expect(dialog).to_contain_text("推断")
    expect(dialog).to_contain_text("<img src=x>喜欢海边")
    expect(dialog.locator("img")).to_have_count(0)
    dialog.get_by_text("鱼鱼日记", exact=True).click()
    text = dialog.inner_text()
    assert (
        text.index("2026-12-25")
        < text.index("新日记")
        < text.index("2026-12-24")
        < text.index("旧日记")
    )
    dialog.get_by_text("编辑", exact=True).first.click()
    expect(editor).to_have_attribute("maxlength", "600")
    editor.fill("a" * 600)
    dialog.get_by_text("保存", exact=True).click()
    expect(dialog).to_contain_text("a" * 600)
    assert dialog.evaluate(
        'el => [el, ...el.querySelectorAll("div")].every(n => n.scrollWidth <= n.clientWidth + 1)'
    )
    dialog.get_by_text("删除", exact=True).first.click()
    expect(dialog).not_to_contain_text("a" * 600)
    assert writes[-1] == ("DELETE", "/api/memory/growth/5", None)
    dialog.get_by_text("长期记忆", exact=True).click()
    expect(dialog).to_contain_text("旧记忆")


@pytest.mark.parametrize("days", [7, 30, 0])
def test_review_requires_informed_consent_and_refresh(center, days):
    page, _, state, writes = center
    dialog = _open_memory(page)
    dialog.get_by_text("设置", exact=True).click()
    dialog.locator("select").select_option(str(days))
    start = dialog.get_by_role("button", name="开始回顾")
    page.once("dialog", lambda d: d.dismiss())
    start.click()
    assert not writes
    prompts = _accept_dialogs(page)
    start.click()
    expect(start).to_be_disabled()
    assert writes == [("POST", "/api/memory/growth/review", {"days": days})]
    for term in ("独立模型", "附件", "工具", "费用", "耗时", str(days) if days else "全部"):
        assert term in prompts[0]
    expect(dialog).to_contain_text("回顾中")
    state.update(review="failed", failed=1, pending=0, available=False)
    dialog.get_by_role("button", name=re.compile("刷新")).click()
    expect(dialog).to_contain_text("失败")
    expect(start).to_be_disabled()


def test_off_allows_deletion_and_global_clear(center):
    page, fake, _, writes = center
    fake.enabled = False
    fake.items = []
    dialog = _open_memory(page)
    _accept_dialogs(page)
    expect(dialog).to_contain_text("周五还书")
    expect(dialog.get_by_text("编辑", exact=True)).to_have_count(0)
    dialog.get_by_text("用户画像", exact=True).click()
    dialog.get_by_text("删除", exact=True).click()
    expect(dialog).not_to_contain_text("喜欢海边")
    assert writes == [("DELETE", "/api/memory/growth/3", None)]
    dialog.get_by_text("设置", exact=True).click()
    expect(dialog.get_by_role("button", name="开始回顾")).to_be_disabled()
    dialog.locator("#memory-clear").click()
    expect(dialog.locator("#memory-clear")).to_be_hidden()
    dialog.get_by_text("鱼鱼日记", exact=True).click()
    expect(dialog).not_to_contain_text("新日记")


def test_scope_mismatch_never_combines_snapshots(center):
    page, _, state, _ = center
    _accept_dialogs(page)
    page.route(
        "**/api/memory/growth",
        lambda r: r.fulfill(
            json=dict(state, enabled=True, revision=0),
            headers={"X-Memory-Scope": "another-session"},
        ),
    )
    page.click("#side-toggle")
    with page.expect_response("**/api/memory/growth"):
        page.click("#side-memory")
    dialog = page.locator("#memory-dialog")
    expect(dialog).to_be_hidden()
    assert "旧记忆" not in dialog.text_content() and "周五还书" not in dialog.text_content()


def test_pending_notes_are_visible_and_can_be_cleared(center):
    page, fake, state, _ = center
    fake.items = []
    state.update(entries=[], drafts=2)
    dialog = _open_memory(page)
    _accept_dialogs(page)
    expect(dialog).to_contain_text("2 条素材")
    dialog.get_by_text("清空全部", exact=True).click()
    expect(dialog.locator("#memory-clear")).to_be_hidden()
    expect(dialog).not_to_contain_text("2 条素材")


def test_legacy_profile_still_uses_legacy_id(center):
    page, fake, state, writes = center
    state.update(profile_ids=[1])
    dialog = _open_memory(page)
    _accept_dialogs(page)
    expect(dialog).not_to_contain_text("旧记忆")
    dialog.get_by_text("用户画像", exact=True).click()
    dialog.locator(".memory-item").filter(has_text="旧记忆").get_by_text("删除").click()
    expect(dialog).not_to_contain_text("旧记忆")
    assert len(fake.calls("DELETE")) == 1 and not writes
