package com.agentdeck.app.ui

import android.widget.Toast
import androidx.activity.compose.BackHandler
import androidx.compose.foundation.BorderStroke
import androidx.compose.foundation.background
import androidx.compose.foundation.clickable
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.PaddingValues
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.Spacer
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.height
import androidx.compose.foundation.layout.heightIn
import androidx.compose.foundation.layout.navigationBarsPadding
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.size
import androidx.compose.foundation.layout.statusBarsPadding
import androidx.compose.foundation.layout.width
import androidx.compose.foundation.lazy.LazyColumn
import androidx.compose.foundation.lazy.items
import androidx.compose.foundation.rememberScrollState
import androidx.compose.foundation.shape.CircleShape
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.foundation.verticalScroll
import androidx.compose.material.icons.Icons
import androidx.compose.material.icons.automirrored.rounded.ArrowBack
import androidx.compose.material.icons.rounded.Close
import androidx.compose.material.icons.rounded.ErrorOutline
import androidx.compose.material.icons.rounded.KeyboardArrowRight
import androidx.compose.material.icons.rounded.Refresh
import androidx.compose.material.icons.rounded.Waves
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
import androidx.compose.runtime.mutableIntStateOf
import androidx.compose.runtime.mutableLongStateOf
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.rememberCoroutineScope
import androidx.compose.runtime.setValue
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.platform.LocalContext
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.text.style.TextOverflow
import androidx.compose.ui.unit.dp
import androidx.compose.ui.unit.sp
import androidx.compose.ui.window.Dialog
import androidx.lifecycle.Lifecycle
import androidx.lifecycle.LifecycleEventObserver
import androidx.lifecycle.compose.LocalLifecycleOwner
import com.agentdeck.app.DeckApp
import com.agentdeck.app.data.DeckException
import com.agentdeck.app.data.ShoalEvent
import com.agentdeck.app.data.ShoalItem
import com.agentdeck.app.ui.theme.DeckPalette
import kotlinx.coroutines.CancellationException
import kotlinx.coroutines.delay
import kotlinx.coroutines.isActive
import kotlinx.coroutines.launch
import java.text.SimpleDateFormat
import java.util.Date
import java.util.Locale
import java.util.TimeZone

/** 小鱼协作每页条数（服务端约定：历史新到旧，每次最多 20 条）。 */
internal const val SHOAL_PAGE_SIZE = 20

/** 轮询间隔：运行中可见页每 1–2 秒拉一次。 */
private const val SHOAL_POLL_MS = 1500L

/** 小鱼状态的中文文案（未知状态也不能显示成 JSON 或英文枚举）。 */
internal fun shoalStateLabel(state: String): String = when (state) {
    "running" -> "执行中"
    "waiting" -> "限流等待"
    "stopping" -> "停止中"
    "stopped" -> "已停止"
    "done" -> "已完成"
    "failed" -> "未完成"
    "interrupted" -> "服务重启中断"
    else -> "进行中"
}

internal fun shoalStateColor(state: String, palette: DeckPalette): Color = when (state) {
    "running", "stopping" -> palette.accent
    "waiting" -> Color(0xFFD9902F)
    "done" -> Color(0xFF3FA66B)
    "failed" -> Color(0xFFD9534F)
    else -> palette.inkSoft
}

/** 任务标题：服务端没给时用占位，不显示空行。 */
internal fun shoalItemTitle(item: ShoalItem): String = item.title.ifBlank { "小鱼任务" }

/** 卡片摘要：公开回复优先，没有就退回委派内容。 */
internal fun shoalPreview(item: ShoalItem): String {
    val reply = item.events.lastOrNull { it.role == "assistant" && it.text.isNotBlank() }?.text
    if (!reply.isNullOrBlank()) return reply.trim()
    return item.events.lastOrNull { it.role == "task" && it.text.isNotBlank() }?.text?.trim().orEmpty()
}

/** 某个事件块的标题：委派 / 工具名 / 公开回复。 */
internal fun shoalEventRoleLabel(event: ShoalEvent): String = when (event.role) {
    "task" -> "委派"
    "tool" -> if (event.name.isBlank()) "工具" else "工具 · ${event.name}"
    "assistant" -> "公开回复"
    else -> if (event.name.isNotBlank()) event.name else "记录"
}

/** Unix 秒 → 北京时间 `MM-dd HH:mm`；未知返回空串。 */
internal fun formatShoalTime(seconds: Long): String {
    if (seconds <= 0L) return ""
    return runCatching {
        val format = SimpleDateFormat("MM-dd HH:mm", Locale.CHINA)
        format.timeZone = TimeZone.getTimeZone("Asia/Shanghai")
        format.format(Date(seconds * 1000L))
    }.getOrDefault("")
}

/** 翻页游标：取这一页最后一条的 cursor（不能用时间或 slot 代替）。 */
internal fun shoalNextBefore(page: List<ShoalItem>): Long? {
    val last = page.lastOrNull()?.cursor ?: 0L
    return if (page.size >= SHOAL_PAGE_SIZE && last > 0L) last else null
}

/**
 * 把最新一页（新到旧）合进已加载的多页列表：更新已有项状态、把新出现的小鱼补到最前，
 * 保留已翻出来的更早分页。按 id 匹配（同一会话内唯一）。
 */
internal fun mergeShoalPages(current: List<ShoalItem>, firstPage: List<ShoalItem>): List<ShoalItem> {
    val freshById = firstPage.associateBy { it.id }
    val existingIds = current.mapTo(HashSet()) { it.id }
    val added = firstPage.filter { it.id !in existingIds }
    val updated = current.map { freshById[it.id] ?: it }
    return added + updated
}

/**
 * 聊天消息里的「小鱼协作」卡：同一批（session + batch）一张。
 *
 * - 收到开始事件立即出现；开始事件可能早于第一条任务入库，空列表时稍后重查；
 * - 任务运行中每 1.5 秒拉一次，全部到终态就停；结束事件到来后再刷新一次；
 * - 切后台停止请求，回前台继续；点一行打开详情（委派 / 工具活动 / 公开回复，可单独停止）；
 * - 列表为空且已结束：这次没有派出（例如并发已满）；读取失败只手动重试，不自动重发聊天。
 */
@Composable
fun ShoalCard(block: Block.Shoal, palette: DeckPalette) {
    val api = DeckApp.instance.api
    val lifecycleOwner = LocalLifecycleOwner.current
    var items by remember(block.sessionId, block.batch) { mutableStateOf<List<ShoalItem>?>(null) }
    var error by remember(block.sessionId, block.batch) { mutableStateOf<String?>(null) }
    var loading by remember(block.sessionId, block.batch) { mutableStateOf(true) }
    var retryToken by remember(block.sessionId, block.batch) { mutableIntStateOf(0) }
    var foreground by remember { mutableStateOf(lifecycleOwner.lifecycle.currentState.isAtLeast(Lifecycle.State.STARTED)) }
    var detailId by remember(block.sessionId, block.batch) { mutableStateOf<String?>(null) }

    DisposableEffect(lifecycleOwner) {
        val observer = LifecycleEventObserver { _, event ->
            when (event) {
                Lifecycle.Event.ON_START -> foreground = true
                Lifecycle.Event.ON_STOP -> foreground = false
                else -> Unit
            }
        }
        lifecycleOwner.lifecycle.addObserver(observer)
        onDispose { lifecycleOwner.lifecycle.removeObserver(observer) }
    }

    LaunchedEffect(block.sessionId, block.batch, block.finished, foreground, retryToken) {
        if (!foreground) return@LaunchedEffect
        if (items == null) loading = true
        error = null
        var emptyPolls = 0
        var idlePolls = 0
        while (isActive) {
            val fresh = try {
                api.shoal(block.sessionId, batch = block.batch)
            } catch (cancel: CancellationException) {
                throw cancel
            } catch (e: DeckException) {
                if (e.code == 401) return@LaunchedEffect
                error = when (e.code) {
                    404 -> "这轮小鱼记录已不存在或无权访问"
                    else -> e.message.orEmpty().ifBlank { "小鱼协作加载失败（${e.code}）" }
                }
                loading = false
                break
            } catch (_: Exception) {
                error = "小鱼协作加载失败：网络异常"
                loading = false
                break
            }
            items = fresh
            loading = false
            error = null
            if (fresh.any { it.active }) {
                // 运行中：1.5 秒后继续拉，直到全部到终态
                emptyPolls = 0
                idlePolls = 0
                delay(SHOAL_POLL_MS)
                continue
            }
            if (block.finished) {
                // 已收到结束事件：这次刷新就是最后一次（空列表表示没派出）
                break
            }
            if (fresh.isEmpty()) {
                // 开始事件早于第一条任务入库：稍后重查几次；仍为空就先停，等结束事件或手动刷新
                emptyPolls++
                if (emptyPolls >= 8) break
                delay(700L)
            } else {
                // 任务已到终态但结束事件还没到：再确认几次，避免提前收尾
                idlePolls++
                if (idlePolls >= 3) break
                delay(SHOAL_POLL_MS)
            }
        }
    }

    val list = items.orEmpty()
    val runningCount = list.count { it.active }
    val summary = when {
        error != null -> "读取失败"
        loading && items == null -> "准备中…"
        list.isEmpty() -> if (block.finished) "未派出" else "准备中…"
        runningCount > 0 -> "运行中 $runningCount/${list.size}"
        else -> "共 ${list.size} 条"
    }

    Surface(
        shape = RoundedCornerShape(12.dp),
        color = palette.softFill,
        border = BorderStroke(1.dp, palette.line),
        modifier = Modifier
            .fillMaxWidth()
            .padding(top = 6.dp, bottom = 2.dp),
    ) {
        Column(modifier = Modifier.padding(horizontal = 10.dp, vertical = 8.dp)) {
            Row(verticalAlignment = Alignment.CenterVertically) {
                Icon(
                    Icons.Rounded.Waves,
                    contentDescription = null,
                    tint = palette.accent,
                    modifier = Modifier.size(16.dp),
                )
                Spacer(Modifier.width(5.dp))
                Text(
                    text = "小鱼协作",
                    fontSize = 13.sp,
                    fontWeight = FontWeight.Medium,
                    color = palette.ink,
                    modifier = Modifier.weight(1f),
                )
                Text(text = summary, fontSize = 11.5.sp, color = palette.inkSoft)
            }
            Spacer(Modifier.height(4.dp))

            when {
                error != null -> Column {
                    Text(
                        text = error.orEmpty(),
                        fontSize = 12.sp,
                        color = Color(0xFFD9534F),
                        lineHeight = 17.sp,
                    )
                    TextButton(
                        onClick = { retryToken++ },
                        contentPadding = PaddingValues(horizontal = 4.dp, vertical = 0.dp),
                    ) { Text("重试", fontSize = 12.sp, color = palette.accent) }
                }

                loading && items == null -> Row(verticalAlignment = Alignment.CenterVertically) {
                    CircularProgressIndicator(
                        modifier = Modifier.size(13.dp),
                        strokeWidth = 1.6.dp,
                        color = palette.accent,
                    )
                    Spacer(Modifier.width(6.dp))
                    Text("小鱼准备中…", fontSize = 12.sp, color = palette.inkSoft)
                }

                list.isEmpty() -> Row(verticalAlignment = Alignment.CenterVertically) {
                    Text(
                        text = if (block.finished) "这次没有派出小鱼（可能并发已满）" else "等待小鱼开工…",
                        fontSize = 12.sp,
                        color = palette.inkSoft,
                        modifier = Modifier.weight(1f),
                    )
                    TextButton(
                        onClick = { retryToken++ },
                        contentPadding = PaddingValues(horizontal = 4.dp, vertical = 0.dp),
                    ) { Text("刷新", fontSize = 12.sp, color = palette.accent) }
                }

                else -> Column(verticalArrangement = Arrangement.spacedBy(1.dp)) {
                    list.forEach { item ->
                        ShoalRow(
                            item = item,
                            palette = palette,
                            onClick = { detailId = item.id },
                        )
                    }
                }
            }
        }
    }

    val selectedId = detailId
    LaunchedEffect(selectedId, items) {
        if (selectedId != null && items != null && items.orEmpty().none { it.id == selectedId }) {
            detailId = null
        }
    }
    if (selectedId != null) {
        val selected = list.firstOrNull { it.id == selectedId }
        if (selected != null) {
            ShoalDetailDialog(
                sessionId = block.sessionId,
                itemId = selectedId,
                initial = selected,
                liveItem = selected,
                pollSelf = false,
                palette = palette,
                onDismiss = { detailId = null },
            )
        }
    }
}

@Composable
private fun ShoalRow(item: ShoalItem, palette: DeckPalette, onClick: () -> Unit) {
    Row(
        verticalAlignment = Alignment.CenterVertically,
        modifier = Modifier
            .fillMaxWidth()
            .clickable(onClick = onClick)
            .padding(vertical = 6.dp, horizontal = 2.dp),
    ) {
        Box(
            modifier = Modifier
                .size(22.dp)
                .background(palette.activeFill, CircleShape),
            contentAlignment = Alignment.Center,
        ) {
            Text(
                text = (if (item.slot > 0) item.slot else 1).toString(),
                fontSize = 11.sp,
                fontWeight = FontWeight.Medium,
                color = palette.activeText,
            )
        }
        Spacer(Modifier.width(8.dp))
        Column(modifier = Modifier.weight(1f)) {
            Row(verticalAlignment = Alignment.CenterVertically) {
                Text(
                    text = shoalItemTitle(item),
                    fontSize = 13.sp,
                    fontWeight = FontWeight.Medium,
                    color = palette.ink,
                    maxLines = 1,
                    overflow = TextOverflow.Ellipsis,
                    modifier = Modifier.weight(1f, fill = false),
                )
                Spacer(Modifier.width(6.dp))
                Text(
                    text = shoalStateLabel(item.state),
                    fontSize = 11.sp,
                    color = shoalStateColor(item.state, palette),
                )
            }
            val preview = shoalPreview(item)
            if (preview.isNotEmpty()) {
                Text(
                    text = preview,
                    fontSize = 11.5.sp,
                    lineHeight = 16.sp,
                    color = palette.inkSoft,
                    maxLines = 2,
                    overflow = TextOverflow.Ellipsis,
                )
            }
        }
        Icon(
            Icons.Rounded.KeyboardArrowRight,
            contentDescription = "查看这条小鱼",
            tint = palette.inkSoft.copy(alpha = 0.7f),
            modifier = Modifier.size(18.dp),
        )
    }
}

/**
 * 一条小鱼的详情：委派、工具活动与公开回复（纯文本，不解析外链/HTML）。
 *
 * [pollSelf] 为 true（协作记录页打开）时自己每 1.5 秒刷新直到终态；从聊天卡片打开时
 * 直接跟随卡片的轮询结果（[liveItem]），不重复请求。
 */
@Composable
internal fun ShoalDetailDialog(
    sessionId: String,
    itemId: String,
    initial: ShoalItem,
    liveItem: ShoalItem?,
    pollSelf: Boolean,
    palette: DeckPalette,
    onDismiss: () -> Unit,
) {
    val api = DeckApp.instance.api
    val scope = rememberCoroutineScope()
    val lifecycleOwner = LocalLifecycleOwner.current
    var item by remember(itemId) { mutableStateOf(liveItem ?: initial) }
    var foreground by remember { mutableStateOf(lifecycleOwner.lifecycle.currentState.isAtLeast(Lifecycle.State.STARTED)) }
    var loadError by remember(itemId) { mutableStateOf<String?>(null) }
    var retryToken by remember(itemId) { mutableIntStateOf(0) }
    var stopping by remember(itemId) { mutableStateOf(false) }
    var stopNotice by remember(itemId) { mutableStateOf<String?>(null) }
    var stopError by remember(itemId) { mutableStateOf<String?>(null) }

    LaunchedEffect(liveItem) {
        if (liveItem != null && liveItem.id == itemId) item = liveItem
    }

    DisposableEffect(lifecycleOwner) {
        val observer = LifecycleEventObserver { _, event ->
            when (event) {
                Lifecycle.Event.ON_START -> foreground = true
                Lifecycle.Event.ON_STOP -> foreground = false
                else -> Unit
            }
        }
        lifecycleOwner.lifecycle.addObserver(observer)
        onDispose { lifecycleOwner.lifecycle.removeObserver(observer) }
    }

    suspend fun refreshOnce() {
        try {
            val list = api.shoal(sessionId, batch = item.batch.ifBlank { null })
            val found = list.firstOrNull { it.id == itemId }
            if (found != null) {
                item = found
                loadError = null
            } else if (item.batch.isNotBlank()) {
                // 按批次没找到：再按会话历史找一次（可能在别的批次或已滚出当前页）
                val fallback = api.shoal(sessionId).firstOrNull { it.id == itemId }
                if (fallback != null) {
                    item = fallback
                    loadError = null
                }
            }
        } catch (cancel: CancellationException) {
            throw cancel
        } catch (e: DeckException) {
            if (e.code == 401) return
            loadError = if (e.code == 404) "这条小鱼记录已不存在或无权访问"
            else e.message.orEmpty().ifBlank { "刷新失败（${e.code}）" }
        } catch (_: Exception) {
            loadError = "刷新失败：网络异常"
        }
    }

    // 记录页打开的详情自己轮询；运行中或停止中每 1.5 秒一次，到终态 / 切后台 / 关闭就停
    LaunchedEffect(itemId, pollSelf, foreground, item.active) {
        if (!pollSelf || !foreground || !item.active) return@LaunchedEffect
        while (isActive) {
            refreshOnce()
            if (loadError != null) break   // 失败不自动重试，等用户点「重试」
            if (!item.active) break
            delay(SHOAL_POLL_MS)
        }
    }

    // 手动刷新（终态条目也能点刷新 / 重试）
    LaunchedEffect(retryToken) {
        if (retryToken > 0) refreshOnce()
    }

    fun requestStop() {
        if (stopping) return
        stopping = true
        stopNotice = null
        stopError = null
        scope.launch {
            try {
                val accepted = api.stopShoal(sessionId, itemId)
                stopNotice = if (accepted) "已请求停止，等它收尾（已发出的请求可能要等返回）"
                else "停止请求返回已结束，正在刷新…"
                // 立即刷新一次，让状态尽快反映；卡片模式由卡片自己的轮询更新
                refreshOnce()
            } catch (cancel: CancellationException) {
                throw cancel
            } catch (e: DeckException) {
                if (e.code == 401) {
                    stopping = false
                    return@launch
                }
                stopError = when (e.code) {
                    404 -> "这条小鱼不存在或无权停止，已刷新"
                    400 -> "停止请求无效（缺少操作头）"
                    else -> e.message.orEmpty().ifBlank { "停止失败（${e.code}）" }
                }
                if (e.code == 404) refreshOnce()
            } catch (_: Exception) {
                stopError = "停止失败：网络异常，请稍后再试"
            }
            stopping = false
        }
    }

    Dialog(onDismissRequest = onDismiss) {
        Surface(
            shape = RoundedCornerShape(16.dp),
            color = palette.bubble,
            border = BorderStroke(1.dp, palette.line),
            modifier = Modifier
                .fillMaxWidth()
                .heightIn(max = 600.dp),
        ) {
            Column(modifier = Modifier.padding(start = 16.dp, end = 8.dp, top = 12.dp, bottom = 10.dp)) {
                Row(verticalAlignment = Alignment.CenterVertically) {
                    Icon(
                        Icons.Rounded.Waves,
                        contentDescription = null,
                        tint = palette.accent,
                        modifier = Modifier.size(18.dp),
                    )
                    Spacer(Modifier.width(6.dp))
                    Column(modifier = Modifier.weight(1f)) {
                        Text(
                            text = shoalItemTitle(item),
                            fontSize = 15.5.sp,
                            fontWeight = FontWeight.Bold,
                            color = palette.ink,
                            lineHeight = 21.sp,
                        )
                        val time = formatShoalTime(item.created)
                        Text(
                            text = buildString {
                                if (item.slot > 0) append("第 ${item.slot} 号小鱼")
                                if (time.isNotEmpty()) {
                                    if (isNotEmpty()) append(" · ")
                                    append(time)
                                }
                                if (isEmpty()) append("查看详情")
                            },
                            fontSize = 11.5.sp,
                            color = palette.inkSoft,
                        )
                    }
                    IconButton(onClick = onDismiss, modifier = Modifier.size(44.dp)) {
                        Icon(
                            Icons.Rounded.Close,
                            contentDescription = "关闭",
                            tint = palette.inkSoft,
                            modifier = Modifier.size(20.dp),
                        )
                    }
                }

                Spacer(Modifier.height(4.dp))
                Row(
                    verticalAlignment = Alignment.CenterVertically,
                    modifier = Modifier.padding(end = 8.dp),
                ) {
                    Surface(
                        shape = RoundedCornerShape(999.dp),
                        color = shoalStateColor(item.state, palette).copy(alpha = 0.14f),
                    ) {
                        Text(
                            text = shoalStateLabel(item.state),
                            fontSize = 11.5.sp,
                            color = shoalStateColor(item.state, palette),
                            modifier = Modifier.padding(horizontal = 8.dp, vertical = 3.dp),
                        )
                    }
                    Spacer(Modifier.weight(1f))
                    if (item.active && item.state != "stopping") {
                        TextButton(
                            onClick = { requestStop() },
                            enabled = !stopping,
                            contentPadding = PaddingValues(horizontal = 8.dp, vertical = 2.dp),
                        ) {
                            Text(
                                text = if (stopping) "正在停止…" else "停止这条小鱼",
                                fontSize = 12.5.sp,
                                color = Color(0xFFD9534F),
                            )
                        }
                    } else if (item.state == "stopping" || (stopping && item.active)) {
                        Text("停止中…", fontSize = 12.sp, color = palette.inkSoft)
                    } else if (!item.active) {
                        TextButton(
                            onClick = { retryToken++ },
                            contentPadding = PaddingValues(horizontal = 8.dp, vertical = 2.dp),
                        ) { Text("刷新", fontSize = 12.5.sp, color = palette.accent) }
                    }
                }

                stopNotice?.let { message ->
                    Text(
                        text = message,
                        fontSize = 12.sp,
                        lineHeight = 17.sp,
                        color = palette.inkSoft,
                        modifier = Modifier.padding(end = 8.dp, top = 2.dp, bottom = 2.dp),
                    )
                }
                stopError?.let { message ->
                    Text(
                        text = message,
                        fontSize = 12.sp,
                        lineHeight = 17.sp,
                        color = Color(0xFFD9534F),
                        modifier = Modifier.padding(end = 8.dp, top = 2.dp, bottom = 2.dp),
                    )
                }

                Spacer(Modifier.height(6.dp))
                Column(
                    modifier = Modifier
                        .weight(1f, fill = false)
                        .verticalScroll(rememberScrollState())
                        .padding(end = 8.dp),
                    verticalArrangement = Arrangement.spacedBy(8.dp),
                ) {
                    if (loadError != null) {
                        Row(verticalAlignment = Alignment.CenterVertically) {
                            Icon(
                                Icons.Rounded.ErrorOutline,
                                contentDescription = null,
                                tint = Color(0xFFD9534F),
                                modifier = Modifier.size(15.dp),
                            )
                            Spacer(Modifier.width(5.dp))
                            Text(
                                text = loadError.orEmpty(),
                                fontSize = 12.sp,
                                color = Color(0xFFD9534F),
                                modifier = Modifier.weight(1f),
                            )
                            TextButton(
                                onClick = { retryToken++ },
                                contentPadding = PaddingValues(horizontal = 4.dp, vertical = 0.dp),
                            ) { Text("重试", fontSize = 12.sp, color = palette.accent) }
                        }
                    }
                    if (item.events.isEmpty()) {
                        Text(
                            text = if (item.active) "正在准备这条小鱼的委派内容…" else "这条小鱼没有留下公开内容",
                            fontSize = 12.5.sp,
                            color = palette.inkSoft,
                        )
                    } else {
                        item.events.forEach { event ->
                            Column {
                                Text(
                                    text = shoalEventRoleLabel(event),
                                    fontSize = 11.5.sp,
                                    fontWeight = FontWeight.Medium,
                                    color = palette.activeText,
                                )
                                if (event.text.isNotBlank()) {
                                    Spacer(Modifier.height(2.dp))
                                    Text(
                                        text = event.text,
                                        fontSize = 13.5.sp,
                                        lineHeight = 20.sp,
                                        color = palette.ink,
                                    )
                                }
                            }
                        }
                    }
                }

                Row(
                    horizontalArrangement = Arrangement.End,
                    modifier = Modifier
                        .fillMaxWidth()
                        .padding(top = 4.dp, end = 8.dp),
                ) {
                    TextButton(onClick = onDismiss) { Text("关闭", color = palette.accent) }
                }
            }
        }
    }
}

/**
 * 侧边栏「更多 → 小鱼协作记录」：当前主会话以往的小鱼任务。
 *
 * 只读历史 + 查看详情 + 查看中停止仍在跑的小鱼；不把小鱼列为聊天，也不能给它们发消息。
 * 运行中的条目在页内每 1.5 秒刷新状态；切后台清空，回前台重拉；删除主会话由服务端一并删除。
 */
@Composable
fun ShoalRecordScreen(
    palette: DeckPalette,
    sessionId: String?,
    sessionTitle: String,
    onBack: () -> Unit,
) {
    val api = DeckApp.instance.api
    val context = LocalContext.current
    val lifecycleOwner = LocalLifecycleOwner.current
    val scope = rememberCoroutineScope()

    var items by remember { mutableStateOf<List<ShoalItem>>(emptyList()) }
    var loading by remember { mutableStateOf(true) }
    var error by remember { mutableStateOf<String?>(null) }
    var loadingMore by remember { mutableStateOf(false) }
    var moreError by remember { mutableStateOf<String?>(null) }
    var nextBefore by remember { mutableStateOf<Long?>(null) }
    var detail by remember { mutableStateOf<ShoalItem?>(null) }
    var foreground by remember { mutableStateOf(lifecycleOwner.lifecycle.currentState.isAtLeast(Lifecycle.State.STARTED)) }
    var epoch by remember { mutableIntStateOf(0) }
    var reloadOnResume by remember { mutableStateOf(false) }
    var reloadToken by remember { mutableIntStateOf(0) }
    var alive by remember { mutableStateOf(true) }
    DisposableEffect(Unit) { onDispose { alive = false } }

    fun toast(text: String) = Toast.makeText(context, text, Toast.LENGTH_SHORT).show()

    fun clearLocal() {
        epoch += 1
        items = emptyList()
        loading = false
        error = null
        loadingMore = false
        moreError = null
        nextBefore = null
        detail = null
    }

    suspend fun loadFirst(silent: Boolean = false) {
        val target = sessionId ?: return
        val myEpoch = epoch
        if (!silent) loading = true
        error = null
        try {
            val page = api.shoal(target)
            if (!alive || myEpoch != epoch) return
            items = page
            nextBefore = shoalNextBefore(page)
            loading = false
        } catch (cancel: CancellationException) {
            throw cancel
        } catch (e: DeckException) {
            if (!alive || myEpoch != epoch) return
            if (e.code == 401) {
                clearLocal()
                return
            }
            error = e.message.orEmpty().ifBlank { "加载失败（${e.code}）" }
            loading = false
        } catch (_: Exception) {
            if (!alive || myEpoch != epoch) return
            error = "网络异常，请稍后重试"
            loading = false
        }
    }

    fun loadMore() {
        val target = sessionId ?: return
        val before = nextBefore ?: return
        if (loadingMore || loading) return
        val myEpoch = epoch
        loadingMore = true
        moreError = null
        scope.launch {
            try {
                val page = api.shoal(target, before = before)
                if (!alive || myEpoch != epoch) return@launch
                val known = items.mapTo(HashSet()) { it.id }
                items = items + page.filter { it.id !in known }
                nextBefore = shoalNextBefore(page)
                loadingMore = false
            } catch (cancel: CancellationException) {
                throw cancel
            } catch (e: DeckException) {
                if (!alive || myEpoch != epoch) return@launch
                if (e.code == 401) {
                    clearLocal()
                    return@launch
                }
                moreError = e.message.orEmpty().ifBlank { "加载更早失败（${e.code}）" }
                loadingMore = false
            } catch (_: Exception) {
                if (!alive || myEpoch != epoch) return@launch
                moreError = "加载更早失败：网络异常"
                loadingMore = false
            }
        }
    }

    // 首次进入 / 手动刷新
    LaunchedEffect(sessionId, reloadToken) {
        if (sessionId == null) {
            loading = false
            items = emptyList()
            return@LaunchedEffect
        }
        loading = true
        loadFirst()
    }

    // 切后台清空本页状态；回前台重新拉
    DisposableEffect(lifecycleOwner) {
        val observer = LifecycleEventObserver { _, event ->
            when (event) {
                Lifecycle.Event.ON_STOP -> {
                    foreground = false
                    clearLocal()
                    reloadOnResume = true
                }
                Lifecycle.Event.ON_START -> {
                    foreground = true
                    if (reloadOnResume) {
                        reloadOnResume = false
                        reloadToken += 1
                    }
                }
                else -> Unit
            }
        }
        lifecycleOwner.lifecycle.addObserver(observer)
        onDispose { lifecycleOwner.lifecycle.removeObserver(observer) }
    }

    // 列表里有运行中的小鱼：每 1.5 秒刷新最新一页，更新已有项状态、补上刚出现的小鱼；失败即停
    val anyActive = items.any { it.active }
    LaunchedEffect(anyActive, foreground, sessionId, detail != null) {
        val target = sessionId ?: return@LaunchedEffect
        if (!anyActive || !foreground || detail != null) return@LaunchedEffect
        while (isActive) {
            delay(SHOAL_POLL_MS)
            val myEpoch = epoch
            val fresh = try {
                api.shoal(target)
            } catch (cancel: CancellationException) {
                throw cancel
            } catch (e: DeckException) {
                if (e.code == 401) return@LaunchedEffect
                break
            } catch (_: Exception) {
                break
            }
            if (!alive || myEpoch != epoch) return@LaunchedEffect
            items = mergeShoalPages(items, fresh)
            if (items.none { it.active }) break
        }
    }

    androidx.activity.compose.BackHandler { onBack() }

    Column(
        modifier = Modifier
            .fillMaxSize()
            .background(palette.bg)
            .statusBarsPadding()
            .navigationBarsPadding(),
    ) {
        Row(
            verticalAlignment = Alignment.CenterVertically,
            modifier = Modifier
                .fillMaxWidth()
                .background(palette.pinkPale.copy(alpha = 0.55f))
                .padding(start = 4.dp, end = 8.dp, top = 4.dp, bottom = 6.dp),
        ) {
            IconButton(onClick = onBack) {
                Icon(
                    Icons.AutoMirrored.Rounded.ArrowBack,
                    contentDescription = "返回",
                    tint = palette.ink,
                )
            }
            Column(modifier = Modifier.weight(1f)) {
                Text(
                    text = "小鱼协作记录",
                    fontSize = 17.sp,
                    fontWeight = FontWeight.Bold,
                    color = palette.ink,
                )
                Text(
                    text = if (sessionId == null) "还没有会话"
                    else "当前会话" + if (sessionTitle.isNotBlank()) " · $sessionTitle" else "",
                    fontSize = 11.5.sp,
                    color = palette.inkSoft,
                    maxLines = 1,
                    overflow = TextOverflow.Ellipsis,
                )
            }
            IconButton(
                onClick = { reloadToken += 1 },
                enabled = !loading,
            ) {
                Icon(
                    Icons.Rounded.Refresh,
                    contentDescription = "刷新",
                    tint = palette.inkSoft,
                )
            }
        }

        Text(
            text = "仅供查看：小鱼不是普通聊天，不能继续向它们发消息；删除主会话时这些记录会一起删除。",
            fontSize = 11.5.sp,
            lineHeight = 17.sp,
            color = palette.inkSoft,
            modifier = Modifier.padding(horizontal = 16.dp, vertical = 8.dp),
        )

        when {
            sessionId == null -> Box(
                modifier = Modifier
                    .fillMaxSize()
                    .padding(24.dp),
                contentAlignment = Alignment.Center,
            ) {
                Text("还没有会话，聊一句之后再来看看小鱼协作记录", fontSize = 13.sp, color = palette.inkSoft)
            }

            loading && items.isEmpty() -> Box(
                modifier = Modifier.fillMaxSize(),
                contentAlignment = Alignment.Center,
            ) { CircularProgressIndicator(color = palette.accent) }

            error != null && items.isEmpty() -> Column(
                modifier = Modifier
                    .fillMaxWidth()
                    .padding(24.dp),
                horizontalAlignment = Alignment.CenterHorizontally,
            ) {
                Text(error.orEmpty(), fontSize = 13.sp, color = Color(0xFFD9534F), lineHeight = 19.sp)
                Spacer(Modifier.height(8.dp))
                TextButton(onClick = { reloadToken += 1 }) {
                    Text("重试", color = palette.accent)
                }
            }

            items.isEmpty() -> Box(
                modifier = Modifier
                    .fillMaxSize()
                    .padding(24.dp),
                contentAlignment = Alignment.Center,
            ) {
                Text("当前会话还没有小鱼协作记录", fontSize = 13.sp, color = palette.inkSoft)
            }

            else -> LazyColumn(
                modifier = Modifier.fillMaxSize(),
                contentPadding = PaddingValues(start = 14.dp, end = 14.dp, top = 2.dp, bottom = 20.dp),
                verticalArrangement = Arrangement.spacedBy(8.dp),
            ) {
                items(items = items, key = { it.id }) { item ->
                    ShoalRecordCard(item = item, palette = palette, onClick = { detail = item })
                }
                item(key = "footer") {
                    Column(
                        horizontalAlignment = Alignment.CenterHorizontally,
                        modifier = Modifier
                            .fillMaxWidth()
                            .padding(top = 4.dp),
                    ) {
                        if (moreError != null) {
                            Text(
                                text = moreError.orEmpty(),
                                fontSize = 12.sp,
                                color = Color(0xFFD9534F),
                            )
                            Spacer(Modifier.height(4.dp))
                        }
                        if (nextBefore != null) {
                            if (loadingMore) {
                                CircularProgressIndicator(
                                    modifier = Modifier.size(18.dp),
                                    strokeWidth = 2.dp,
                                    color = palette.accent,
                                )
                            } else {
                                TextButton(onClick = { loadMore() }) {
                                    Text(if (moreError != null) "重试加载更早" else "加载更早的小鱼记录", color = palette.accent)
                                }
                            }
                        } else if (error != null) {
                            Text(error.orEmpty(), fontSize = 12.sp, color = Color(0xFFD9534F))
                        } else {
                            Text("没有更多记录了", fontSize = 11.5.sp, color = palette.inkSoft)
                        }
                    }
                }
            }
        }
    }

    detail?.let { open ->
        // 详情跟随列表里的最新状态；自己轮询直到终态
        val live = items.firstOrNull { it.id == open.id } ?: open
        ShoalDetailDialog(
            sessionId = sessionId.orEmpty(),
            itemId = open.id,
            initial = live,
            liveItem = null,
            pollSelf = true,
            palette = palette,
            onDismiss = { detail = null },
        )
    }
}

@Composable
private fun ShoalRecordCard(item: ShoalItem, palette: DeckPalette, onClick: () -> Unit) {
    Surface(
        onClick = onClick,
        shape = RoundedCornerShape(12.dp),
        color = palette.bubble,
        border = BorderStroke(1.dp, palette.line),
        modifier = Modifier.fillMaxWidth(),
    ) {
        Column(modifier = Modifier.padding(horizontal = 12.dp, vertical = 10.dp)) {
            Row(verticalAlignment = Alignment.CenterVertically) {
                Box(
                    modifier = Modifier
                        .size(22.dp)
                        .background(palette.activeFill, CircleShape),
                    contentAlignment = Alignment.Center,
                ) {
                    Text(
                        text = (if (item.slot > 0) item.slot else 1).toString(),
                        fontSize = 11.sp,
                        fontWeight = FontWeight.Medium,
                        color = palette.activeText,
                    )
                }
                Spacer(Modifier.width(8.dp))
                Text(
                    text = shoalItemTitle(item),
                    fontSize = 13.5.sp,
                    fontWeight = FontWeight.Medium,
                    color = palette.ink,
                    maxLines = 1,
                    overflow = TextOverflow.Ellipsis,
                    modifier = Modifier.weight(1f),
                )
                Spacer(Modifier.width(6.dp))
                Text(
                    text = shoalStateLabel(item.state),
                    fontSize = 11.5.sp,
                    color = shoalStateColor(item.state, palette),
                )
            }
            val preview = shoalPreview(item)
            if (preview.isNotEmpty()) {
                Spacer(Modifier.height(4.dp))
                Text(
                    text = preview,
                    fontSize = 12.5.sp,
                    lineHeight = 18.sp,
                    color = palette.inkSoft,
                    maxLines = 2,
                    overflow = TextOverflow.Ellipsis,
                )
            }
            val time = formatShoalTime(item.created)
            if (time.isNotEmpty()) {
                Spacer(Modifier.height(4.dp))
                Text(text = time, fontSize = 11.sp, color = palette.inkSoft.copy(alpha = 0.85f))
            }
        }
    }
}
