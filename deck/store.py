"""会话与消息的持久化（SQLite）。

一条会话 = sessions 一行 + messages 若干行。消息整条存成 JSON（payload 列）——
assistant 消息可能带 tool_calls，tool 消息带 tool_call_id 和长结果，结构不固定，
用 JSON 最省事，以后加字段也不用改表。
"""
import json
import time
import uuid

from . import db

LIST_LIMIT = 200          # 侧边栏最多列这么多条，再多就不现实了
TITLE_MAX = 24


def _title_from(text):
    """拿用户第一句话当标题。"""
    text = " ".join((text or "").split())
    if not text:
        return "新会话"
    return text[:TITLE_MAX] + ("…" if len(text) > TITLE_MAX else "")


def create(user_id, title=""):
    sid = uuid.uuid4().hex
    now = time.time()
    with db.cursor() as conn:
        conn.execute(
            "INSERT INTO sessions (id, user_id, title, cut_off, created_at, updated_at) "
            "VALUES (?, ?, ?, 0, ?, ?)",
            (sid, user_id, title or "新会话", now, now),
        )
    return {"id": sid, "title": title or "新会话", "messages": 0,
            "created_at": now, "updated_at": now}


def list_for_user(user_id):
    """侧边栏用：按最近更新排序，带消息条数。"""
    with db.cursor() as conn:
        rows = conn.execute(
            "SELECT s.id, s.title, s.created_at, s.updated_at, "
            "       (SELECT COUNT(*) FROM messages m WHERE m.session_id = s.id) AS msg_count "
            "FROM sessions s WHERE s.user_id = ? "
            "ORDER BY s.updated_at DESC LIMIT ?",
            (user_id, LIST_LIMIT),
        ).fetchall()
    return [{"id": r["id"], "title": r["title"], "messages": r["msg_count"],
             "created_at": r["created_at"], "updated_at": r["updated_at"]} for r in rows]


def get(user_id, session_id):
    """按 id 取会话，顺带校验归属（不是自己的当不存在）。"""
    with db.cursor() as conn:
        row = conn.execute(
            "SELECT * FROM sessions WHERE id = ? AND user_id = ?",
            (session_id, user_id),
        ).fetchone()
    return dict(row) if row else None


def delete(user_id, session_id):
    with db.cursor() as conn:
        cur = conn.execute(
            "DELETE FROM sessions WHERE id = ? AND user_id = ?", (session_id, user_id))
        return cur.rowcount > 0


def rename(user_id, session_id, title):
    title = " ".join((title or "").split())[:60] or "新会话"
    with db.cursor() as conn:
        conn.execute(
            "UPDATE sessions SET title = ? WHERE id = ? AND user_id = ?",
            (title, session_id, user_id),
        )


def load_messages(session_id, for_model=False, with_ids=False):
    """把一条会话的全部消息读出来（不含 system 提示词）。

    for_model=True 时会把正文里的产物标记（[[artifact:id|标题]]）剥掉——
    那是给前端渲染卡片用的，模型不需要看到。
    """
    with db.cursor() as conn:
        rows = conn.execute(
            "SELECT id,payload,ts FROM messages WHERE session_id = ? ORDER BY seq",
            (session_id,),
        ).fetchall()
    out = []
    for row in rows:
        try:
            item = json.loads(row["payload"])
        except ValueError:
            continue
        if not isinstance(item, dict):
            continue
        if with_ids or for_model:
            item["_msg_id"] = row["id"]
        if for_model:
            # 图片按日期卸载需要消息时间；只给模型投影，不进 API 字段。
            item["_ts"] = row["ts"]
        if for_model and isinstance(item.get("content"), str) and '[[artifact:' in item['content']:
            from .tools.render import strip_marks

            item['_marked_content'] = item['content']
            item["content"] = strip_marks(item["content"])
        out.append(item)
    return out


def save_messages(session_id, messages, cut_off=False, first_user_text="", *, answer_turns=None):
    """按本会话的持久 id 更新，返回对应行号，避免裁剪和重复文本导致引用错位。"""
    now = time.time()
    payloads = []
    for index, item in enumerate(messages or []):
        payload = dict(item)
        if answer_turns and index in answer_turns:
            payload['_turn_id'], payload['_turn_segment'] = answer_turns[index]
        # 生成中也会保存。多模态请求中的图片数据只在内存里使用。
        if payload.get('role') == 'user' and isinstance(payload.get('content'), list):
            # 保留来源，防止历史回顾把图片说明当作用户的纯文字原话。
            payload['_multimodal'] = True
            payload['content'] = '\n'.join(part['text'] for part in payload['content']
                                           if isinstance(part, dict) and part.get('type') == 'text'
                                           and isinstance(part.get('text'), str))
        mid = payload.pop('_msg_id', None)
        try:
            ts = float(payload.pop('_ts', now))
        except (TypeError, ValueError):
            ts = now
        marked = payload.pop('_marked_content', None)
        if marked:
            from .tools.render import strip_marks

            if payload.get('content') == strip_marks(marked):
                payload['content'] = marked
        payloads.append((mid, json.dumps(payload, ensure_ascii=False), ts))
    ids = []
    with db.cursor() as conn:
        conn.execute('BEGIN IMMEDIATE')
        existing = {row['id'] for row in conn.execute(
            'SELECT id FROM messages WHERE session_id=?', (session_id,))}
        for seq, (mid, body, ts) in enumerate(payloads):
            if mid in existing:
                existing.remove(mid)
                conn.execute('UPDATE messages SET seq=?, payload=? WHERE id=? AND session_id=?',
                             (seq, body, mid, session_id))
            else:
                mid = conn.execute(
                    'INSERT INTO messages (session_id,seq,payload,ts) VALUES (?,?,?,?)',
                    (session_id, seq, body, ts)).lastrowid
            ids.append(mid)
        conn.executemany('DELETE FROM messages WHERE session_id=? AND id=?',
                         ((session_id, mid) for mid in existing))
        conn.execute(
            "UPDATE sessions SET updated_at = ?, cut_off = ? WHERE id = ?",
            (now, 1 if cut_off else 0, session_id),
        )
        if first_user_text:
            # 只改「还没起过名」的会话，别把用户改过的标题冲掉
            conn.execute(
                "UPDATE sessions SET title = ? WHERE id = ? AND (title = '' OR title = '新会话')",
                (_title_from(first_user_text), session_id),
            )
    return ids


def touch(session_id):
    """只更新时间戳（会话有过动静但不是被整条改写的场景）。"""
    with db.cursor() as conn:
        conn.execute("UPDATE sessions SET updated_at = ? WHERE id = ?",
                     (time.time(), session_id))


def count_for_user(user_id):
    with db.cursor() as conn:
        row = conn.execute("SELECT COUNT(*) AS n FROM sessions WHERE user_id = ?",
                           (user_id,)).fetchone()
    return row["n"] if row else 0

def _content_of(message):
    """把一条消息的 content 拍成纯文本。带图那轮 content 是个列表，这里只留一句说明。"""
    content = message.get("content")
    if isinstance(content, list):
        texts = [part.get("text", "") for part in content
                 if isinstance(part, dict) and part.get("type") == "text"]
        has_image = any(isinstance(part, dict) and part.get("type") == "image_url"
                        for part in content)
        text = "\n".join(t for t in texts if t)
        return (text + "\n[图片]" if has_image else text).strip()
    return (content or "").strip()


def display(messages, with_ids=False):
    """给网页/APP 聊天区看的精简版：只留用户和助手正文，工具/内部消息不摆出来。"""
    items = []
    for message in messages:
        role = message.get("role")
        if role not in ("user", "assistant") or message.get("internal"):
            continue
        text = _content_of(message)
        if not text:
            continue
        if role == "user":
            if text.startswith(("[系统自动附加图片]", "【之前聊过的内容已经压成摘要了，接着聊就好】")):
                continue
            marker = text.find("【上一轮中断检查点】")
            if marker >= 0:
                text = text[:marker].strip()
        if text:
            item = {"role": role, "text": text}
            if with_ids and message.get("_msg_id") is not None:
                item["id"] = int(message["_msg_id"])
                if role == 'assistant' and message.get('_turn_id'):
                    item['turn_id'] = message['_turn_id']
                    if '_turn_segment' in message:
                        item['segment'] = message['_turn_segment']
                if role == 'user' and message.get('_reply'):
                    item['reply'] = message['_reply']
                if role == 'assistant' and message.get('_memory_refs'):
                    item['memory_count'] = len(message['_memory_refs'])
                if role == 'assistant' and message.get('_await_user'):
                    item['await_user'] = message['_await_user']
            items.append(item)
    return items
