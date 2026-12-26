"""引用、分支和搜索共用的可见正文。永远不从工具结果或推理字段提取。"""
import json
import re
import time
import uuid
from itertools import islice

from . import db, store
from .tools.render import strip_marks

_UPLOAD_LINE = re.compile(r'^\[(?:附件|图片) #[0-9a-f]+[ \t]+uploads/[^\r\n]*\]\r?$', re.I | re.M)
_UPLOAD = re.compile(r'\[(?:附件|图片) #[0-9a-f]+(?:\s+uploads/[^\]]*)?\]', re.I)
_STICKER = re.compile(r'\[sticker:[^\]]*\]', re.I)


def _decode(row):
    try:
        data = json.loads(row['payload'])
    except (ValueError, TypeError, RecursionError):
        return None
    if isinstance(data, dict):
        data['_msg_id'] = row['id']
        return data
    return None


def message(owner, sid, mid):
    if not 0 < mid < 2**63:
        return None
    with db.cursor() as conn:
        row = conn.execute('SELECT m.id,m.payload FROM messages m JOIN sessions s ON s.id=m.session_id '
                           'WHERE s.user_id=? AND s.id=? AND m.id=?', (owner, sid, mid)).fetchone()
    return _decode(row) if row else None


def _plain(text):
    text = _UPLOAD_LINE.sub('', strip_marks(text))
    return _STICKER.sub('', _UPLOAD.sub('', text)).strip()


def _visible(row):
    msg = _decode(row)
    if not msg:
        return None
    items = store.display([msg], with_ids=True)
    if not items:
        return None
    item = items[0]
    item['text'] = _plain(item['text'])
    return item


def resolve_reply(sid, reply_to=None, quote=None, reply_turn_id=None, reply_segment=None):
    """调用方已验证会话归属。生成中的引用必须在相应轮次真正落库后核对。"""
    selected = (quote or '').strip()
    if len(selected) > 2000:
        raise ValueError('引用文字最多 2000 字')
    if reply_segment is not None and (not reply_turn_id or not 0 <= reply_segment < 2**63):
        raise ValueError('请指定生成中的轮次和有效段落')
    if reply_to is None and reply_turn_id is None:
        if selected:
            raise ValueError('请选择引用的消息')
        return None
    if reply_turn_id is not None and (reply_to is not None or not selected or not reply_turn_id):
        raise ValueError('请指定一条回复和已显示的引用文字')
    found = None
    visible = False
    with db.cursor() as conn:
        if reply_turn_id is not None:
            candidates = conn.execute(
                "SELECT id,payload,json_extract(payload,'$._turn_segment') AS segment FROM messages WHERE session_id=? "
                "AND CASE WHEN json_valid(payload) THEN json_extract(payload,'$._turn_id') END=? "
                "ORDER BY seq", (sid, reply_turn_id))
        elif 0 < reply_to < 2**63:
            candidates = conn.execute('SELECT id,payload FROM messages WHERE session_id=? AND id=?',
                                      (sid, reply_to))
        else:
            raise KeyError('消息不存在')
        for ordinal, row in enumerate(candidates):
            item = _visible(row)
            if not item or (reply_turn_id and item['role'] != 'assistant'):
                continue
            visible = True
            if reply_segment is not None:
                segment = row['segment'] if row['segment'] is not None else ordinal
                if segment != reply_segment:
                    continue
            if selected and selected not in item['text']:
                continue
            if not item['text']:
                raise ValueError('这条消息没有可引用的文字')
            if found:
                raise ValueError('多段回复包含相同的文字，请重新选择原文')
            found = {'id': row['id'], 'role': item['role'], 'text': selected or item['text'][:500]}
    if found:
        return found
    if visible:
        raise ValueError('引用和原文不一致，请重新选择')
    raise KeyError('引用的消息已不可用')


def branch(owner, sid, mid):
    """同一事务读取原会话并只写入公开文字。新消息有独立 id。"""
    new_sid = uuid.uuid4().hex
    now = time.time()
    with db.cursor() as conn:
        conn.execute('BEGIN IMMEDIATE')
        src = conn.execute('SELECT title FROM sessions WHERE id=? AND user_id=?', (sid, owner)).fetchone()
        if not src:
            raise KeyError('会话不存在')
        title = '分支 · ' + (_plain(src['title']) or '新会话')[:55]
        conn.execute('INSERT INTO sessions(id,user_id,title,created_at,updated_at) VALUES(?,?,?,?,?)',
                     (new_sid, owner, title, now, now))
        mapping = {}
        turns = {}
        for row in conn.execute('SELECT id,payload,ts FROM messages WHERE session_id=? ORDER BY seq', (sid,)):
            item = _visible(row)
            if not item:
                continue
            body = {'role': item['role'], 'content': item['text'] or '（原消息仅含媒体或附件）',
                    '_branched': True}
            if tid := item.get('turn_id'):
                if tid not in turns:
                    turns[tid] = uuid.uuid4().hex
                body['_turn_id'] = turns[tid]
                if 'segment' in item:
                    body['_turn_segment'] = item['segment']
            ref = item.get('reply')
            if ref and ref['id'] in mapping:
                body['_reply'] = {**ref, 'id': mapping[ref['id']]}
            mapping[row['id']] = conn.execute(
                'INSERT INTO messages(session_id,seq,payload,ts) VALUES(?,?,?,?)',
                (new_sid, len(mapping), json.dumps(body, ensure_ascii=False), row['ts'])).lastrowid
            if row['id'] == mid:
                break
        else:
            raise KeyError('找不到这条消息')
    return {'id': new_sid, 'title': title}


def _matches(conn, owner, pattern):
    sessions = conn.execute('SELECT id,title FROM sessions WHERE user_id=? ORDER BY updated_at DESC,id',
                            (owner,))
    for session in sessions:
        sid = session['id']
        title = _plain(session['title']) or '新会话'
        if pattern.search(title):
            yield {'session_id': sid, 'title': title, 'message_id': None, 'role': 'title', 'snippet': title}
        for row in conn.execute('SELECT id,payload FROM messages WHERE session_id=? ORDER BY seq DESC',
                                (sid,)):
            item = _visible(row)
            if not item:
                continue
            text = item['text']
            match = pattern.search(text)
            if match:
                start, end = max(0, match.start() - 40), match.end() + 65
                snippet = ('…' if start else '') + text[start:end] + ('…' if end < len(text) else '')
                yield {'session_id': sid, 'title': title, 'message_id': row['id'],
                       'role': item['role'], 'snippet': snippet}


def search(owner, query, limit, offset):
    pattern = re.compile(re.escape(query), re.IGNORECASE)
    with db.cursor() as conn:
        items = list(islice(_matches(conn, owner, pattern), offset, offset + limit + 1))
    return {'items': items[:limit], 'has_more': len(items) > limit}
