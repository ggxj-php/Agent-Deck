package com.agentdeck.app.ui

import com.agentdeck.app.ui.components.buildTurnLayout
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Test

/** 「执行过程」总组的拆分规则：进组什么、留外什么、怎么数。 */
class TurnLayoutTest {

    private fun texts(layout: com.agentdeck.app.ui.components.TurnLayout) =
        layout.outside.filter { it.block is Block.Text }.map { (it.block as Block.Text).markdown }

    @Test
    fun `plain reply without trace has no process group`() {
        val blocks = listOf(Block.Text("一"), Block.Sticker("http://x/a.webp"), Block.Text("二"))
        val layout = buildTurnLayout(blocks, answerIndex = -1, streaming = false, outcome = TurnOutcome.DONE)

        assertFalse(layout.hasProcess)
        assertEquals(3, layout.outside.size)
        assertTrue(layout.process.isEmpty())
        assertEquals(listOf(0, 1, 2), layout.outside.map { it.index })
    }

    @Test
    fun `running turn keeps everything inside the group`() {
        val blocks = listOf(
            Block.Thinking("先想"),
            Block.Tool("search", args = "{}"),
            Block.Text("中间进度"),
        )
        val layout = buildTurnLayout(blocks, answerIndex = -1, streaming = true, outcome = TurnOutcome.RUNNING)

        assertTrue(layout.hasProcess)
        // 运行中最后一段正文还不是答案，不能扔到组外
        assertEquals(3, layout.process.size)
        assertTrue(layout.outside.isEmpty())
        assertEquals(1, layout.toolCount)
    }

    @Test
    fun `answer anchor moves only the final text outside`() {
        val blocks = listOf(
            Block.Thinking("想"),
            Block.Tool("search", args = "{}"),
            Block.Text("进度说明"),
            Block.Text("最终答案"),
        )
        // answer 落在最后一个正文块（下标 3）
        val layout = buildTurnLayout(blocks, answerIndex = 3, streaming = false, outcome = TurnOutcome.DONE)

        assertEquals(listOf("最终答案"), texts(layout))
        assertEquals(listOf(2), layout.process.filter { it.block is Block.Text }.map { it.index })
        assertEquals(1, layout.outside.size)
    }

    @Test
    fun `artifact after the answer stays outside`() {
        val blocks = listOf(
            Block.Thinking("想"),
            Block.Text("最终答案"),
            Block.Artifact("a1", "图"),
        )
        val layout = buildTurnLayout(blocks, answerIndex = 1, streaming = false, outcome = TurnOutcome.DONE)

        assertTrue(layout.outside.any { it.block is Block.Artifact })
        // 组外是「最终答案 + 答案之后的产物」
        assertEquals(2, layout.outside.size)
        // 答案之前没有 artifact，产物计数为 0
        assertEquals(0, layout.artifactCount)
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
        val layout = buildTurnLayout(blocks, answerIndex = 4, streaming = false, outcome = TurnOutcome.DONE)

        assertEquals(2, layout.artifactCount)
        assertEquals(1, layout.toolCount)
    }

    @Test
    fun `failed turn keeps everything inside and lifts the notice out`() {
        val blocks = listOf(
            Block.Thinking("想"),
            Block.Tool("search", args = "{}"),
            Block.Text("半截正文"),
            Block.Notice("出错了", isError = true),
        )
        val layout = buildTurnLayout(blocks, answerIndex = -1, streaming = false, outcome = TurnOutcome.FAILED)

        // 失败不切最终答案：正文留在组里
        assertTrue(layout.process.any { it.block is Block.Text })
        // 错误提示必须在组外，不然折叠起来就看不到失败原因了
        assertEquals(listOf(3), layout.outside.map { it.index })
    }

    @Test
    fun `old backend without answer falls back to the last text on finish`() {
        val blocks = listOf(
            Block.Tool("search", args = "{}"),
            Block.Text("进度"),
            Block.Text("答案"),
        )
        val layout = buildTurnLayout(blocks, answerIndex = -1, streaming = false, outcome = TurnOutcome.DONE)

        assertEquals(listOf("答案"), texts(layout))
    }

    @Test
    fun `ask card always stays outside`() {
        val blocks = listOf(
            Block.Thinking("想"),
            Block.Ask("选哪个", listOf("A", "B")),
        )
        val layout = buildTurnLayout(blocks, answerIndex = -1, streaming = false, outcome = TurnOutcome.DONE)

        assertEquals(1, layout.outside.size)
        assertTrue(layout.outside.single().block is Block.Ask)
        assertEquals(1, layout.outside.single().index)
    }
}
