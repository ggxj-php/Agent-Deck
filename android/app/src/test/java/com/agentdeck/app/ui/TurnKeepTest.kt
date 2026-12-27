package com.agentdeck.app.ui

import org.junit.Assert.assertEquals
import org.junit.Assert.assertTrue
import org.junit.Test

/**
 * 一轮结束后历史对账要保住本地气泡里的执行过程（思考 / 工具链）。
 *
 * 历史接口只回正文与段编号；直接覆盖列表会让刚跑完的「执行过程 · 已完成 · N 个工具」
 * 整条消失，回复只剩正文。
 */
class TurnKeepTest {

    private fun user(id: Long, text: String) =
        UiMessage(id = id, role = Role.USER, blocks = listOf(Block.Text(text)), serverId = id)

    private fun text(markdown: String, messageId: Long = 0L, segment: Int = -1) =
        Block.Text(markdown, messageId = messageId, segment = segment)

    private fun tool(name: String) = Block.Tool(name = name, args = "{}", result = "ok", done = true)

    private fun localAssistant(
        id: Long,
        turnId: String,
        vararg blocks: Block,
        streaming: Boolean = false,
        outcome: TurnOutcome = TurnOutcome.RUNNING,
    ) = UiMessage(
        id = id,
        role = Role.ASSISTANT,
        blocks = blocks.toList(),
        streaming = streaming,
        outcome = outcome,
        turnId = turnId,
    )

    @Test
    fun finishedTurnKeepsToolChainAndOnlyTakesHistoryIds() {
        val local = listOf(
            user(1L, "你自己搜一下看看"),
            localAssistant(
                2L, "t1",
                Block.Thinking("先查一下", done = true),
                tool("search_kb"),
                text("查过了，确实抓到了——", segment = 0),
                tool("fetch"),
                text("但本鱼得先说清楚：", segment = 1),
                outcome = TurnOutcome.DONE,
            ),
        )
        val loaded = listOf(
            user(41L, "你自己搜一下看看"),
            UiMessage(
                id = 42L, role = Role.ASSISTANT, turnId = "t1",
                blocks = listOf(
                    text("查过了，确实抓到了——", messageId = 43L, segment = 0),
                    text("但本鱼得先说清楚：", messageId = 44L, segment = 1),
                ),
                serverId = 44L, memoryCount = 6, memoryMessageId = 44L,
            ),
        )

        val merged = TurnKeep.preserveLocalBubble(local, loaded, emptyList(), "t1")

        assertEquals(2, merged.size)
        val bubble = merged.last()
        assertEquals(Role.ASSISTANT, bubble.role)
        // 工具链与思考块没被历史刷掉
        assertEquals(2, bubble.blocks.count { it is Block.Tool })
        assertEquals(1, bubble.blocks.count { it is Block.Thinking })
        // 正文段的编号从历史补上，段号保持本地顺序
        val texts = bubble.blocks.filterIsInstance<Block.Text>()
        assertEquals(listOf(43L, 44L), texts.map { it.messageId })
        assertEquals(listOf(0, 1), texts.map { it.segment })
        // 记忆来源与编号也跟历史对齐
        assertEquals(44L, bubble.serverId)
        assertEquals(6, bubble.memoryCount)
        assertEquals(44L, bubble.memoryMessageId)
        assertEquals(TurnOutcome.DONE, bubble.outcome)
    }

    @Test
    fun snapshotRestoresToolChainAfterConcurrentHistoryOverwroteLocal() {
        // 结束时拍的快照（带工具链），本地列表已被另一次历史刷新换成纯正文
        val snapshot = localAssistant(
            2L, "t1",
            tool("search_kb"),
            text("查过了", segment = 0),
            outcome = TurnOutcome.DONE,
        )
        val local = listOf(
            user(41L, "你自己搜一下看看"),
            UiMessage(
                id = 42L, role = Role.ASSISTANT, turnId = "t1",
                blocks = listOf(text("查过了", messageId = 43L, segment = 0)),
                serverId = 43L,
            ),
        )
        val loaded = listOf(
            user(41L, "你自己搜一下看看"),
            UiMessage(
                id = 42L, role = Role.ASSISTANT, turnId = "t1",
                blocks = listOf(text("查过了", messageId = 43L, segment = 0)),
                serverId = 43L, memoryCount = 2, memoryMessageId = 43L,
            ),
        )

        val merged = TurnKeep.preserveLocalBubble(local, loaded, emptyList(), "t1", keep = snapshot)

        assertEquals(2, merged.size)
        val bubble = merged.last()
        assertEquals(1, bubble.blocks.count { it is Block.Tool })
        assertEquals(43L, bubble.blocks.filterIsInstance<Block.Text>().single().messageId)
        assertEquals(2, bubble.memoryCount)
    }

    @Test
    fun newerTurnInHistoryWinsOverStaleLocalBubble() {
        val local = listOf(
            user(1L, "旧问题"),
            localAssistant(2L, "t1", tool("search_kb"), text("旧回答", segment = 0)),
        )
        val loaded = listOf(
            user(41L, "旧问题"),
            UiMessage(id = 42L, role = Role.ASSISTANT, turnId = "t1", blocks = listOf(text("旧回答", 43L, 0)), serverId = 43L),
            user(44L, "新问题"),
            UiMessage(id = 45L, role = Role.ASSISTANT, turnId = "t2", blocks = listOf(text("新回答", 46L, 0)), serverId = 46L),
        )

        val merged = TurnKeep.preserveLocalBubble(local, loaded, emptyList(), "t1")

        assertEquals(loaded, merged)
        assertTrue(merged.none { msg -> msg.blocks.any { it is Block.Tool } })
    }

    @Test
    fun newerPromptWithoutReplyDropsStaleLocalBubble() {
        val local = listOf(
            user(1L, "旧问题"),
            localAssistant(2L, "t1", tool("search_kb"), text("旧回答", segment = 0)),
        )
        val loaded = listOf(
            user(41L, "旧问题"),
            UiMessage(id = 42L, role = Role.ASSISTANT, turnId = "t1", blocks = listOf(text("旧回答", 43L, 0)), serverId = 43L),
            user(44L, "别处刚发的新问题"),
        )

        val merged = TurnKeep.preserveLocalBubble(local, loaded, emptyList(), "t1")

        assertEquals(loaded, merged)
    }

    @Test
    fun stopBeforeFirstTokenStillShowsLocalBubbleAfterSamePrompt() {
        val local = listOf(
            user(1L, "在吗"),
            localAssistant(2L, "t1", Block.Notice("已停止"), outcome = TurnOutcome.INTERRUPTED),
        )
        val loaded = listOf(user(41L, "在吗"))

        val merged = TurnKeep.preserveLocalBubble(local, loaded, listOf("已停止"), "t1")

        assertEquals(2, merged.size)
        assertEquals(Role.ASSISTANT, merged.last().role)
        assertEquals(1, merged.last().blocks.count { it is Block.Notice && it.text == "已停止" })
    }

    @Test
    fun tailNoticesAreRestoredWithoutDuplicates() {
        val local = listOf(
            user(1L, "问"),
            localAssistant(
                2L, "t1", text("半句", segment = 0), Block.Notice("未确认停止，请核对回复状态。"),
                outcome = TurnOutcome.INTERRUPTED,
            ),
        )
        val loaded = listOf(
            user(41L, "问"),
            UiMessage(id = 42L, role = Role.ASSISTANT, turnId = "t1", blocks = listOf(text("半句", 43L, 0)), serverId = 43L),
        )

        val infer = TurnKeep.preserveLocalBubble(
            local, loaded, listOf("未确认停止，请核对回复状态。"), "t1",
        )

        val notices = infer.last().blocks.filterIsInstance<Block.Notice>().map { it.text }
        assertEquals(listOf("未确认停止，请核对回复状态。"), notices)
    }

    @Test
    fun blankTurnIdFallsBackToPlainHistoryWithNotices() {
        val loaded = listOf(
            user(41L, "问"),
            UiMessage(id = 42L, role = Role.ASSISTANT, blocks = listOf(text("答", 42L, 0)), serverId = 42L),
        )

        val merged = TurnKeep.preserveLocalBubble(emptyList(), loaded, listOf("补充未发送，已保留草稿。"), "")

        assertEquals(2, merged.size)
        assertEquals(1, merged.last().blocks.count { it is Block.Notice })
    }

    @Test
    fun withTailNoticesAddsNoticeBubbleWhenHistoryEndsWithPrompt() {
        val loaded = listOf(user(41L, "问"))

        val merged = TurnKeep.withTailNotices(loaded, listOf("已停止"))

        assertEquals(2, merged.size)
        assertEquals(Role.ASSISTANT, merged.last().role)
        assertEquals("已停止", (merged.last().blocks.single() as Block.Notice).text)
    }
}
