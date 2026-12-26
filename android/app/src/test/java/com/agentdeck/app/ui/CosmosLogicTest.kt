package com.agentdeck.app.ui

import com.agentdeck.app.data.MemoryGrowthEntry
import com.agentdeck.app.data.MemoryGrowthSnapshot
import com.agentdeck.app.data.MemoryItem
import com.agentdeck.app.data.MemorySnapshot
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNotNull
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test

/**
 * 记忆星海「鱼鱼眼中的你」（20261226 文档 03）纯逻辑：
 * 北京时间/相识天数、记忆计数口径、分类、印象优先级、标签、时间线。
 */
class CosmosLogicTest {

    // 北京时间 2026-12-26 00:00:00 = 1798214400；12-25 23:59:59 = 1798214399
    private val dec26 = 1798214400.0
    private val dec26NoonMillis = 1798257600000L   // 2026-12-26 12:00 北京时间
    private val dec27MorningMillis = 1798329600000L // 2026-12-27 08:00 北京时间

    private val old = MemorySnapshot(
        enabled = true,
        revision = 5,
        items = listOf(
            MemoryItem(id = 1, text = "我喜欢先看结论"),
            MemoryItem(id = 2, text = "在做一个笔记 App"),
        ),
        scope = "scopeA",
    )

    private val growth = MemoryGrowthSnapshot(
        enabled = true,
        revision = 5,
        available = true,
        entries = listOf(
            MemoryGrowthEntry(1, "profile", "可能偏好简短的回复", "inferred", "2026-12-26"),
            MemoryGrowthEntry(2, "diary", "今天聊了蓝莓种植计划。", "summary", "2026-12-25"),
            MemoryGrowthEntry(3, "task", "跟进蓝莓苗到货", "explicit", "2026-12-24"),
            MemoryGrowthEntry(4, "fact", "项目用 Kotlin 写", "confirmed", ""),
        ),
        profileIds = listOf(1),
        scope = "scopeA",
    )

    // ---------------- 日期 / 时间 ----------------

    @Test
    fun `公历与天序号互转并兼容闰年`() {
        assertEquals(0L, civilToDay(1970, 1, 1))
        assertEquals(Triple(1970, 1, 1), dayToCivil(0L))
        assertEquals(20813L, civilToDay(2026, 12, 26))
        assertEquals(Triple(2026, 12, 26), dayToCivil(20813L))
        assertEquals(civilToDay(2024, 2, 29), civilToDay(2024, 3, 1) - 1)
        for (day in listOf(-1L, 0L, 11017L, 20813L)) {
            val (y, m, d) = dayToCivil(day)
            assertEquals(day, civilToDay(y, m, d))
        }
    }

    @Test
    fun `日期字符串只接受真实存在的 yyyy-MM-dd`() {
        assertEquals(20813L, parseDayString("2026-12-26"))
        assertEquals(20813L, parseDayString(" 2026-12-26 "))
        assertNotNull(parseDayString("2024-02-29"))
        assertNull(parseDayString("2025-02-29"))
        assertNull(parseDayString("2026-02-30"))
        assertNull(parseDayString("2026-13-01"))
        assertNull(parseDayString("2026-1-1"))
        assertNull(parseDayString("20261226"))
        assertNull(parseDayString(""))
    }

    @Test
    fun `北京时间零点切换日期`() {
        assertEquals(20812L, beijingDayNumber(1798214399.0))
        assertEquals(20813L, beijingDayNumber(1798214400.0))
        assertEquals(20813L, beijingDayNumberFromMillis(dec26NoonMillis))
        assertNull(beijingDayNumber(0.0))
        assertNull(beijingDayNumber(-1.0))
    }

    @Test
    fun `星期以星期一为 0`() {
        assertEquals(3, weekdayMondayFirst(civilToDay(1970, 1, 1))) // 周四
        assertEquals(5, weekdayMondayFirst(civilToDay(2026, 12, 26))) // 周六
        assertEquals(6, weekdayMondayFirst(civilToDay(2026, 12, 27))) // 周日
        assertEquals(0, weekdayMondayFirst(civilToDay(2026, 12, 28))) // 周一
    }

    @Test
    fun `相识天数含首尾按北京时间且未知返回空`() {
        assertEquals(1, acquaintanceDays(dec26, dec26NoonMillis))
        assertEquals(2, acquaintanceDays(dec26, dec27MorningMillis))
        // 12-25 23:59:59 注册 → 12-26 已是第 2 天
        assertEquals(2, acquaintanceDays(1798214399.0, dec26NoonMillis))
        // 时间在未来也不能算出 0 天或负数
        assertEquals(1, acquaintanceDays(dec27MorningMillis / 1000.0, dec26NoonMillis))
        assertNull(acquaintanceDays(0.0, dec26NoonMillis))
        assertNull(acquaintanceDays(-10.0, dec26NoonMillis))
    }

    // ---------------- 记录与计数 ----------------

    @Test
    fun `旧记忆按 profile_ids 归画像其余归事实且键不串`() {
        val records = cosmosRecords(old, growth)
        assertEquals(6, records.size)
        val oldById = records.filter { it.source == "old" }.associateBy { it.id }
        assertEquals("profile", oldById.getValue(1).kind)
        assertEquals("fact", oldById.getValue(2).kind)
        assertEquals("", oldById.getValue(1).day)
        val growthById = records.filter { it.source == "growth" }.associateBy { it.id }
        assertEquals("profile", growthById.getValue(1).kind)
        assertEquals("diary", growthById.getValue(2).kind)
        assertEquals("task", growthById.getValue(3).kind)
        assertEquals("fact", growthById.getValue(4).kind)
        // 旧 id 1 与成长 id 1 是不同记录，键必须带来源
        assertEquals("old:1", oldById.getValue(1).key)
        assertEquals("growth:1", growthById.getValue(1).key)
        assertEquals(records.size, records.map { it.key }.toSet().size)
    }

    @Test
    fun `记忆数等于旧 items 加非日记 entries 日记单列不重复计数`() {
        assertEquals(5 to 1, cosmosCounts(old, growth))
        // profile_ids 指向的旧条目仍只算一次，不会在计数里消失也不会多算
        val linked = old.copy(items = old.items.take(1))
        assertEquals(4 to 1, cosmosCounts(linked, growth))
        assertEquals(0 to 0, cosmosCounts(null, null))
        val diaries = MemoryGrowthSnapshot(
            entries = listOf(
                MemoryGrowthEntry(1, "diary", "日记一", "summary", "2026-12-26"),
                MemoryGrowthEntry(2, "diary", "日记二", "summary", "2026-12-25"),
            ),
            profileIds = listOf(2),
        )
        assertEquals(2 to 2, cosmosCounts(old, diaries))
    }

    @Test
    fun `分类与依据文案`() {
        assertEquals("偏好与习惯", cosmosKindLabel("profile"))
        assertEquals("事实与项目", cosmosKindLabel("fact"))
        assertEquals("跟进事项", cosmosKindLabel("task"))
        assertEquals("鱼鱼日记", cosmosKindLabel("diary"))
        assertEquals("记忆", cosmosKindLabel("other"))

        val records = cosmosRecords(old, growth)
        assertEquals("关联原话", cosmosBasisLabel(records.first { it.source == "old" && it.id == 1L }))
        assertEquals("原有记忆", cosmosBasisLabel(records.first { it.source == "old" && it.id == 2L }))
        assertEquals("本人原话", cosmosBasisLabel(records.first { it.source == "growth" && it.id == 3L }))
        assertEquals("鱼鱼推断，待确认", cosmosBasisLabel(records.first { it.source == "growth" && it.id == 1L }))
        assertEquals("本人已确认", cosmosBasisLabel(records.first { it.source == "growth" && it.id == 4L }))
        assertEquals("自动日记", cosmosBasisLabel(records.first { it.source == "growth" && it.id == 2L }))
        val edited = CosmosRecord("growth", 9, "fact", "手改", "edited", "2026-12-26")
        assertEquals("用户手改", cosmosBasisLabel(edited))
        assertEquals("待确认", cosmosBasisLabel(edited.copy(basis = "weird")))
    }

    // ---------------- 印象 / 标签 ----------------

    @Test
    fun `有本人原话确认时推断不进印象`() {
        val impressions = cosmosImpressions(cosmosRecords(old, growth))
        assertEquals(3, impressions.size)
        assertFalse(impressions.any { it.inferred })
        assertTrue(impressions.any { it.basis == "confirmed" })
    }

    @Test
    fun `只有推断时展示推断且明确标待确认`() {
        val onlyInferred = listOf(
            CosmosRecord("growth", 1, "profile", "可能喜欢安静", "inferred", "2026-12-26"),
            CosmosRecord("growth", 2, "fact", "可能在学 Kotlin", "inferred", "2026-12-27"),
        )
        val impressions = cosmosImpressions(onlyInferred)
        assertEquals(2, impressions.size)
        assertTrue(impressions.all { it.inferred })
        assertEquals(listOf("2026-12-27", "2026-12-26"), impressions.map { it.day })
        assertTrue(impressions.all { cosmosBasisLabel(it) == "鱼鱼推断，待确认" })
        // 日记不进入印象
        val withDiary = onlyInferred + CosmosRecord("growth", 3, "diary", "日记", "summary", "2026-12-27")
        assertTrue(cosmosImpressions(withDiary).none { it.kind == "diary" })
    }

    @Test
    fun `推断与已确认混合时只留下确定内容`() {
        val list = listOf(
            CosmosRecord("growth", 1, "profile", "可能喜欢海", "inferred", "2026-12-26"),
            CosmosRecord("growth", 2, "profile", "喜欢海", "confirmed", "2026-12-26"),
        )
        val impressions = cosmosImpressions(list)
        assertEquals(listOf(2L), impressions.map { it.id })
    }

    @Test
    fun `空数据得到空印象空标签空时间线且不虚构`() {
        assertTrue(cosmosRecords(null, null).isEmpty())
        assertTrue(cosmosImpressions(emptyList()).isEmpty())
        assertTrue(cosmosTags(emptyList()).isEmpty())
        assertTrue(cosmosTagSources(emptyList()).isEmpty())
        assertTrue(cosmosRecordDays(emptyList()).isEmpty())
        assertTrue(cosmosTimeline(emptyList(), null, null).isEmpty())
        val emptySnapshots = cosmosRecords(MemorySnapshot(), MemoryGrowthSnapshot())
        assertTrue(emptySnapshots.isEmpty())
        assertEquals(0 to 0, cosmosCounts(MemorySnapshot(), MemoryGrowthSnapshot()))
    }

    @Test
    fun `标签从印象原文拆句且能定位原文`() {
        val records = listOf(
            CosmosRecord("growth", 1, "profile", "我喜欢安静地看书，也喜欢周末爬山", "confirmed", "2026-12-26"),
            CosmosRecord("growth", 2, "profile", "重视家人的感受", "explicit", "2026-12-25"),
        )
        val sources = cosmosTagSources(records)
        assertEquals(listOf("我喜欢安静地看书", "重视家人的感受"), sources.map { it.first })
        assertEquals(1L, sources[0].second.id)
        assertEquals("我喜欢安静地看书，也喜欢周末爬山", sources[0].second.text)
        assertEquals(sources.map { it.first }, cosmosTags(records))
        // 推断标签也必须来自推断原文
        val inferredOnly = listOf(
            CosmosRecord("growth", 5, "profile", "可能喜欢摄影", "inferred", "2026-12-26"),
        )
        val inferredSources = cosmosTagSources(inferredOnly)
        assertEquals(1, inferredSources.size)
        assertEquals(true, inferredSources[0].second.inferred)
        assertTrue(inferredSources[0].first in "可能喜欢摄影")
    }

    // ---------------- 日历与时间线 ----------------

    @Test
    fun `日历只标有日期记录且旧记忆不进日历`() {
        val records = cosmosRecords(old, growth)
        val days = cosmosRecordDays(records)
        assertEquals(
            setOf(civilToDay(2026, 12, 26), civilToDay(2026, 12, 25), civilToDay(2026, 12, 24)),
            days,
        )
        assertTrue(cosmosRecordDays(cosmosRecords(old, null)).isEmpty())
    }

    @Test
    fun `时间线按记录日期倒序并可分类与按日过滤`() {
        val records = cosmosRecords(old, growth)

        // 印象/全部：只显示带日期的记录，倒序
        val allDated = cosmosTimeline(records, kind = null, dayFilter = null)
        assertEquals(listOf("2026-12-26", "2026-12-25", "2026-12-24"), allDated.map { it.day })
        assertTrue(allDated.all { it.kind != "diary" || it.day == "2026-12-25" })

        // 分类：旧记忆没日期排最后，但不会被丢掉
        val profile = cosmosTimeline(records, kind = "profile", dayFilter = null)
        assertEquals(listOf("2026-12-26", ""), profile.map { it.day })
        val fact = cosmosTimeline(records, kind = "fact", dayFilter = null)
        assertEquals(listOf("", ""), fact.map { it.day })
        assertEquals(setOf("old", "growth"), fact.map { it.source }.toSet())

        // 同日多条都在，按来源/id 稳定排序
        val extra = records + CosmosRecord("growth", 8, "task", "同日另一条", "explicit", "2026-12-26")
        val day26 = cosmosTimeline(extra, kind = null, dayFilter = civilToDay(2026, 12, 26))
        assertEquals(2, day26.size)
        assertEquals(listOf(1L, 8L), day26.map { it.id })

        // 选了日期没有记录就为空（不拼接旧记忆）
        assertTrue(cosmosTimeline(records, kind = null, dayFilter = civilToDay(2026, 12, 1)).isEmpty())
        assertTrue(cosmosTimeline(records, kind = "diary", dayFilter = civilToDay(2026, 12, 26)).isEmpty())
    }

    @Test
    fun `数量上限与文档一致`() {
        val many = (1..250).map { CosmosRecord("growth", it.toLong(), "fact", "第 $it 条", "explicit", "2026-12-26") }
        assertEquals(COSMOS_MAX_ITEMS, cosmosTimeline(many, null, null).size)
        assertEquals(COSMOS_MAX_ITEMS, cosmosCategoryRecords(many, "fact").size)
        // 标签来自印象（最多 3 条），每条从原文拆一个标签，不会凭空多出
        assertEquals(3, cosmosTags((1..20).map { CosmosRecord("growth", it.toLong(), "profile", "喜欢第${it}种颜色", "explicit", "2026-12-26") }).size)
    }
}
