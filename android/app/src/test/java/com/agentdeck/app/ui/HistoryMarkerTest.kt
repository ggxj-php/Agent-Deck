package com.agentdeck.app.ui

import com.agentdeck.app.data.HistoryItem
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Test

/**
 * 历史正文里的标记解析（APP-workdoc-v3 §4、§5）。
 *
 * 服务端只在实时流里发 `artifact` 事件；历史接口没有独立事件，成品身份全写在正文标记的
 * 第三段里。解析不出来，刷新一次成品就退回「过程草图」，被折进执行过程。
 */
class HistoryMarkerTest {

    private val noStickers: (String, String) -> String = { _, _ -> "" }

    private fun artifacts(text: String): List<Block.Artifact> =
        HistoryParser.toMessages(listOf(HistoryItem("assistant", text, 1)), noStickers)
            .flatMap { it.blocks }
            .filterIsInstance<Block.Artifact>()

    // ---------------- 正文标记 ----------------

    @Test
    fun twoSegmentMarkerIsPlainArtifact() {
        val one = artifacts("画好了。\n[[artifact:0123456789abcdef|图1-1 接待室]]").single()
        assertEquals("0123456789abcdef", one.id)
        assertEquals("图1-1 接待室", one.title)
        assertFalse(one.deliverable)
    }

    /** 第三段是标记的一部分，不能被当成标题尾巴。 */
    @Test
    fun thirdSegmentMarksDeliverableAndIsStrippedFromTitle() {
        val one = artifacts("[[artifact:0123456789abcdef|图1-1 接待室|deliverable]]").single()
        assertEquals("图1-1 接待室", one.title)
        assertTrue(one.deliverable)
    }

    @Test
    fun deliverableFlagIgnoresCase() {
        val one = artifacts("[[artifact:0123456789abcdef|图|Deliverable]]").single()
        assertTrue(one.deliverable)
        assertEquals("图", one.title)
    }

    /** 一段正文里混着草图和成品：各归各的，不能按「最后一张」猜。 */
    @Test
    fun mixedMarkersKeepTheirOwnIdentity() {
        val text = "草案：[[artifact:aaaaaaaaaaaaaaaa|草图]]\n" +
            "成品：[[artifact:bbbbbbbbbbbbbbbb|最终图|deliverable]]"
        val found = artifacts(text)
        assertEquals(listOf("草图", "最终图"), found.map { it.title })
        assertEquals(listOf(false, true), found.map { it.deliverable })
    }

    /** 代码块里的标记只是示例文本，不能当产物拆出去。 */
    @Test
    fun markerInsideCodeFenceIsIgnored() {
        val text = "示例：\n```\n[[artifact:0123456789abcdef|图|deliverable]]\n```"
        assertTrue(artifacts(text).isEmpty())
    }

    // ---------------- 历史兜底过滤 ----------------

    @Test
    fun internalImageMessageIsDropped() {
        // 服务端 display() 会滤掉，但老数据/换服务端时漏了就会冒出紫色内部气泡
        val items = listOf(
            HistoryItem("user", "看下这个", 1),
            HistoryItem("user", "[系统自动附加图片] uploads/abc123.jpg。这是上轮生成的原图。", 2),
        )
        val messages = HistoryParser.toMessages(items, noStickers)
        assertEquals(1, messages.size)
        assertEquals("看下这个", (messages.single().blocks.single() as Block.Text).markdown)
    }

    @Test
    fun checkpointTailIsTruncatedToVisiblePart() {
        val raw = "继续\n\n【上一轮中断检查点】上一轮没有正常跑完，下面是从中断点留下的进度。\n" +
            "- 已完成：读取 7 页 PDF\n- 待办：裁剪题目图片"
        val message = HistoryParser.toMessages(listOf(HistoryItem("user", raw, 7)), noStickers).single()
        assertEquals("继续", (message.blocks.single() as Block.Text).markdown)
    }

    /** 只有 checkpoint、前面什么都没写的旧数据：没有可见文字就该整条丢掉，不能留空气泡。 */
    @Test
    fun checkpointOnlyMessageIsDropped() {
        val raw = "【上一轮中断检查点】上一轮没有正常跑完。"
        assertTrue(HistoryParser.toMessages(listOf(HistoryItem("user", raw, 8)), noStickers).isEmpty())
    }
}
