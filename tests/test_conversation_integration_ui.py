"""用真实浏览器和临时 HTTP 服务跑通聊天操作。模型与聊天库沿用队列测试的隔离环境。"""
import socket
import threading
from urllib.parse import urlsplit

import pytest

pytest.importorskip('playwright.sync_api')
import uvicorn  # noqa: E402
from playwright.sync_api import expect  # noqa: E402
from test_chat_queue import chat, wait_idle, web  # noqa: E402,F401
from test_sidebar_ui import browser  # noqa: E402,F401

from deck import auth, memory, settings, store  # noqa: E402


@pytest.fixture
def site(chat, browser, tmp_path, monkeypatch):  # noqa: F811
    monkeypatch.setenv('TAFFY_MEMORY_DB', str(tmp_path / 'private.sqlite'))
    monkeypatch.delenv('BGE_TOKEN', raising=False)
    admin = tmp_path / 'admin.json'
    admin.write_text('{"memory_semantic": false}', encoding='utf-8')
    monkeypatch.setattr(settings, 'SETTINGS_PATH', str(admin))
    monkeypatch.setattr(settings, '_cache', None)
    config = uvicorn.Config(web.app, lifespan='off', ws='none', log_config=None, access_log=False)
    server = uvicorn.Server(config)
    with socket.socket() as sock:
        sock.bind(('127.0.0.1', 0))
        sock.listen()
        origin = f'http://127.0.0.1:{sock.getsockname()[1]}'
        thread = threading.Thread(target=server.run, kwargs={'sockets': [sock]}, daemon=True)
        thread.start()
        context = browser.new_context(viewport={'width': 360, 'height': 740}, locale='zh-CN')
        context.add_cookies([{'name': auth.COOKIE_NAME, 'value': chat.c.cookies[auth.COOKIE_NAME], 'url': origin}])

        def local_only(route):
            url = route.request.url
            if not url.startswith(origin + '/'):
                return route.abort()
            path = urlsplit(url).path
            # 仅放行本次需要的本地接口，避免触发其它子系统。
            if not path.startswith('/api/') or path.startswith((
                '/api/auth/me', '/api/sessions', '/api/chat', '/api/memory', '/api/search',
            )):
                return route.continue_()
            route.fulfill(json={})

        context.route('**/*', local_only)
        context.set_default_timeout(6000)
        try:
            yield chat, context, origin
        finally:
            chat.release.set()
            context.close()
            server.should_exit = True
            thread.join(timeout=8)
            assert not thread.is_alive()


def test_search_correct_quote_and_branch(site):
    q, context, origin = site
    revision = memory.set_enabled(1, True)['revision']
    assert memory.remember(1, revision, '我养了梨树', '我养了梨树')
    refs = memory.trace_refs(memory.recall(1, '梨树')[1])
    _, target = store.save_messages(q.sid, [
        {'role': 'user', 'content': '阳台种什么？'},
        {'role': 'assistant', 'content': '先看梨树的叶子。', '_memory_refs': refs},
    ])
    # 从另一个会话开始，强制通过服务端定位，不能只在已加载的 DOM 中滚动。
    latest = store.create(1, '其他会话')['id']
    page = context.new_page()
    page.goto(origin)
    page.wait_for_function('sid => sessionId === sid', arg=latest)
    page.locator('#side-toggle').click()
    page.get_by_role('button', name='搜索会话').click()
    page.get_by_role('searchbox').fill('梨树')
    with page.expect_response(f'**/api/sessions/{q.sid}/messages?*anchor={target}') as anchor:
        page.locator('.cv-result').click()
    assert anchor.value.ok
    row = page.locator(f'.history-target[data-message-id="{target}"]')
    expect(row).to_be_in_viewport()
    row.get_by_role('button', name='本次带入了 1 条记忆').click()
    panel = page.locator('dialog[open]')
    expect(panel).to_contain_text('我养了梨树')
    panel.get_by_role('button', name='纠正').click()
    panel.get_by_role('textbox').fill('我养了桃树')
    page.once('dialog', lambda dialog: dialog.accept())
    panel.get_by_role('button', name='保存修改').click()
    expect(panel).to_contain_text('我养了桃树')
    records = q.device.get(f'/api/sessions/{q.sid}/messages/{target}/memories').json()['items']
    assert [record['text'] for record in records] == ['我养了桃树']
    panel.get_by_role('button', name='关闭', exact=True).click()
    row.get_by_role('button', name='消息操作').click()
    page.get_by_role('button', name='选段引用').click()
    page.get_by_role('textbox', name='消息原文').evaluate('el => el.setSelectionRange(2, 4)')
    page.get_by_role('button', name='引用所选文字').click()
    page.fill('#input', '为什么')
    page.click('#send')
    expect(page.locator('.msg.agent[data-message-id]').last).to_contain_text('收到为什么')
    asked = page.locator('.msg.user[data-message-id]').last
    expect(asked.get_by_role('button', name='查看引用原文')).to_contain_text('梨树')
    expect(page.locator('#send')).to_have_text('发送')
    asked.get_by_role('button', name='消息操作').click()
    page.get_by_role('button', name='从这里创建分支').click()
    page.wait_for_function('old => sessionId && sessionId !== old', arg=q.sid)
    fork = page.evaluate('sessionId')
    history = q.device.get(f'/api/sessions/{fork}/messages').json()['history']
    assert len(history) == 3 and history[1]['id'] != target
    assert 'memory_count' not in history[1]
    assert history[2]['reply'] == {'id': history[1]['id'], 'role': 'assistant', 'text': '梨树'}
    assert len(store.load_messages(q.sid)) == 4


def test_queued_reply_survives_closing_web_page(site):
    q, context, origin = site
    (target,) = store.save_messages(q.sid, [{'role': 'assistant', 'content': '车次列表'}])
    page = context.new_page()
    page.goto(origin)
    row = page.locator(f'.msg[data-message-id="{target}"]')
    expect(row).to_be_visible()
    page.fill('#input', '第一条')
    page.click('#send')
    expect(page.locator('#send')).to_have_text('停止')
    row.get_by_role('button', name='消息操作').click()
    page.get_by_role('button', name='引用这条消息').click()
    page.fill('#input', '查票价')
    page.click('#queue-add')
    expect(page.locator('[data-queue-id]')).to_contain_text('查票价')
    page.close()
    queued = q.device.get(q.path).json()['items']
    assert len(queued) == 1 and queued[0]['reply_to'] == target
    q.release.set()
    wait_idle(q)
    assert [text for text, _ in q.calls] == ['第一条', '查票价']
    page = context.new_page()
    page.goto(origin)
    expect(page.locator('.msg.agent[data-message-id]')).to_have_count(3)
    expect(page.locator('.msg.agent').last).to_contain_text('收到查票价')
    page.get_by_role('button', name='查看引用原文').click()
    expect(page.locator(f'.history-target[data-message-id="{target}"]')).to_be_in_viewport()
