package com.agentdeck.app.ui.components

import com.agentdeck.app.ui.Block
import com.agentdeck.app.ui.TurnOutcome
import com.agentdeck.app.ui.sinkDeliverableCards
import com.agentdeck.app.ui.UiMessage
import com.agentdeck.app.ui.Role
import org.junit.Assert.assertEquals
import org.junit.Assert.assertTrue
import org.junit.Test

/**
 * 下沉之后，气泡里真正画出来的顺序（APP-workdoc-v5）。
 *
 * 前面 [com.agentdeck.app.ui.DeliverableSinkTest] 验的是块顺序；这里验的是排版函数把块拆成
 * 「执行过程组 + 组外内容」之后，组外那串东西的最后一项确实是最终交付卡——用户眼睛看到的就是它。
 */
class TurnLayoutSinkTest {

    private fun layoutOf(blocks: List<Block>, answerIndex: Int = -1, streaming: Boolean = false) =
        buildTurnLayout(
            blocks = blocks,
            answerIndex = answerIndex,
            streaming = streaming,
            outcome = TurnOutcome.DONE,
        )

    private fun outsideText(layout: TurnLayout): List<String> = layout.outside.map { item ->
        when (val block = item.block) {
            is Block.Text -> "text:" + block.markdown.take(6)
            is Block.Artifact -> "art:" + block.id + if (block.deliverable) "!" else ""
            is Block.Tool -> "tool"
            is Block.Thinking -> "think"
            is Block.Sticker -> "sticker"
            is Block.Notice -> "notice"
            is Block.Ask -> "ask"
        }
    }

    /** 实时回合：画完图继续写正文，收尾下沉后卡片排在最后。 */
    @Test
    fun deliverableRendersAfterFinalText() {
        val message = UiMessage(
            id = 1,
            role = Role.ASSISTANT,
            blocks = listOf(
                Block.Text("三、BCE 分析"),
                Block.Artifact(id = "aaaaaaaaaaaaaaaa", title = "第3题图", deliverable = true),
                Block.Text("四、分析类属性与关系"),
            ),
            answerIndex = 2,
        )
        val layout = layoutOf(sinkDeliverableCards(message).blocks, answerIndex = 2)
        // 这一轮没有思考/工具，不建「执行过程」组，全部按原顺序铺开：卡片必须在最后
        assertEquals(
            listOf("text:三、BCE ", "text:四、分析类属", "art:aaaaaaaaaaaaaaaa!"),
            outsideText(layout),
        )
        assertTrue(layout.outside.last().block is Block.Artifact)
    }

    /** 两张成品：组外顺序 = 出现顺序，且都在正文之后。 */
    @Test
    fun twoDeliverablesKeepOrderAtBottom() {
        val message = UiMessage(
            id = 1,
            role = Role.ASSISTANT,
            blocks = listOf(
                Block.Artifact(id = "aaaaaaaaaaaaaaaa", title = "Q1", deliverable = true),
                Block.Text("正文一"),
                Block.Artifact(id = "bbbbbbbbbbbbbbbb", title = "Q2", deliverable = true),
                Block.Text("正文二"),
            ),
            answerIndex = 3,
        )
        val sunk = sinkDeliverableCards(message)
        val layout = layoutOf(sunk.blocks, answerIndex = sunk.answerIndex)
        assertEquals(
            listOf("text:正文一", "text:正文二", "art:aaaaaaaaaaaaaaaa!", "art:bbbbbbbbbbbbbbbb!"),
            outsideText(layout),
        )
    }

    /** 中间产物照旧留在「执行过程」组里，不下沉。 */
    @Test
    fun processSketchStaysInGroup() {
        val blocks = listOf(
            Block.Artifact(id = "cccccccccccccccc", title = "草图", deliverable = false),
            Block.Text("正文"),
            Block.Artifact(id = "aaaaaaaaaaaaaaaa", title = "成品", deliverable = true),
        )
        val layout = layoutOf(blocks, answerIndex = 1)
        assertTrue(layout.process.any { it.block is Block.Artifact && !(it.block as Block.Artifact).deliverable })
        assertEquals(listOf("text:正文", "art:aaaaaaaaaaaaaaaa!"), outsideText(layout))
    }

    /** 中断的回合：卡片同样在组外、正文之后（组会保持展开，但顺序不变）。 */
    @Test
    fun interruptedTurnStillEndsWithCard() {
        val sunk = sinkDeliverableCards(
            UiMessage(
                id = 1,
                role = Role.ASSISTANT,
                blocks = listOf(
                    Block.Artifact(id = "aaaaaaaaaaaaaaaa", title = "图", deliverable = true),
                    Block.Text("写到一半被掐断"),
                ),
            )
        )
        val layout = buildTurnLayout(
            blocks = sunk.blocks,
            answerIndex = sunk.answerIndex,
            streaming = false,
            outcome = TurnOutcome.INTERRUPTED,
        )
        assertEquals("art:aaaaaaaaaaaaaaaa!", outsideText(layout).last())
    }
}
