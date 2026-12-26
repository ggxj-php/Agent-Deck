"""历史回答只保存来源标识。查看时按登录身份查仍有效的私有记录。"""

import json
import re
import sqlite3

import pytest
import test_memory_flow as flow

from deck import db, memory, memory_growth, memory_records, settings, store

rest = flow.rest
DAY = "2025-02-15"


@pytest.fixture
def api(rest, tmp_path, monkeypatch):
    monkeypatch.setattr(db, "DB_PATH", str(tmp_path / "chat.db"))
    monkeypatch.setattr(db, "_ready", False)
    monkeypatch.setattr(settings, "_cache", {"memory_semantic": False})
    with db.cursor() as c:
        c.executemany(
            "INSERT INTO users(id,name,password_hash,invite_code,created_at) VALUES(?,?,'',?,0)",
            [(1, "甲", "a"), (2, "乙", "b")],
        )
    memory.set_enabled(1, True)
    memory.set_enabled(2, True)
    return rest


def seed(owner=1):
    # 两张表的 id 特意相同。另有一条无关的记忆不应出现在来源里。
    flow._save(owner, "我养了梨树", "我养了梨树")
    flow._save(owner, "周末喝白茶", "周末喝白茶")
    memory_growth.ticket(owner)
    with memory._connect() as c:
        c.execute(
            "INSERT INTO growth_entries(owner,kind,basis,day,text) VALUES(?,'fact','inferred',?,?)",
            (owner, DAY, "梨树在阳台"),
        )
    return memory.recall(owner, "梨树")[1]


def message_url(owner=1, **fields):
    sid = store.create(owner)["id"]
    (mid,) = store.save_messages(sid, [{"role": "assistant", "content": "好的", **fields}])
    return f"/api/sessions/{sid}/messages/{mid}/memories"


def test_recall_keeps_text_contract_and_only_records_real_identifiers(api):
    texts = seed()
    assert json.loads(json.dumps(texts)) == ["我养了梨树", f"[{DAY} 事实·推断，未确认] 梨树在阳台"]
    refs = memory.trace_refs([*texts, "纯文本", str(texts[0])])
    assert [(r["source"], r["id"]) for r in refs] == [("memory", 1), ("growth", 1)]
    assert all(set(r) == {"source", "id", "tag"} and re.fullmatch("[0-9a-f]{32}", r["tag"]) for r in refs)
    assert refs == memory.trace_refs(memory.recall(1, "梨树")[1])


def test_answer_tracks_corrections_via_existing_edit_routes(api):
    url = message_url(_memory_refs=memory.trace_refs(seed()))
    status, headers, data = api("GET", url)
    assert status == 200 and "no-store" in headers["cache-control"]
    assert [r["text"] for r in data["items"]] == ["我养了梨树", "梨树在阳台"]
    assert all(set(r) == {"source", "id", "kind", "text", "day", "basis"} for r in data["items"])
    scope = headers["x-memory-scope"]
    assert api("PATCH", "/api/memory/1", payload={"text": "改种杏树"}, scope=scope)[0] == 200
    assert api("PATCH", "/api/memory/growth/1", payload={"text": "搬到庭院"}, scope=scope)[0] == 200
    items = api("GET", url)[2]["items"]
    assert [(r["source"], r["kind"], r["text"]) for r in items] == [
        ("memory", "memory", "改种杏树"), ("growth", "fact", "搬到庭院"),
    ]
    assert items[1]["day"] == DAY and all(i["basis"] == "edited" for i in items)


def test_old_profile_links_to_the_editable_memory_not_same_id_growth(api):
    seed()
    with memory._connect() as c:
        c.execute("INSERT INTO growth_profiles(owner,item,day) VALUES(1,1,?)", (DAY,))
    texts = memory.recall(1, "火星")[1]
    assert texts == [f"[{DAY} 画像·本人原话] 我养了梨树"]
    url = message_url(_memory_refs=memory.trace_refs(texts))
    (item,) = api("GET", url)[2]["items"]
    assert (item["source"], item["kind"], item["id"]) == ("memory", "profile", 1)


def test_session_and_message_must_both_match_the_logged_in_owner(api):
    refs = memory.trace_refs(seed())
    url = message_url(_memory_refs=refs)
    assert api("GET", url, user=None)[0] == 401
    assert api("GET", url, user="tok-b", query="?owner=1")[0] == 404
    other = message_url(owner=2, _memory_refs=refs)
    assert api("GET", other, user="tok-b")[2] == {"items": []}
    sid = message_url().split("/")[3]
    assert api("GET", url.replace(url.split("/")[3], sid))[0] == 404
    for private in ({"internal": True}, {"role": "tool"}, {"role": "user"}, {"content": ""}):
        assert api("GET", message_url(_memory_refs=refs, **private))[0] == 404


def test_unavailable_and_missing_evidence_never_guess_from_content(api, monkeypatch):
    refs = memory.trace_refs(seed())
    assert api("GET", message_url(content="我养了梨树"))[2] == {"items": []}
    malformed = [None, 1, {"source": "memory", "id": 1}, {**refs[0], "id": True},
                 {**refs[0], "id": 2**80}, {**refs[0], "tag": "0" * 32}]
    assert api("GET", message_url(_memory_refs=malformed))[2] == {"items": []}
    url = message_url(_memory_refs=refs)
    memory.set_enabled(1, False)
    assert api("GET", url)[2] == {"items": []}
    memory.set_enabled(1, True)
    with monkeypatch.context() as m:
        m.setattr(settings, "memory_feature_enabled", lambda: False)
        assert api("GET", url)[2] == {"items": []}
    monkeypatch.setattr(memory, "_connect", lambda: (_ for _ in ()).throw(sqlite3.OperationalError()))
    assert api("GET", url)[2] == {"items": []}


def test_deleted_retired_and_reused_numbers_never_resolve_to_other_records(api):
    url = message_url(_memory_refs=memory.trace_refs(seed()))
    with memory._connect() as c:
        c.execute("UPDATE growth_entries SET retired=1 WHERE owner=1")
    assert [r["text"] for r in api("GET", url)[2]["items"]] == ["我养了梨树"]
    memory.remove(1, 1)
    assert api("GET", url)[2] == {"items": []}
    memory.clear(1)
    with memory._connect() as c:
        c.execute("DELETE FROM sqlite_sequence WHERE name IN ('memory_items','growth_entries')")
    new_refs = memory.trace_refs(seed())
    assert [(r["source"], r["id"]) for r in new_refs] == [("memory", 1), ("growth", 1)]
    assert api("GET", url)[2] == {"items": []}


def test_existing_rows_keep_identity_across_restarts_and_show_full_diary(api, monkeypatch, tmp_path):
    path = tmp_path / "before-traces.db"
    monkeypatch.setenv("TAFFY_MEMORY_DB", str(path))
    diary = "梨树开花了。" * 60 + "日记末尾"
    with sqlite3.connect(path) as c:
        c.executescript(memory._SCHEMA + memory_records.SCHEMA)
        c.execute("INSERT INTO memory_owners VALUES (1,1,7)")
        c.execute("INSERT INTO memory_items(owner,text,created_at) VALUES (1,'种梨树',0)")
        memory_records.ensure(c, 1)
        c.execute(
            "INSERT INTO growth_entries(owner,kind,basis,day,text) VALUES(1,'diary','summary',?,?)",
            (DAY, diary),
        )
    revision, texts = memory.recall(1, "梨树")
    assert revision == 7 and len(texts) == 2 and "日记末尾" not in texts[1]
    url = message_url(_memory_refs=memory.trace_refs(texts))
    monkeypatch.setattr(memory, "_schema_ready", set())
    items = api("GET", url)[2]["items"]
    assert [(item["kind"], item["text"]) for item in items] == [("memory", "种梨树"), ("diary", diary)]
