package com.agentdeck.app.ui

import com.agentdeck.app.data.HistoryItem
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNull
import org.junit.Assert.assertSame
import org.junit.Assert.assertTrue
import org.junit.Test

/**
 * 交付槽位与旧图替换（APP-workdoc-v4）。
 *
 * 同一道题被画两次时，两版都带 `deliverable=true`，界面上就并排出现两张「最终交付」。
 * 身份必须按 `deliverable_key` 认，不能按标题——不同题目同名是常态。
 */
class DeliverableSlotTest {

    private fun assistant(id: Long, vararg blocks: Block) =
        UiMessage(id = id, role = Role.ASSISTANT, blocks = blocks.toList())

    private fun art(id: String, key: String = "", deliverable: Boolean = true) =
        Block.Artifact(id = id, title = "图", deliverable = deliverable, key = key)

    private fun artifactsOf(messages: List<UiMessage>): List<Block.Artifact> =
        messages.flatMap { it.blocks }.filterIsInstance<Block.Artifact>()

    // ---------------- 用例 1/3/4/5：槽位怎么记 ----------------

    @Test
    fun firstFinalArtifactTakesTheSlot() {
        // 槽位还空着：没有旧卡要撤
        assertNull(slotToReplace(emptyMap(), "Q3", "aaaa"))
        // 没有 key 的产物永远不参与替换
        assertNull(slotToReplace(mapOf("Q3" to "aaaa"), null, "bbbb"))
    }

    @Test
    fun differentKeysDoNotTouchEachOther() {
        val finals = mapOf("Q3" to "aaaa", "Q4" to "bbbb")
        // 新题（槽位还空着）不撤任何东西
        assertNull(slotToReplace(finals, "Q5", "eeee"))
        // 各自的旧版只在自己的槽位里被认出来
        assertEquals("aaaa", slotToReplace(finals, "Q3", "cccc"))
        assertEquals("bbbb", slotToReplace(finals, "Q4", "dddd"))
        // 两张都保留，谁也不是谁的旧版
        val messages = listOf(assistant(1, art("aaaa", "Q3"), art("bbbb", "Q4")))
        assertEquals(listOf("aaaa", "bbbb"), artifactsOf(messages).map { it.id })
    }

    /** 没有 key 的老服务端：多张图照旧并排保留，客户端不做跨图替换。 */
    @Test
    fun missingKeyFallsBackToOldBehaviour() {
        val finals = mapOf("Q4" to "aaaa")
        assertNull(slotToReplace(finals, "", "bbbb"))
        assertNull(slotToReplace(finals, "   ", "bbbb"))
        assertNull(normalizeSlotKey(null))
        assertNull(normalizeSlotKey(""))
        assertNull(normalizeSlotKey(" \t\n "))
    }

    /** 重复推送同一张图（断线重放）：不该把自己当旧版撤掉。 */
    @Test
    fun republishingSameIdIsNotASupersede() {
        assertNull(slotToReplace(mapOf("Q4" to "aaaa"), "Q4", "aaaa"))
    }

    // ---------------- 用例 2：同 key 两版 ----------------

    @Test
    fun sameKeySecondVersionReplacesTheFirst() {
        // 第一版
        var messages = listOf(assistant(1, Block.Text("画好了"), art("aaaa", "Q4")))
        var finals = mapOf("Q4" to "aaaa")

        // 服务端：superseded(A) → artifact(B)
        val stale = slotToReplace(finals, "Q4", "bbbb")
        assertEquals("aaaa", stale)
        finals = dropSupersededSlot(finals, "Q4", "aaaa")
        assertTrue(finals.isEmpty())

        // 新卡到达（ViewModel 的顺序：先挂新卡，再撤旧卡）
        messages = removeArtifactCard(messages, stale!!)
        messages = listOf(messages.single().let {
            it.copy(blocks = it.blocks + art("bbbb", "Q4"))
        })
        finals = finals + ("Q4" to "bbbb")

        assertEquals(listOf("bbbb"), artifactsOf(messages).map { it.id })
        assertTrue(artifactsOf(messages).single().deliverable)
        assertEquals(mapOf("Q4" to "bbbb"), finals)
    }

    // ---------------- 用例 5：非最终图 ----------------

    @Test
    fun processSketchKeepsItsPlaceAndDoesNotTakeTheSlot() {
        // deliverable=false：不进槽位表，也不会被后来的最终版撤掉
        assertFalse(art("aaaa", "Q4", deliverable = false).deliverable)
        val finals = emptyMap<String, String>()
        val messages = listOf(assistant(1, art("aaaa", "Q4", deliverable = false), art("bbbb", "Q4")))
        assertEquals(listOf("aaaa", "bbbb"), artifactsOf(messages).map { it.id })
        assertTrue(finals.isEmpty())
    }

    // ---------------- 用例 6：历史 ----------------

    /**
     * 历史刷新后只该有一个「最终交付」：后端已经把被顶掉的旧版降级成两段标记，
     * 客户端不需要（也不应该）自己按标题去重。
     */
    @Test
    fun historyShowsOnlyTheDowngradedSurvivor() {
        val text = "第一版：[[artifact:aaaaaaaaaaaaaaaa|用例图|deliverable]]\n" +
            "第二版：[[artifact:bbbbbbbbbbbbbbbb|用例图|deliverable]]"
        val marks = historyArtifacts(text)
        // 两段都还标着 deliverable（服务端还没来得及降级）时，App 也不会自作主张删图
        assertEquals(2, marks.size)
        assertTrue(marks.all { it.deliverable })

        // 服务端降级后的样子：旧版退回两段标记，成品身份只在最新那版上
        val downgraded = "第一版：[[artifact:aaaaaaaaaaaaaaaa|用例图]]\n" +
            "第二版：[[artifact:bbbbbbbbbbbbbbbb|用例图|deliverable]]"
        val after = historyArtifacts(downgraded, id = 2L)
        assertEquals(listOf(false, true), after.map { it.deliverable })
        // 历史标记没有 key：槽位表不该被历史填充，刷新后也不会互相撤
        assertTrue(after.all { it.key.isEmpty() })
    }

    private fun historyArtifacts(text: String, id: Long = 1L): List<Block.Artifact> =
        HistoryParser.toMessages(listOf(HistoryItem("assistant", text, id))) { _, _ -> "" }
            .flatMap { it.blocks }
            .filterIsInstance<Block.Artifact>()

    // ---------------- 用例 7：幂等与容错 ----------------

    @Test
    fun duplicateSupersededIsIdempotent() {
        val once = dropSupersededSlot(mapOf("Q4" to "aaaa"), "Q4", "aaaa")
        val twice = dropSupersededSlot(once, "Q4", "aaaa")
        assertEquals(emptyMap<String, String>(), once)
        assertEquals(once, twice)
    }

    /** 迟到的 superseded：槽位已经指向新图，不能把新图也清掉。 */
    @Test
    fun lateSupersededDoesNotClearTheNewSlot() {
        val finals = mapOf("Q4" to "bbbb")
        assertEquals(finals, dropSupersededSlot(finals, "Q4", "aaaa"))
    }

    /** 未知 id：删不到东西，也不报错。 */
    @Test
    fun unknownIdIsIgnored() {
        val messages = listOf(assistant(1, art("aaaa", "Q4")))
        assertSame(messages, removeArtifactCard(messages, "ffff"))
        assertEquals(messages, removeArtifactCard(messages, ""))
    }

    /** 老服务端不给 key 时也发 superseded：按 id 把指向它的槽位清掉。 */
    @Test
    fun supersededWithoutKeyStillWorks() {
        val finals = mapOf("Q4" to "aaaa", "Q3" to "cccc")
        assertEquals(mapOf("Q3" to "cccc"), dropSupersededSlot(finals, "", "aaaa"))
    }

    // ---------------- 卡片移除的副作用 ----------------

    /** 摘掉前面的产物块，answerIndex 必须整体前移，否则「执行过程」切点错位。 */
    @Test
    fun removalShiftsAnswerIndex() {
        val message = assistant(
            1,
            art("aaaa", "Q4"),
            Block.Text("画好了"),
        ).copy(answerIndex = 1)
        val cleaned = removeArtifactCard(listOf(message), "aaaa").single()
        assertEquals(1, cleaned.blocks.size)
        assertEquals(0, cleaned.answerIndex)
        assertTrue(cleaned.blocks.single() is Block.Text)
    }

    /** 只剩这张图的消息：摘完就是空气泡，整条丢掉。 */
    @Test
    fun removalDropsEmptyBubble() {
        val messages = listOf(
            assistant(1, Block.Text("前面那句")),
            assistant(2, art("aaaa", "Q4")),
        )
        val cleaned = removeArtifactCard(messages, "aaaa")
        assertEquals(listOf(1L), cleaned.map { it.id })
    }

    /** 正在流式的那条不能丢：后面还有事件要往里写。 */
    @Test
    fun removalKeepsStreamingBubble() {
        val streaming = assistant(2, art("aaaa", "Q4")).copy(streaming = true)
        val cleaned = removeArtifactCard(listOf(streaming), "aaaa")
        assertEquals(1, cleaned.size)
        assertTrue(cleaned.single().blocks.isEmpty())
    }

    /** 旧卡在前面的某一轮：跨轮也要撤掉（槽位是会话级的）。 */
    @Test
    fun removalReachesEarlierTurns() {
        val messages = listOf(
            assistant(1, Block.Text("第一轮"), art("aaaa", "Q4")),
            assistant(2, Block.Text("这张画错了，重画")),
        )
        val cleaned = removeArtifactCard(messages, "aaaa")
        assertEquals(2, cleaned.size)
        assertTrue(artifactsOf(cleaned).isEmpty())
        assertEquals(1, cleaned.first().blocks.size)
    }
}
