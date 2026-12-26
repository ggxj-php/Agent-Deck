"""在本地拦截网络请求，用真实聊天页检查消息操作、搜索和记忆来源。"""

from urllib.parse import urlsplit

import pytest

pytest.importorskip("playwright.sync_api")
from playwright.sync_api import expect  # noqa: E402
from test_sidebar_ui import browser, make_page  # noqa: E402,F401


@pytest.fixture()
def page(make_page):  # noqa: F811
    p, _ = make_page(viewport={"width": 320, "height": 640})
    p.wait_for_load_state("networkidle")
    p.set_default_timeout(3500)
    p.evaluate(
        """() => {
          messagesEl.replaceChildren();
          renderHistory([
            {id: 11, role: 'user', text: '请看第二段'},
            {id: 12, role: 'assistant', text: '先看 **重点**，再看例题。', memory_count: 2},
            {id: 13, role: 'user', text: '请看第二段', reply: {id: 12, role: 'assistant', text: '重点'}},
          ]);
        }"""
    )
    return p


def test_quote_control_fits_narrow_screen_and_opens_menu(page):
    for row in page.locator('.msg').all():
        control = row.locator('.cv-more')
        expect(control).to_have_text('引用')
        expect(control.locator('svg')).to_be_visible()
        expect(control).to_have_attribute('aria-haspopup', 'dialog')
        assert control.bounding_box()['height'] >= 40
        assert row.locator('.msg-acts').evaluate('bar => bar.scrollWidth <= bar.clientWidth')
    page.locator('.msg.agent .cv-more').click()
    expect(page.get_by_role('button', name='选段引用')).to_be_visible()
    expect(page.get_by_role('button', name='从这里创建分支')).to_be_visible()


def test_reply_uses_selected_id_preserves_draft_and_ignores_old_sessions(page):
    page.fill("#input", "还没写完")
    page.locator(".msg.user").last.get_by_role("button", name="消息操作").click()
    page.get_by_role("button", name="引用这条消息").click()
    expect(page.locator("#reply-draft")).to_contain_text("请看第二段")
    expect(page.locator("#input")).to_have_value("还没写完")
    assert page.evaluate("conversation.payload()") == {"reply_to": 13}
    page.get_by_role("button", name="取消引用").click()
    assert page.evaluate("conversation.payload()") == {}

    # 滑过助手的气泡，然后长按用户消息。前一个计时器不能抢先弹出菜单。
    assistant = page.locator(".msg.agent .bubble")
    assistant.dispatch_event("pointerdown", {"pointerType": "touch"})
    assistant.dispatch_event("pointermove", {"pointerType": "touch", "clientY": 80})
    page.locator(".msg.user .text").first.dispatch_event("pointerdown", {"pointerType": "touch"})
    page.get_by_role("button", name="引用这条消息").click()
    assert page.evaluate("conversation.payload()") == {"reply_to": 11}
    page.click("#side-toggle")
    page.locator(".side-item-title").nth(1).click()
    expect(page.locator("#reply-draft")).to_be_hidden()
    assert page.evaluate("conversation.payload()") == {}


def test_excerpt_uses_literal_source_and_jump_targets_replied_message(page):
    page.locator(".msg.agent").get_by_role("button", name="消息操作").click()
    page.get_by_role("button", name="选段引用").click()
    field = page.get_by_role("textbox", name="消息原文")
    expect(field).to_have_value("先看 **重点**，再看例题。")
    field.evaluate("el => el.setSelectionRange(5, 7)")
    page.get_by_role("button", name="引用所选文字").click()
    assert page.evaluate("conversation.payload()") == {"reply_to": 12, "quote": "重点"}
    page.evaluate("conversation.clear()")
    page.locator(".msg.user").last.get_by_role("button", name="查看引用原文").click()
    selected = page.locator('.history-target[data-message-id="12"]')
    expect(selected).to_be_in_viewport()
    assert selected.evaluate("node => getComputedStyle(node).outlineStyle !== 'none'")


def test_excerpt_rejects_empty_and_counts_unicode_characters(page):
    page.evaluate("renderHistory([{role:'assistant', id:24, text:'🌊'.repeat(2001)}])")
    page.locator(".msg.agent").last.get_by_role("button", name="消息操作").click()
    page.get_by_role("button", name="选段引用").click()
    field = page.get_by_role("textbox", name="消息原文")
    choose = page.get_by_role("button", name="引用所选文字")
    choose.click()
    expect(page.locator("dialog[open] .cv-note")).to_contain_text("选中")
    field.evaluate("el => el.select()")
    choose.click()
    expect(page.locator("dialog[open] .cv-note")).to_contain_text("2000")
    assert page.evaluate("conversation.payload()") == {}
    field.evaluate("el => el.setSelectionRange(0, 4000)")
    choose.click()
    assert page.evaluate("conversation.payload()") == {"reply_to": 24, "quote": "🌊" * 2000}


def test_live_reply_freezes_public_excerpt_and_upgrades_when_saved(page):
    page.evaluate(
        """() => {
          window.liveRow = addAgent();
          thinkingChunk(liveRow, '内部过程');
          contentChunk(liveRow, '公开');
          window.streamItem = {role:'assistant', turn_id:'run-1',
            text:'[图片 #abc123]公开\\n[图片 #abc123 uploads/a.jpg：[状态] 摘要]\\n'};
          conversation.message(liveRow.row, streamItem);
          contentChunk(liveRow, '内容');
          streamItem.text += '内容';
        }"""
    )
    row = page.locator(".msg.agent").last
    row.get_by_role("button", name="消息操作").click()
    expect(page.locator("dialog[open]")).not_to_contain_text("内部过程")
    expect(page.locator("dialog[open]")).not_to_contain_text("#abc123")
    expect(page.get_by_role("button", name="从这里创建分支")).to_have_count(0)
    page.get_by_role("button", name="引用当前内容").click()
    page.evaluate("streamItem.text += '和后续'")
    assert page.evaluate("conversation.payload()") == {"reply_turn_id": "run-1", "quote": "公开\n\n内容"}
    page.evaluate("streamItem.id = 25; conversation.message(liveRow.row, streamItem)")
    expect(row.get_by_role("button", name="消息操作")).to_have_count(1)
    assert page.evaluate("conversation.payload()") == {"reply_to": 25, "quote": "公开\n\n内容"}


def test_two_matching_segments_keep_the_selected_message_id(page):
    page.evaluate(
        """() => {
          window.liveTurn = addAgent();
          liveTurn.item = {role:'assistant', text:'', turn_id:'run-2', segment:0};
          handleEvent(liveTurn, {type:'content', text:'同一段话'});
          handleEvent(liveTurn, {type:'answer_break'});
          handleEvent(liveTurn, {type:'content', text:'同一段话'});
        }"""
    )
    row = page.locator('.msg.agent').last
    expect(row.locator('.content')).to_have_count(2)
    row.locator('.content').first.dispatch_event('pointerdown', {'pointerType': 'touch'})
    page.get_by_role("button", name="引用当前内容").click()
    assert page.evaluate("conversation.payload()") == {
        "reply_turn_id": "run-2", "quote": "同一段话", "reply_segment": 0,
    }
    assert page.evaluate("conversation.preview().segment") == 0
    page.evaluate("""handleEvent(liveTurn, {type:'message_ids', turn_id:'run-2',
                   assistant_id:42, assistant_ids:[41,42]})""")
    assert page.evaluate("conversation.payload()") == {"reply_to": 41, "quote": "同一段话"}


def test_fish_and_tools_share_one_reply_and_keep_earlier_text_reachable(page):
    page.route('**/api/shoal?*', lambda route: route.fulfill(json={'items': [
        {'slot': 1, 'title': '查长春天气', 'state': 'done'}]}))
    page.evaluate("""() => {
      messagesEl.replaceChildren();
      const turn = addAgent();
      turn.item = {role:'assistant', text:'', turn_id:'weather', segment:0};
      for (const event of [
        {type:'thinking', text:'检查日期'}, {type:'content', text:'派一条小鱼。'},
        {type:'tool_start', name:'delegate_fish'},
        {type:'shoal', session_id:sessionId, batch:'fish', finished:true},
        {type:'tool_end', name:'delegate_fish'}, {type:'thinking', text:'核对温度'},
        {type:'content', text:'查到了。'}, {type:'tool_start', name:'search'},
        {type:'tool_end', name:'search', result:'原始结果'},
        {type:'content', text:'搜索结果有缓存。'}, {type:'answer_break'},
        {type:'content', text:'宽城区今天晴。'}, {type:'answer'},
        {type:'message_ids', turn_id:'weather', assistant_id:44, assistant_ids:[41,42,43,44], memory_count:5},
      ]) handleEvent(turn, event);
      collapseProcess(turn);
    }""")
    row = page.locator('.msg.agent')
    expect(row).to_have_count(1)
    for selector in ['.avatar', '.bubble', '.process', '.cv-more', '.cv-trace', '.shoal-card']:
        expect(row.locator(selector)).to_have_count(1)
    expect(row.locator('.shoal-card')).to_contain_text('查长春天气')
    expect(row.locator('.cv-trace')).to_have_text('本次带入了 5 条记忆')
    expect(row.locator('.process[open]')).to_have_count(0)
    expect(row.locator('.content').last).to_be_visible()
    expect(row.locator('.content').last).to_have_text('宽城区今天晴。')
    assert page.evaluate('locateMessage(42)')
    expect(page.locator('.history-target')).to_have_text('查到了。')
    expect(page.locator('.history-target')).to_be_in_viewport()
    page.locator('.history-target').dispatch_event('pointerdown', {'pointerType': 'touch'})
    page.get_by_role('button', name='引用这条消息').click()
    assert page.evaluate('conversation.payload()') == {'reply_to': 42}


def test_history_groups_only_one_turn_and_selection_resolves_its_source(page):
    page.evaluate("""() => {
      messagesEl.replaceChildren();
      renderHistory([
        {id:31, role:'assistant', turn_id:'a', text:'第一段原文'},
        {id:32, role:'assistant', turn_id:'a', text:'第二段原文', memory_count:2},
        {id:33, role:'assistant', turn_id:'b', text:'另一轮'},
        {id:34, role:'user', text:'接着说'},
        {id:35, role:'assistant', turn_id:'b', text:'新的回答'},
      ]);
    }""")
    expect(page.locator('.agent')).to_have_count(3)
    row = page.locator('.agent').first
    expect(row.locator('.content')).to_have_text(['第一段原文', '第二段原文'])
    expect(row.locator('.cv-more')).to_have_count(1)
    expect(row.locator('.cv-trace')).to_have_count(1)
    row.locator('.content p').first.evaluate('p => getSelection().setBaseAndExtent(p.firstChild, 0, p.firstChild, 3)')
    row.locator('.cv-more').click()
    page.get_by_role('button', name='引用所选文字').click()
    assert page.evaluate('conversation.payload()') == {'reply_to': 31, 'quote': '第一段'}


def test_reloading_legacy_turn_without_segment_numbers_keeps_quoted_id(page):
    page.evaluate("""() => {
      window.reloadHistory = () => {
        messagesEl.replaceChildren();
        renderHistory([
          {id:31, role:'assistant', turn_id:'old', text:'第一段原文'},
          {id:32, role:'assistant', turn_id:'old', text:'第二段原文'},
        ]);
      };
      reloadHistory();
    }""")
    page.locator('.content').first.dispatch_event('pointerdown', {'pointerType': 'touch'})
    page.get_by_role('button', name='引用这条消息').click()
    assert page.evaluate('conversation.payload()') == {'reply_to': 31}
    page.evaluate('reloadHistory()')
    assert page.evaluate('conversation.payload()') == {'reply_to': 31}


def test_branch_double_click_creates_only_one_session(page):
    requests = []

    def create(route):
        requests.append(route.request)
        route.fulfill(json={"id": "fork", "title": "例题分支"})

    page.route("**/api/sessions/s0/branch", create)
    page.locator(".msg.agent").get_by_role("button", name="消息操作").click()
    action = page.get_by_role("button", name="从这里创建分支")
    action.evaluate("button => {button.click(); button.click()}")
    page.wait_for_function("sessionId === 'fork'")
    assert len(requests) == 1
    assert requests[0].method == "POST"
    assert requests[0].post_data_json == {"message_id": 12}


def test_stale_branch_does_not_switch_the_user_back(page):
    pending = []
    page.route("**/api/sessions/s0/branch", lambda route: pending.append(route))
    page.locator(".msg.agent").get_by_role("button", name="消息操作").click()
    with page.expect_request("**/branch"):
        page.get_by_role("button", name="从这里创建分支").click()
    page.get_by_role("button", name="关闭", exact=True).click()
    page.evaluate("switchSession('s1')")
    fork = {"id": "old-fork", "title": "旧会话的分支"}
    page.route("**/api/sessions", lambda r: r.fulfill(json={"sessions": [fork, {"id": "s1", "title": "当前"}]}))
    pending[0].fulfill(json=fork)
    expect(page.locator(".side-item-title").first).to_have_text(fork["title"])
    assert page.evaluate("sessionId") == "s1"


def test_search_discards_late_results_paginates_and_loads_old_conversation(page):
    held = []
    queries = []
    hit = {"session_id": "old", "title": "数学", "message_id": 27, "role": "assistant", "snippet": "例题<img>"}

    def answer(route):
        assert route.request.method == "POST"
        assert not urlsplit(route.request.url).query
        params = route.request.post_data_json
        queries.append(params)
        if params["q"] == "旧":
            held.append(route)
        elif params["offset"] == 0:
            route.fulfill(json={"items": [hit], "has_more": True})
        else:
            title = dict(hit, role="title", message_id=None, title="例题二", snippet="例题二")
            route.fulfill(json={"items": [title], "has_more": False})

    page.route("**/api/search", answer)
    page.route(
        "**/api/sessions/old/messages*",
        lambda r: r.fulfill(json={"history": [{"id": 27, "role": "assistant", "text": "这是例题"}]}),
    )
    page.click("#side-toggle")
    page.get_by_role("button", name="搜索会话").click()
    field = page.get_by_role("searchbox")
    field.fill("会" * 101)
    expect(page.locator("dialog[open] .cv-note")).to_contain_text("100")
    assert not queries
    with page.expect_request("**/api/search"):
        field.fill("旧")
    field.fill("例题")
    results = page.locator(".cv-result")
    expect(results).to_have_count(1)
    held[0].fulfill(json={"items": [dict(hit, snippet="过期结果")], "has_more": False})
    page.get_by_role("button", name="加载更多结果").click()
    expect(results).to_have_count(2)
    expect(results.first).to_contain_text("例题<img>")
    expect(results.locator("img")).to_have_count(0)
    assert queries[-1] == {"q": "例题", "limit": 20, "offset": 1}
    assert page.locator("dialog[open]").evaluate("d => d.scrollWidth <= d.clientWidth")
    results.first.click()
    expect(page.locator('[data-message-id="27"]')).to_be_in_viewport()
    expect(page.locator("dialog[open]")).to_have_count(0)


@pytest.mark.parametrize(
    "source,kind,path", [("memory", "memory", "memory/7"), ("growth", "diary", "memory/growth/7")]
)
def test_trace_reads_only_on_demand_and_corrects_with_login_scope(page, source, kind, path):
    reads, writes = [], []
    item = {"source": source, "id": 7, "kind": kind, "text": "数学<img>", "basis": "explicit", "day": ""}

    def trace(route):
        reads.append(route.request.url)
        route.fulfill(json={"items": [item]}, headers={"X-Memory-Scope": "current-user"})

    def edit(route):
        writes.append(route.request)
        item.update(text="代数", basis="edited")
        route.fulfill(json={"items": [{"text": "不相关的全库记录"}]})

    page.route("**/api/sessions/s0/messages/12/memories", trace)
    page.route(f"**/api/{path}", edit)
    page.on("dialog", lambda d: d.accept())
    assert not reads
    page.get_by_role("button", name="本次带入了 2 条记忆").click()
    panel = page.locator("dialog[open]")
    expect(panel).to_contain_text("数学<img>")
    expect(panel.locator("img")).to_have_count(0)
    expect(panel).to_contain_text("不可用")
    panel.get_by_role("button", name="纠正").click()
    panel.get_by_role("textbox").fill("代数")
    panel.get_by_role("button", name="保存修改").click()
    expect(panel).to_contain_text("代数")
    expect(panel).not_to_contain_text("不相关的全库记录")
    assert len(reads) == 2 and len(writes) == 1
    assert writes[0].method == "PATCH"
    assert writes[0].headers["x-memory-scope"] == "current-user"
    assert writes[0].headers["x-memory-action"] == "1"
    assert writes[0].post_data_json == {"text": "代数"}
    page.evaluate("window.dispatchEvent(new Event('pagehide'))")
    expect(panel).to_have_count(0)
    expect(page.locator("body")).not_to_contain_text("代数")


def test_trace_forgets_old_account_data_when_edit_is_rejected(page):
    pending = []
    item = {"source": "memory", "id": 7, "kind": "memory", "text": "原账号内容", "basis": "explicit"}
    items = [item, dict(item, id=8, text="另一条记录")]
    page.route(
        "**/api/sessions/s0/messages/12/memories",
        lambda r: r.fulfill(json={"items": items}, headers={"X-Memory-Scope": "old-user"}),
    )
    page.route("**/api/memory/7", lambda r: pending.append(r))
    page.on("dialog", lambda d: d.accept())
    page.get_by_role("button", name="本次带入了 2 条记忆").click()
    panel = page.locator("dialog[open]")
    editors = panel.get_by_role("button", name="纠正")
    editors.first.click()
    expect(editors).to_be_disabled()
    panel.get_by_role("button", name="取消").click()
    expect(editors.last).to_be_enabled()
    editors.first.click()
    panel.get_by_role("textbox").fill("原账号草稿")
    with page.expect_request("**/api/memory/7"):
        panel.get_by_role("button", name="保存修改").click()
    expect(panel.get_by_role("textbox")).to_be_disabled()
    expect(panel.get_by_role("button", name="取消")).to_be_disabled()
    pending[0].fulfill(status=412, json={"detail": "换号"})
    expect(page.locator("#status")).to_contain_text("登录")
    expect(page.locator(".cv-sheet")).to_have_count(0)
