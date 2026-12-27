package com.agentdeck.app.ui.components

import com.agentdeck.app.ui.Block
import com.agentdeck.app.ui.Role
import com.agentdeck.app.ui.UiMessage
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Test

/** 可见段抽取：编号、段号、提问段与纯文本清洗（增量文档 §1）。 */
class VisibleSegmentsTest {

    @Test
    fun weatherCaseFourSegmentsKeepTheirOwnNumbers() {
        val message = UiMessage(
            id = 1L,
            role = Role.ASSISTANT,
            turnId = "t1",
            blocks = listOf(
                Block.Text("41 派小鱼去查长春宽城区天气", messageId = 41, segment = 0),
                Block.Tool("search", args = "{}", result = "ok", done = true),
                Block.Text("42 小鱼回来了：search 结果", messageId = 42, segment = 1),
                Block.Text("43 缓存说明", messageId = 43, segment = 2),
                Block.Text("44 最终天气：晴", messageId = 44, segment = 3),
            ),
        )
        val segments = visibleSegmentsOf(message)
        assertEquals(listOf(0, 1, 2, 3), segments.map { it.segment })
        assertEquals(listOf(41L, 42L, 43L, 44L), segments.map { it.messageId })
        assertEquals("44 最终天气：晴", segments.last().plain)
    }

    @Test
    fun legacyBlocksWithoutSegmentNumberStaySeparateWithNegativeSegment() {
        val message = UiMessage(
            id = 2L,
            role = Role.ASSISTANT,
            blocks = listOf(
                Block.Text("第一段"),
                Block.Text("第二段"),
            ),
        )
        val segments = visibleSegmentsOf(message)
        assertEquals(listOf(-1, -1), segments.map { it.segment })
        assertEquals(listOf("第一段", "第二段"), segments.map { it.plain })
    }

    @Test
    fun stickerAndArtifactBlocksDoNotTakeSegmentSlots() {
        val message = UiMessage(
            id = 3L,
            role = Role.ASSISTANT,
            blocks = listOf(
                Block.Text("正文", messageId = 10, segment = 1),
                Block.Sticker("http://x/s.webp"),
                Block.Artifact("aaaaaaaaaaaaaaaa", "图"),
            ),
        )
        val segments = visibleSegmentsOf(message)
        assertEquals(1, segments.size)
        assertEquals(1, segments.single().segment)
        assertEquals(10L, segments.single().messageId)
    }

    @Test
    fun askQuestionIsVisibleSegmentAndStripsMarkers() {
        val message = UiMessage(
            id = 4L,
            role = Role.ASSISTANT,
            blocks = listOf(
                Block.Text("[sticker:happy:smile.webp]", messageId = 20, segment = 0),
                Block.Ask("周末去哪儿？", listOf("周六", "周日"), messageId = 21, segment = 1),
            ),
        )
        val segments = visibleSegmentsOf(message)
        assertEquals(1, segments.size)
        val ask = segments.single()
        assertEquals(1, ask.segment)
        assertEquals(21L, ask.messageId)
        assertTrue(ask.isAsk)
        assertEquals("周末去哪儿？", ask.plain)
    }

    @Test
    fun userMessageIsSingleSegmentUsingServerId() {
        val message = UiMessage(
            id = 5L,
            role = Role.USER,
            serverId = 77L,
            blocks = listOf(Block.Text("再去上海")),
        )
        val segments = visibleSegmentsOf(message)
        assertEquals(1, segments.size)
        assertEquals(-1, segments.single().segment)
        assertEquals(77L, segments.single().messageId)
        assertEquals("再去上海", segments.single().plain)
        assertFalse(segments.single().isAsk)
    }

    @Test
    fun blankOrMarkerOnlyContentHasNoVisibleSegments() {
        val message = UiMessage(
            id = 6L,
            role = Role.ASSISTANT,
            blocks = listOf(Block.Text("[[artifact:0123456789abcdef|图]]")),
        )
        assertTrue(visibleSegmentsOf(message).isEmpty())
    }
}
