package com.agentdeck.app.data

import org.json.JSONArray
import org.junit.Assert.assertEquals
import org.junit.Assert.assertTrue
import org.junit.Test

/** 任务清单的解析：状态怎么认、坏数据怎么丢。 */
class TodoParseTest {

    private fun items(raw: String): List<TodoItem> =
        parseTodoItems(JSONArray(raw))

    @Test
    fun parsesAllThreeStatuses() {
        val list = items(
            """[
                {"content":"读取 PDF","status":"completed"},
                {"content":"画 Q1 活动图","status":"in_progress"},
                {"content":"生成 docx","status":"pending"}
            ]""",
        )
        assertEquals(3, list.size)
        assertEquals(TodoStatus.COMPLETED, list[0].status)
        assertEquals(TodoStatus.IN_PROGRESS, list[1].status)
        assertEquals(TodoStatus.PENDING, list[2].status)
        assertEquals("画 Q1 活动图", list[1].content)
    }

    @Test
    fun unknownStatusFallsBackToPending() {
        val list = items("""[{"content":"看看","status":"blocked"}]""")
        assertEquals(TodoStatus.PENDING, list.single().status)
    }

    @Test
    fun dropsBlankContent() {
        val list = items("""[{"content":"  ","status":"pending"},{"content":"干活","status":"pending"}]""")
        assertEquals(1, list.size)
        assertEquals("干活", list.single().content)
    }

    @Test
    fun emptyOrMissingArrayIsEmpty() {
        assertTrue(parseTodoItems(null).isEmpty())
        assertTrue(parseTodoItems(JSONArray("[]")).isEmpty())
    }

    @Test
    fun eventCarriesWholeList() {
        // 服务端每次都发完整列表：解析出来必须是原样一整份，不能只取最后几条
        val event = ChatEvent.Todo(
            parseTodoItems(JSONArray("""[{"content":"a","status":"completed"},{"content":"b","status":"pending"}]""")),
        )
        assertEquals(2, event.items.size)
        assertEquals("a", event.items.first().content)
        assertEquals("b", event.items.last().content)
        assertEquals(TodoStatus.COMPLETED, event.items.first().status)
    }
}
