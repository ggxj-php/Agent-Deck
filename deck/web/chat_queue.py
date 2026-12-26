"""单进程 Hub 的会话发送队列。HTTP 连接只负责提交和查看，推进由上一轮收尾触发。"""

import hashlib
import json
import logging
import threading
from contextlib import contextmanager
from typing import Annotated

from fastapi import HTTPException, Path, Query, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field

from .. import auth, conversation, db, git_approval, store

MAX_PENDING = 20
_UNCERTAIN = '队首可能已经发出，请先核对历史，再撤回或继续发送'
_INVALID_REPLY = '队首引用已失效，请撤回后重新选择'
_CHANGED = '队列已变化，请刷新后再试'
_CHECK = '队列已暂停，请核对后继续发送'
_UNSENT = 'session_id=? AND user_id=? AND payload IS NOT NULL'
_PENDING = _UNSENT + ' AND active=0'
_ItemId = Annotated[int, Path(gt=0, lt=2**63)]


class _Message(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True)
    message: str = Field(min_length=1, max_length=100000, pattern=r'\S')


class Enqueue(_Message):
    request_id: str = Field(min_length=1, max_length=128, pattern=r'^[\w.:-]+$')
    turn_id: str = Field(min_length=1, max_length=128)
    thinking: bool | None = None
    reply_to: int | None = Field(None, gt=0, lt=2**63)
    reply_turn_id: str | None = Field(None, max_length=128)
    reply_segment: int | None = Field(None, ge=0, lt=2**63)
    quote: str | None = Field(None, max_length=2000)

    def check_reply(self, sid):
        # 正在生成的文字尚未入库，发送时由 _start_chat 按轮次核对原文。
        if self.reply_turn_id is not None:
            if (self.reply_turn_id != self.turn_id or self.reply_to is not None
                    or not (self.quote or '').strip()):
                raise HTTPException(422, '请选择本轮正在回复的文字')
            return
        if self.reply_segment is not None:
            raise HTTPException(422, '请指定引用段落所属的回复轮次')
        try:
            conversation.resolve_reply(sid, self.reply_to, self.quote)
        except KeyError as exc:
            raise HTTPException(404, '引用的消息已不可用') from exc
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc


class Edit(_Message):
    version: int | None = Field(None, gt=0, lt=2**63)


class Resume(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True)
    id: int = Field(gt=0, lt=2**63)
    version: int = Field(gt=0, lt=2**63)


def _rows(sid, owner, running_item=None):
    # 收尾和补写暂停若都因存储故障失败，仍需让用户看到未确认的队首。
    # 只隐藏当前后台轮次确实正在处理的那一项。
    sql = f'SELECT * FROM chat_queue WHERE {_UNSENT} AND id!=? ORDER BY id'
    args = (sid, owner, running_item or 0)
    with db.cursor() as conn:
        rows = conn.execute(sql, args).fetchall()
    if rows and rows[0]['active']:
        _pause(sid, owner, _UNCERTAIN)
        with db.cursor() as conn:
            rows = conn.execute(sql, args).fetchall()
    return rows


def _later_reason(reason):
    # 发送结果和失效的引用只属于这一次尝试。撤回队首后不误报下一条。
    return _CHECK if reason in (_UNCERTAIN, _INVALID_REPLY) else reason


def _pause(sid, owner, reason):
    with db.cursor() as conn:
        conn.execute('UPDATE chat_queue SET active=0,reason=CASE WHEN active=1 THEN ? ELSE ? END '
                     f'WHERE {_UNSENT}', (reason, _later_reason(reason), sid, owner))


def _confirm_delivery(turn):
    """线程启动不能证明消息已保存。收尾时确认本轮的用户消息仍在会话中。"""
    with db.cursor() as conn:
        changed = conn.execute(
            "UPDATE chat_queue SET active=0,payload=NULL,reason='' WHERE id=? AND active=1 "
            "AND session_id=? AND user_id=? AND EXISTS (SELECT 1 FROM messages "
            "WHERE session_id=chat_queue.session_id AND id=? AND json_extract(payload,'$.role')='user')",
            (turn.queue_item_id, turn.session_id, turn.owner_id, getattr(turn, 'user_id', None)))
        return bool(changed.rowcount)


class ChatQueue:
    def __init__(self, get_hub, request_type, start_chat):
        self._hub = get_hub
        self._request = request_type
        self._start_chat = start_chat
        # 分组短锁只覆盖启动、交接和队列变更，不占用整轮生成用的 _session_lock。
        self._locks = [threading.Lock() for _ in range(128)]

    def guard(self, sid):
        return self._locks[hash(sid) % len(self._locks)]

    def recover(self):
        """在服务接收第一条请求前执行。保留发送结果不明的警告。"""
        with db.cursor() as conn:
            conn.execute("UPDATE chat_queue SET active=0,version=version+1,reason=CASE WHEN active=1 THEN ? "
                         "WHEN reason='' THEN ? ELSE reason END WHERE payload IS NOT NULL",
                         (_UNCERTAIN, '服务已重启，请核对后继续发送'))

    def start(self, req, user, interactive):
        with self.guard(req.session_id):
            self._hub().finishing = self._finishing
            return self._start_chat(req, user, interactive)

    @contextmanager
    def _finishing(self, turn):
        sid, owner = turn.session_id, turn.owner_id
        with self.guard(sid):
            yield  # turn.finish()；之后即使立即收到新请求，也得等到交接完成
            if not turn.has_queue or self._hub().live(sid) is not turn:
                return
            try:
                if turn.queue_item_id is not None and not _confirm_delivery(turn):
                    _pause(sid, owner, _UNCERTAIN)
                    return
                rows = _rows(sid, owner)
                if not rows or rows[0]['reason']:
                    return
                if getattr(turn, 'awaiting_user', False):
                    _pause(sid, owner, '请先回答上一轮的问题，再继续发送')
                    return
                if not turn.ok or turn.cancelled or not turn.advance_queue:
                    _pause(sid, owner, '上一轮已停止、未完成或等待确认，请核对后继续发送')
                    return
                self._dispatch(sid, owner, rows)
            except HTTPException:
                pass  # _dispatch 已将可公开的暂停原因写入数据库
            except Exception as exc:
                logging.error('队列交接中断 (%s)', type(exc).__name__)
                try:
                    _pause(sid, owner, _UNCERTAIN if turn.queue_item_id is not None else _CHECK)
                except Exception as error:
                    # 库仍不可用时，之后读取时也不允许其他普通轮次接管旧队列。
                    logging.error('队列暂停写入失败 (%s)', type(error).__name__)

    def _dispatch(self, sid, owner, rows):
        """调用方持有 guard。发出前先留下不确定标记，防止进程中断后盲目重发。"""
        item = rows[0]
        user = auth.find_by_id(owner)
        if not user or auth.is_banned(user) or not store.get(owner, sid):
            _pause(sid, owner, '账号或会话状态已变化，请核对后继续发送')
            raise HTTPException(409, '账号或会话状态已变化')
        try:
            pending = git_approval.pending_approvals(owner, sid)
        except Exception as exc:
            reason = '暂时无法核对审批状态，请稍后继续发送'
            _pause(sid, owner, reason)
            raise HTTPException(503, reason) from exc
        if pending:
            reason = '请先处理待确认的 Git 操作，再继续发送'
            _pause(sid, owner, reason)
            raise HTTPException(409, reason)
        req = self._request(session_id=sid, **json.loads(item['payload']))
        with db.cursor() as conn:
            changed = conn.execute(f'UPDATE chat_queue SET active=1,version=version+1,reason=? WHERE {_PENDING} '
                                   'AND id=? AND version=? AND reason=?',
                                   (_UNCERTAIN, sid, owner, item['id'], item['version'], item['reason']))
            if not changed.rowcount:
                raise HTTPException(409, _CHANGED)
            conn.execute(f"UPDATE chat_queue SET reason='' WHERE {_PENDING}", (sid, owner))
        try:
            self._hub().finishing = self._finishing
            turn = self._start_chat(req, user, bool(item['interactive']))
        except HTTPException as exc:
            reason = _INVALID_REPLY if exc.status_code in (404, 422) else _CHANGED
            _pause(sid, owner, reason)
            raise HTTPException(409, reason) from exc
        except Exception as exc:
            _pause(sid, owner, _UNCERTAIN)
            raise HTTPException(503, _UNCERTAIN) from exc
        turn.queue_item_id = item['id']
        turn.has_queue = True

    def snapshot(self, sid, owner):
        turn = self._hub().live(sid)
        state = turn.state() if turn and turn.owner_id == owner else {}
        running = state.get('running', False)
        rows = _rows(sid, owner, turn.queue_item_id if running else None)
        reason = rows[0]['reason'] if rows else ''
        if rows and not (running and turn.has_queue) and not reason:
            reason = _CHECK
        items = [dict(id=row['id'], version=row['version'], request_id=row['request_id'],
                      **json.loads(row['payload'])) for row in rows]
        return JSONResponse(dict(items=items, paused=bool(reason), reason=reason, running=running,
                                 turn_id=state.get('turn_id', '')), headers={'Cache-Control': 'no-store'})

    def enqueue(self, sid, owner, req, interactive):
        digest = hashlib.sha256(req.model_dump_json().encode()).digest()
        with db.cursor() as conn:
            seen = conn.execute('SELECT fingerprint FROM chat_queue WHERE session_id=? AND user_id=? '
                                'AND request_id=?', (sid, owner, req.request_id)).fetchone()
            if seen:
                if seen['fingerprint'] != digest:
                    raise HTTPException(409, '同一请求编号不能用于不同消息')
                return
            turn = self._hub().live(sid)
            if (not turn or turn.owner_id != owner or turn.id != req.turn_id
                    or not turn.state()['running'] or turn.cancelled):
                raise HTTPException(409, '回复已切换，消息未排队，请核对会话')
            req.check_reply(sid)
            rows = _rows(sid, owner, turn.queue_item_id)
            if len(rows) >= MAX_PENDING:
                raise HTTPException(409, f'最多可排队 {MAX_PENDING} 条消息')
            reason = _later_reason(rows[0]['reason']) if rows else ''
            if rows and not turn.has_queue and not reason:
                reason = _CHECK
                conn.execute(f'UPDATE chat_queue SET reason=? WHERE {_PENDING}', (reason, sid, owner))
            payload = req.model_dump_json(exclude={'turn_id', 'request_id'})
            conn.execute('INSERT INTO chat_queue (session_id,user_id,request_id,fingerprint,'
                         'interactive,payload,reason) VALUES(?,?,?,?,?,?,?)',
                         (sid, owner, req.request_id, digest, interactive, payload, reason))
        turn.has_queue = True

    def change(self, sid, owner, item_id, version, message=None):
        with db.cursor() as conn:
            row = conn.execute(f'SELECT version,payload FROM chat_queue WHERE {_PENDING} AND id=?',
                               (sid, owner, item_id)).fetchone()
            if not row or (version is not None and version != row['version']):
                raise HTTPException(409, _CHANGED)
            payload = None
            if message is not None:
                payload = json.dumps({**json.loads(row['payload']), 'message': message}, ensure_ascii=False)
            changed = conn.execute(f'UPDATE chat_queue SET payload=?,version=version+1 WHERE {_PENDING} '
                                   'AND id=? AND version=?', (payload, sid, owner, item_id, row['version']))
            if not changed.rowcount:
                raise HTTPException(409, _CHANGED)

    def resume(self, sid, owner, req):
        turn = self._hub().live(sid)
        if turn and turn.state()['running']:
            raise HTTPException(409, '请等当前回复结束后再继续发送')
        rows = _rows(sid, owner)
        if not rows or rows[0]['id'] != req.id or rows[0]['version'] != req.version:
            raise HTTPException(409, _CHANGED)
        self._dispatch(sid, owner, rows)


def bind_queue(app, get_hub, request_type, start_chat, owned_session, interactive):
    queue = ChatQueue(get_hub, request_type, start_chat)
    path = '/api/sessions/{sid}/queue'

    @app.get(path)
    def get_queue(sid: str, request: Request):
        with queue.guard(sid):
            return queue.snapshot(sid, owned_session(request, sid)['id'])

    @app.post(path)
    def enqueue(sid: str, req: Enqueue, request: Request):
        with queue.guard(sid):
            owner = owned_session(request, sid)['id']
            queue.enqueue(sid, owner, req, interactive(request))
            return queue.snapshot(sid, owner)

    @app.patch(path + '/{item_id}')
    def edit_queue(sid: str, item_id: _ItemId, req: Edit, request: Request):
        with queue.guard(sid):
            owner = owned_session(request, sid)['id']
            queue.change(sid, owner, item_id, req.version, req.message)
            return queue.snapshot(sid, owner)

    @app.delete(path + '/{item_id}')
    def withdraw(sid: str, item_id: _ItemId, request: Request,
                 version: int | None = Query(None, gt=0, lt=2**63)):
        with queue.guard(sid):
            owner = owned_session(request, sid)['id']
            queue.change(sid, owner, item_id, version)
            return queue.snapshot(sid, owner)

    @app.post(path + '/resume')
    def resume_queue(sid: str, request: Request, req: Resume):
        with queue.guard(sid):
            owner = owned_session(request, sid)['id']
            queue.resume(sid, owner, req)
            return queue.snapshot(sid, owner)

    return queue
