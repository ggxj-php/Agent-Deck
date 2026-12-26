"""真实 HTTP、Hub 线程和 SQLite；仅替换外部模型和工作区副作用。"""

import threading
import time
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from deck import auth, db, git_approval, store
from deck.web import app as web
from deck.web.live import Hub, Turn


@pytest.fixture
def chat(tmp_path, monkeypatch):
    monkeypatch.setattr(db, 'DB_PATH', str(tmp_path / 'test.sqlite'))
    monkeypatch.setattr(db, '_ready', False)
    with db.cursor() as conn:
        conn.executemany('INSERT INTO users(id,name,password_hash,invite_code,created_at) '
                         "VALUES(?,?,'-',?,1)", [(1, 'alice', 'a'), (2, 'bob', 'b')])
    sid = store.create(1)['id']
    client, device, other = (TestClient(web.app) for _ in range(3))
    for account, c in [(1, client), (1, device), (2, other)]:
        c.cookies.set(auth.COOKIE_NAME, auth.issue_token(account))
    monkeypatch.setattr(web, 'hub', Hub())
    monkeypatch.setattr(web, '_checkpoint_file', lambda sid: str(tmp_path / sid))
    monkeypatch.setattr(web.memory_growth, 'ticket', lambda _: None)
    monkeypatch.setattr(web.state_store, 'get_for', lambda *a: None)
    monkeypatch.setattr(web.state_store, 'set_for', lambda *a: None)
    monkeypatch.setattr(web.shoal, 'stop_session', lambda *a: None)
    monkeypatch.setattr(web.sandbox, 'delete_session_workspace', lambda *a: True)
    monkeypatch.setattr(web.uploads, 'purge_session', lambda *a: 0)
    q = SimpleNamespace(c=client, device=device, other=other, sid=sid, user=auth.find_by_id(1),
                        path=f'/api/sessions/{sid}/queue', calls=[], mode='ok',
                        started=threading.Event(), release=threading.Event())

    class Agent(web.DeckAgent):
        def ask_stream(self, text, image, thinking, images):
            q.calls.append((text, thinking))
            self.messages.append({'role': 'user', 'content': text, **getattr(self, 'user_meta', {})})
            if text == '第一条':
                q.started.set()
                assert q.release.wait(10)
                if q.mode == 'crash':
                    raise RuntimeError('模型掉线')
                if q.mode in ('error', 'cut'):
                    yield {'type': q.mode}
                if q.mode == 'segments':
                    self.messages.append({'role': 'assistant', 'content': '收到第一条'})
                    yield {'type': 'content', 'text': '收到第一条'}
            self.cut_off = False
            self.messages.append({'role': 'assistant', 'content': f'收到{text}'})
            yield {'type': 'content', 'text': f'收到{text}'}
            yield {'type': 'done', 'awaiting': text == '第一条' and q.mode == 'awaiting'}

    monkeypatch.setattr(web, 'DeckAgent', Agent)
    yield q
    q.release.set()
    wait_idle(q)
    for c in (client, device, other):
        c.close()


def begin(q):
    # 不消费响应体，模拟发送成功后关闭页面。
    req = web.ChatRequest(session_id=q.sid, message='第一条')
    stream = web.chat(req, SimpleNamespace(headers={}, state=SimpleNamespace(user=q.user)))
    assert q.started.wait(3)
    return {'turn_id': stream.headers['x-turn-id'], 'request_id': 'req-1', 'message': '第二条'}


def wait_idle(q):
    end = time.monotonic() + 5
    while time.monotonic() < end:
        with web.chat_queue.guard(q.sid):  # 等交接完成；账号被封时不能依赖 HTTP 状态码
            turn = web.hub.live(q.sid)
            if not turn or not turn.state()['running']:
                return
        time.sleep(.01)
    pytest.fail('后台会话未结束')


def resume_request(snapshot):
    item = snapshot['items'][0]
    return {'id': item['id'], 'version': item['version']}


def test_device_edits_and_withdrawals_do_not_revive_on_retry(chat):
    q = chat
    body = begin(q)
    first = q.c.post(q.path, json=body)
    assert first.status_code == 200, first.text
    assert 'no-store' in q.device.get(q.path).headers['cache-control']
    item = first.json()['items'][0]
    assert q.device.get(q.path).json()['items'] == [item]
    assert q.other.get(q.path).status_code == 404
    assert q.other.post(q.path, json=body).status_code == 404
    path = f"{q.path}/{item['id']}"
    assert q.other.patch(path, json={'message': 'x'}).status_code == 404
    assert q.other.delete(path).status_code == 404
    edit = {'version': item['version'], 'message': '修改后'}
    assert q.device.patch(path, json=edit).status_code == 200
    assert q.c.patch(path, json=edit).status_code == 409
    assert q.c.delete(path, params={'version': item['version']}).status_code == 409
    again = q.c.post(q.path, json=body).json()['items']
    assert len(again) == 1 and again[0]['message'] == '修改后'
    assert q.c.delete(path, params={'version': again[0]['version']}).json()['items'] == []
    assert q.device.post(q.path, json=body).json()['items'] == []
    q.release.set()
    wait_idle(q)
    assert q.calls == [('第一条', None)]


def test_fifo_survives_disconnect_duplicate_posts_and_switches_streams(chat):
    q = chat
    body = begin(q)
    with ThreadPoolExecutor(2) as pool:
        posted = list(pool.map(lambda c: c.post(q.path, json=body), [q.c, q.device]))
    assert [r.status_code for r in posted] == [200, 200]
    assert q.c.post(q.path, json=dict(body, message='不同请求')).status_code == 409
    queued = q.c.post(q.path, json=dict(body, request_id='req-2', thinking=True)).json()
    assert len(queued['items']) == 2
    assert queued['running'] and queued['turn_id'] == body['turn_id'] and not queued['paused']
    assert q.c.post('/api/chat', json={'session_id': q.sid, 'message': '抢跑'}).status_code == 409
    assert q.c.delete(f'/api/sessions/{q.sid}').status_code == 409
    q.release.set()
    wait_idle(q)
    state = q.c.post(q.path, json=body).json()
    assert not state['items'] and not state['running'] and not state['paused']
    assert state['turn_id'] and state['turn_id'] != body['turn_id']
    assert q.calls == [('第一条', None), ('第二条', None), ('第二条', True)]
    assert [m['text'] for m in store.display(store.load_messages(q.sid))] == [
        '第一条', '收到第一条', '第二条', '收到第二条', '第二条', '收到第二条']
    params = {'session_id': q.sid, 'turn_id': body['turn_id'], 'since': 1}
    assert q.c.get('/api/chat/live/stream', params=params).status_code == 409
    params.update(turn_id=state['turn_id'], since=0)
    replay = q.c.get('/api/chat/live/stream', params=params)
    assert replay.headers['x-turn-id'] == state['turn_id'] and '收到第二条' in replay.text
    assert q.device.delete(f"{q.path}/{queued['items'][0]['id']}").status_code == 409


@pytest.mark.parametrize('mode', ['cut', 'error', 'crash', 'awaiting', 'stop', 'approval', 'ban',
                                  'save_failed'])
def test_queue_pauses_until_explicit_resume(chat, monkeypatch, mode):
    q = chat
    q.mode = mode
    body = begin(q)
    assert q.c.post(q.path, json=body).status_code == 200
    with monkeypatch.context() as patch:
        if mode == 'stop':
            assert q.c.post('/api/chat/stop', json={'session_id': q.sid,
                                                   'turn_id': body['turn_id']}).json()['ok']
        if mode == 'save_failed':
            def fail_save(*a, **kw):
                raise OSError('磁盘已满')
            patch.setattr(store, 'save_messages', fail_save)
        if mode == 'ban':
            auth.set_ban(1)
        if mode == 'approval':
            patch.setattr(git_approval, 'pending_approvals', lambda *a: [{'approval_id': 'a'}])
        q.release.set()
        wait_idle(q)
        if mode == 'ban':
            auth.clear_ban(1)
            q.c.cookies.set(auth.COOKIE_NAME, auth.issue_token(1))
        queued = q.c.get(q.path).json()
        assert queued['paused'] and queued['reason'] and len(queued['items']) == 1
        if mode == 'awaiting':
            assert '回答上一轮的问题' in queued['reason']
        if mode == 'approval':
            assert q.c.post(q.path + '/resume', json=resume_request(queued)).status_code == 409
    if mode == 'stop':
        interrupt = {'session_id': q.sid, 'after_turn_id': body['turn_id'], 'message': '插嘴'}
        assert q.c.post('/api/chat', json=interrupt).status_code == 200
        assert q.c.get(q.path).json()['paused']
    assert all(text != '第二条' for text, _ in q.calls)
    assert q.c.post(q.path + '/resume', json=resume_request(queued)).status_code == 200
    wait_idle(q)
    assert [text for text, _ in q.calls].count('第二条') == 1
    assert q.c.get(q.path).json()['items'] == []


def test_recovery_waits_for_user_and_deleted_session_cannot_be_replayed(chat, monkeypatch):
    q = chat
    original = Turn(q.sid, 1)
    web.hub._turns[q.sid] = original
    body = {'turn_id': original.id, 'request_id': 'job', 'message': '重启前'}
    try:
        q.c.post(q.path, json=body).raise_for_status()
    finally:
        original.finish()
    monkeypatch.setattr(web, 'hub', Hub())
    web.chat_queue.recover()
    state = q.device.get(q.path).json()
    assert state['paused'] and not state['running'] and not q.calls
    assert state['items'][0]['message'] == '重启前'
    assert q.c.delete(f'/api/sessions/{q.sid}').status_code == 200
    assert q.c.post(q.path + '/resume', json=resume_request(state)).status_code == 404
    assert q.c.post(q.path, json=body).status_code == 404
    assert not q.calls


def test_stale_turn_and_untrusted_reply_cannot_enter_the_queue(chat):
    q = chat
    body = begin(q)
    assert q.c.post(q.path, json=dict(body, turn_id='old')).status_code == 409
    for extra in ({'files': [{'id': 'x'}]}, {'images': ['x']}, {'message': '  '},
                  {'reply_turn_id': 'old', 'quote': '原话'}, {'reply_turn_id': body['turn_id']},
                  {'quote': '没有目标'}, {'reply_to': 1, 'reply_turn_id': body['turn_id']}):
        assert q.c.post(q.path, json={**body, **extra}).status_code == 422
    assert q.c.post(q.path, json=dict(body, reply_to=999999)).status_code == 404
    assert q.c.get(q.path).json()['items'] == []
    valid = dict(body, reply_turn_id=body['turn_id'], quote='收到第一条')
    assert q.c.post(q.path, json=valid).status_code == 200
    q.release.set()
    wait_idle(q)
    history = store.display(store.load_messages(q.sid, with_ids=True), with_ids=True)
    assert history[2]['reply'] == {'id': history[1]['id'], 'role': 'assistant', 'text': '收到第一条'}


def test_queued_segment_survives_cross_device_edit_retry_and_dispatch(chat):
    q = chat
    q.mode = 'segments'
    body = begin(q)
    assert q.c.post(q.path, json=dict(body, reply_segment=0)).status_code == 422
    cited = dict(body, reply_turn_id=body['turn_id'], quote='收到第一条', reply_segment=0)
    for invalid in (-1, True, '0', 2**63):
        assert q.c.post(q.path, json=dict(cited, reply_segment=invalid)).status_code == 422
    first = q.c.post(q.path, json=cited)
    assert first.status_code == 200, first.text
    item = first.json()['items'][0]
    assert item['reply_segment'] == 0
    assert q.device.get(q.path).json()['items'] == [item]
    assert q.device.post(q.path, json=dict(cited, reply_segment=1)).status_code == 409
    edit = q.device.patch(f"{q.path}/{item['id']}", json={'message': '已修改', 'version': item['version']})
    assert edit.json()['items'][0]['reply_segment'] == 0
    assert q.c.post(q.path, json=cited).json()['items'] == edit.json()['items']
    last = dict(cited, reply_segment=1, request_id='third', message='第三条')
    q.c.post(q.path, json=last).raise_for_status()
    q.release.set()
    wait_idle(q)
    history = store.display(store.load_messages(q.sid, with_ids=True), with_ids=True)
    assert history[3]['reply']['id'] == history[1]['id']
    assert history[5]['reply']['id'] == history[2]['id']
    assert q.calls == [('第一条', None), ('已修改', None), ('第三条', None)]
    assert q.c.post(q.path, json=cited).json()['items'] == []


def test_withdrawal_competing_with_dispatch_has_only_one_winner(chat):
    q = chat
    response = q.c.post(q.path, json=begin(q))
    assert response.status_code == 200
    item = response.json()['items'][0]
    with ThreadPoolExecutor(2) as pool:
        withdrawal = pool.submit(q.device.delete, f"{q.path}/{item['id']}")
        q.release.set()
        status = withdrawal.result().status_code
    wait_idle(q)
    count = [text for text, _ in q.calls].count('第二条')
    assert (status, count) in ((200, 0), (409, 1))


def test_resume_requires_the_reviewed_version_of_the_first_item(chat):
    q = chat
    q.mode = 'cut'
    body = begin(q)
    assert q.c.post(q.path, json=body).status_code == 200
    assert q.c.post(q.path, json=dict(body, request_id='third', message='第三条')).status_code == 200
    q.release.set()
    wait_idle(q)
    stale = resume_request(q.c.get(q.path).json())
    path = f"{q.path}/{stale['id']}"
    edit = q.device.patch(path, json={'version': stale['version'], 'message': '改写'})
    edited = resume_request(edit.json())
    assert q.c.post(q.path + '/resume', json=stale).status_code == 409
    assert q.device.delete(path).status_code == 200
    assert q.c.post(q.path + '/resume', json=edited).status_code == 409
    assert q.c.post(q.path + '/resume', json={}).status_code == 422
    assert q.calls == [('第一条', None)]


def test_dispatch_failure_before_user_save_keeps_the_item_for_review(chat, monkeypatch):
    q = chat
    body = begin(q)
    q.c.post(q.path, json=body).raise_for_status()

    def unavailable(*args, **kwargs):
        raise OSError('无法读取历史')

    # 第一轮已经读取过历史。让下一轮在后台线程启动后、首次写入用户消息前失败。
    with monkeypatch.context() as patch:
        patch.setattr(store, 'load_messages', unavailable)
        q.release.set()
        wait_idle(q)
    state = q.c.get(q.path).json()
    assert state['paused'] and state['items'][0]['message'] == '第二条'
    assert q.c.post(q.path + '/resume', json=resume_request(state)).status_code == 200
    wait_idle(q)
    assert q.calls == [('第一条', None), ('第二条', None)]


def test_approval_query_failure_stays_paused_across_unrelated_turns(chat, monkeypatch):
    q = chat
    body = begin(q)
    q.c.post(q.path, json=body).raise_for_status()

    def unavailable(*args):
        raise RuntimeError('审批状态不可用')

    with monkeypatch.context() as patch:
        patch.setattr(git_approval, 'pending_approvals', unavailable)
        q.release.set()
        wait_idle(q)
    assert q.c.get(q.path).json()['paused']
    q.started.clear()
    q.release.clear()
    another = dict(begin(q), request_id='third', message='第三条')
    assert q.c.post(q.path, json=another).json()['paused']
    q.release.set()
    wait_idle(q)
    assert [i['message'] for i in q.c.get(q.path).json()['items']] == ['第二条', '第三条']
    assert q.calls == [('第一条', None), ('第一条', None)]


def test_uncommitted_turn_after_restart_requires_fresh_confirmation(chat, monkeypatch):
    q = chat
    body = begin(q)
    original = q.c.post(q.path, json=body).json()
    q.c.post(q.path, json=dict(body, request_id='third', message='第三条')).raise_for_status()
    q.mode = 'cut'
    q.release.set()
    wait_idle(q)
    checked = resume_request(q.c.get(q.path).json())

    turn = Turn(q.sid, 1)

    def start_without_worker(req, user, interactive):
        web.hub._turns[q.sid] = turn
        return turn

    with monkeypatch.context() as patch:
        patch.setattr(web.chat_queue, '_start_chat', start_without_worker)
        try:
            running = q.c.post(q.path + '/resume', json=checked).json()
            assert running['running'] and [i['message'] for i in running['items']] == ['第三条']
            assert q.c.delete(f"{q.path}/{checked['id']}").status_code == 409
        finally:
            turn.finish()
    monkeypatch.setattr(web, 'hub', Hub())
    web.chat_queue.recover()
    state = q.c.get(q.path).json()
    assert state['paused'] and '核对' in state['reason']
    assert [i['message'] for i in state['items']] == ['第二条', '第三条']
    assert resume_request(state) != checked
    assert q.device.post(q.path + '/resume', json=checked).status_code == 409
    assert q.c.post(q.path, json=body).json()['items'][0]['id'] == original['items'][0]['id']
    assert q.calls == [('第一条', None)]


def test_invented_live_quote_pauses_without_skipping_to_the_next_message(chat):
    q = chat
    body = begin(q)
    cited = dict(body, reply_turn_id=body['turn_id'], quote='不存在的内容')
    q.c.post(q.path, json=cited).raise_for_status()
    q.c.post(q.path, json=dict(body, request_id='third', message='第三条')).raise_for_status()
    q.release.set()
    wait_idle(q)
    state = q.c.get(q.path).json()
    assert state['paused'] and '引用' in state['reason'] and len(state['items']) == 2
    assert q.calls == [('第一条', None)]
    first = state['items'][0]
    remaining = q.device.delete(f"{q.path}/{first['id']}").json()
    assert remaining['paused'] and '引用' not in remaining['reason']
    q.c.post(q.path + '/resume', json=resume_request(remaining)).raise_for_status()
    wait_idle(q)
    assert q.calls == [('第一条', None), ('第三条', None)]


def test_unconfirmed_active_row_is_visible_when_storage_recovers(chat, monkeypatch):
    from deck.web import chat_queue as queue_module

    q = chat
    body = begin(q)
    q.c.post(q.path, json=body).raise_for_status()
    q.c.post(q.path, json=dict(body, request_id='third', message='第三条')).raise_for_status()

    def unavailable(*args):
        raise OSError('收尾时数据库不可用')

    with monkeypatch.context() as patch:
        patch.setattr(queue_module, '_confirm_delivery', unavailable)
        patch.setattr(queue_module, '_pause', unavailable)
        q.release.set()
        wait_idle(q)
    state = q.c.get(q.path).json()
    assert [item['message'] for item in state['items']] == ['第二条', '第三条']
    assert state['paused'] and '核对历史' in state['reason']
    front = state['items'][0]
    remaining = q.c.delete(f"{q.path}/{front['id']}?version={front['version']}").json()
    assert remaining['paused'] and remaining['items'][0]['message'] == '第三条'
    assert '可能已经发出' not in remaining['reason']
    assert q.calls == [('第一条', None), ('第二条', None)]
