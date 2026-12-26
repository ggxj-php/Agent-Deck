package com.agentdeck.app.ui

import android.content.Context
import android.app.Activity
import android.content.Intent
import android.content.IntentFilter
import android.graphics.BitmapFactory
import android.os.BatteryManager
import android.provider.Settings
import android.widget.Toast
import androidx.activity.compose.BackHandler
import androidx.compose.animation.core.animateFloatAsState
import androidx.compose.animation.core.animateOffsetAsState
import androidx.compose.animation.core.tween
import androidx.compose.foundation.BorderStroke
import androidx.compose.foundation.Canvas
import androidx.compose.foundation.Image
import androidx.compose.foundation.background
import androidx.compose.foundation.clickable
import androidx.compose.foundation.interaction.MutableInteractionSource
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.BoxWithConstraints
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.ExperimentalLayoutApi
import androidx.compose.foundation.layout.FlowRow
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.Spacer
import androidx.compose.foundation.layout.aspectRatio
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.height
import androidx.compose.foundation.layout.heightIn
import androidx.compose.foundation.layout.navigationBarsPadding
import androidx.compose.foundation.layout.offset
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.size
import androidx.compose.foundation.layout.statusBarsPadding
import androidx.compose.foundation.layout.width
import androidx.compose.foundation.rememberScrollState
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.foundation.verticalScroll
import androidx.compose.material.icons.Icons
import androidx.compose.material.icons.rounded.Close
import androidx.compose.material.icons.rounded.KeyboardArrowLeft
import androidx.compose.material.icons.rounded.KeyboardArrowRight
import androidx.compose.material3.CircularProgressIndicator
import androidx.compose.material3.Icon
import androidx.compose.material3.IconButton
import androidx.compose.material3.Surface
import androidx.compose.material3.Text
import androidx.compose.material3.TextButton
import androidx.compose.runtime.Composable
import androidx.compose.runtime.DisposableEffect
import androidx.compose.runtime.LaunchedEffect
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableFloatStateOf
import androidx.compose.runtime.mutableIntStateOf
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.rememberCoroutineScope
import androidx.compose.runtime.setValue
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.draw.clip
import androidx.compose.ui.draw.drawBehind
import androidx.compose.ui.geometry.Offset
import androidx.compose.ui.geometry.Size
import androidx.compose.ui.graphics.Brush
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.graphics.ImageBitmap
import androidx.compose.ui.graphics.Shadow
import androidx.compose.ui.graphics.asImageBitmap
import androidx.compose.ui.graphics.drawscope.DrawScope
import androidx.compose.ui.graphics.drawscope.Stroke
import androidx.compose.ui.graphics.drawscope.rotate
import androidx.compose.ui.graphics.graphicsLayer
import androidx.compose.ui.input.pointer.PointerEventPass
import androidx.compose.ui.input.pointer.pointerInput
import androidx.compose.ui.layout.layout
import androidx.compose.ui.platform.LocalContext
import androidx.compose.ui.platform.LocalView
import androidx.core.view.WindowCompat
import androidx.compose.ui.platform.LocalDensity
import androidx.compose.ui.text.TextStyle
import androidx.compose.ui.text.font.FontFamily
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.text.style.TextAlign
import androidx.compose.ui.unit.Constraints
import androidx.compose.ui.unit.Density
import androidx.compose.ui.unit.IntOffset
import androidx.compose.ui.unit.dp
import androidx.compose.ui.unit.sp
import androidx.lifecycle.Lifecycle
import androidx.lifecycle.LifecycleEventObserver
import androidx.lifecycle.compose.LocalLifecycleOwner
import com.agentdeck.app.DeckApp
import com.agentdeck.app.data.Account
import com.agentdeck.app.data.DeckException
import com.agentdeck.app.data.MemoryGrowthSnapshot
import com.agentdeck.app.data.MemorySnapshot
import kotlinx.coroutines.CancellationException
import kotlinx.coroutines.delay
import kotlinx.coroutines.isActive
import kotlinx.coroutines.launch
import kotlin.math.cos
import kotlin.math.roundToInt
import kotlin.math.sin

// ---------------- 时间与日期（统一北京时间 UTC+8，兼容 minSdk 24，不依赖 java.time） ----------------

private const val BEIJING_OFFSET_MS = 8L * 3600_000L
private const val DAY_MS = 86_400_000L

/** 时间线/日历最多展示的条目数（和记忆中心一致）。 */
internal const val COSMOS_MAX_ITEMS = 200

/** 火星…不，地球上的相识循环周期（秒）：两条轨道光点每圈分别约 60 秒 / 80 秒。 */
private const val COSMOS_LOOP_SECONDS = 80.0

/** 把 Unix 秒折算成北京时间的「天序号」（1970-01-01 起的天数）。未知返回 null。 */
internal fun beijingDayNumber(epochSeconds: Double): Long? {
    if (epochSeconds <= 0.0) return null
    val ms = (epochSeconds * 1000.0).toLong()
    return Math.floorDiv(ms + BEIJING_OFFSET_MS, DAY_MS)
}

/** 毫秒时间戳 → 北京时间天序号。 */
internal fun beijingDayNumberFromMillis(millis: Long): Long =
    Math.floorDiv(millis + BEIJING_OFFSET_MS, DAY_MS)

/** 公历（年/月/日）→ 1970-01-01 起的天数（Howard Hinnant 算法）。 */
internal fun civilToDay(year: Int, month: Int, day: Int): Long {
    val y = year - if (month <= 2) 1 else 0
    val era = (if (y >= 0) y else y - 399) / 400
    val yoe = y - era * 400
    val mp = month + if (month > 2) -3 else 9
    val doy = (153 * mp + 2) / 5 + day - 1
    val doe = yoe * 365 + yoe / 4 - yoe / 100 + doy
    return era.toLong() * 146097L + doe - 719468L
}

/** 天序号 → (年, 月, 日)。 */
internal fun dayToCivil(days: Long): Triple<Int, Int, Int> {
    val z = days + 719468L
    val era = (if (z >= 0) z else z - 146096L) / 146097L
    val doe = z - era * 146097L
    val yoe = (doe - doe / 1460L + doe / 36524L - doe / 146096L) / 365L
    val y = yoe + era * 400L
    val doy = doe - (365L * yoe + yoe / 4L - yoe / 100L)
    val mp = (5L * doy + 2L) / 153L
    val d = doy - (153L * mp + 2L) / 5L + 1L
    val m = mp + if (mp < 10L) 3L else -9L
    return Triple((y + if (m <= 2L) 1L else 0L).toInt(), m.toInt(), d.toInt())
}

/** 解析 `yyyy-MM-dd`（服务端的 `day`）：不是合法日期返回 null。 */
internal fun parseDayString(day: String): Long? {
    val match = Regex("^(\\d{4})-(\\d{2})-(\\d{2})$").matchEntire(day.trim()) ?: return null
    val year = match.groupValues[1].toIntOrNull() ?: return null
    val month = match.groupValues[2].toIntOrNull() ?: return null
    val date = match.groupValues[3].toIntOrNull() ?: return null
    if (month !in 1..12 || date !in 1..31) return null
    val number = civilToDay(year, month, date)
    return number.takeIf { dayToCivil(it) == Triple(year, month, date) }
}

/** 星期一 = 0 … 星期日 = 6（1970-01-01 是星期四）。 */
internal fun weekdayMondayFirst(day: Long): Int = Math.floorMod(day + 3L, 7L).toInt()

/** 相识天数：注册日到今天（含首尾），按北京时间日期算；注册时间未知返回 null（界面显示「—」）。 */
internal fun acquaintanceDays(createdAtSeconds: Double, nowMillis: Long): Int? {
    val start = beijingDayNumber(createdAtSeconds) ?: return null
    val today = beijingDayNumberFromMillis(nowMillis)
    val days = today - start + 1L
    return when {
        days < 1L -> 1
        days > Int.MAX_VALUE -> Int.MAX_VALUE
        else -> days.toInt()
    }
}

// ---------------- 星海数据（记忆 + 成长快照 → 分类、印象、标签、时间线） ----------------

/**
 * 星海展示的一条记录。键是 `(来源, id)` 两段：旧列表与成长列表的数字 id 是独立命名空间。
 * [kind]：`profile` 偏好与习惯 / `fact` 事实与项目 / `task` 跟进事项 / `diary` 鱼鱼日记。
 * 旧记忆（`source=old`）没有日期，按 `profile_ids` 归入画像，其余归入事实与项目。
 */
internal data class CosmosRecord(
    val source: String,
    val id: Long,
    val kind: String,
    val text: String,
    val basis: String,
    val day: String,
) {
    val key: String get() = "$source:$id"
    val dayNumber: Long? get() = if (day.isEmpty()) null else parseDayString(day)
    val inferred: Boolean get() = basis == "inferred"
}

internal fun cosmosRecords(old: MemorySnapshot?, growth: MemoryGrowthSnapshot?): List<CosmosRecord> {
    val profileIds = growth?.profileIds.orEmpty().toSet()
    val growthRecords = growth?.entries.orEmpty().map { entry ->
        CosmosRecord(
            source = "growth",
            id = entry.id,
            kind = entry.kind,
            text = entry.text,
            basis = entry.basis,
            day = entry.day,
        )
    }
    val oldRecords = old?.items.orEmpty().map { item ->
        CosmosRecord(
            source = "old",
            id = item.id,
            // profile_ids 指向的旧条目只归画像（关联原话），其余旧记忆归事实与项目
            kind = if (item.id in profileIds) "profile" else "fact",
            text = item.text,
            basis = "explicit",
            day = "",
        )
    }
    return growthRecords + oldRecords
}

/** 记忆数（旧 items 去掉已归入画像的 + 非日记 entries，linked 旧条目不重复计）与日记数。 */
internal fun cosmosCounts(old: MemorySnapshot?, growth: MemoryGrowthSnapshot?): Pair<Int, Int> {
    val oldItems = old?.items.orEmpty().size
    val entries = growth?.entries.orEmpty()
    val memories = oldItems + entries.count { it.kind != "diary" }
    val diaries = entries.count { it.kind == "diary" }
    return memories to diaries
}

internal fun cosmosKindLabel(kind: String): String = when (kind) {
    "profile" -> "偏好与习惯"
    "fact" -> "事实与项目"
    "task" -> "跟进事项"
    "diary" -> "鱼鱼日记"
    else -> "记忆"
}

/** 记录的说明文案：推断必须显式写出「鱼鱼推断，待确认」，不能伪装成事实。 */
internal fun cosmosBasisLabel(record: CosmosRecord): String = when (record.basis) {
    "explicit" -> when {
        record.source == "old" && record.kind == "profile" -> "关联原话"
        record.source == "old" -> "原有记忆"
        else -> "本人原话"
    }
    "inferred" -> "鱼鱼推断，待确认"
    "confirmed" -> "本人已确认"
    "summary" -> "自动日记"
    "edited" -> "用户手改"
    else -> "待确认"
}

private fun CosmosRecord.sortRank(): Long = dayNumber ?: Long.MIN_VALUE

/** 某颗行星（kind）的记录，按日期倒序；旧关联原话没有日期排最后。 */
internal fun cosmosCategoryRecords(records: List<CosmosRecord>, kind: String): List<CosmosRecord> =
    records.filter { it.kind == kind }
        .sortedWith(compareByDescending<CosmosRecord> { it.dayNumber ?: Long.MIN_VALUE }.thenBy { it.source }.thenBy { it.id })
        .take(COSMOS_MAX_ITEMS)

/**
 * 默认「印象」：只有本人原话、手改、确认（以及未标推断的旧记忆）优先；
 * 没有任何已确认内容时才展示推断，并标「鱼鱼推断，待确认」。
 */
internal fun cosmosImpressions(records: List<CosmosRecord>): List<CosmosRecord> {
    val nonDiary = records.filter { it.kind != "diary" }
    val firm = nonDiary.filter { it.basis != "inferred" }
        .sortedWith(compareByDescending<CosmosRecord> { it.dayNumber ?: Long.MIN_VALUE }.thenBy { it.source }.thenBy { it.id })
    if (firm.isNotEmpty()) return firm.take(3)
    return nonDiary.filter { it.basis == "inferred" }
        .sortedWith(compareByDescending<CosmosRecord> { it.dayNumber ?: Long.MIN_VALUE }.thenBy { it.source }.thenBy { it.id })
        .take(2)
}

private val TAG_HINTS = listOf("喜欢", "习惯", "偏好", "热爱", "爱吃", "重视", "擅长", "希望", "不喜欢", "讨厌")

/**
 *「你的标签」及原文出处：从印象里的每条文字拆短句；优先取含偏好/习惯词的短句（跳过「也…」这类承接分句），
 * 不编造没有出现过的标签；点标签能回到这条原文。
 */
internal fun cosmosTagSources(records: List<CosmosRecord>): List<Pair<String, CosmosRecord>> {
    val tags = LinkedHashMap<String, CosmosRecord>()
    for (record in cosmosImpressions(records)) {
        val clauses = record.text
            .split('，', '。', '；', ';', ',', '、', '\n', '！', '!', '？', '?')
            .map { it.trim().trim('“', '”', '"', '\'', '：', ':') }
            .filter { it.length in 2..40 }
        if (clauses.isEmpty()) continue
        val preferred = clauses.firstOrNull { clause ->
            !clause.startsWith("也") && !clause.startsWith("还") && !clause.startsWith("但") &&
                clause.length <= 20 && TAG_HINTS.any { clause.contains(it) }
        }
        val picked = preferred
            ?: clauses.firstOrNull { it.length <= 20 }
            ?: clauses.first()
        val tag = picked.take(18).trim()
        if (tag.length >= 2) tags.putIfAbsent(tag, record)
        if (tags.size >= 6) break
    }
    return tags.toList()
}

/** 「你的标签」：从印象里的每条文字拆短句，不编造没有出现过的标签。 */
internal fun cosmosTags(records: List<CosmosRecord>): List<String> =
    cosmosTagSources(records).map { it.first }

/** 日历上哪些日期有记录（无日期的旧记忆不进日历）。 */
internal fun cosmosRecordDays(records: List<CosmosRecord>): Set<Long> =
    records.mapNotNull { it.dayNumber }.toSet()

/**
 * 成长时间线：选分类（null = 印象/全部）与日期（null = 全部日期）过滤，按记录日期倒序。
 * 旧记忆没有日期：选了具体日期时不显示；不选日期时排在分类末尾。
 */
internal fun cosmosTimeline(records: List<CosmosRecord>, kind: String?, dayFilter: Long?): List<CosmosRecord> {
    val base = if (kind == null) records.filter { it.dayNumber != null } else records.filter { it.kind == kind }
    val filtered = if (dayFilter == null) base else base.filter { it.dayNumber == dayFilter }
    return filtered
        .sortedWith(compareByDescending<CosmosRecord> { it.dayNumber ?: Long.MIN_VALUE }.thenBy { it.source }.thenBy { it.id })
        .take(COSMOS_MAX_ITEMS)
}

// ---------------- 星河配色（不跟随聊天主题，像在观星） ----------------

private object CosmosColors {
    val bgTop = Color(0xFF060D1F)
    val bgBottom = Color(0xFF081224)
    val ink = Color(0xFFF2F6FF)
    val inkSoft = Color(0xFFABBBD7)
    val accent = Color(0xFF89E3F3)
    val inferred = Color(0xFFF8C18D)
    val line = Color(0xFF16233D)
    val chipBg = Color(0xFF14233F)
    val chipBorder = Color(0xFF22375C)
    val calendarRecordBg = Color(0xFF1B2E50)
    val calendarMuted = Color(0xFF7F93B3)
    val error = Color(0xFFFF9A8F)
}

/** 星图上的天体：中心相对坐标与占星图宽（1:0.97）的比例，来自设计文档 §04。 */
private data class CosmosBody(
    val kind: String?,
    val label: String,
    val asset: String,
    val cx: Float,
    val cy: Float,
    val widthFraction: Float,
)

private val COSMOS_BODIES = listOf(
    CosmosBody(null, "印象", "gaia", 0.50f, 0.46f, 0.36f),
    CosmosBody("profile", "偏好与习惯", "amber", 0.24f, 0.18f, 0.42f),
    CosmosBody("task", "跟进事项", "glacier", 0.81f, 0.26f, 0.17f),
    CosmosBody("fact", "事实与项目", "ember", 0.20f, 0.66f, 0.19f),
    CosmosBody("diary", "鱼鱼日记", "iris", 0.73f, 0.74f, 0.24f),
)

private class CosmosBitmaps(private val map: Map<String, ImageBitmap>) {
    operator fun get(asset: String): ImageBitmap? = map[asset]
}

@Composable
private fun rememberCosmosBitmaps(): CosmosBitmaps {
    val context = LocalContext.current
    return remember {
        val map = HashMap<String, ImageBitmap>()
        listOf("gaia", "amber", "glacier", "ember", "iris", "milky-way").forEach { name ->
            runCatching {
                context.assets.open("cosmos/$name.webp").use { stream ->
                    BitmapFactory.decodeStream(stream)?.asImageBitmap()
                }
            }.getOrNull()?.let { map[name] = it }
        }
        CosmosBitmaps(map)
    }
}

/** 低电量（≤15% 且未充电）或系统关闭动画（减弱动态）时用静态星图，不跑轨道光点。 */
private fun cosmosReduceMotion(context: Context): Boolean {
    val scale = runCatching {
        Settings.Global.getFloat(context.contentResolver, Settings.Global.ANIMATOR_DURATION_SCALE, 1f)
    }.getOrDefault(1f)
    if (scale == 0f) return true
    val capacity = runCatching {
        val manager = context.getSystemService(Context.BATTERY_SERVICE) as? BatteryManager
        manager?.getIntProperty(BatteryManager.BATTERY_PROPERTY_CAPACITY) ?: -1
    }.getOrDefault(-1)
    if (capacity in 0..15) {
        val charging = runCatching {
            val intent = context.registerReceiver(null, IntentFilter(Intent.ACTION_BATTERY_CHANGED))
            val status = intent?.getIntExtra(BatteryManager.EXTRA_STATUS, -1) ?: -1
            status == BatteryManager.BATTERY_STATUS_CHARGING || status == BatteryManager.BATTERY_STATUS_FULL
        }.getOrDefault(false)
        if (!charging) return true
    }
    return false
}

/**
 * 「鱼鱼眼中的你」——记忆星海（双鱼与星海 20261226 文档 01/03/04）。
 *
 * - 直接打开也先拉当前账号快照：并行读 `/api/memory` 与 `/api/memory/growth`，两处 `X-Memory-Scope`
 *   必须一致且非空；412 关闭页面并丢弃旧数据（不是登录过期）；旧服务端没有 growth 接口（404）时
 *   降级为只展示原有记忆。
 * - 相识天数取 `/api/auth/me` 的 `user.created_at` 到今天（含首尾，北京时间）；未知显示「—」。
 * - 印象只优先展示本人原话、手改、确认；只有推断时明确标「鱼鱼推断，待确认」，不写「已确认」。
 * - 切后台清空本页状态，回前台重拉；页面关闭释放位图与动画。
 */
@Composable
fun CosmosScreen(
    account: Account?,
    onBack: () -> Unit,
    onOpenMemory: (() -> Unit)? = null,
) {
    val api = DeckApp.instance.api
    val context = LocalContext.current
    val view = LocalView.current
    val scope = rememberCoroutineScope()
    val lifecycleOwner = LocalLifecycleOwner.current

    // 观星页是深色画布：状态栏改浅色图标，离开时还原聊天页的浅色状态栏
    DisposableEffect(view) {
        val window = (view.context as? Activity)?.window
        val controller = window?.let { WindowCompat.getInsetsController(it, view) }
        val previousLight = controller?.isAppearanceLightStatusBars
        val previousColor = window?.statusBarColor
        if (window != null && controller != null) {
            controller.isAppearanceLightStatusBars = false
            @Suppress("DEPRECATION")
            window.statusBarColor = 0xFF060D1F.toInt()
        }
        onDispose {
            if (window != null && controller != null) {
                controller.isAppearanceLightStatusBars = previousLight ?: true
                @Suppress("DEPRECATION")
                if (previousColor != null) window.statusBarColor = previousColor
            }
        }
    }

    var loading by remember { mutableStateOf(true) }
    var old by remember { mutableStateOf<MemorySnapshot?>(null) }
    var growth by remember { mutableStateOf<MemoryGrowthSnapshot?>(null) }
    var scopeValue by remember { mutableStateOf("") }
    var freshAccount by remember { mutableStateOf<Account?>(null) }
    var error by remember { mutableStateOf<String?>(null) }
    var notice by remember { mutableStateOf<String?>(null) }
    var epoch by remember { mutableIntStateOf(0) }
    var reloadOnResume by remember { mutableStateOf(false) }
    var alive by remember { mutableStateOf(true) }
    var reloadToken by remember { mutableIntStateOf(0) }
    DisposableEffect(Unit) { onDispose { alive = false } }

    fun toast(text: String) = Toast.makeText(context, text, Toast.LENGTH_SHORT).show()

    fun clearLocal() {
        epoch += 1
        old = null
        growth = null
        scopeValue = ""
        freshAccount = null
        error = null
        notice = null
        loading = false
    }

    /** 412 / scope 不一致：丢弃旧数据并关闭页面（不能当登录过期）。 */
    fun expire(message: String) {
        clearLocal()
        toast(message)
        onBack()
    }

    suspend fun reload(first: Boolean) {
        val myEpoch = epoch
        if (first) loading = true
        try {
            val me = try {
                api.me()
            } catch (cancel: CancellationException) {
                throw cancel
            } catch (e: DeckException) {
                if (e.code == 401) {
                    clearLocal()
                    return
                }
                null
            } catch (_: Exception) {
                null
            }
            if (!alive || myEpoch != epoch) return
            val newOld = api.memory()
            if (!alive || myEpoch != epoch) return
            val expected = scopeValue
            if (newOld.scope.isEmpty() || (expected.isNotEmpty() && newOld.scope != expected)) {
                expire("登录状态变了，请重新打开「鱼鱼眼中的你」")
                return
            }
            val newGrowth = try {
                api.memoryGrowth()
            } catch (cancel: CancellationException) {
                throw cancel
            } catch (e: DeckException) {
                if (!alive || myEpoch != epoch) return
                if (e.code == 404) {
                    // 旧服务端：没有成长接口，只展示原有记忆
                    growth = null
                    old = newOld
                    freshAccount = me?.account
                    scopeValue = if (expected.isEmpty()) newOld.scope else expected
                    error = null
                    notice = "当前服务端不支持成长记忆，只显示原有记忆"
                    return
                }
                throw e
            }
            if (!alive || myEpoch != epoch) return
            if (newGrowth.scope.isEmpty() || newGrowth.scope != newOld.scope) {
                expire("登录状态变了，请重新打开「鱼鱼眼中的你」")
                return
            }
            if (expected.isEmpty()) scopeValue = newOld.scope
            old = newOld
            growth = newGrowth
            freshAccount = me?.account
            error = null
            notice = null
        } catch (cancel: CancellationException) {
            throw cancel
        } catch (e: DeckException) {
            if (!alive || myEpoch != epoch) return
            when (e.code) {
                401 -> clearLocal()
                412 -> expire("登录状态变了，请重新打开「鱼鱼眼中的你」")
                else -> error = if (old == null && growth == null) {
                    e.message.orEmpty().ifBlank { "加载失败（${e.code}）" }
                } else {
                    "刷新失败：${e.message.orEmpty().ifBlank { "服务异常（${e.code}）" }}"
                }
            }
        } catch (_: Exception) {
            if (!alive || myEpoch != epoch) return
            error = if (old == null && growth == null) "网络异常，请稍后重试" else "刷新失败：网络异常"
        } finally {
            if (alive && myEpoch == epoch) loading = false
        }
    }

    LaunchedEffect(reloadToken) { reload(first = true) }

    // 切后台清掉快照与 scope（界面不残留旧数据）；回前台重新拉当前账号
    DisposableEffect(lifecycleOwner) {
        val observer = LifecycleEventObserver { _, event ->
            when (event) {
                Lifecycle.Event.ON_STOP -> {
                    clearLocal()
                    reloadOnResume = true
                }
                Lifecycle.Event.ON_START -> {
                    if (reloadOnResume) {
                        reloadOnResume = false
                        scope.launch { reload(first = true) }
                    }
                }
                else -> Unit
            }
        }
        lifecycleOwner.lifecycle.addObserver(observer)
        onDispose { lifecycleOwner.lifecycle.removeObserver(observer) }
    }

    BackHandler { onBack() }

    val currentOld = old
    val currentGrowth = growth
    val records = remember(currentOld, currentGrowth) { cosmosRecords(currentOld, currentGrowth) }
    val counts = remember(currentOld, currentGrowth) { cosmosCounts(currentOld, currentGrowth) }
    val currentAccount = freshAccount ?: account
    val daysTogether = remember(currentAccount?.createdAt) {
        acquaintanceDays(currentAccount?.createdAt ?: 0.0, System.currentTimeMillis())
    }
    val bitmaps = rememberCosmosBitmaps()
    val hasData = currentOld != null || currentGrowth != null
    val fontScale = LocalDensity.current.fontScale
    val bigFont = fontScale >= 1.4f

    var selectedKind by remember { mutableStateOf<String?>(null) }   // null = 印象（地球）
    var selectedDay by remember { mutableStateOf<Long?>(null) }
    var monthInitialized by remember { mutableStateOf(false) }
    val todayCivil = remember { dayToCivil(beijingDayNumberFromMillis(System.currentTimeMillis())) }
    var calYear by remember { mutableIntStateOf(todayCivil.first) }
    var calMonth by remember { mutableIntStateOf(todayCivil.second) }

    // 默认日历停在最新一条记录的月份（没有记录就是当前北京时间月份）
    LaunchedEffect(records) {
        if (!monthInitialized && records.isNotEmpty()) {
            val latest = records.mapNotNull { it.dayNumber }.maxOrNull()
            if (latest != null) {
                val civil = dayToCivil(latest)
                calYear = civil.first
                calMonth = civil.second
            }
            monthInitialized = true
        }
    }

    var focusedTag by remember { mutableStateOf<String?>(null) }
    val impressions = remember(records) { cosmosImpressions(records) }
    val categoryRecords = remember(records, selectedKind) {
        selectedKind?.let { cosmosCategoryRecords(records, it) }.orEmpty()
    }
    val tagSources = remember(records) { cosmosTagSources(records) }
    LaunchedEffect(tagSources) {
        if (focusedTag != null && tagSources.none { it.first == focusedTag }) focusedTag = null
    }
    val recordDays = remember(records) { cosmosRecordDays(records) }
    val timeline = remember(records, selectedKind, selectedDay) { cosmosTimeline(records, selectedKind, selectedDay) }

    Box(
        modifier = Modifier
            .fillMaxSize()
            .background(Brush.verticalGradient(listOf(CosmosColors.bgTop, CosmosColors.bgBottom)))
            .statusBarsPadding()
            .navigationBarsPadding(),
    ) {
        Column(modifier = Modifier.fillMaxSize()) {
            // 标题吸顶 + 关闭（热区 ≥ 44dp）
            Row(
                verticalAlignment = Alignment.CenterVertically,
                modifier = Modifier
                    .fillMaxWidth()
                    .padding(start = 20.dp, end = 8.dp, top = 6.dp),
            ) {
                Text(
                    text = "鱼鱼眼中的你",
                    fontSize = 20.sp,
                    fontWeight = FontWeight.Bold,
                    color = CosmosColors.ink,
                    modifier = Modifier.weight(1f),
                )
                IconButton(onClick = onBack, modifier = Modifier.size(48.dp)) {
                    Icon(
                        Icons.Rounded.Close,
                        contentDescription = "关闭鱼鱼眼中的你",
                        tint = CosmosColors.ink,
                        modifier = Modifier.size(22.dp),
                    )
                }
            }

            Column(
                modifier = Modifier
                    .fillMaxWidth()
                    .weight(1f)
                    .verticalScroll(rememberScrollState()),
            ) {
            when {
                loading && !hasData -> Box(
                    modifier = Modifier
                        .fillMaxWidth()
                        .height(460.dp),
                    contentAlignment = Alignment.Center,
                ) {
                    CircularProgressIndicator(color = CosmosColors.accent)
                }

                error != null && !hasData -> Column(
                    horizontalAlignment = Alignment.CenterHorizontally,
                    modifier = Modifier
                        .fillMaxWidth()
                        .padding(horizontal = 24.dp, vertical = 80.dp),
                ) {
                    Text(
                        text = error.orEmpty(),
                        fontSize = 14.sp,
                        lineHeight = 21.sp,
                        color = CosmosColors.error,
                        textAlign = TextAlign.Center,
                    )
                    Spacer(Modifier.height(10.dp))
                    TextButton(onClick = { reloadToken += 1 }) {
                        Text("重试", color = CosmosColors.accent)
                    }
                }

                else -> {
                    // 三个数：相识天数 / 条记忆 / 篇日记（数字等宽）
                    CosmosStatsRow(
                        days = daysTogether,
                        memories = counts.first,
                        diaries = counts.second,
                    )

                    CosmosScene(
                        bitmaps = bitmaps,
                        counts = mapOf(
                            "profile" to records.count { it.kind == "profile" },
                            "task" to records.count { it.kind == "task" },
                            "fact" to records.count { it.kind == "fact" },
                            "diary" to records.count { it.kind == "diary" },
                        ),
                        selectedKind = selectedKind,
                        onSelect = { selectedKind = it },
                        bigFont = bigFont,
                        modifier = Modifier.padding(horizontal = 18.dp),
                    )

                    Text(
                        text = "记忆星海 · 轻触行星，探索记忆",
                        fontSize = 12.sp,
                        color = CosmosColors.inkSoft,
                        textAlign = TextAlign.Center,
                        modifier = Modifier
                            .fillMaxWidth()
                            .padding(top = 6.dp, bottom = 10.dp),
                    )

                    Column(modifier = Modifier.padding(horizontal = 20.dp)) {
                        HorizontalCosmosDivider()

                        notice?.let { message ->
                            Text(
                                text = message,
                                fontSize = 12.sp,
                                lineHeight = 18.sp,
                                color = CosmosColors.inferred,
                                modifier = Modifier.padding(top = 10.dp),
                            )
                        }
                        error?.let { message ->
                            Row(
                                verticalAlignment = Alignment.CenterVertically,
                                modifier = Modifier.padding(top = 10.dp),
                            ) {
                                Text(
                                    text = message,
                                    fontSize = 12.sp,
                                    lineHeight = 18.sp,
                                    color = CosmosColors.error,
                                    modifier = Modifier.weight(1f),
                                )
                                TextButton(onClick = { reloadToken += 1 }) {
                                    Text("重试", color = CosmosColors.accent)
                                }
                            }
                        }

                        // 大字号：行星标签改成星图下方两列文字入口，不截掉含义
                        if (bigFont) {
                            CosmosTextEntries(
                                selectedKind = selectedKind,
                                counts = mapOf(
                                    "profile" to records.count { it.kind == "profile" },
                                    "task" to records.count { it.kind == "task" },
                                    "fact" to records.count { it.kind == "fact" },
                                    "diary" to records.count { it.kind == "diary" },
                                ),
                                onSelect = { selectedKind = it },
                            )
                        }

                        Spacer(Modifier.height(14.dp))

                        // 文字区：印象或当前分类
                        if (selectedKind == null) {
                            CosmosImpressions(impressions = impressions, hasAnyRecord = records.isNotEmpty())
                        } else {
                            CosmosCategoryHeader(
                                title = cosmosKindLabel(selectedKind.orEmpty()),
                                count = records.count { it.kind == selectedKind },
                            )
                            Spacer(Modifier.height(10.dp))
                            if (categoryRecords.isEmpty()) {
                                Text(
                                    text = "「${cosmosKindLabel(selectedKind.orEmpty())}」还空着。去「我的记忆」添加或开启自动记忆后再来看看。",
                                    fontSize = 13.sp,
                                    lineHeight = 21.sp,
                                    color = CosmosColors.inkSoft,
                                )
                            } else {
                                Column(verticalArrangement = Arrangement.spacedBy(14.dp)) {
                                    categoryRecords.forEach { record ->
                                        val meta = buildList {
                                            if (record.day.isNotEmpty()) add(record.day)
                                            add(cosmosKindLabel(record.kind))
                                            add(cosmosBasisLabel(record))
                                        }.joinToString(" · ")
                                        Column(
                                            modifier = Modifier
                                                .fillMaxWidth()
                                                .drawLeftRule(
                                                    if (record.inferred) CosmosColors.inferred else CosmosColors.accent,
                                                )
                                                .padding(start = 12.dp),
                                        ) {
                                            Text(
                                                text = meta,
                                                fontSize = 11.5.sp,
                                                lineHeight = 16.sp,
                                                color = if (record.inferred) CosmosColors.inferred else CosmosColors.inkSoft,
                                                modifier = Modifier.padding(bottom = 3.dp),
                                            )
                                            Text(
                                                text = record.text,
                                                fontSize = 15.sp,
                                                lineHeight = 24.sp,
                                                color = CosmosColors.ink,
                                            )
                                        }
                                    }
                                }
                            }
                        }

                        if (tagSources.isNotEmpty()) {
                            Spacer(Modifier.height(20.dp))
                            CosmosSectionTitle("你的标签")
                            Spacer(Modifier.height(10.dp))
                            CosmosTagChips(
                                sources = tagSources,
                                selectedTag = focusedTag,
                                onTagClick = { tag ->
                                    if (focusedTag == tag) {
                                        focusedTag = null
                                    } else {
                                        focusedTag = tag
                                        selectedKind = null
                                        selectedDay = null
                                    }
                                },
                            )
                            val located = tagSources.firstOrNull { it.first == focusedTag }
                            if (located != null) {
                                val record = located.second
                                Spacer(Modifier.height(10.dp))
                                Surface(
                                    shape = RoundedCornerShape(12.dp),
                                    color = CosmosColors.chipBg,
                                    border = BorderStroke(1.dp, CosmosColors.accent.copy(alpha = 0.55f)),
                                    modifier = Modifier.fillMaxWidth(),
                                ) {
                                    Column(modifier = Modifier.padding(12.dp)) {
                                        Text(
                                            text = "标签原文 · " + cosmosBasisLabel(record) +
                                                if (record.day.isNotEmpty()) " · ${record.day}" else "",
                                            fontSize = 11.5.sp,
                                            lineHeight = 16.sp,
                                            color = CosmosColors.accent,
                                        )
                                        Spacer(Modifier.height(4.dp))
                                        Text(
                                            text = record.text,
                                            fontSize = 15.sp,
                                            lineHeight = 25.sp,
                                            color = CosmosColors.ink,
                                        )
                                    }
                                }
                            }
                        }

                        Spacer(Modifier.height(22.dp))
                        CosmosSectionTitle("记忆日历")
                        Spacer(Modifier.height(8.dp))
                        CosmosCalendar(
                            year = calYear,
                            month = calMonth,
                            recordDays = recordDays,
                            selectedDay = selectedDay,
                            onPrevMonth = {
                                if (calMonth == 1) {
                                    calYear -= 1
                                    calMonth = 12
                                } else {
                                    calMonth -= 1
                                }
                            },
                            onNextMonth = {
                                if (calMonth == 12) {
                                    calYear += 1
                                    calMonth = 1
                                } else {
                                    calMonth += 1
                                }
                            },
                            onDayClick = { day ->
                                selectedDay = if (selectedDay == day) null else day
                            },
                        )

                        Spacer(Modifier.height(22.dp))
                        Row(verticalAlignment = Alignment.CenterVertically) {
                            Text(
                                text = "成长时间线",
                                fontSize = 15.sp,
                                fontWeight = FontWeight.Bold,
                                color = CosmosColors.ink,
                                modifier = Modifier.weight(1f),
                            )
                            Text(
                                text = "全部日期",
                                fontSize = 12.5.sp,
                                color = if (selectedDay != null) CosmosColors.accent else CosmosColors.inkSoft,
                                modifier = Modifier
                                    .clip(RoundedCornerShape(6.dp))
                                    .clickable(
                                        interactionSource = remember { MutableInteractionSource() },
                                        indication = null,
                                    ) { selectedDay = null }
                                    .padding(horizontal = 6.dp, vertical = 4.dp),
                            )
                        }
                        Spacer(Modifier.height(8.dp))

                        CosmosTimeline(
                            items = timeline,
                            selectedKind = selectedKind,
                            selectedDay = selectedDay,
                            recordsExist = records.isNotEmpty(),
                        )

                        Spacer(Modifier.height(14.dp))
                        Text(
                            text = "日期按北京时间显示。原有记忆没有日期，不计入日历。",
                            fontSize = 11.5.sp,
                            lineHeight = 17.sp,
                            color = CosmosColors.calendarMuted,
                        )
                        if (onOpenMemory != null) {
                            Text(
                                text = "去「我的记忆」确认或修改 ›",
                                fontSize = 12.5.sp,
                                color = CosmosColors.accent,
                                modifier = Modifier
                                    .clip(RoundedCornerShape(6.dp))
                                    .clickable(onClick = onOpenMemory)
                                    .padding(vertical = 8.dp),
                            )
                        } else {
                            Spacer(Modifier.height(10.dp))
                        }
                    }
                }
            }
            }
        }
    }
}

@Composable
private fun CosmosStatsRow(days: Int?, memories: Int, diaries: Int) {
    Row(
        modifier = Modifier
            .fillMaxWidth()
            .padding(horizontal = 20.dp, vertical = 12.dp),
        verticalAlignment = Alignment.CenterVertically,
    ) {
        CosmosStatCell(value = days?.toString() ?: "—", label = "相识天数", modifier = Modifier.weight(1f))
        CosmosStatDivider()
        CosmosStatCell(value = memories.toString(), label = "条记忆", modifier = Modifier.weight(1f))
        CosmosStatDivider()
        CosmosStatCell(value = diaries.toString(), label = "篇日记", modifier = Modifier.weight(1f))
    }
}

@Composable
private fun CosmosStatCell(value: String, label: String, modifier: Modifier = Modifier) {
    Column(modifier = modifier, horizontalAlignment = Alignment.CenterHorizontally) {
        Text(
            text = value,
            fontSize = 23.sp,
            fontWeight = FontWeight.Medium,
            color = CosmosColors.ink,
            style = TextStyle(fontFeatureSettings = "tnum"),
            maxLines = 1,
        )
        Spacer(Modifier.height(2.dp))
        Text(text = label, fontSize = 11.5.sp, color = CosmosColors.inkSoft, maxLines = 1)
    }
}

@Composable
private fun CosmosStatDivider() {
    Box(
        modifier = Modifier
            .width(1.dp)
            .height(26.dp)
            .background(CosmosColors.line),
    )
}

@Composable
private fun HorizontalCosmosDivider() {
    Box(
        modifier = Modifier
            .fillMaxWidth()
            .height(1.dp)
            .background(CosmosColors.line),
    )
}

@Composable
private fun CosmosSectionTitle(text: String) {
    Text(
        text = text,
        fontSize = 15.sp,
        fontWeight = FontWeight.Bold,
        color = CosmosColors.ink,
    )
}

private fun Modifier.centeredBelow(xPx: Float, topPx: Float, parentWidthPx: Int, marginPx: Int): Modifier =
    layout { measurable, constraints ->
        val placeable = measurable.measure(Constraints(maxWidth = constraints.maxWidth))
        val maxLeft = (parentWidthPx - placeable.width - marginPx).coerceAtLeast(marginPx)
        val left = (xPx - placeable.width / 2f).roundToInt().coerceIn(marginPx, maxLeft)
        layout(placeable.width, placeable.height) {
            placeable.place(left, topPx.roundToInt())
        }
    }

private data class DustStar(val x: Float, val y: Float, val radiusDp: Float, val alpha: Float, val twinkle: Float)

/**
 * 星图场景：银河背景 + 两条轨道/光点/星尘（一个 Canvas 统一画）+ 5 颗可点天体 + 标签。
 * 触摸视差 ≤ 5dp；选中行星放大 1.12 倍并加柔和外发光；减弱动态/低电量时静态。
 */
@Composable
private fun CosmosScene(
    bitmaps: CosmosBitmaps,
    counts: Map<String, Int>,
    selectedKind: String?,
    onSelect: (String?) -> Unit,
    bigFont: Boolean,
    modifier: Modifier = Modifier,
) {
    val context = LocalContext.current
    val density = LocalDensity.current
    val lifecycleOwner = LocalLifecycleOwner.current
    var resumed by remember { mutableStateOf(lifecycleOwner.lifecycle.currentState.isAtLeast(Lifecycle.State.RESUMED)) }
    DisposableEffect(lifecycleOwner) {
        val observer = LifecycleEventObserver { _, event ->
            when (event) {
                Lifecycle.Event.ON_RESUME -> resumed = true
                Lifecycle.Event.ON_PAUSE, Lifecycle.Event.ON_STOP -> resumed = false
                else -> Unit
            }
        }
        lifecycleOwner.lifecycle.addObserver(observer)
        onDispose { lifecycleOwner.lifecycle.removeObserver(observer) }
    }
    val reduceMotion = remember { cosmosReduceMotion(context) }
    // 轨道相位：0..2π 循环约 80 秒；只在 Canvas 的绘制阶段读取，不触发整页重组
    val phase = remember { mutableFloatStateOf(0.55f) }
    LaunchedEffect(resumed, reduceMotion) {
        if (!resumed || reduceMotion) return@LaunchedEffect
        val startNs = System.nanoTime()
        while (isActive) {
            val seconds = (System.nanoTime() - startNs) / 1_000_000_000.0
            phase.floatValue = ((seconds % COSMOS_LOOP_SECONDS) / COSMOS_LOOP_SECONDS * (2 * Math.PI)).toFloat()
            delay(40L)
        }
    }
    val dust = remember {
        val random = java.util.Random(20261226L)
        List(100) {
            DustStar(
                x = random.nextFloat(),
                y = random.nextFloat(),
                radiusDp = 0.45f + random.nextFloat() * 1.05f,
                alpha = 0.16f + random.nextFloat() * 0.5f,
                twinkle = random.nextFloat() * 6.28f,
            )
        }
    }
    val maxParallaxPx = with(density) { 5.dp.toPx() }
    var parallaxTarget by remember { mutableStateOf(Offset.Zero) }
    val animatedParallax by animateOffsetAsState(parallaxTarget, tween(280), label = "cosmosParallax")
    val parallax = if (reduceMotion) Offset.Zero else animatedParallax
    val background = remember { bitmaps["milky-way"] }
    LaunchedEffect(reduceMotion) { if (reduceMotion) parallaxTarget = Offset.Zero }

    BoxWithConstraints(
        modifier = modifier
            .fillMaxWidth()
            .aspectRatio(1f / 0.97f)
            .pointerInput(reduceMotion) {
                awaitPointerEventScope {
                    while (true) {
                        val event = awaitPointerEvent(PointerEventPass.Initial)
                        val position = event.changes.lastOrNull()?.position ?: continue
                        if (reduceMotion || size.width <= 0 || size.height <= 0) continue
                        val nx = ((position.x / size.width) - 0.5f) * 2f
                        val ny = ((position.y / size.height) - 0.5f) * 2f
                        parallaxTarget = Offset(
                            nx.coerceIn(-1f, 1f) * maxParallaxPx,
                            ny.coerceIn(-1f, 1f) * maxParallaxPx,
                        )
                    }
                }
            },
    ) {
        val widthPx = constraints.maxWidth.toFloat()
        val heightPx = constraints.maxHeight.toFloat()

        if (background != null) {
            Image(
                bitmap = background,
                contentDescription = null,
                contentScale = androidx.compose.ui.layout.ContentScale.Crop,
                alignment = Alignment.Center,
                modifier = Modifier
                    .matchParentSize()
                    .graphicsLayer {
                        translationX = parallax.x * 0.5f
                        translationY = parallax.y * 0.5f
                    },
            )
        }
        // 顶部/底部渐隐到页面背景
        Box(
            modifier = Modifier
                .matchParentSize()
                .background(
                    Brush.verticalGradient(
                        0f to Color(0xE6060D1F),
                        0.15f to Color.Transparent,
                        0.84f to Color.Transparent,
                        1f to CosmosColors.bgBottom,
                    ),
                ),
        )

        Canvas(
            modifier = Modifier
                .matchParentSize()
                .graphicsLayer {
                    translationX = parallax.x * 0.75f
                    translationY = parallax.y * 0.75f
                },
        ) {
            val currentPhase = phase.floatValue
            drawCosmosBackdrop(
                widthPx = widthPx,
                heightPx = heightPx,
                density = density.density,
                phase = currentPhase,
                dust = dust,
                staticScene = reduceMotion,
            )
        }

        // 天体：中心坐标按星图宽高比例落点；地球选中 = 印象
        COSMOS_BODIES.forEach { body ->
            val selected = if (body.kind == null) selectedKind == null else selectedKind == body.kind
            CosmosBodyLayer(
                bitmap = bitmaps[body.asset],
                body = body,
                count = body.kind?.let { counts[it] } ?: 0,
                selected = selected,
                showLabel = !bigFont,
                staticScene = reduceMotion,
                widthPx = widthPx,
                heightPx = heightPx,
                density = density,
                onClick = {
                    if (body.kind == null) onSelect(null) else onSelect(body.kind)
                },
            )
        }
    }
}

@Composable
private fun CosmosBodyLayer(
    bitmap: ImageBitmap?,
    body: CosmosBody,
    count: Int,
    selected: Boolean,
    showLabel: Boolean,
    staticScene: Boolean,
    widthPx: Float,
    heightPx: Float,
    density: Density,
    onClick: () -> Unit,
) {
    if (bitmap == null) return
    val sizePx = widthPx * body.widthFraction
    val cx = widthPx * body.cx
    val cy = heightPx * body.cy
    val ratio = bitmap.height.toFloat() / bitmap.width.coerceAtLeast(1)
    val heightPxBody = sizePx * ratio
    val outerPx = sizePx * 1.38f
    val animatedScale by animateFloatAsState(
        targetValue = if (selected) 1.12f else 1f,
        animationSpec = tween(durationMillis = 220),
        label = "cosmosBodyScale",
    )
    val animatedGlow by animateFloatAsState(
        targetValue = if (selected) 1f else 0f,
        animationSpec = tween(durationMillis = 220),
        label = "cosmosBodyGlow",
    )
    val scale = if (staticScene) (if (selected) 1.12f else 1f) else animatedScale
    val glow = if (staticScene) (if (selected) 1f else 0f) else animatedGlow
    Box(
        modifier = Modifier
            .offset {
                IntOffset(
                    (cx - outerPx / 2f).roundToInt(),
                    (cy - outerPx / 2f).roundToInt(),
                )
            }
            .size(with(density) { outerPx.toDp() }),
        contentAlignment = Alignment.Center,
    ) {
        Box(
            modifier = Modifier
                .matchParentSize()
                .graphicsLayer { alpha = glow }
                .background(
                    Brush.radialGradient(
                        colors = listOf(Color(0x9989E3F3), Color(0x3089E3F3), Color.Transparent),
                    ),
                ),
        )
        Image(
            bitmap = bitmap,
            contentDescription = if (body.kind == null) "回到印象"
            else "${body.label} $count",
            modifier = Modifier
                .size(
                    width = with(density) { sizePx.toDp() },
                    height = with(density) { heightPxBody.toDp() },
                )
                .graphicsLayer {
                    scaleX = scale
                    scaleY = scale
                }
                .clickable(
                    interactionSource = remember { MutableInteractionSource() },
                    indication = null,
                    onClick = onClick,
                ),
        )
    }
    if (showLabel) {
        Box(
            modifier = Modifier.centeredBelow(
                xPx = cx,
                topPx = cy + heightPxBody / 2f + with(density) { 1.dp.toPx() },
                parentWidthPx = widthPx.roundToInt(),
                marginPx = with(density) { 4.dp.roundToPx() },
            ),
        ) {
            Text(
                text = if (body.kind == null) body.label else "${body.label} $count",
                fontSize = 12.sp,
                lineHeight = 16.sp,
                color = if (selected) CosmosColors.accent else Color(0xFFE7F0FF),
                style = TextStyle(shadow = Shadow(Color(0xE6000000), Offset(0f, 1.5f), 5f)),
                maxLines = 2,
                textAlign = TextAlign.Center,
                modifier = Modifier
                    .clip(RoundedCornerShape(4.dp))
                    .clickable(
                        interactionSource = remember { MutableInteractionSource() },
                        indication = null,
                        onClick = onClick,
                    )
                    .padding(horizontal = 3.dp, vertical = 1.dp),
            )
        }
    }
}

/** 星尘 + 两条细轨道 + 轨道光点：全部在这一个 Canvas 里画。 */
private fun DrawScope.drawCosmosBackdrop(
    widthPx: Float,
    heightPx: Float,
    density: Float,
    phase: Float,
    dust: List<DustStar>,
    staticScene: Boolean,
) {
    // 星尘：约 100 个微弱光点，静态画面时固定亮度
    dust.forEach { star ->
        val flicker = if (staticScene) 1f else (0.62f + 0.38f * sin(phase * 2f + star.twinkle))
        drawCircle(
            color = Color(0xFFDCEBFF),
            radius = star.radiusDp * density,
            center = Offset(star.x * widthPx, star.y * heightPx),
            alpha = (star.alpha * flicker).coerceIn(0f, 1f),
        )
    }

    val cx = widthPx * 0.50f
    val cy = heightPx * 0.46f
    val orbitColor = CosmosColors.accent
    val strokeWidth = 1f * density

    // 两条细轨道（椭圆，分别倾斜 -12° / +18°）
    rotate(degrees = -12f, pivot = Offset(cx, cy)) {
        drawOval(
            color = orbitColor.copy(alpha = 0.16f),
            topLeft = Offset(cx - widthPx * 0.43f, cy - heightPx * 0.31f),
            size = androidx.compose.ui.geometry.Size(widthPx * 0.86f, heightPx * 0.62f),
            style = Stroke(width = strokeWidth),
        )
    }
    rotate(degrees = 18f, pivot = Offset(cx, cy)) {
        drawOval(
            color = orbitColor.copy(alpha = 0.13f),
            topLeft = Offset(cx - widthPx * 0.35f, cy - heightPx * 0.26f),
            size = androidx.compose.ui.geometry.Size(widthPx * 0.70f, heightPx * 0.52f),
            style = Stroke(width = strokeWidth),
        )
    }

    fun orbitPoint(rx: Float, ry: Float, tiltDegrees: Float, angle: Float): Offset {
        val x = rx * cos(angle)
        val y = ry * sin(angle)
        val radians = Math.toRadians(tiltDegrees.toDouble())
        val c = cos(radians).toFloat()
        val s = sin(radians).toFloat()
        return Offset(cx + x * c - y * s, cy + x * s + y * c)
    }

    fun drawOrbitDot(rx: Float, ry: Float, tilt: Float, angle: Float, bright: Boolean) {
        val point = orbitPoint(rx, ry, tilt, angle)
        val coreRadius = (if (bright) 2.3f else 1.4f) * density
        drawCircle(color = orbitColor, radius = coreRadius * 3.4f, center = point, alpha = if (bright) 0.18f else 0.1f)
        drawCircle(color = orbitColor, radius = coreRadius, center = point, alpha = if (bright) 0.95f else 0.55f)
    }

    // 轨道 1：每圈约 60 秒（相位基准 80 秒）；轨道 2：每圈约 80 秒
    val firstOrbitRx = widthPx * 0.43f
    val firstOrbitRy = heightPx * 0.31f
    val secondOrbitRx = widthPx * 0.35f
    val secondOrbitRy = heightPx * 0.26f
    val angle1 = phase * (COSMOS_LOOP_SECONDS / 60.0).toFloat()
    val angle2 = phase
    drawOrbitDot(firstOrbitRx, firstOrbitRy, -12f, angle1, bright = true)
    drawOrbitDot(firstOrbitRx, firstOrbitRy, -12f, angle1 + (Math.PI * 0.86).toFloat(), bright = false)
    drawOrbitDot(secondOrbitRx, secondOrbitRy, 18f, angle2 + 1.9f, bright = true)
    drawOrbitDot(secondOrbitRx, secondOrbitRy, 18f, angle2 + 4.7f, bright = false)
}

/** 大字号模式下的两列文字入口（替代行星上的小标签）。 */
@Composable
private fun CosmosTextEntries(
    selectedKind: String?,
    counts: Map<String, Int>,
    onSelect: (String?) -> Unit,
) {
    val entries: List<Pair<String?, String>> = listOf(
        null to "印象",
        "profile" to "偏好与习惯",
        "task" to "跟进事项",
        "fact" to "事实与项目",
        "diary" to "鱼鱼日记",
    )
    Column(
        modifier = Modifier.padding(top = 12.dp),
        verticalArrangement = Arrangement.spacedBy(8.dp),
    ) {
        entries.chunked(2).forEach { row ->
            Row(
                horizontalArrangement = Arrangement.spacedBy(8.dp),
                modifier = Modifier.fillMaxWidth(),
            ) {
                row.forEach { (kind, label) ->
                    val selected = selectedKind == kind
                    val count = if (kind == null) 0 else (counts[kind] ?: 0)
                    val text = if (kind == null) label else "$label $count"
                    Surface(
                        onClick = { onSelect(kind) },
                        shape = RoundedCornerShape(10.dp),
                        color = if (selected) CosmosColors.accent.copy(alpha = 0.18f) else CosmosColors.chipBg,
                        border = BorderStroke(
                            1.dp,
                            if (selected) CosmosColors.accent else CosmosColors.chipBorder,
                        ),
                        modifier = Modifier.weight(1f),
                    ) {
                        Text(
                            text = text,
                            fontSize = 13.5.sp,
                            lineHeight = 19.sp,
                            color = if (selected) CosmosColors.accent else CosmosColors.ink,
                            textAlign = TextAlign.Center,
                            modifier = Modifier.padding(horizontal = 8.dp, vertical = 10.dp),
                        )
                    }
                }
                if (row.size == 1) Spacer(Modifier.weight(1f))
            }
        }
    }
}

@Composable
private fun CosmosCategoryHeader(title: String, count: Int) {
    Text(
        text = "$title · $count",
        fontSize = 17.sp,
        fontWeight = FontWeight.Bold,
        color = CosmosColors.ink,
        lineHeight = 24.sp,
    )
}

@Composable
private fun CosmosImpressions(impressions: List<CosmosRecord>, hasAnyRecord: Boolean) {
    Text(
        text = "关于你，我记得",
        fontSize = 15.sp,
        fontWeight = FontWeight.Bold,
        color = CosmosColors.ink,
    )
    if (impressions.isEmpty()) {
        Spacer(Modifier.height(10.dp))
        Text(
            text = if (hasAnyRecord) "还没有可写进印象的内容。去「我的记忆」确认或添加几条吧。"
            else "这里还空着。开启自动记忆、和鱼鱼多聊几次，这里会慢慢出现它眼中的你。",
            fontSize = 13.sp,
            lineHeight = 21.sp,
            color = CosmosColors.inkSoft,
        )
        return
    }
    Spacer(Modifier.height(10.dp))
    Column(verticalArrangement = Arrangement.spacedBy(14.dp)) {
        impressions.forEach { record ->
            Column(
                modifier = Modifier
                    .fillMaxWidth()
                    .drawLeftRule(if (record.inferred) CosmosColors.inferred else CosmosColors.accent)
                    .padding(start = 12.dp),
            ) {
                // 本人确认与推断用文字 + 不同边线双重区分
                if (record.inferred || record.basis == "confirmed") {
                    Text(
                        text = if (record.inferred) "鱼鱼推断，待确认" else "本人已确认",
                        fontSize = 11.5.sp,
                        lineHeight = 16.sp,
                        color = if (record.inferred) CosmosColors.inferred else CosmosColors.inkSoft,
                        modifier = Modifier.padding(bottom = 3.dp),
                    )
                }
                Text(
                    text = record.text,
                    fontSize = 17.sp,
                    lineHeight = 29.sp,
                    color = CosmosColors.ink,
                )
            }
        }
    }
}

/** 左侧 2dp 竖线（drawBehind 直接画，不生成 clip 图层）。 */
private fun Modifier.drawLeftRule(color: Color): Modifier =
    drawBehind {
        drawRect(
            color = color,
            topLeft = Offset.Zero,
            size = Size(width = 2.dp.toPx(), height = size.height),
        )
    }

@OptIn(ExperimentalLayoutApi::class)
@Composable
private fun CosmosTagChips(
    sources: List<Pair<String, CosmosRecord>>,
    selectedTag: String?,
    onTagClick: (String) -> Unit,
) {
    FlowRow(
        horizontalArrangement = Arrangement.spacedBy(8.dp),
        verticalArrangement = Arrangement.spacedBy(8.dp),
    ) {
        sources.forEach { (tag, _) ->
            val selected = selectedTag == tag
            Surface(
                onClick = { onTagClick(tag) },
                shape = RoundedCornerShape(999.dp),
                color = if (selected) CosmosColors.accent.copy(alpha = 0.2f) else CosmosColors.chipBg,
                border = BorderStroke(1.dp, if (selected) CosmosColors.accent else CosmosColors.chipBorder),
            ) {
                Text(
                    text = tag,
                    fontSize = 12.5.sp,
                    lineHeight = 17.sp,
                    color = if (selected) CosmosColors.accent else Color(0xFFD7ECF8),
                    modifier = Modifier.padding(horizontal = 13.dp, vertical = 8.dp),
                )
            }
        }
    }
}

/**
 * 记忆日历：星期一开头；只有有记录的日期才可点，选中反色，再点恢复全部。
 * 日期按北京时间，原有记忆没有日期，不进日历。
 */
@Composable
private fun CosmosCalendar(
    year: Int,
    month: Int,
    recordDays: Set<Long>,
    selectedDay: Long?,
    onPrevMonth: () -> Unit,
    onNextMonth: () -> Unit,
    onDayClick: (Long) -> Unit,
) {
    val firstDay = civilToDay(year, month, 1)
    val nextMonthFirst = if (month == 12) civilToDay(year + 1, 1, 1) else civilToDay(year, month + 1, 1)
    val daysInMonth = (nextMonthFirst - firstDay).toInt()
    val leading = weekdayMondayFirst(firstDay)
    val cellCount = ((leading + daysInMonth + 6) / 7) * 7

    Column(modifier = Modifier.fillMaxWidth()) {
        Row(verticalAlignment = Alignment.CenterVertically) {
            IconButton(onClick = onPrevMonth, modifier = Modifier.size(40.dp)) {
                Icon(
                    Icons.Rounded.KeyboardArrowLeft,
                    contentDescription = "上个月",
                    tint = CosmosColors.inkSoft,
                )
            }
            Text(
                text = "$year 年 $month 月",
                fontSize = 14.sp,
                fontWeight = FontWeight.Bold,
                color = CosmosColors.ink,
                textAlign = TextAlign.Center,
                style = TextStyle(fontFeatureSettings = "tnum"),
                modifier = Modifier.weight(1f),
            )
            IconButton(onClick = onNextMonth, modifier = Modifier.size(40.dp)) {
                Icon(
                    Icons.Rounded.KeyboardArrowRight,
                    contentDescription = "下个月",
                    tint = CosmosColors.inkSoft,
                )
            }
        }
        Spacer(Modifier.height(2.dp))
        Row(modifier = Modifier.fillMaxWidth()) {
            listOf("一", "二", "三", "四", "五", "六", "日").forEach { weekday ->
                Text(
                    text = weekday,
                    fontSize = 11.5.sp,
                    color = CosmosColors.calendarMuted,
                    textAlign = TextAlign.Center,
                    modifier = Modifier.weight(1f),
                )
            }
        }
        Spacer(Modifier.height(6.dp))
        val rows = cellCount / 7
        repeat(rows) { row ->
            Row(
                modifier = Modifier
                    .fillMaxWidth()
                    .padding(vertical = 3.dp),
            ) {
                repeat(7) { column ->
                    val cell = row * 7 + column
                    val dayOfMonth = cell - leading + 1
                    Box(
                        modifier = Modifier
                            .weight(1f)
                            .height(38.dp),
                        contentAlignment = Alignment.Center,
                    ) {
                        if (dayOfMonth in 1..daysInMonth) {
                            val dayNumber = firstDay + (dayOfMonth - 1)
                            val hasRecord = dayNumber in recordDays
                            val selected = selectedDay == dayNumber
                            val base = Modifier
                                .size(36.dp)
                                .clip(RoundedCornerShape(10.dp))
                            val clickable = if (hasRecord) {
                                Modifier.clickable(
                                    interactionSource = remember { MutableInteractionSource() },
                                    indication = null,
                                ) { onDayClick(dayNumber) }
                            } else {
                                Modifier
                            }
                            Box(
                                modifier = base
                                    .then(
                                        when {
                                            selected -> Modifier.background(CosmosColors.accent)
                                            hasRecord -> Modifier.background(CosmosColors.calendarRecordBg)
                                            else -> Modifier
                                        },
                                    )
                                    .then(clickable),
                                contentAlignment = Alignment.Center,
                            ) {
                                Text(
                                    text = dayOfMonth.toString(),
                                    fontSize = 13.sp,
                                    fontWeight = if (selected) FontWeight.Bold else FontWeight.Normal,
                                    color = when {
                                        selected -> Color(0xFF06121F)
                                        hasRecord -> Color(0xFFEAF5FF)
                                        else -> CosmosColors.calendarMuted.copy(alpha = 0.75f)
                                    },
                                    style = TextStyle(fontFeatureSettings = "tnum"),
                                )
                            }
                        }
                    }
                }
            }
        }
    }
}

@Composable
private fun CosmosTimeline(
    items: List<CosmosRecord>,
    selectedKind: String?,
    selectedDay: Long?,
    recordsExist: Boolean,
) {
    if (items.isEmpty()) {
        val message = when {
            !recordsExist -> "还没有记忆记录。开启自动记忆并多聊几次后再来看看。"
            selectedDay != null -> "这一天「${selectedKind?.let { cosmosKindLabel(it) } ?: "全部记录"}」没有内容，点上面「全部日期」恢复。"
            selectedKind != null -> "「${cosmosKindLabel(selectedKind)}」还空着。去「我的记忆」添加或开启自动记忆后再来看看。"
            else -> "还没有带日期的记录。原有记忆没有日期，不计入日历。"
        }
        Text(
            text = message,
            fontSize = 12.5.sp,
            lineHeight = 19.sp,
            color = CosmosColors.inkSoft,
        )
        return
    }
    Column(verticalArrangement = Arrangement.spacedBy(14.dp)) {
        items.forEach { record ->
            Column(
                modifier = Modifier
                    .fillMaxWidth()
                    .drawLeftRule(if (record.inferred) CosmosColors.inferred else CosmosColors.accent)
                    .padding(start = 12.dp),
            ) {
                val meta = buildList {
                    val day = record.day
                    if (day.isNotEmpty()) add(day)
                    add(cosmosKindLabel(record.kind))
                    add(cosmosBasisLabel(record))
                }.joinToString(" · ")
                Text(
                    text = meta,
                    fontSize = 11.5.sp,
                    lineHeight = 16.sp,
                    color = if (record.inferred) CosmosColors.inferred else CosmosColors.inkSoft,
                    modifier = Modifier.padding(bottom = 3.dp),
                )
                Text(
                    text = record.text,
                    fontSize = 15.sp,
                    lineHeight = 24.sp,
                    color = CosmosColors.ink,
                )
            }
        }
    }
}
