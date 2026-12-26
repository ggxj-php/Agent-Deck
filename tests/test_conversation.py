import json

import pytest
from fastapi.testclient import TestClient

from deck import auth, core, db, memory_history, store
from deck.web import app as web
from deck.web.live import Hub


@pytest.fixture
def chats(tmp_path, monkeypatch):
    monkeypatch.setattr(db, 'DB_PATH', str(tmp_path / 'chat.sqlite'))
    monkeypatch.setattr(db, '_ready', False)
    with db.cursor() as conn:
        conn.executemany('INSERT INTO users(id,name,password_hash,invite_code,created_at) '
                         "VALUES(?,?,'-',?,1)", [(1, 'alice', 'a'), (2, 'bob', 'b')])
    client = TestClient(web.app)
    client.cookies.set(auth.COOKIE_NAME, auth.issue_token(1))
    monkeypatch.setattr(web, 'hub', Hub())
    monkeypatch.setattr(web.memory_growth, 'ticket', lambda _: None)
    monkeypatch.setattr(web, '_checkpoint_file', lambda sid: str(tmp_path / sid))
    monkeypatch.setattr(web.state_store, 'get_for', lambda *a: None)
    monkeypatch.setattr(web.state_store, 'set_for', lambda *a: None)
    sid = store.create(1, '先前的安排')['id']
    other = store.create(2, '别人家的安排')['id']
    store.save_messages(sid, [
        {'role': 'user', 'content': '同一句'},
        {'role': 'assistant', 'content': '先去杭州，再去上海。', 'reasoning_content': '隐私'},
        {'role': 'user', 'content': '隐私', 'internal': True},
        {'role': 'tool', 'content': '隐私'},
        {'role': 'user', 'content': '[系统自动附加图片]隐私'},
        {'role': 'user', 'content': '同一句'},
        {'role': 'user', 'content': '发个文件\n[附件 #abcd uploads/abcd.txt（x，1KB）：隐私]'},
        {'role': 'assistant', 'content': '再去杭州【余杭】[[artifact:1234567890abcdef|图]]'},
        {'role': 'user', 'content': '下文【上一轮中断检查点】隐私'},
    ])
    store.save_messages(other, [{'role': 'user', 'content': '杭州 隐私'}])
    yield client, sid, other
    client.close()


def rows(sid):
    return store.display(store.load_messages(sid, with_ids=True), with_ids=True)


def test_ids_survive_model_projection_duplicates_and_compression(chats):
    c, sid, other = chats
    initial = rows(sid)
    history = store.load_messages(sid, for_model=True)
    store.save_messages(sid, history + [{'role': 'user', 'content': '同一句'}])
    assert rows(sid)[:-1] == initial
    assert rows(sid)[-1]['id'] > initial[-1]['id']
    store.save_messages(sid, store.load_messages(sid, for_model=True)[5:])
    assert rows(sid)[0]['id'] == initial[2]['id']
    path = f'/api/sessions/{sid}/messages'
    page = c.get(path, params={'limit': 1, 'before': initial[3]['id']}).json()
    assert page['history'] == [initial[2]]
    assert c.get(path, params={'anchor': initial[0]['id']}).status_code == 404
    assert rows(other)[0]['text'] == '杭州 隐私'


def test_search_all_owned_sessions_redaction_and_exact_jump(chats):
    c, sid, other = chats
    for _ in range(202):
        store.create(1)
    assert sid not in [s['id'] for s in store.list_for_user(1)]
    def search(q, offset=0):
        res = c.post('/api/search', json={'q': q, 'limit': 1, 'offset': offset})
        assert res.status_code == 200
        assert 'no-store' in res.headers['cache-control']
        return res.json()
    assert search('隐私')['items'] == []
    assert search('%')['items'] == []
    assert search('安排')['items'][0]['message_id'] is None
    assert search('杭州')['has_more']
    item = search('杭州', 1)['items'][0]
    assert item['session_id'] == sid and item['message_id'] == rows(sid)[1]['id']
    page = c.get(f'/api/sessions/{sid}/messages', params={'anchor': item['message_id'], 'limit': 2}).json()
    assert len(page['history']) == 2 and page['has_newer']
    assert item['message_id'] in [m['id'] for m in page['history']]
    more = c.get(f'/api/sessions/{sid}/messages', params={'after': page['newest_id'], 'limit': 1}).json()
    assert more['history'][0]['id'] > page['newest_id']


def test_history_keeps_turn_together_at_page_edges_and_in_a_branch(chats):
    c, sid, _ = chats
    ids = store.save_messages(sid, [
        {'role': 'user', 'content': '天气'},
        {'role': 'assistant', 'content': '去看看'},
        {'role': 'tool', 'content': '内部'},
        {'role': 'assistant', 'content': '天气晴'},
        {'role': 'user', 'content': '好'},
    ], answer_turns={1: ('sun', 0), 3: ('sun', 1)})
    path = f'/api/sessions/{sid}/messages'
    assert len(c.get(path, params={'limit': 1, 'anchor': ids[1]}).json()['history']) == 1
    for params in [{'anchor': ids[0]}, {'anchor': ids[1]}, {'anchor': ids[3]}, {'before': ids[4]}, {'after': ids[0]}]:
        page = c.get(path, params={'limit': 1, 'whole_turns': True, **params}).json()
        expected = [ids[1], ids[3]] if 'after' in params else [ids[0], ids[1], ids[3]]
        assert [item['id'] for item in page['history']] == expected
        assert page['has_more'] == ('after' in params) and page['has_newer']
        assert (page['oldest_id'], page['newest_id']) == (expected[0], ids[3])
    fork = web.conversation.branch(1, sid, ids[3])
    first, second = rows(fork['id'])[-2:]
    assert first['turn_id'] == second['turn_id'] != 'sun'
    assert [first['id'], second['id']] != [ids[1], ids[3]]


def test_reconnect_page_includes_the_question_before_a_long_partial_answer(chats):
    c, sid, _ = chats
    messages = [{'role': 'user', 'content': '上一轮'}, {'role': 'assistant', 'content': '已完成'},
                {'role': 'user', 'content': '本轮提问'}]
    messages.extend({'role': 'assistant', 'content': f'第{i}段'} for i in range(31))
    ids = store.save_messages(sid, messages, answer_turns={i + 3: ('live', i) for i in range(31)})
    path = f'/api/sessions/{sid}/messages'
    params = {'limit': 30, 'whole_turns': True}
    latest = c.get(path, params=params).json()
    assert latest['oldest_id'] == ids[2]
    assert [item['id'] for item in latest['history']] == ids[2:]
    earlier = c.get(path, params={**params, 'before': latest['oldest_id']}).json()
    assert [item['id'] for item in earlier['history']] == ids[:2]


def test_branch_copies_only_visible_prefix_and_remaps_replies(chats):
    c, sid, other = chats
    history = store.load_messages(sid, for_model=True)
    original = rows(sid)
    history[5]['_reply'] = {'id': original[1]['id'], 'role': 'assistant', 'text': '再去上海'}
    store.save_messages(sid, history)
    def branch(s, mid):
        return c.post(f'/api/sessions/{s}/branch', json={'message_id': mid})
    assert branch(other, rows(other)[0]['id']).status_code == 404
    assert branch(sid, rows(other)[0]['id']).status_code == 404
    assert branch(sid, store.load_messages(sid, with_ids=True)[2]['_msg_id']).status_code == 404
    res = branch(sid, rows(sid)[4]['id'])
    assert res.status_code == 200
    new = res.json()['id']
    history = rows(new)
    assert len(history) == 5 and len(rows(sid)) == 6
    assert history[2]['reply']['id'] == history[1]['id'] != original[1]['id']
    raw = json.dumps(store.load_messages(new), ensure_ascii=False)
    for secret in ['隐私', '下文', 'artifact:', 'uploads/', 'tool']:
        assert secret not in raw
    store.delete(1, sid)
    assert rows(new) == history


def test_reply_is_checked_and_separate_from_new_text(chats, monkeypatch):
    c, sid, other = chats
    sent = []

    class Agent(web.DeckAgent):
        def ask_stream(self, text, *_):
            self.messages.append({'role': 'user', 'content': text, **self.user_meta})
            sent.append((self.memory_source, core._sendable(self.messages)))
            self.messages.append({'role': 'assistant', 'content': '好呀'})
            yield {'type': 'done'}

    monkeypatch.setattr(web, 'DeckAgent', Agent)
    def send(mid, quote):
        return c.post('/api/chat', json={'session_id': sid, 'message': '第二站呢',
                                        'reply_to': mid, 'quote': quote})
    target = rows(sid)[1]['id']
    assert send(rows(other)[0]['id'], '杭州').status_code == 404
    assert send(target, '不存在').status_code == 422
    assert send(target, '再去上海').status_code == 200
    assert sent[0][0] == '第二站呢'
    projection = sent[0][1][-1]
    assert '再去上海' in projection['content'] and '第二站呢' in projection['content']
    assert '_reply' not in projection and '_msg_id' not in projection
    assert rows(sid)[-2]['text'] == '第二站呢'
    assert rows(sid)[-2]['reply'] == {'id': target, 'role': 'assistant', 'text': '再去上海'}
    original = store.load_messages(sid)[-2]
    assert memory_history._original(json.dumps(original)) == '第二站呢'
    assert memory_history._original(json.dumps({**original, '_branched': True})) is None


def test_picture_description_stays_out_of_plain_text_review_after_reload(chats):
    _, sid, _ = chats
    parts = [{'type': 'text', 'text': '一幅水彩画'},
             {'type': 'image_url', 'image_url': {'url': 'data:image/png;base64,YWJj'}}]
    store.save_messages(sid, [{'role': 'user', 'content': parts}])
    store.save_messages(sid, store.load_messages(sid, for_model=True))
    saved, = store.load_messages(sid)
    assert saved['content'] == '一幅水彩画' and 'data:image/' not in json.dumps(saved)
    assert memory_history._original(json.dumps(saved)) is None
    assert core._sendable([saved]) == [{'role': 'user', 'content': '一幅水彩画'}]


def _ids(response):
    events = [json.loads(line[6:]) for line in response.text.splitlines()
              if line.startswith('data: {')]
    return [e for e in events if e.get('type') == 'message_ids']


@pytest.mark.parametrize('fail_first', [False, True])
def test_live_ids_align_with_history_and_only_latest_answer_has_refs(chats, monkeypatch, fail_first):
    c, sid, _ = chats
    save = store.save_messages
    refs = [{'source': 'memory', 'id': 1, 'tag': 'c' * 32}]

    def one_failure(*args, **kwargs):
        monkeypatch.setattr(store, 'save_messages', save)
        raise OSError('busy')

    if fail_first:
        monkeypatch.setattr(store, 'save_messages', one_failure)

    class Agent(web.DeckAgent):
        def ask_stream(self, text, *_):
            self.messages.append({'role': 'user', 'content': text, **self.user_meta})
            self.memory_refs = refs
            self.messages.append({'role': 'assistant', 'content': '先看看'})
            yield {'type': 'thinking', 'text': '不公开'}
            self.messages.append({'role': 'assistant', 'content': '第一站'})
            yield {'type': 'done'}

    monkeypatch.setattr(web, 'DeckAgent', Agent)
    previous = rows(sid)
    for _ in range(2):
        resp = c.post('/api/chat', json={'session_id': sid, 'message': '同一句'})
        tid = resp.headers['X-Turn-Id']
        events = _ids(resp)
        current = rows(sid)
        assert current[:-3] == previous
        assert events[-1]['user_id'] == current[-3]['id']
        if len(events) == 2:
            assert events[0]['user_id'] == events[-1]['user_id'] and events[0]['assistant_id'] is None
        assert events[-1]['assistant_id'] == current[-1]['id']
        assert events[-1]['assistant_ids'] == [current[-2]['id'], current[-1]['id']]
        page = c.get(f'/api/sessions/{sid}/messages', params={'limit': 2}).json()
        assert [(p['turn_id'], p['segment']) for p in page['history']] == [(tid, 0), (tid, 1)]
        assert web.conversation.resolve_reply(sid, reply_turn_id=tid, quote='先看')['id'] == current[-2]['id']
        assert events[-1]['memory_count'] == current[-1]['memory_count'] == 1
        assert 'memory_count' not in current[-2] and refs[0]['tag'] not in resp.text
        assert store.load_messages(sid)[-1]['_turn_id'] == tid
        params = {'session_id': sid, 'turn_id': tid}
        assert _ids(c.get('/api/chat/live/stream', params=params)) == events
        params['turn_id'] = 'wrong'
        assert c.get('/api/chat/live/stream', params=params).status_code == 409
        assert c.get('/api/chat/live', params=params).json()['assistant_id'] == current[-1]['id']
        previous = current


@pytest.mark.parametrize('stopped', [True, False])
def test_initial_user_saved_before_preflight_survives_failure(chats, monkeypatch, stopped):
    c, sid, _ = chats
    previous = rows(sid)

    class Agent(web.DeckAgent):
        def ask_stream(self, text, *_):
            if not stopped:
                raise OSError('预检失败')
            self.messages[1:] = [{'role': 'user', 'content': '【之前聊过的内容已经压成摘要了，接着聊就好】\n摘要'}]
            web.hub.live(sid).cancel()
            yield {'type': 'compressed'}

    monkeypatch.setattr(web, 'DeckAgent', Agent)
    resp = c.post('/api/chat', json={'session_id': sid, 'message': '新问题'})
    assert rows(sid) == [*previous, {'role': 'user', 'text': '新问题', 'id': _ids(resp)[0]['user_id']}]
    assert not web.hub.live(sid).advance_queue


def test_offline_confirmation_is_a_durable_visible_question_only(chats, monkeypatch):
    c, sid, _ = chats
    ask = {'question': '去哪儿？', 'options': ['杭州', '上海'], 'allow_custom': True}

    class Agent(web.DeckAgent):
        def ask_stream(self, text, *_):
            self.messages.append({'role': 'user', 'content': text, **self.user_meta})
            yield {'type': 'await_user', **ask, 'arguments': '不能公开'}
            yield {'type': 'done', 'awaiting': True}

    monkeypatch.setattr(web, 'DeckAgent', Agent)
    resp = c.post('/api/chat', json={'session_id': sid, 'message': '选目的地'})
    question = rows(sid)[-1]
    assert question == {'role': 'assistant', 'id': _ids(resp)[-1]['assistant_id'],
                        'text': ask['question'], 'await_user': ask, 'turn_id': resp.headers['X-Turn-Id'], 'segment': 0}
    assert web.hub.live(sid).awaiting_user and not web.hub.live(sid).advance_queue
    assert '_await_user' not in core._sendable(store.load_messages(sid, for_model=True))[-1]
    branch = web.conversation.branch(1, sid, question['id'])
    assert 'await_user' not in rows(branch['id'])[-1]


def test_stopped_quote_matches_only_published_text(chats, monkeypatch):
    c, sid, _ = chats

    class Agent(web.DeckAgent):
        def ask_stream(self, text, *_):
            self.messages.append({'role': 'user', 'content': text, **self.user_meta})
            if text == '开始':
                yield {'type': 'content', 'text': '刚说到第三站'}
                assert web.hub.live(sid).cancel()
                yield {'type': 'content', 'text': '未公开'}
            else:
                self.messages.append({'role': 'assistant', 'content': '好'})
                yield {'type': 'done'}

    monkeypatch.setattr(web, 'DeckAgent', Agent)
    first = c.post('/api/chat', json={'session_id': sid, 'message': '开始'})
    tid = first.headers['X-Turn-Id']
    mid = _ids(first)[-1]['assistant_id']
    assert rows(sid)[-1] == {'role': 'assistant', 'text': '刚说到第三站', 'id': mid, 'turn_id': tid, 'segment': 0}
    body = {'session_id': sid, 'message': '详细说', 'reply_turn_id': tid, 'after_turn_id': tid}
    assert c.post('/api/chat', json={**body, 'reply_turn_id': 'other', 'quote': '第三站'}).status_code == 422
    assert c.post('/api/chat', json={**body, 'quote': '未公开'}).status_code in (404, 422)
    assert c.post('/api/chat', json={**body, 'quote': '第三站'}).status_code == 200
    assert rows(sid)[-2]['reply'] == {'role': 'assistant', 'id': mid, 'text': '第三站'}
    assert c.post('/api/chat', json={**body, 'quote': '第三站'}).status_code == 409


def test_branch_never_rehydrates_old_upload(chats, monkeypatch):
    c, sid, _ = chats
    ids = store.save_messages(sid, [{'role': 'user', 'content': '截图[图片 #abc123]\n'
                                    '[图片 #abc123 uploads/abc123.jpg：[状态] 隐藏摘要]'}])
    assert not c.post('/api/search', json={'q': '隐藏摘要'}).json()['items']
    marker = core.uploads.marker_text([{'id': 'abc123', 'path': 'uploads/x.png'}], {'abc123': '[状态] 测试'})
    assert marker.count(']') == 1
    branch = c.post(f'/api/sessions/{sid}/branch', json={'message_id': ids[-1]}).json()
    messages = store.load_messages(branch['id'], for_model=True)
    assert messages[0]['content'] == '截图'
    monkeypatch.setattr(core.uploads, 'data_url', lambda *a, **kw: pytest.fail('不应读旧图'))
    core._rehydrate([{'role': 'system'}, {**messages[0], 'content': '[图片 #abc123]'}], owner=1)


def test_same_text_different_segments_cannot_silently_switch_target(chats):
    c, sid, _ = chats
    msg = {'role': 'assistant', 'content': '相同的句子', '_turn_id': 'turn-x'}
    ids = store.save_messages(sid, [msg, msg])
    for i in (0, 1):
        ref = web.conversation.resolve_reply(sid, quote='相同', reply_turn_id='turn-x', reply_segment=i)
        assert ref['id'] == ids[i]
    for segment in (-1, 2, None):
        with pytest.raises(ValueError):
            web.conversation.resolve_reply(sid, quote='相同', reply_turn_id='turn-x', reply_segment=segment)
    req = {'session_id': sid, 'message': '看看', 'reply_segment': 0}
    assert c.post('/api/chat', json=req).status_code == 422
    persisted = store.load_messages(sid, for_model=True)
    store.save_messages(sid, persisted, answer_turns={0: ('turn-x', 0), 1: ('turn-x', 1)})
    store.save_messages(sid, store.load_messages(sid, for_model=True)[1:])
    with pytest.raises(ValueError):
        web.conversation.resolve_reply(sid, quote='相同', reply_turn_id='turn-x', reply_segment=0)
    assert web.conversation.resolve_reply(sid, quote='相同', reply_turn_id='turn-x', reply_segment=1)['id'] == ids[1]


def test_stopped_after_todo_nudge_keeps_separate_ids(chats, monkeypatch):
    c, sid, _ = chats
    save = store.save_messages

    def late_save(*args, **kwargs):
        if not kwargs.get('answer_turns'):
            raise OSError('初次保存和部分保存都失败')
        return save(*args, **kwargs)

    monkeypatch.setattr(store, 'save_messages', late_save)

    class Agent(web.DeckAgent):
        def ask_stream(self, text, *_):
            self.messages.append({'role': 'user', 'content': text, **self.user_meta})
            yield {'type': 'content', 'text': '第一段'}
            self.messages.extend([{'role': 'assistant', 'content': '第一段'},
                                  {'role': 'user', 'internal': True, 'content': '内部收尾'}])
            yield {'type': 'answer_break'}
            yield {'type': 'content', 'text': '第二段'}
            assert web.hub.live(sid).cancel()
            yield {'type': 'content', 'text': '未公开'}

    monkeypatch.setattr(web, 'DeckAgent', Agent)
    response = c.post('/api/chat', json={'session_id': sid, 'message': '开始'})
    parts = rows(sid)[-2:]
    assert [item['text'] for item in parts] == ['第一段', '第二段']
    assert _ids(response)[-1]['assistant_ids'] == [item['id'] for item in parts]
    assert _ids(response)[-1]['user_id'] == rows(sid)[-3]['id']
