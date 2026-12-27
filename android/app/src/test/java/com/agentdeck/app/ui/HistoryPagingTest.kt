package com.agentdeck.app.ui

import com.agentdeck.app.data.HistoryItem
import com.agentdeck.app.data.historyPath
import org.junit.Assert.assertEquals
import org.junit.Assert.assertTrue
import org.junit.Test

/**
 * 历史分页：请求路径、稳定 id、往前贴页。
 *
 * 服务端协议见 `pagination-history-api`：首屏 `limit=30`，往前翻
 * `before=<上一页 oldest_id>&with_context=0`。
 */
class HistoryPagingTest {

    private val noStickers: (String, String) -> String = { _, _ -> "" }

    // ---------------- 请求路径 ----------------

    @Test
    fun firstPageOnlyCarriesLimit() {
        assertEquals(
            "/api/sessions/abc/messages?limit=30",
            historyPath("abc", limit = 30),
        )
    }

    @Test
    fun olderPageCarriesCursorAndSkipsContext() {
        assertEquals(
            "/api/sessions/abc/messages?limit=30&before=290602&with_context=0",
            historyPath("abc", limit = 30, before = 290602L, withContext = false),
        )
    }

    /** 不传分页参数 = 老请求，必须一个查询串都不带（老服务端靠这个保持全量行为）。 */
    @Test
    fun noPagingParamsMeansLegacyRequest() {
        assertEquals("/api/sessions/abc/messages", historyPath("abc"))
    }

    // ---------------- 稳定 id ----------------

    @Test
    fun serverIdsAreUsedAsMessageIds() {
        val items = listOf(
            HistoryItem("user", "第一句", 290602),
            HistoryItem("assistant", "第二句", 290603),
        )
        val messages = HistoryParser.toMessages(items, noStickers)
        assertEquals(listOf(290602L, 290603L), messages.map { it.id })
    }

    /** 老服务端不返回 id：退回按顺序编号，和以前一模一样。 */
    @Test
    fun missingIdsFallBackToSequentialNumbers() {
        val items = listOf(
            HistoryItem("user", "第一句"),
            HistoryItem("assistant", "第二句"),
        )
        val messages = HistoryParser.toMessages(items, noStickers)
        assertEquals(listOf(1L, 2L), messages.map { it.id })
    }

    /** 两页各自编号会撞 key；有数据库 id 时同一个 id 在两页里必须一致。 */
    @Test
    fun sameMessageGetsSameIdAcrossPages() {
        val page = listOf(HistoryItem("user", "同一条", 290610))
        assertEquals(
            HistoryParser.toMessages(page, noStickers).single().id,
            HistoryParser.toMessages(page, noStickers).single().id,
        )
    }

    // ---------------- 往前贴页 ----------------

    @Test
    fun olderPageIsPrependedInOrder() {
        val existing = HistoryParser.toMessages(
            listOf(HistoryItem("user", "新问题", 300), HistoryItem("assistant", "新回答", 301)),
            noStickers,
        )
        val older = HistoryParser.toMessages(
            listOf(HistoryItem("user", "老问题", 290), HistoryItem("assistant", "老回答", 291)),
            noStickers,
        )
        val merged = HistoryParser.prependOlder(older, existing)
        assertEquals(listOf(290L, 291L, 300L, 301L), merged.map { it.id })
        assertEquals("老问题", (merged.first().blocks.first() as Block.Text).markdown)
    }

    @Test
    fun duplicateIdsAreDropped() {
        val existing = HistoryParser.toMessages(listOf(HistoryItem("user", "同一条", 300)), noStickers)
        val older = HistoryParser.toMessages(listOf(HistoryItem("user", "同一条", 300)), noStickers)
        val merged = HistoryParser.prependOlder(older, existing)
        assertEquals(1, merged.size)
    }

    /**
     * 一次回复在库里可能拆成多条 assistant（工具调用会拆条）。分页切点刚好落在拆分处时，
     * 一页内各自都合不起来；贴页时要按同一 turn_id 合回去，否则屏幕上裂成两个同样的气泡。
     */
    @Test
    fun assistantSplitAtPageBoundaryIsMergedBack() {
        val existing = HistoryParser.toMessages(
            listOf(HistoryItem("assistant", "后半段", 301, turnId = "t1", segment = 1)),
            noStickers,
        )
        val older = HistoryParser.toMessages(
            listOf(HistoryItem("assistant", "前半段", 300, turnId = "t1", segment = 0)),
            noStickers,
        )
        val merged = HistoryParser.prependOlder(older, existing)
        assertEquals(1, merged.size)
        val texts = merged.single().blocks.filterIsInstance<Block.Text>().map { it.markdown }
        assertEquals(listOf("前半段", "后半段"), texts)
    }

    /** 缺 turn_id 的旧记录逐条显示：即使相邻助手消息也不跨条合并，各自保留自己的编号。 */
    @Test
    fun legacyAssistantWithoutTurnIdIsNotMerged() {
        val existing = HistoryParser.toMessages(
            listOf(HistoryItem("assistant", "后半段", 301)),
            noStickers,
        )
        val older = HistoryParser.toMessages(
            listOf(HistoryItem("assistant", "前半段", 300)),
            noStickers,
        )
        val merged = HistoryParser.prependOlder(older, existing)
        assertEquals(2, merged.size)
        assertEquals(listOf(300L, 301L), merged.map { it.id })
    }

    /** 同一页里相邻且 turn_id 相同的助手项归为一组；只有 turn_id 没有 segment 也归组并沿用已有 id。 */
    @Test
    fun sameTurnAdjacentItemsGroupEvenWithoutSegment() {
        val messages = HistoryParser.toMessages(
            listOf(
                HistoryItem("user", "问题", 100),
                HistoryItem("assistant", "第一段", 101, turnId = "t9"),
                HistoryItem("assistant", "第二段", 102, turnId = "t9"),
                HistoryItem("assistant", "第三段", 103, turnId = "t9", segment = 1),
            ),
            noStickers,
        )
        assertEquals(2, messages.size)
        val assistant = messages.last()
        val texts = assistant.blocks.filterIsInstance<Block.Text>()
        assertEquals(listOf("第一段", "第二段", "第三段"), texts.map { it.markdown })
        // 缺 segment 时不补 0（保持 -1，由可见段按出现顺序编号）；有 segment 的保留 1
        assertEquals(listOf(-1, -1, 1), texts.map { it.segment })
        assertEquals(listOf(101L, 102L, 103L), texts.map { it.messageId })
        assertEquals(103L, assistant.serverId)
    }

    @Test
    fun emptyOlderPageKeepsExistingList() {
        val existing = HistoryParser.toMessages(listOf(HistoryItem("user", "只有这些", 300)), noStickers)
        assertTrue(HistoryParser.prependOlder(emptyList(), existing) === existing)
    }

    // ---------------- 翻页有没有进展 ----------------

    /**
     * 切点合并不涨条数，但确实补上了新内容。
     *
     * 以前用「合并后 size 没变」判断没进展，这一页会被误判成游标失效：
     * 接着走全量兜底、把 hasMoreHistory 关掉，分页从此再也点不动。
     */
    @Test
    fun mergeAtBoundaryStillCountsAsProgress() {
        val existing = HistoryParser.toMessages(
            listOf(HistoryItem("assistant", "后半段", 301, turnId = "t1", segment = 1)),
            noStickers,
        )
        val older = HistoryParser.toMessages(
            listOf(HistoryItem("assistant", "前半段", 300, turnId = "t1", segment = 0)),
            noStickers,
        )
        val merged = HistoryParser.prependOlder(older, existing)
        assertEquals(existing.size, merged.size)            // 条数一模一样
        assertEquals(1, HistoryParser.freshCount(older, existing))  // 但确实有 1 条新的
    }

    @Test
    fun fullyDuplicatedPageHasNoProgress() {
        val existing = HistoryParser.toMessages(
            listOf(HistoryItem("user", "同一条", 300), HistoryItem("assistant", "同一条回答", 301)),
            noStickers,
        )
        val older = HistoryParser.toMessages(
            listOf(HistoryItem("user", "同一条", 300), HistoryItem("assistant", "同一条回答", 301)),
            noStickers,
        )
        assertEquals(0, HistoryParser.freshCount(older, existing))
    }

    @Test
    fun emptyPageHasNoProgress() {
        val existing = HistoryParser.toMessages(listOf(HistoryItem("user", "只有这些", 300)), noStickers)
        assertEquals(0, HistoryParser.freshCount(emptyList(), existing))
    }
}
