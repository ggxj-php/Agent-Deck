package com.agentdeck.app.ui

import com.agentdeck.app.data.AwaitUserInfo
import com.agentdeck.app.data.HistoryItem
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Test

/** 历史按整轮返回：turn_id 归组、段编号、memory_count 末段、await_user 问题段。 */
class HistoryTurnTest {

    private val noStickers: (String, String) -> String = { _, _ -> "" }

    @Test
    fun memoryCountOnlyOnLastSegmentSetsTraceAnchor() {
        val items = listOf(
            HistoryItem("user", "问长春宽城区天气", 41),
            HistoryItem("assistant", "派小鱼去查", 42, turnId = "t1", segment = 0),
            HistoryItem("assistant", "小鱼回来了：search", 43, turnId = "t1", segment = 1),
            HistoryItem("assistant", "缓存说明", 44, turnId = "t1", segment = 2),
            HistoryItem("assistant", "长春宽城区今天晴", 45, turnId = "t1", segment = 3, memoryCount = 5),
        )
        val messages = HistoryParser.toMessages(items, noStickers)
        assertEquals(2, messages.size)
        val assistant = messages.last()
        assertEquals("t1", assistant.turnId)
        assertEquals(5, assistant.memoryCount)
        assertEquals(45L, assistant.memoryMessageId)
        assertEquals(45L, assistant.serverId)
        val texts = assistant.blocks.filterIsInstance<Block.Text>()
        assertEquals(listOf(42L, 43L, 44L, 45L), texts.map { it.messageId })
        assertEquals(listOf(0, 1, 2, 3), texts.map { it.segment })
    }

    @Test
    fun awaitUserHistoryBecomesNonInteractiveQuestionSegment() {
        val items = listOf(
            HistoryItem(
                role = "assistant",
                text = "周末想去哪儿？",
                id = 46,
                turnId = "t1",
                segment = 4,
                awaitUser = AwaitUserInfo(
                    question = "周末想去哪儿？",
                    options = listOf("周六", "周日"),
                    allowCustom = true,
                ),
            )
        )
        val message = HistoryParser.toMessages(items, noStickers).single()
        val ask = message.blocks.single() as Block.Ask
        assertEquals("周末想去哪儿？", ask.question)
        assertEquals(listOf("周六", "周日"), ask.options)
        assertTrue(ask.allowCustom)
        assertFalse(ask.interactive)
        assertEquals(46L, ask.messageId)
        assertEquals(4, ask.segment)
    }

    @Test
    fun userMessageBreaksTurnGrouping() {
        val items = listOf(
            HistoryItem("assistant", "前一轮", 1, turnId = "t1", segment = 0),
            HistoryItem("user", "新问题", 2),
            HistoryItem("assistant", "后一轮", 3, turnId = "t2", segment = 0),
        )
        val messages = HistoryParser.toMessages(items, noStickers)
        assertEquals(3, messages.size)
        assertEquals(listOf("t1", "", "t2"), messages.map { it.turnId })
    }

    @Test
    fun replyPreviewParsedFromHistoryUserMessage() {
        val items = listOf(
            HistoryItem(
                role = "user",
                text = "再去上海",
                id = 50,
                reply = com.agentdeck.app.data.ReplyRef(42, "assistant", "先去北京，再去上海"),
            )
        )
        val message = HistoryParser.toMessages(items, noStickers).single()
        assertEquals(42L, message.reply?.id)
        assertEquals("assistant", message.reply?.role)
        assertEquals("先去北京，再去上海", message.reply?.text)
        assertEquals(50L, message.serverId)
    }
}
