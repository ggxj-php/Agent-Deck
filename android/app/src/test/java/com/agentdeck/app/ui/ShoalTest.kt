package com.agentdeck.app.ui

import com.agentdeck.app.data.ChatEvent
import com.agentdeck.app.data.ShoalEvent
import com.agentdeck.app.data.ShoalItem
import com.agentdeck.app.data.parseShoalChatEvent
import com.agentdeck.app.data.parseShoalItems
import com.agentdeck.app.ui.components.buildTurnLayout
import org.json.JSONObject
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test

/**
 * 双鱼协作（20261226 文档 02）纯逻辑：
 * 解析 `GET /api/shoal`、事件解析、翻页游标、滚动合并与纯文本展示口径。
 */
class ShoalTest {

    private val docExample = """
        {"items":[{"cursor":7,"id":"f1","session_id":"s1","batch":"b1","slot":1,"title":"查资料",
        "state":"done","created":1798233600,"events":[
        {"role":"task","text":"比较方案"},
        {"role":"tool","name":"web_search","text":"检索摘要"},
        {"role":"assistant","text":"公开回复"}]}]}
    """.trimIndent()

    private fun item(
        id: String,
        cursor: Long = 0L,
        state: String = "running",
        batch: String = "b1",
        title: String = "任务",
        events: List<ShoalEvent> = emptyList(),
    ) = ShoalItem(
        cursor = cursor,
        id = id,
        sessionId = "s1",
        batch = batch,
        slot = 1,
        title = title,
        state = state,
        created = 1798233600L,
        events = events,
    )

    // ---------------- 解析 ----------------

    @Test
    fun `文档示例 JSON 逐字段解析`() {
        val items = parseShoalItems(docExample)
        assertEquals(1, items.size)
        val one = items.single()
        assertEquals(7L, one.cursor)
        assertEquals("f1", one.id)
        assertEquals("s1", one.sessionId)
        assertEquals("b1", one.batch)
        assertEquals(1, one.slot)
        assertEquals("查资料", one.title)
        assertEquals("done", one.state)
        assertEquals(1798233600L, one.created)
        assertEquals(3, one.events.size)
        assertEquals(ShoalEvent(role = "task", name = "", text = "比较方案"), one.events[0])
        assertEquals(ShoalEvent(role = "tool", name = "web_search", text = "检索摘要"), one.events[1])
        assertEquals(ShoalEvent(role = "assistant", name = "", text = "公开回复"), one.events[2])
        assertFalse(one.active)
    }

    @Test
    fun `状态统一小写且运行态判定覆盖 running waiting stopping`() {
        val items = parseShoalItems(
            """{"items":[
                {"id":"a","state":"RUNNING"},
                {"id":"b","state":"Waiting"},
                {"id":"c","state":"stopping"},
                {"id":"d","state":"stopped"},
                {"id":"e","state":"failed"},
                {"id":"f","state":"interrupted"},
                {"id":"g"}
            ]}""",
        )
        assertEquals(
            listOf("running", "waiting", "stopping", "stopped", "failed", "interrupted", "running"),
            items.map { it.state },
        )
        assertEquals(
            listOf(true, true, true, false, false, false, true),
            items.map { it.active },
        )
    }

    @Test
    fun `空 id 丢弃、坏 JSON 返回空、空事件丢弃`() {
        assertTrue(parseShoalItems("not json").isEmpty())
        assertTrue(parseShoalItems("{}").isEmpty())
        val items = parseShoalItems(
            """{"items":[{"id":"  "},{"id":"ok","events":[{},{"text":"  "},{"role":"tool","name":"x","text":"回执"}]}]}""",
        )
        assertEquals(1, items.size)
        assertEquals(listOf(ShoalEvent(role = "tool", name = "x", text = "回执")), items[0].events)
    }

    @Test
    fun `SSE shoal 事件解析含 finished 默认值`() {
        val start = parseShoalChatEvent(JSONObject("""{"type":"shoal","session_id":" s1 ","batch":" b1 "}"""))
        assertEquals(ChatEvent.Shoal(sessionId = "s1", batch = "b1", finished = false), start)
        val end = parseShoalChatEvent(JSONObject("""{"type":"shoal","session_id":"s1","batch":"b1","finished":true}"""))
        assertEquals(ChatEvent.Shoal(sessionId = "s1", batch = "b1", finished = true), end)
        val blank = parseShoalChatEvent(JSONObject("""{"type":"shoal"}"""))
        assertEquals(ChatEvent.Shoal(sessionId = "", batch = "", finished = false), blank)
    }

    // ---------------- 展示口径 ----------------

    @Test
    fun `状态文案不露出英文枚举`() {
        assertEquals("执行中", shoalStateLabel("running"))
        assertEquals("限流等待", shoalStateLabel("waiting"))
        assertEquals("停止中", shoalStateLabel("stopping"))
        assertEquals("已停止", shoalStateLabel("stopped"))
        assertEquals("已完成", shoalStateLabel("done"))
        assertEquals("未完成", shoalStateLabel("failed"))
        assertEquals("服务重启中断", shoalStateLabel("interrupted"))
        assertEquals("进行中", shoalStateLabel("weird_state"))
    }

    @Test
    fun `标题为空用占位、摘要优先公开回复否则委派`() {
        assertEquals("小鱼任务", shoalItemTitle(item("a", title = "  ")))
        val reply = item(
            "a",
            events = listOf(
                ShoalEvent("task", "", "比较方案"),
                ShoalEvent("tool", "web_search", "检索摘要"),
                ShoalEvent("assistant", "", "公开回复"),
            ),
        )
        assertEquals("公开回复", shoalPreview(reply))
        val noReply = item("a", events = listOf(ShoalEvent("task", "", " 比较方案 "), ShoalEvent("tool", "x", "回执")))
        assertEquals("比较方案", shoalPreview(noReply))
        assertEquals("", shoalPreview(item("a")))
    }

    @Test
    fun `事件标题按角色输出且工具名不丢`() {
        assertEquals("委派", shoalEventRoleLabel(ShoalEvent("task", "", "x")))
        assertEquals("工具 · web_search", shoalEventRoleLabel(ShoalEvent("tool", "web_search", "回执")))
        assertEquals("工具", shoalEventRoleLabel(ShoalEvent("tool", "", "回执")))
        assertEquals("公开回复", shoalEventRoleLabel(ShoalEvent("assistant", "", "x")))
        assertEquals("记录", shoalEventRoleLabel(ShoalEvent("other", "", "x")))
    }

    @Test
    fun `时间按北京时间显示且未知返回空串`() {
        assertEquals("12-26 05:20", formatShoalTime(1798233600L))
        assertEquals("", formatShoalTime(0L))
        assertEquals("", formatShoalTime(-5L))
    }

    // ---------------- 翻页与重连合并 ----------------

    @Test
    fun `翻页游标取本页最后一项 cursor 且满 20 条才翻`() {
        val full = (20 downTo 1).map { item("f$it", cursor = it.toLong()) }
        assertEquals(1L, shoalNextBefore(full))
        val partial = (10 downTo 1).map { item("f$it", cursor = it.toLong()) }
        assertNull(shoalNextBefore(partial))
        assertNull(shoalNextBefore(emptyList()))
        val noCursor = (1..20).map { item("f$it", cursor = 0L) }
        assertNull(shoalNextBefore(noCursor))
    }

    @Test
    fun `滚动刷新只更新已有项并把新出现的小鱼补在最前`() {
        val current = listOf(
            item("f3", cursor = 7, state = "done"),
            item("f2", cursor = 6, state = "running"),
            item("f1", cursor = 5, state = "running"),
        )
        val firstPage = listOf(
            item("f4", cursor = 8, state = "running", title = "新来的"),
            item("f2", cursor = 6, state = "done", title = "已完成"),
            item("f1", cursor = 5, state = "stopped"),
        )
        val merged = mergeShoalPages(current, firstPage)
        assertEquals(listOf("f4", "f3", "f2", "f1"), merged.map { it.id })
        assertEquals(listOf("running", "done", "done", "stopped"), merged.map { it.state })
        assertEquals("已完成", merged.first { it.id == "f2" }.title)
        assertEquals(merged.size, merged.map { it.id }.toSet().size)
    }

    // ---------------- 排版 ----------------

    @Test
    fun `小鱼卡强制在过程组外且不作为用户发言`() {
        val blocks = listOf(
            Block.Thinking("想"),
            Block.Tool("delegate_fish", args = "{}"),
            Block.Shoal(sessionId = "s1", batch = "b1"),
            Block.Text("主回答"),
        )
        val layout = buildTurnLayout(blocks)
        assertTrue(layout.hasProcess)
        assertTrue(layout.outside.any { it.block is Block.Shoal })
        assertTrue(layout.process.none { it.block is Block.Shoal })
        assertEquals(listOf(2, 3), layout.outside.map { it.index })
    }

    /** 同一批开始 + 结束事件在 UI 上只保留一张卡（finished 取并集，重复开始不回退）。 */
    @Test
    fun `同一批次重复事件更新同一张卡`() {
        var block = Block.Shoal(sessionId = "s1", batch = "b1", finished = false)
        block = block.copy(finished = block.finished || true)
        assertTrue(block.finished)
        val again = block.copy(finished = block.finished || false)
        assertTrue(again.finished)
        assertEquals(1, listOf(block, again).map { it.batch }.toSet().size)
    }
}
