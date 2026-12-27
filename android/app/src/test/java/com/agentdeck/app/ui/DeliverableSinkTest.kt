package com.agentdeck.app.ui

import com.agentdeck.app.data.HistoryItem
import org.junit.Assert.assertEquals
import org.junit.Assert.assertSame
import org.junit.Assert.assertTrue
import org.junit.Test

/**
 * 最终交付卡下沉到气泡底部（APP-workdoc-v5）。
 *
 * 模型画完成品图常常接着写正文，卡片就卡在正文中间把一条回复劈成两半。历史正文里的
 * `[[artifact:...|deliverable]]` 标记同样写在画图那一刻的位置，刷新后还是卡中间。
 */
class DeliverableSinkTest {

    private fun text(markdown: String) = Block.Text(markdown)

    private fun art(id: String, deliverable: Boolean = true) =
        Block.Artifact(id = id, title = "图", deliverable = deliverable)

    private fun parse(text: String): List<Block> =
        HistoryParser.toMessages(listOf(HistoryItem("assistant", text, 1))) { _, _ -> "" }
            .single()
            .blocks

    private fun assistant(vararg blocks: Block) =
        UiMessage(id = 1, role = Role.ASSISTANT, blocks = blocks.toList())

    // ---------------- 历史：标记在正文中间 ----------------

    @Test
    fun historyMovesMiddleDeliverableToBottom() {
        val blocks = parse(
            "三、BCE 分析\n边界类：……\n[[artifact:aaaaaaaaaaaaaaaa|第3题图|deliverable]]\n时序图按基本事件流展开……",
        )
        // 卡片在最后，正文连成一段（不被卡片劈开）
        assertTrue(blocks.last() is Block.Artifact)
        assertEquals(1, blocks.count { it is Block.Artifact })
        val body = (blocks.first() as Block.Text).markdown
        assertTrue(body.contains("三、BCE 分析"))
        assertTrue(body.contains("时序图按基本事件流展开"))
        assertEquals(2, blocks.size)
    }

    /** 一回合多张成品（多题）：按出现顺序贴在底部，顺序不能反。 */
    @Test
    fun historyKeepsDeliverableOrder() {
        val blocks = parse(
            "开头\n[[artifact:aaaaaaaaaaaaaaaa|Q1|deliverable]]\n中间\n" +
                "[[artifact:bbbbbbbbbbbbbbbb|Q2|deliverable]]\n结尾",
        )
        val cards = blocks.filterIsInstance<Block.Artifact>()
        assertEquals(listOf("aaaaaaaaaaaaaaaa", "bbbbbbbbbbbbbbbb"), cards.map { it.id })
        assertTrue(blocks.takeLast(2).all { it is Block.Artifact })
    }

    /** 中间产物（两段标记）不下沉：它属于「执行过程」，留在原位。 */
    @Test
    fun historyLeavesProcessSketchInPlace() {
        val blocks = parse("开头\n[[artifact:aaaaaaaaaaaaaaaa|草图]]\n结尾\n[[artifact:bbbbbbbbbbbbbbbb|成品|deliverable]]")
        assertEquals(listOf(false, true), blocks.filterIsInstance<Block.Artifact>().map { it.deliverable })
        // 草图夹在正文中间，成品在最后
        val sketchIndex = blocks.indexOfFirst { it is Block.Artifact && !it.deliverable }
        assertTrue(sketchIndex in 1 until blocks.size - 1)
        assertTrue(blocks.last() is Block.Artifact && (blocks.last() as Block.Artifact).deliverable)
    }

    /** 代码块里的标记只是示例文本：既不抠掉，也不出卡。 */
    @Test
    fun historyKeepsMarkerInsideCodeFence() {
        val blocks = parse("示例：\n```\n[[artifact:aaaaaaaaaaaaaaaa|图|deliverable]]\n```")
        assertTrue(blocks.none { it is Block.Artifact })
        assertTrue((blocks.single() as Block.Text).markdown.contains("[[artifact:"))
    }

    /** 连续多条 assistant（工具拆条，同一 turn_id）合并后，卡片仍然只能在最底部。 */
    @Test
    fun historyMergedBubblesStillSink() {
        val items = listOf(
            HistoryItem("assistant", "先画一张\n[[artifact:aaaaaaaaaaaaaaaa|图|deliverable]]", 1, turnId = "t1", segment = 0),
            HistoryItem("assistant", "四、分析类属性、操作与关系\n表格……", 2, turnId = "t1", segment = 1),
        )
        val blocks = HistoryParser.toMessages(items) { _, _ -> "" }.single().blocks
        assertTrue(blocks.last() is Block.Artifact)
        assertTrue((blocks[blocks.size - 2] as Block.Text).markdown.contains("四、分析类属性"))
    }

    // ---------------- 实时：answer / 收尾时下沉 ----------------

    @Test
    fun sinkMovesCardsToBottomInOrder() {
        val msg = assistant(text("一、"), art("aaaa"), text("二、"), art("bbbb"))
        val sunk = sinkDeliverableCards(msg)
        assertEquals(listOf("aaaa", "bbbb"), sunk.blocks.filterIsInstance<Block.Artifact>().map { it.id })
        assertTrue(sunk.blocks.takeLast(2).all { it is Block.Artifact })
        assertTrue(sunk.blocks.first() is Block.Text)
    }

    /** 已经在底部：原样返回，别让列表每次事件都重建（整条气泡会重组）。 */
    @Test
    fun sinkIsIdempotent() {
        val msg = assistant(text("正文"), art("aaaa"))
        assertSame(msg, sinkDeliverableCards(msg))
        val once = sinkDeliverableCards(assistant(text("正文"), art("aaaa"), text("尾巴")))
        assertSame(once, sinkDeliverableCards(once))
    }

    @Test
    fun sinkIgnoresProcessSketches() {
        val msg = assistant(text("正文"), art("aaaa", deliverable = false))
        assertSame(msg, sinkDeliverableCards(msg))
    }

    /** 锚点下标要跟着挪，否则「执行过程」的切点会指到别的块上。 */
    @Test
    fun sinkRemapsAnswerIndex() {
        val msg = assistant(art("aaaa"), text("最终正文"), text("补充")).copy(answerIndex = 1)
        val sunk = sinkDeliverableCards(msg)
        assertEquals(0, sunk.answerIndex)
        assertTrue(sunk.blocks[0] is Block.Text)
    }

    /** 没有正文、只有卡片：没什么可挪的。 */
    @Test
    fun sinkHandlesCardOnlyBubble() {
        val msg = assistant(art("aaaa"))
        assertSame(msg, sinkDeliverableCards(msg))
    }

    /** 翻页时两页交界处合并（同一轮 turn_id）：前一页末尾的卡片要重新沉到合并后的底部。 */
    @Test
    fun prependOlderReSinksMergedBubble() {
        val older = listOf(
            UiMessage(id = 1, role = Role.ASSISTANT, turnId = "t1", blocks = listOf(text("上一段"), art("aaaa"))),
        )
        val existing = listOf(
            UiMessage(id = 2, role = Role.ASSISTANT, turnId = "t1", blocks = listOf(text("下一段"))),
        )
        val merged = HistoryParser.prependOlder(older, existing)
        assertEquals(1, merged.size)
        assertTrue(merged.single().blocks.last() is Block.Artifact)
    }
}
