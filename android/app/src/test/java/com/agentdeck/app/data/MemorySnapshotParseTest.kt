package com.agentdeck.app.data

import com.agentdeck.app.ui.MEMORY_MAX_CHARS
import com.agentdeck.app.ui.memoryEditError
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test

/** `/api/memory` 快照解析：用 20261219 文档 §5.2 的 JSON 原文钉字段名。 */
class MemorySnapshotParseTest {

    @Test
    fun parsesDocSampleEmptySnapshot() {
        val snap = parseMemorySnapshot(
            """{"enabled":false,"revision":0,"items":[]}""",
            scope = "opaque-scope",
        )
        assertFalse(snap.enabled)
        assertEquals(0L, snap.revision)
        assertTrue(snap.items.isEmpty())
        // scope 来自响应头 X-Memory-Scope，不是响应体
        assertEquals("opaque-scope", snap.scope)
    }

    @Test
    fun parsesEnabledSnapshotWithItems() {
        val snap = parseMemorySnapshot(
            """{"enabled":true,"revision":7,"items":[{"id":3,"text":"我喜欢咖啡"},{"id":12,"text":"教材是操作系统"}]}""",
        )
        assertTrue(snap.enabled)
        assertEquals(7L, snap.revision)
        assertEquals(
            listOf(MemoryItem(3, "我喜欢咖啡"), MemoryItem(12, "教材是操作系统")),
            snap.items,
        )
    }

    @Test
    fun dropsBlankTextItems() {
        val snap = parseMemorySnapshot(
            """{"enabled":true,"revision":1,"items":[{"id":1,"text":"  "},{"id":2,"text":"有效"}]}""",
        )
        assertEquals(listOf(2L), snap.items.map { it.id })
    }
}

/** 编辑框本地校验（和服务端 160 字上限一致）。 */
class MemoryEditRuleTest {

    @Test
    fun rejectsBlank() {
        assertEquals("内容不能为空", memoryEditError("   "))
    }

    @Test
    fun rejectsTooLong() {
        val over = "字".repeat(MEMORY_MAX_CHARS + 1)
        assertEquals("单条最多 $MEMORY_MAX_CHARS 字", memoryEditError(over))
    }

    @Test
    fun acceptsNormalText() {
        assertNull(memoryEditError("我喜欢喝无糖美式"))
        assertNull(memoryEditError("字".repeat(MEMORY_MAX_CHARS)))
    }
}
