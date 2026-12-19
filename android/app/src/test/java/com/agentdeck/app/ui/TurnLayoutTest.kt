package com.agentdeck.app.ui

import com.agentdeck.app.ui.components.buildTurnLayout
import com.agentdeck.app.ui.components.processSummary
import com.agentdeck.app.ui.components.TurnLayout
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Test

/**
 * 「执行过程」总组的拆分规则（20261219 文档 §3）。
 *
 * 和旧版最大的区别：
 * - 流式正文始终在组外，最后一次过程分界之后的所有正文都留组外（不再只留最后一块）；
 * - 交付图不算过程分界（`正文 A → 交付图 → 正文 B` 两段都可见）；
 * - 失败 / 中断不再把正文收回组里，错误/中断提示强制在组外。
 */
class TurnLayoutTest {

    private fun texts(layout: TurnLayout) =
        layout.outside.filter { it.block is Block.Text }.map { (it.block as Block.Text).markdown }

    @Test
    fun `plain reply without trace has no process group`() {
        val blocks = listOf(Block.Text("一"), Block.Sticker("http://x/a.webp"), Block.Text("二"))
        val layout = buildTurnLayout(blocks)

        assertFalse(layout.hasProcess)
        assertEquals(3, layout.outside.size)
        assertTrue(layout.process.isEmpty())
        assertEquals(listOf(0, 1, 2), layout.outside.map { it.index })
    }

    @Test
    fun `streaming text stays outside the collapsed group`() {
        // 运行中：刚流出的正文必须立刻可见，不能藏进默认折叠的组里
        val blocks = listOf(
            Block.Thinking("先想"),
            Block.Text("正在写的回答"),
        )
        val layout = buildTurnLayout(blocks)

        assertTrue(layout.hasProcess)
        assertEquals(listOf("正在写的回答"), texts(layout))
        assertEquals(listOf(0), layout.process.map { it.index })
    }

    @Test
    fun `text before a tool gets pulled into the group when tool starts`() {
        // 工具开始时，之前已经流出的那一段收进执行过程组
        val blocks = listOf(
            Block.Thinking("想"),
            Block.Text("我先查一下资料"),
            Block.Tool("search", args = "{}"),
        )
        val layout = buildTurnLayout(blocks)

        assertTrue(layout.hasProcess)
        assertTrue(layout.outside.isEmpty())
        assertEquals(listOf(0, 1, 2), layout.process.map { it.index })
        assertEquals(1, layout.toolCount)
    }

    @Test
    fun `answer after tool keeps all following text outside`() {
        // 不再「只留最后一段」：最后一次分界（工具）之后的所有正文都在组外
        val blocks = listOf(
            Block.Thinking("想"),
            Block.Tool("search", args = "{}"),
            Block.Text("进度说明"),
            Block.Text("最终答案"),
        )
        val layout = buildTurnLayout(blocks)

        assertEquals(listOf("进度说明", "最终答案"), texts(layout))
        assertTrue(layout.process.none { it.block is Block.Text })
        assertEquals(2, layout.outside.size)
    }

    @Test
    fun `deliverable between two text segments keeps both visible`() {
        // 正文 A → 交付图 → 正文 B：两段正文都在组外，交付图也不算分界
        val blocks = listOf(
            Block.Thinking("想"),
            Block.Text("正文 A"),
            Block.Artifact("a1", "成品图", deliverable = true),
            Block.Text("正文 B"),
        )
        val layout = buildTurnLayout(blocks)

        assertTrue(layout.hasProcess)
        // 组里只有思考；组外是 A、交付图、B
        assertEquals(listOf(0), layout.process.map { it.index })
        assertEquals(listOf(1, 2, 3), layout.outside.map { it.index })
        assertEquals(listOf("正文 A", "正文 B"), texts(layout))
        // 成品不算过程产物
        assertEquals(0, layout.artifactCount)
    }

    @Test
    fun `only a deliverable artifact does not create a group`() {
        val blocks = listOf(
            Block.Artifact("a1", "成品图", deliverable = true),
            Block.Text("答案"),
        )
        val layout = buildTurnLayout(blocks)

        assertFalse(layout.hasProcess)
        assertEquals(2, layout.outside.size)
    }

    @Test
    fun `intermediate artifact is a boundary`() {
        // 过程草图是分界：草图之后的正文才是最终回答，草图之前的正文收进组
        val blocks = listOf(
            Block.Thinking("想"),
            Block.Text("先画个草图"),
            Block.Artifact("a1", "草图"),
            Block.Text("答案"),
        )
        val layout = buildTurnLayout(blocks)

        assertEquals(listOf("答案"), texts(layout))
        assertEquals(listOf(0, 1, 2), layout.process.map { it.index })
        assertEquals(1, layout.artifactCount)
    }

    @Test
    fun `failed turn keeps streamed text outside and lifts the notice out`() {
        val blocks = listOf(
            Block.Thinking("想"),
            Block.Tool("search", args = "{}"),
            Block.Text("写到一半"),
            Block.Notice("出错了", isError = true),
        )
        val layout = buildTurnLayout(blocks)

        // 用户正在读的字不能因为报错突然消失
        assertEquals(listOf("写到一半", "出错了"), layout.outside.map {
            when (val b = it.block) {
                is Block.Text -> b.markdown
                is Block.Notice -> b.text
                else -> ""
            }
        })
        // 错误提示在组外
        assertTrue(layout.outside.any { it.block is Block.Notice })
        assertEquals(listOf(0, 1), layout.process.map { it.index })
    }

    @Test
    fun `interrupted turn keeps text and notice outside`() {
        val blocks = listOf(
            Block.Thinking("想"),
            Block.Text("写到一半被掐断"),
            Block.Notice("回复被中断：网络中断", canContinue = true),
        )
        val layout = buildTurnLayout(blocks)

        assertEquals(listOf(1, 2), layout.outside.map { it.index })
        assertEquals(listOf(0), layout.process.map { it.index })
    }

    @Test
    fun `ask card always stays outside`() {
        val blocks = listOf(
            Block.Thinking("想"),
            Block.Ask("选哪个", listOf("A", "B")),
        )
        val layout = buildTurnLayout(blocks)

        assertEquals(1, layout.outside.size)
        assertTrue(layout.outside.single().block is Block.Ask)
        assertEquals(1, layout.outside.single().index)
    }

    @Test
    fun `deliverable artifact stays outside and is not counted`() {
        // 工具传了 deliverable=true：成品图不能跟着过程草图被折进总组，
        // 否则用户看到的就是「答完了但图没了」
        val blocks = listOf(
            Block.Thinking("想"),
            Block.Tool("draw_diagram", args = "{}", result = "{}", done = true),
            Block.Artifact("a1", "成品图", deliverable = true),
            Block.Artifact("a2", "过程草图"),
            Block.Text("答案"),
        )
        val layout = buildTurnLayout(blocks)

        val outsideArtifacts = layout.outside.filter { it.block is Block.Artifact }
        assertEquals(listOf(2), outsideArtifacts.map { it.index })
        // 只有草图算「产物」，成品是交付物不算过程统计
        assertEquals(1, layout.artifactCount)
        assertEquals(1, layout.toolCount)
    }

    @Test
    fun `mid artifacts are counted inside the group`() {
        val blocks = listOf(
            Block.Thinking("想"),
            Block.Artifact("a1", "图1"),
            Block.Artifact("a2", "图2"),
            Block.Tool("render", args = "{}"),
            Block.Text("答案"),
        )
        val layout = buildTurnLayout(blocks)

        assertEquals(2, layout.artifactCount)
        assertEquals(1, layout.toolCount)
        assertEquals(listOf("答案"), texts(layout))
    }

    @Test
    fun `same-name tools pair in appearance order`() {
        val pending = listOf(Block.Tool("search", "{}"), Block.Tool("search", "{}"))
        assertEquals(0, pending.pendingToolIndex("search"))

        val halfDone = listOf(Block.Tool("search", "{}", done = true), Block.Tool("search", "{}"))
        assertEquals(1, halfDone.pendingToolIndex("search"))
        assertEquals(-1, halfDone.pendingToolIndex("other"))
    }
}

/** 「执行过程」摘要文案（§3.1）。 */
class ProcessSummaryTest {

    @Test
    fun `running wording`() {
        assertEquals("执行中…", processSummary(true, TurnOutcome.RUNNING, 0, 0))
        assertEquals("执行中 · 1 个工具", processSummary(true, TurnOutcome.RUNNING, 1, 0))
        assertEquals("执行中 · 2 个工具 · 1 个产物", processSummary(true, TurnOutcome.RUNNING, 2, 1))
    }

    @Test
    fun `done wording omits zero counts`() {
        assertEquals("已完成", processSummary(false, TurnOutcome.DONE, 0, 0))
        assertEquals("已完成 · 1 个工具", processSummary(false, TurnOutcome.DONE, 1, 0))
        assertEquals("已完成 · 2 个产物", processSummary(false, TurnOutcome.DONE, 0, 2))
        assertEquals("已完成 · 3 个工具 · 1 个产物", processSummary(false, TurnOutcome.DONE, 3, 1))
    }

    @Test
    fun `failed and interrupted wording`() {
        assertEquals("处理失败", processSummary(false, TurnOutcome.FAILED, 2, 0))
        assertEquals("已中断", processSummary(false, TurnOutcome.INTERRUPTED, 2, 0))
    }
}
