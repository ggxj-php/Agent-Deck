"""记忆中心：仅聊天成功后入队；模型调用不占写锁，撤销与提交原子互斥。"""

import datetime as dt
import json
import logging
import secrets
import threading
import time

from . import memory, memory_model, settings
from . import memory_analysis as analysis
from . import memory_history as history
from . import memory_records as records

_LOG = logging.getLogger(__name__)
_FIELDS = "id,kind,text,day,basis"


def _active(c, owner):
    row = memory._owner_row(c, owner)
    return bool(row and row["enabled"] and settings.memory_feature_enabled())


def ticket(owner):
    """在请求开始时取授权代次，不能在长回答结束时补领。"""
    memory._check_owner(owner)
    if not settings.memory_feature_enabled():
        return None
    with memory._connect() as c:
        if not _active(c, owner):
            return None
        with memory._transaction(c):
            if not _active(c, owner):
                return None
            records.ensure(c, owner)
            return c.execute("SELECT epoch FROM growth_state WHERE owner=?", (owner,)).fetchone()[0]


def _add(c, owner, kind, day, payload, now):
    c.execute(
        "INSERT OR IGNORE INTO growth_jobs(owner,kind,day,payload,due) VALUES(?,?,?,?,?)",
        (owner, kind, day, json.dumps(payload, ensure_ascii=False), now),
    )


def enqueue(owner, token, text, now=None):
    if not token or not (clean := analysis.safe_source(text)) or not memory_model.available():
        return False
    now = time.time() if now is None else now
    with memory._connect() as c, memory._transaction(c):
        if (
            not _active(c, owner)
            or not c.execute(
                "SELECT 1 FROM growth_state WHERE owner=? AND epoch=?", (owner, token)
            ).fetchone()
        ):
            return False
        if (
            c.execute("SELECT count(*) FROM growth_jobs WHERE owner=?", (owner,)).fetchone()[0]
            >= 500
        ):
            c.execute("UPDATE growth_state SET failed=failed+1 WHERE owner=?", (owner,))
            return False
        _add(c, owner, "turn", records.date_at(now).isoformat(), clean, now)
        return True


def review(owner, days, now=None):
    memory._check_owner(owner)
    if type(days) is not int or days not in (0, 7, 30):
        raise ValueError("请选择最近 7 天、30 天或全部历史")
    now = time.time() if now is None else now
    with memory._connect() as c, memory._transaction(c):
        if not _active(c, owner) or not memory_model.available():
            raise ValueError("记忆已关闭或分析模型未配置")
        records.ensure(c, owner)
        row = c.execute("SELECT review FROM growth_state WHERE owner=?", (owner,)).fetchone()
        if row[0] == "running":
            raise ValueError("已有回顾任务正在运行")
        c.execute("UPDATE growth_state SET review='running' WHERE owner=?", (owner,))
        _add(c, owner, "review", "", {"days": days, "until": now, "cursor": None}, now)
    return snapshot(owner)


def snapshot(owner):
    memory._check_owner(owner)
    with memory._connect() as c:
        c.execute("BEGIN")
        row = memory._owner_row(c, owner)
        state = c.execute(
            "SELECT review,failed FROM growth_state WHERE owner=?", (owner,)
        ).fetchone()
        entries = c.execute(
            f"SELECT {_FIELDS} FROM growth_entries WHERE owner=? AND retired=0 "
            "ORDER BY day DESC,id DESC",
            (owner,),
        )
        return {
            "enabled": bool(row and row["enabled"]),
            "revision": row["revision"] if row else 0,
            "available": settings.memory_feature_enabled() and memory_model.available(),
            "entries": [dict(entry) for entry in entries],
            "drafts": c.execute(
                "SELECT count(*) FROM growth_notes WHERE owner=?", (owner,)
            ).fetchone()[0],
            "profile_ids": [
                r[0] for r in c.execute("SELECT item FROM growth_profiles WHERE owner=?", (owner,))
            ],
            "pending": c.execute(
                "SELECT count(*) FROM growth_jobs WHERE owner=?", (owner,)
            ).fetchone()[0],
            "review": state["review"] if state else "idle",
            "failed": state["failed"] if state else 0,
        }


def confirm(owner, ids):
    """只确认本次选中的推断；任一条被改动或删除则整批回滚。"""
    memory._check_owner(owner)
    if not 1 <= len(ids) <= 200 or len(set(ids)) != len(ids):
        raise ValueError("请选择 1 至 200 条不同的待确认记忆")
    for item_id in ids:
        if type(item_id) is not int or not 0 < item_id < 2**63:
            raise ValueError("记忆编号无效")
    with memory._connect() as c, memory._transaction(c):
        if not _active(c, owner):
            raise ValueError("记忆已关闭，不能确认")
        changed = c.executemany(
            "UPDATE growth_entries SET basis='confirmed' WHERE owner=? AND id=? "
            "AND basis='inferred' AND kind!='diary' AND retired=0",
            [(owner, item_id) for item_id in ids],
        )
        if changed.rowcount != len(ids):
            raise KeyError("待确认记忆已变化")
        memory._bump_revision(c, owner)
    return snapshot(owner)


def change(owner, item_id, text=None):
    memory._check_owner(owner)
    memory._check_item_id(item_id)
    with memory._connect() as c, memory._transaction(c):
        key = (owner, item_id)
        row = c.execute(
            "SELECT kind,day FROM growth_entries WHERE owner=? AND id=? AND retired=0", key
        ).fetchone()
        if not row:
            raise KeyError(item_id)
        if text is None:
            c.execute("DELETE FROM growth_entries WHERE owner=? AND id=?", key)
        else:
            if not _active(c, owner):
                raise ValueError("记忆已关闭，不能编辑")
            limit = 600 if row["kind"] == "diary" else 160
            if not (text := analysis.safe_text(text, limit)):
                raise ValueError(f"请输入 1 到 {limit} 字，避免敏感信息或指令")
            c.execute(
                "UPDATE growth_entries SET basis='edited',text=? WHERE owner=? AND id=?",
                (text, *key),
            )
        records.invalidate(c, owner, item_id, row["day"] if row["kind"] == "diary" else None)
        memory._bump_revision(c, owner)
    return snapshot(owner)


def _schedule(c, now):
    local = dt.datetime.fromtimestamp(now, records.BJ)
    cutoff = (local - dt.timedelta(hours=3)).date().isoformat()
    # 只为有素材的日子生成日记；批量回顾翻完页后再汇总。
    for row in c.execute(
        """SELECT DISTINCT n.owner,n.day FROM growth_notes n
        JOIN memory_owners o ON o.owner=n.owner AND o.enabled=1
        WHERE n.day<? AND NOT EXISTS (SELECT 1 FROM growth_jobs j WHERE j.owner=n.owner
        AND (j.kind='review' OR (j.day=n.day AND j.kind IN ('turn','diary')))) LIMIT 50""",
        (cutoff,),
    ).fetchall():
        _add(c, row["owner"], "diary", row["day"], {}, now)
    # dirty=首次未整理的日期；未到下一个周一不提前整理。
    monday = local.date() - dt.timedelta(days=local.weekday())
    if local.weekday() == 0 and local.hour < 4:
        monday -= dt.timedelta(days=7)
    week = monday.isoformat()
    for row in c.execute(
        """SELECT s.owner FROM growth_state s JOIN memory_owners o ON o.owner=s.owner
        WHERE o.enabled=1 AND s.dirty!=0 AND s.dirty<? AND s.last_week<?
        AND NOT EXISTS(SELECT 1 FROM growth_jobs j WHERE j.owner=s.owner AND j.kind IN ('review','diary','reflect'))
        AND NOT EXISTS(SELECT 1 FROM growth_notes n WHERE n.owner=s.owner AND n.day<?) LIMIT 50""",
        (week, week, week),
    ).fetchall():
        _add(c, row["owner"], "reflect", week, {}, now)


def _claim(now):
    with memory._connect() as c, memory._transaction(c):
        _schedule(c, now)
        row = c.execute(
            """SELECT j.* FROM growth_jobs j JOIN memory_owners o ON o.owner=j.owner
            WHERE o.enabled=1 AND j.due<=? AND j.until_ts<=? AND NOT EXISTS
            (SELECT 1 FROM growth_jobs x WHERE x.owner=j.owner AND x.until_ts>?)
            ORDER BY j.due,j.id LIMIT 1""",
            (now, now, now),
        ).fetchone()
        if not row:
            return None
        job = dict(row)
        job["lease"] = secrets.token_hex(16)
        c.execute(
            "UPDATE growth_jobs SET lease=?,until_ts=? WHERE id=?",
            (job["lease"], now + max(180, memory_model.MEMORY_MODEL_TIMEOUT * 2 + 30), job["id"]),
        )
        return job


def _valid(c, j):
    return (
        _active(c, j["owner"])
        and c.execute(
            "SELECT 1 FROM growth_jobs WHERE id=? AND owner=? AND lease=?",
            (j["id"], j["owner"], j["lease"]),
        ).fetchone()
    )


def _run(j):
    owner, kind, day = j["owner"], j["kind"], j["day"]
    payload = json.loads(j["payload"])
    if kind == "review":
        rows, cursor = history.page(owner, **payload)
        texts = [s for row in rows if (s := analysis.safe_source(row["text"]))]
        day = rows[0]["day"] if rows else ""
    with memory._connect() as c:
        if kind == "diary":
            prior = c.execute(
                "SELECT text,basis FROM growth_entries WHERE owner=? AND day=? AND kind='diary'",
                (owner, day),
            ).fetchone()
            if prior and prior["basis"] == "edited":
                return {}
            batch = c.execute(
                "SELECT id,text FROM growth_notes WHERE owner=? AND day=? ORDER BY id LIMIT 48",
                (owner, day),
            ).fetchall()
            if not batch:
                return {}
            notes = [r["text"] for r in batch]
            if prior:
                notes.insert(0, prior["text"])
        elif kind == "reflect":
            days = [
                dict(r)
                for r in c.execute(
                    "SELECT day,text FROM growth_entries WHERE owner=? AND kind='diary' "
                    "AND day<? ORDER BY day DESC LIMIT 7",
                    (owner, day),
                )
            ]
            entries = [
                dict(r)
                for r in c.execute(
                    f"SELECT {_FIELDS} FROM growth_entries WHERE owner=? AND kind!='diary' "
                    "AND retired=0 ORDER BY (basis IN ('edited','confirmed')) DESC,day DESC,id DESC LIMIT 80",
                    (owner,),
                )
            ]
        if not _valid(c, j):
            return {}
    if kind == "turn":
        return analysis.extract([payload])
    if kind == "review":
        result = analysis.extract(texts) if texts else {}
        result.update(
            day=day, next_page={**payload, "cursor": cursor} if cursor is not None else None
        )
        return result
    if kind == "diary":
        return {"diary": analysis.diary(day, notes), "through": batch[-1]["id"]}
    if kind == "reflect":
        return analysis.reflect(days, entries) if days or entries else {}
    raise ValueError("未知任务类型")


def _store(c, owner, day, items):
    refs = []
    for item in items:
        text = item["text"]
        old_item = c.execute(
            "SELECT id FROM memory_items WHERE owner=? AND text=?", (owner, text)
        ).fetchone()
        if old_item:
            refs.append(-old_item[0])
            if item["kind"] == "profile":
                c.execute(
                    "INSERT OR IGNORE INTO growth_profiles(owner,item,day) VALUES(?,?,?)",
                    (owner, old_item[0], day),
                )
            continue
        row = c.execute(
            "SELECT id,basis,day FROM growth_entries WHERE owner=? AND text=? AND kind!='diary'",
            (owner, text),
        ).fetchone()
        if row:
            refs.append(row["id"])
            if row["basis"] not in ("edited", "confirmed") and day >= row["day"]:
                c.execute(
                    "UPDATE growth_entries SET day=?,retired=0,basis=CASE WHEN basis='explicit' THEN basis ELSE ? END "
                    "WHERE owner=? AND id=?",
                    (day, item["basis"], owner, row["id"]),
                )
            continue
        if (
            c.execute(
                "SELECT count(*) FROM growth_entries WHERE owner=? AND kind!='diary' AND retired=0",
                (owner,),
            ).fetchone()[0]
            >= 200
        ):
            old = c.execute(
                "SELECT id FROM growth_entries WHERE owner=? AND basis='inferred' AND retired=0 "
                "AND day<=? ORDER BY day,id LIMIT 1",
                (owner, day),
            ).fetchone()
            if not old:
                continue
            c.execute("DELETE FROM growth_entries WHERE owner=? AND id=?", (owner, old[0]))
        new = c.execute(
            "INSERT INTO growth_entries(owner,kind,basis,day,text) VALUES(?,?,?,?,?)",
            (owner, item["kind"], item["basis"], day, text),
        )
        refs.append(new.lastrowid)
    return refs


def _finish(c, j, result, now):
    owner, kind = j["owner"], j["kind"]
    day = result.get("day", j["day"])
    c.execute("DELETE FROM growth_jobs WHERE id=?", (j["id"],))
    if kind == "review":
        if result.get("next_page"):
            _add(c, owner, "review", "", result["next_page"], now + 1)
        else:
            c.execute("UPDATE growth_state SET review='done' WHERE owner=?", (owner,))
    if kind == "diary":
        c.execute(
            "DELETE FROM growth_notes WHERE owner=? AND day=? AND id<=?",
            (owner, day, result.get("through", 2**63 - 1)),
        )
        if result.get("diary"):
            c.execute(
                """INSERT INTO growth_entries(owner,kind,basis,day,text) VALUES(?,'diary','summary',?,?)
                ON CONFLICT(owner,day) WHERE kind='diary' DO UPDATE SET text=excluded.text WHERE basis!='edited' """,
                (owner, day, result["diary"]),
            )
    if kind == "reflect":
        c.executemany(
            "DELETE FROM growth_entries WHERE owner=? AND id=? AND basis='inferred' AND kind!='diary'",
            [(owner, i) for i in result.get("retire", [])],
        )
        c.execute("UPDATE growth_state SET last_week=?,dirty=0 WHERE owner=?", (day, owner))
    elif result.get("items") or result.get("diary"):
        c.execute(
            "UPDATE growth_state SET dirty=CASE WHEN dirty=0 OR dirty>? THEN ? ELSE dirty END WHERE owner=?",
            (day, day, owner),
        )
    refs = _store(c, owner, day, result.get("items", []))
    if result.get("note"):
        c.execute(
            "INSERT OR IGNORE INTO growth_notes(owner,day,text) VALUES(?,?,?)",
            (owner, day, result["note"]),
        )
        note_id = c.execute(
            "SELECT id FROM growth_notes WHERE owner=? AND day=? AND text=?",
            (owner, day, result["note"]),
        ).fetchone()[0]
        c.executemany(
            "INSERT OR IGNORE INTO growth_sources(note,item) VALUES(?,?)",
            [(note_id, r) for r in refs],
        )
    if result.get("items") or result.get("diary") or result.get("retire"):
        memory._bump_revision(c, owner)


def _failed(c, j, now):
    if j["attempts"] < 2:
        c.execute(
            "UPDATE growth_jobs SET attempts=attempts+1,due=?,lease=NULL,until_ts=0 WHERE id=?",
            (now + 30 * (4 ** j["attempts"]), j["id"]),
        )
        return
    owner = j["owner"]
    c.execute("DELETE FROM growth_jobs WHERE id=?", (j["id"],))
    c.execute("UPDATE growth_state SET failed=failed+1 WHERE owner=?", (owner,))
    if j["kind"] == "review":
        c.execute("UPDATE growth_state SET review='failed' WHERE owner=?", (owner,))
    if j["kind"] == "diary":
        c.execute("DELETE FROM growth_notes WHERE owner=? AND day=?", (owner, j["day"]))
    if j["kind"] == "reflect":
        c.execute("UPDATE growth_state SET last_week=? WHERE owner=?", (j["day"], owner))


def step(now=None):
    if not settings.memory_feature_enabled() or not memory_model.available():
        return False
    now = time.time() if now is None else now
    j = _claim(now)
    if not j:
        return False
    try:
        result = _run(j)
    except Exception as exc:
        _LOG.warning("memory job %s failed: %s", j["kind"], type(exc).__name__)
        result = None
    with memory._connect() as c, memory._transaction(c):
        if _valid(c, j):
            if result is None:
                _failed(c, j, now)
            else:
                _finish(c, j, result, now)
    return True


def start():
    stop = threading.Event()

    def run():
        while not stop.is_set():
            try:
                busy = step()
            except Exception as exc:
                _LOG.warning("memory worker unavailable: %s", type(exc).__name__)
                busy = False
            stop.wait(0.5 if busy else 10)

    threading.Thread(target=run, name="memory-growth", daemon=True).start()
    return stop.set
