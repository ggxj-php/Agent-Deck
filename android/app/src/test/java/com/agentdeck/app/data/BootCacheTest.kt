package com.agentdeck.app.data

import org.junit.Assert.assertEquals
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test

/** 启动缓存的编解码：只测纯函数部分（落盘要 Context，真机/模拟器上验）。 */
class BootCacheTest {

    private val snapshot = BootCache.Snapshot(
        baseUrl = "https://deck.example",
        accountId = 7L,
        accountName = "小林",
        persona = Persona(
            id = "taffy",
            name = "塔菲",
            selfName = "塔菲",
            userName = "小林",
            avatar = "/static/avatar/taffy.png",
            welcome = "今天想聊点什么？",
            placeholder = "说点什么…",
            statusOnline = "在线",
            statusThinking = "思考中",
            theme = "#5b6b8c",
        ),
        sessions = listOf(
            SessionSummary(id = "s1", title = "第一个会话", messages = 42, updatedAt = 1_700_000_000.0),
            SessionSummary(id = "s2", title = "第二个", messages = 3, updatedAt = 1_700_000_100.0),
        ),
        stickers = mapOf("happy" to listOf("a.gif", "b.gif"), "sad" to listOf("c.gif")),
        sessionId = "s1",
        history = listOf(
            HistoryItem(role = "user", text = "在吗", id = 101L),
            // 正文里的表情包标记要原样带回来：渲染时还得靠它挑图
            HistoryItem(role = "assistant", text = "在的～[sticker:happy:a.gif]", id = 102L),
        ),
        context = ContextUsage(known = true, tokens = 12_000, limit = 128_000, percent = 9.4, messages = 2),
        hasMore = true,
        oldestId = 101L,
    )

    @Test
    fun `round trip keeps everything needed to draw the first screen`() {
        val decoded = BootCache.decode(BootCache.encode(snapshot), snapshot.baseUrl)!!

        assertEquals(snapshot.accountId, decoded.accountId)
        assertEquals(snapshot.accountName, decoded.accountName)
        assertEquals("塔菲", decoded.persona.name)
        assertEquals("#5b6b8c", decoded.persona.theme)
        assertEquals(listOf("s1", "s2"), decoded.sessions.map { it.id })
        assertEquals(42, decoded.sessions.first().messages)
        assertEquals(listOf("a.gif", "b.gif"), decoded.stickers["happy"])
        assertEquals("s1", decoded.sessionId)
        assertEquals(listOf(101L, 102L), decoded.history.map { it.id })
        assertEquals("在的～[sticker:happy:a.gif]", decoded.history.last().text)
        assertEquals(128_000, decoded.context.limit)
        assertEquals(9.4, decoded.context.percent, 0.0001)
        assertTrue(decoded.hasMore)
        assertEquals(101L, decoded.oldestId)
    }

    @Test
    fun `cache from another server is ignored`() {
        val text = BootCache.encode(snapshot)
        assertNull(BootCache.decode(text, "https://other.example"))
    }

    @Test
    fun `broken or foreign payload decodes to null instead of crashing`() {
        assertNull(BootCache.decode("", snapshot.baseUrl))
        assertNull(BootCache.decode("{not json", snapshot.baseUrl))
        assertNull(BootCache.decode("""{"v":99,"base_url":"${snapshot.baseUrl}"}""", snapshot.baseUrl))
    }

    @Test
    fun `snapshot without any session is not worth keeping`() {
        val empty = snapshot.copy(sessionId = "", sessions = emptyList(), history = emptyList())
        assertNull(BootCache.decode(BootCache.encode(empty), empty.baseUrl))
    }

    @Test
    fun `history entries with empty text are dropped`() {
        val withBlank = snapshot.copy(
            history = listOf(
                HistoryItem(role = "user", text = "", id = 1L),
                HistoryItem(role = "user", text = "正文", id = 2L),
            ),
        )
        val decoded = BootCache.decode(BootCache.encode(withBlank), snapshot.baseUrl)!!
        assertEquals(listOf(2L), decoded.history.map { it.id })
    }

    /** 老版本把服务端返回的对象整个存成了字符串，这些脏值不能一直躺在缓存里。 */
    @Test
    fun `poisoned sticker entries from older versions are cleaned on load`() {
        val raw = """
            {"v":1,"base_url":"https://deck.example",
             "stickers":{"happy":["{\"name\":\"a.webp\",\"size\":123}","b.webp"]},
             "session":{"id":"s1"}}
        """.trimIndent()
        val decoded = BootCache.decode(raw, "https://deck.example")!!
        assertEquals(listOf("a.webp", "b.webp"), decoded.stickers["happy"])
    }
}
