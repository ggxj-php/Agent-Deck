package com.agentdeck.app.data

import org.json.JSONObject
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test

/** 新轮次/编号/停止回执/定位翻页的协议解析（增量文档 §1、§3）。 */
class ConversationEventsTest {

    @Test
    fun messageIdsParsesTurnAndAllIds() {
        val obj = JSONObject(
            """{"type":"message_ids","turn_id":"t1","user_id":41,"assistant_id":44,
                "assistant_ids":[42,43,44],"memory_count":5}"""
        )
        val event = parseMessageIds(obj)
        assertEquals("t1", event.turnId)
        assertEquals(41L, event.userId)
        assertEquals(44L, event.assistantId)
        assertEquals(listOf(42L, 43L, 44L), event.assistantIds)
        assertEquals(5, event.memoryCount)
    }

    @Test
    fun messageIdsSkipsNonPositiveAndNullIds() {
        val obj = JSONObject(
            """{"type":"message_ids","turn_id":"t1","user_id":null,"assistant_id":null,
                "assistant_ids":[0,42,null,43],"memory_count":0}"""
        )
        val event = parseMessageIds(obj)
        assertNull(event.userId)
        assertNull(event.assistantId)
        assertEquals(listOf(42L, 43L), event.assistantIds)
    }

    @Test
    fun stoppedRequiresStrictBooleanTrueForSaved() {
        assertTrue(parseStoppedEvent(JSONObject("""{"type":"stopped","turn_id":"t1","saved":true}""")).saved)
        assertEquals("t1", parseStoppedEvent(JSONObject("""{"type":"stopped","turn_id":"t1","saved":true}""")).turnId)
        assertFalse(parseStoppedEvent(JSONObject("""{"type":"stopped","turn_id":"t1","saved":"true"}""")).saved)
        assertFalse(parseStoppedEvent(JSONObject("""{"type":"stopped","turn_id":"t1","saved":false}""")).saved)
        assertFalse(parseStoppedEvent(JSONObject("""{"type":"stopped","turn_id":"t1"}""")).saved)
    }

    @Test
    fun liveStateParsesFullFields() {
        val obj = JSONObject(
            """{"session_id":"s1","running":true,"turn_id":"t1","cancelled":true,
                "ok":false,"error":"x","message":"正在停止","chunks":3,
                "user_id":41,"assistant_id":44,"assistant_ids":[42,43,44],"memory_count":5,
                "reply":{"id":40,"role":"assistant","text":"被引用的话"}}"""
        )
        val live = parseLiveState(obj)
        assertTrue(live.running)
        assertEquals("t1", live.turnId)
        assertTrue(live.cancelled)
        assertFalse(live.ok)
        assertEquals("正在停止", live.message)
        assertEquals(3, live.chunks)
        assertEquals(41L, live.userId)
        assertEquals(44L, live.assistantId)
        assertEquals(listOf(42L, 43L, 44L), live.assistantIds)
        assertEquals(5, live.memoryCount)
        assertEquals(40L, live.reply?.id)
        assertEquals("被引用的话", live.reply?.text)
    }

    @Test
    fun oldServerLiveOnlyHasRunning() {
        val live = parseLiveState(JSONObject("""{"session_id":"s1","running":false}"""))
        assertFalse(live.running)
        assertEquals("", live.turnId)
        assertFalse(live.cancelled)
        assertTrue(live.ok)
        assertNull(live.userId)
        assertNull(live.assistantId)
        assertTrue(live.assistantIds.isEmpty())
        assertEquals(0, live.memoryCount)
    }

    // ---------------- 历史请求路径 ----------------

    @Test
    fun historyPathForAnchorIncludesWholeTurnsAndNoContext() {
        assertEquals(
            "/api/sessions/s1/messages?limit=30&anchor=45&whole_turns=1&with_context=0",
            historyPath("s1", limit = 30, withContext = false, anchor = 45L, wholeTurns = true),
        )
    }

    @Test
    fun historyPathForAfterAndBefore() {
        assertEquals(
            "/api/sessions/s1/messages?limit=30&after=50&whole_turns=1&with_context=0",
            historyPath("s1", limit = 30, withContext = false, after = 50L, wholeTurns = true),
        )
        assertEquals(
            "/api/sessions/s1/messages?limit=30&before=40&whole_turns=1&with_context=0",
            historyPath("s1", limit = 30, withContext = false, before = 40L, wholeTurns = true),
        )
    }

    @Test
    fun historyPathKeepsLegacyRequestWithoutPaging() {
        assertEquals("/api/sessions/s1/messages", historyPath("s1"))
    }
}
