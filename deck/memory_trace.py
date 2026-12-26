"""回答的记忆来源。聊天库只存引用，正文和编辑状态始终从私有库获取。"""

import re
import sqlite3

from . import settings


def migrate(c):
    """在建库事务中给存量和新记录分配随机标识。删库重建或复用行号也不会串到旧回答。"""
    for table in ("memory_items", "growth_entries"):
        columns = {r["name"] for r in c.execute(f"PRAGMA table_info({table})")}
        if table == "memory_items" and "basis" not in columns:
            c.execute("ALTER TABLE memory_items ADD COLUMN basis TEXT NOT NULL DEFAULT 'explicit'")
        if "trace_tag" not in columns:
            c.execute(f"ALTER TABLE {table} ADD COLUMN trace_tag TEXT")
            c.execute(f"UPDATE {table} SET trace_tag=lower(hex(randomblob(16)))")
        c.execute(
            f"""CREATE TRIGGER IF NOT EXISTS {table}_trace_tag AFTER INSERT ON {table}
                BEGIN
                  UPDATE {table} SET trace_tag=lower(hex(randomblob(16)))
                  WHERE id=NEW.id AND owner=NEW.owner;
                END"""
        )


class Recalled(str):
    """保留召回文本的比较、去重和 JSON 格式，只在本轮内存中附上来源。"""

    def __new__(cls, text, source, row):
        result = super().__new__(cls, text)
        result.ref = {"source": source, "id": row["id"], "tag": row["trace_tag"]}
        return result


_QUERIES = {
    "memory": """SELECT i.id, i.text, i.basis, coalesce(p.day,'') AS day,
                      CASE WHEN p.item IS NULL THEN 'memory' ELSE 'profile' END AS kind
               FROM memory_items i LEFT JOIN growth_profiles p ON p.owner=i.owner AND p.item=i.id
               WHERE i.owner=? AND i.id=? AND i.trace_tag=?""",
    "growth": """SELECT id,text,basis,day,kind FROM growth_entries
               WHERE owner=? AND id=? AND trace_tag=? AND retired=0""",
}


def current_items(owner, refs):
    """在同一只读快照中检查开关、归属和标识。旧消息不按回答正文重新猜测。"""
    from . import memory

    memory._check_owner(owner)
    if not isinstance(refs, list) or not refs or not settings.memory_feature_enabled():
        return []
    try:
        with memory._connect() as c:
            c.execute("BEGIN")
            row = memory._owner_row(c, owner)
            if not row or not row["enabled"]:
                return []
            items = []
            for ref in refs:
                if not isinstance(ref, dict):
                    continue
                source, key, tag = ref.get("source"), ref.get("id"), ref.get("tag")
                if not isinstance(source, str) or source not in _QUERIES:
                    continue
                if type(key) is not int or not 0 < key < 2**63:
                    continue
                if not isinstance(tag, str) or not re.fullmatch("[0-9a-f]{32}", tag):
                    continue
                item = c.execute(_QUERIES[source], (owner, key, tag)).fetchone()
                if item:
                    items.append({"source": source, **dict(item)})
            return items if settings.memory_feature_enabled() else []
    except (sqlite3.Error, OSError, ValueError):
        return []
