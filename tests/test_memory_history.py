"""历史回顾只看授权范围内、未混入内部内容的用户原话。"""

from datetime import datetime

import pytest

from deck import db, store
from deck.config import RESUME_INSTRUCTION

END = datetime.fromisoformat("2026-12-26T00:00:00.25+08:00").timestamp()
DAY = 86400


@pytest.fixture(autouse=True)
def database(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "DB_PATH", str(tmp_path / "history.db"))
    monkeypatch.setattr(db, "_ready", False)
    with db.cursor() as conn:
        conn.executemany(
            "INSERT INTO users(id,name,password_hash,invite_code,created_at) VALUES(?,?,?,?,?)",
            [(1, "alice", "-", "a", 1), (2, "bob", "-", "b", 1)],
        )


def msg(text, ts=END, role="user", **extra):
    return {"role": role, "content": text, "_ts": ts, **extra}


def pages(days):
    from deck.memory_history import page

    cursor = None
    for _ in range(20):
        rows, following = page(1, days, END, cursor)
        assert len({r["day"] for r in rows}) <= 1
        assert len(rows) <= 12 and sum(len(r["text"]) for r in rows) <= 6000
        yield from rows
        if following is None:
            return
        assert not cursor or following > cursor
        cursor = following
    pytest.fail("历史分页未结束")


@pytest.mark.parametrize("days,count", [(7, 3), (30, 5), (0, 6)])
def test_authorized_window_and_beijing_order(days, count):
    store.save_messages(store.create(2)["id"], [msg("别人的话")])
    store.save_messages(
        store.create(1)["id"],
        [
            msg("未授权", END + 0.01),
            msg("截止"),
            msg("昨天", END - 0.26),
            msg("七天", END - 7 * DAY),
            msg("更早", END - 7 * DAY - 0.01),
            msg("三十天", END - 30 * DAY),
            msg("最早", END - 30 * DAY - 1),
        ],
    )
    assert (
        list(pages(days))
        == [
            {"day": "2026-11-25", "text": "最早"},
            {"day": "2026-11-26", "text": "三十天"},
            {"day": "2026-12-19", "text": "更早"},
            {"day": "2026-12-19", "text": "七天"},
            {"day": "2026-12-25", "text": "昨天"},
            {"day": "2026-12-26", "text": "截止"},
        ][-count:]
    )


def test_same_timestamp_rewrite_does_not_replay_or_skip():
    from deck.memory_history import page

    a, b = sorted(store.create(1)["id"] for _ in range(2))
    first = [msg(str(n) + "鱼" * 499) for n in range(9)]
    second = [msg(str(n)) for n in range(9, 14)]
    store.save_messages(b, second)
    store.save_messages(a, first)
    rows, cursor = page(1, 0, END, None)
    assert cursor == [END, b, 2]
    store.save_messages(b, second + [msg("后来", END + 0.01)])
    tail, done = page(1, 0, END, cursor)
    assert done is None
    assert [r["text"] for r in rows + tail] == [m["content"] for m in first + second]


def test_only_original_plain_user_text():
    sid = store.create(1)["id"]
    store.save_messages(
        sid,
        [
            *(msg("其他", role=r) for r in ("system", "tool", "assistant", "developer")),
            msg("内部", internal=True),
            msg("结果", tool_call_id="id"),
            msg("图", attachments=["a"]),
            msg([{"type": "text", "text": "图片描述"}]),
            msg("看图\n[图片 #abc123 uploads/a.jpg：摘要]"),
            msg("文档\n[附件 #abc123 uploads/a.pdf]"),
            msg("[系统自动附加图片] 工具结果"),
            msg("继续\n【上一轮中断检查点】内部进度"),
            msg(RESUME_INSTRUCTION),
            msg("【之前聊过的内容已经压成摘要了，接着聊就好】\n合成摘要"),
            msg("【收尾检查】Todo"),
            msg("<<<外部内容开始：工具结果"),
            msg("[[artifact:id|卡片]]"),
            msg("我的密码是 password123"),
            msg("鱼" * 501),
            msg(None),
            msg("  "),
            msg("  我喜欢\n海风  "),
        ],
    )
    with db.cursor() as conn:
        conn.executemany(
            "INSERT INTO messages(session_id,seq,payload,ts) VALUES(?,?,?,?)",
            [(sid, 100, "{", END), (sid, 101, "[]", END)],
        )
    assert list(pages(7)) == [{"day": "2026-12-26", "text": "  我喜欢\n海风  "}]


def test_filtered_batches_advance_to_next_safe_message():
    store.save_messages(store.create(1)["id"], [msg("内部", internal=True)] * 500 + [msg("原文")])
    assert list(pages(0)) == [{"day": "2026-12-26", "text": "原文"}]


@pytest.mark.parametrize(
    "owner,days,until",
    [(True, 0, END), (1, False, END), (1, 31, END), (1, 7, float("inf")), (1, 0, "invalid")],
)
def test_invalid_scope_never_broadens_access(owner, days, until):
    from deck.memory_history import page

    with pytest.raises(ValueError):
        page(owner, days, until, None)
