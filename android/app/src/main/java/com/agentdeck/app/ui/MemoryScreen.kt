package com.agentdeck.app.ui

import android.widget.Toast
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
import androidx.compose.foundation.layout.navigationBarsPadding
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.size
import androidx.compose.foundation.layout.statusBarsPadding
import androidx.compose.foundation.layout.width
import androidx.compose.foundation.lazy.LazyColumn
import androidx.compose.foundation.lazy.items
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.material.icons.Icons
import androidx.compose.material.icons.automirrored.rounded.ArrowBack
import androidx.compose.material.icons.rounded.ErrorOutline
import androidx.compose.material.icons.rounded.Refresh
import androidx.compose.material3.AlertDialog
import androidx.compose.material3.CircularProgressIndicator
import androidx.compose.material3.Icon
import androidx.compose.material3.IconButton
import androidx.compose.material3.OutlinedTextField
import androidx.compose.material3.OutlinedTextFieldDefaults
import androidx.compose.material3.Surface
import androidx.compose.material3.Switch
import androidx.compose.material3.SwitchDefaults
import androidx.compose.material3.Text
import androidx.compose.material3.TextButton
import androidx.compose.runtime.Composable
import androidx.compose.runtime.DisposableEffect
import androidx.compose.runtime.LaunchedEffect
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.rememberCoroutineScope
import androidx.compose.runtime.setValue
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.draw.clip
import androidx.compose.ui.graphics.Brush
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.platform.LocalContext
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.text.style.TextAlign
import androidx.compose.ui.unit.dp
import androidx.compose.ui.unit.sp
import androidx.lifecycle.Lifecycle
import androidx.lifecycle.LifecycleEventObserver
import androidx.lifecycle.compose.LocalLifecycleOwner
import com.agentdeck.app.DeckApp
import com.agentdeck.app.data.DeckException
import com.agentdeck.app.data.MemoryGrowthEntry
import com.agentdeck.app.data.MemoryGrowthSnapshot
import com.agentdeck.app.data.MemoryItem
import com.agentdeck.app.data.MemorySnapshot
import com.agentdeck.app.ui.theme.DeckPalette
import kotlinx.coroutines.CancellationException
import kotlinx.coroutines.launch

/** 单条长期记忆字数上限 / 每人最多条数 / 日记字数上限（和服务端校验保持一致）。 */
internal const val MEMORY_MAX_CHARS = 160
internal const val MEMORY_MAX_ITEMS = 200
internal const val DIARY_MAX_CHARS = 600

/** 成长条目编辑上限：日记 600 字，其它 160 字。 */
internal fun growthMaxChars(kind: String): Int = if (kind == "diary") DIARY_MAX_CHARS else MEMORY_MAX_CHARS

/**
 * 编辑框提交前的校验：返回要显示的错误，没问题返回 null。
 * 空内容 / 超长在本地就挡住，不白跑一趟服务端。
 */
internal fun memoryEditError(draft: String, maxChars: Int = MEMORY_MAX_CHARS): String? {
    val text = draft.trim()
    return when {
        text.isEmpty() -> "内容不能为空"
        text.length > maxChars -> "单条最多 $maxChars 字"
        else -> null
    }
}

/** `entries.kind` 的中文名。 */
internal fun growthKindLabel(kind: String): String = when (kind) {
    "profile" -> "用户画像"
    "fact" -> "事实 / 项目"
    "task" -> "待跟进事项"
    "diary" -> "鱼鱼日记"
    else -> "记忆"
}

/**
 * `entries.basis` 的展示文案。
 * 推断必须显式标为「鱼鱼推断，待确认」，不能展示成已核实事实。
 */
internal fun growthBasisLabel(basis: String): String = when (basis) {
    "explicit" -> "本人原话"
    "inferred" -> "鱼鱼推断，待确认"
    "confirmed" -> "已确认"
    "summary" -> "自动日记"
    "edited" -> "用户手改"
    else -> "待确认"
}

/**
 * 可确认的成长条目：非日记 + `basis=inferred`（用户已确认 / 手改 / 明确原话不再出现确认按钮）。
 * 服务端只允许确认 inferred 的非日记条目，且关闭记忆时会返回 409。
 */
internal fun isConfirmableGrowth(entry: MemoryGrowthEntry): Boolean =
    entry.kind != "diary" && entry.basis == "inferred" && entry.id > 0L

/**
 * 当前分类「已显示且可确认」的 id：按展示顺序去重、最多 200 个。
 * 只发给确认接口当前分类里已经展示的条目，不跨分类，也不包含未显示的新增内容。
 */
internal fun confirmableDisplayedIds(entries: List<MemoryGrowthEntry>): List<Long> =
    entries.asSequence()
        .filter(::isConfirmableGrowth)
        .map { it.id }
        .distinct()
        .take(MEMORY_MAX_ITEMS)
        .toList()

/** 回顾任务状态文案。 */
internal fun reviewStateLabel(review: String): String = when (review) {
    "running" -> "回顾中…"
    "done" -> "回顾提取结束（日记可能仍在处理）"
    "failed" -> "回顾失败"
    else -> "未回顾或已取消"
}

/**
 * 「我的记忆」= 记忆中心（20261226 文档 二）。
 *
 * 页面分四个页签：长期记忆 / 用户画像 / 鱼鱼日记 / 设置。
 * - 打开时 GET `/api/memory` 与 `/api/memory/growth`，要求两边 `X-Memory-Scope` 一致且非空；
 *   旧服务端没有 growth 接口（404）时只展示旧列表并禁用成长相关操作。
 * - 所有写请求带 `X-Memory-Action: 1` 和本次打开取得的 scope；写成功后重拉两份快照。
 * - 401 由 DeckApi 全局清理回登录页；412 立即关闭面板并丢弃旧数据，绝不自动重放写操作。
 * - 关闭（enabled=false）后仍可查看、删除、清空，只是不能编辑、不能提交回顾。
 * - 默认只整理新对话；历史回顾必须用户选择范围并二次确认后才 POST，绝不自动提交。
 * - 切后台 / 销毁页面清空本页数据，回前台重拉。
 */
@Composable
fun MemoryScreen(
    palette: DeckPalette,
    onBack: () -> Unit,
    onOpenCosmos: (() -> Unit)? = null,
) {
    val scope = rememberCoroutineScope()
    val context = LocalContext.current
    val api = DeckApp.instance.api
    val lifecycleOwner = LocalLifecycleOwner.current

    var loading by remember { mutableStateOf(true) }
    var old by remember { mutableStateOf<MemorySnapshot?>(null) }
    var growth by remember { mutableStateOf<MemoryGrowthSnapshot?>(null) }
    // 旧服务端没有 growth 接口：只提供旧列表，禁用画像 / 日记 / 回顾等新操作
    var legacy by remember { mutableStateOf(false) }
    var scopeValue by remember { mutableStateOf("") }
    var error by remember { mutableStateOf<String?>(null) }
    var notice by remember { mutableStateOf<String?>(null) }
    var writing by remember { mutableStateOf(false) }
    var tab by remember { mutableStateOf(0) }

    var editingOld by remember { mutableStateOf<MemoryItem?>(null) }
    var editingGrowth by remember { mutableStateOf<MemoryGrowthEntry?>(null) }
    var pendingDeleteOld by remember { mutableStateOf<MemoryItem?>(null) }
    var pendingDeleteGrowth by remember { mutableStateOf<MemoryGrowthEntry?>(null) }
    var confirmClear by remember { mutableStateOf(false) }
    var reviewDays by remember { mutableStateOf<Int?>(null) }
    var confirmReview by remember { mutableStateOf(false) }
    // 确认推断：单条确认 / 按当前分类「全部确认」；均为用户二次确认后才发请求
    var confirmOne by remember { mutableStateOf<MemoryGrowthEntry?>(null) }
    var confirmBatchIds by remember { mutableStateOf<List<Long>?>(null) }

    // 每次清空本地状态（切后台 / 401 / 412 / 过期）都 +1；旧回包靠它失效
    var epoch by remember { mutableStateOf(0) }
    var reloadOnResume by remember { mutableStateOf(false) }
    var alive by remember { mutableStateOf(true) }
    DisposableEffect(Unit) { onDispose { alive = false } }

    fun toast(text: String) = Toast.makeText(context, text, Toast.LENGTH_SHORT).show()

    fun clearLocal() {
        epoch += 1
        old = null
        growth = null
        legacy = false
        scopeValue = ""
        writing = false
        error = null
        notice = null
        editingOld = null
        editingGrowth = null
        pendingDeleteOld = null
        pendingDeleteGrowth = null
        confirmClear = false
        confirmReview = false
        reviewDays = null
        confirmOne = null
        confirmBatchIds = null
        loading = false
    }

    /** 412 / scope 不一致 / 作用域失效：丢弃旧数据并关闭面板（不是登录过期）。 */
    fun expire(message: String) {
        clearLocal()
        toast(message)
        onBack()
    }

    suspend fun reload(first: Boolean) {
        val myEpoch = epoch
        if (first) loading = true
        try {
            val newOld = api.memory()
            if (!alive || myEpoch != epoch) return
            val expected = scopeValue
            if (newOld.scope.isEmpty() || (expected.isNotEmpty() && newOld.scope != expected)) {
                expire("登录状态变了，请重新打开「我的记忆」")
                return
            }
            if (legacy) {
                old = newOld
                error = null
                return
            }
            val newGrowth = try {
                api.memoryGrowth()
            } catch (e: DeckException) {
                if (e.code == 404) {
                    // 旧服务端：没有 growth 接口，只展示旧列表
                    if (!alive || myEpoch != epoch) return
                    legacy = true
                    growth = null
                    old = newOld
                    scopeValue = if (expected.isEmpty()) newOld.scope else expected
                    error = null
                    return
                }
                throw e
            }
            if (!alive || myEpoch != epoch) return
            if (newGrowth.scope.isEmpty() || newGrowth.scope != newOld.scope) {
                expire("登录状态变了，请重新打开「我的记忆」")
                return
            }
            if (expected.isEmpty()) scopeValue = newOld.scope
            old = newOld
            growth = newGrowth
            error = null
        } catch (cancel: CancellationException) {
            throw cancel
        } catch (e: DeckException) {
            if (!alive || myEpoch != epoch) return
            when (e.code) {
                401 -> clearLocal()
                412 -> expire("登录状态变了，请重新打开「我的记忆」")
                else -> {
                    val message = e.message.orEmpty().ifBlank { "加载失败（${e.code}）" }
                    error = if (old == null) message else "刷新失败：$message"
                }
            }
        } catch (_: Exception) {
            if (!alive || myEpoch != epoch) return
            error = if (old == null) "网络异常，请稍后重试" else "刷新失败：网络异常"
        } finally {
            if (alive && myEpoch == epoch) loading = false
        }
    }

    suspend fun handleWriteError(e: DeckException, myEpoch: Int) {
        if (!alive || myEpoch != epoch) return
        // 确认弹窗里报错时先收起弹窗，让页面顶部的错误提示可见
        confirmOne = null
        confirmBatchIds = null
        when (e.code) {
            401 -> {
                clearLocal()
                return
            }
            412 -> {
                expire("登录状态变了，请重新打开「我的记忆」")
                return
            }
            404 -> {
                // 条目不见了（或不属于当前账号）：刷新列表
                notice = "内容已变化或不存在，已刷新列表"
                reload(first = false)
                if (alive && myEpoch == epoch) writing = false
                return
            }
            409 -> error = e.message.orEmpty().ifBlank { "记忆当前已关闭，不能操作" }
            422 -> error = e.message.orEmpty().ifBlank { "内容格式不对，请刷新后重试" }
            400 -> error = e.message.orEmpty().ifBlank { "请求被拒绝，请检查内容" }
            429 -> error = e.message.orEmpty().ifBlank { "操作太频繁，稍后再试" }
            else -> error = e.message.orEmpty().ifBlank { "操作失败（${e.code}）" }
        }
        if (alive && myEpoch == epoch) writing = false
    }

    /** 旧记忆写操作（长期记忆 / 开关 / 清空）。写成功后重拉两份快照。 */
    fun writeOld(action: suspend (String) -> MemorySnapshot, onDone: () -> Unit = {}) {
        if (writing) return
        val sc = scopeValue
        if (sc.isEmpty()) {
            error = "会话状态不完整，请返回后重新打开「我的记忆」"
            return
        }
        val myEpoch = epoch
        writing = true
        error = null
        notice = null
        scope.launch {
            try {
                val next = action(sc)
                if (!alive || myEpoch != epoch) return@launch
                old = next
                onDone()
                reload(first = false)
                if (alive && myEpoch == epoch) writing = false
            } catch (cancel: CancellationException) {
                throw cancel
            } catch (e: DeckException) {
                handleWriteError(e, myEpoch)
            } catch (_: Exception) {
                if (alive && myEpoch == epoch) {
                    error = "网络异常，这次没有保存成功，请先刷新确认状态"
                    writing = false
                }
            }
        }
    }

    /** 成长写操作（编辑 / 删除 / 回顾）。写成功后重拉两份快照。 */
    fun writeGrowth(action: suspend (String) -> MemoryGrowthSnapshot, onDone: () -> Unit = {}) {
        if (writing) return
        val sc = scopeValue
        if (sc.isEmpty()) {
            error = "会话状态不完整，请返回后重新打开「我的记忆」"
            return
        }
        val myEpoch = epoch
        writing = true
        error = null
        notice = null
        scope.launch {
            try {
                val next = action(sc)
                if (!alive || myEpoch != epoch) return@launch
                growth = next
                onDone()
                reload(first = false)
                if (alive && myEpoch == epoch) writing = false
            } catch (cancel: CancellationException) {
                throw cancel
            } catch (e: DeckException) {
                handleWriteError(e, myEpoch)
            } catch (_: Exception) {
                if (alive && myEpoch == epoch) {
                    error = "网络异常，这次没有保存成功，请先刷新确认状态"
                    writing = false
                }
            }
        }
    }

    fun refreshQuietly() {
        if (writing) return
        notice = null
        scope.launch { reload(first = false) }
    }

    /**
     * 确认一批推断（单条或当前分类全部可见）。
     * 只传 1–200 个去重后的正整数 id；成功后用服务端返回的新快照并重拉两份快照。
     */
    fun confirmEntries(ids: List<Long>, onDone: () -> Unit, message: String) {
        if (writing) return
        val valid = ids.filter { it > 0L }.distinct().take(MEMORY_MAX_ITEMS)
        if (valid.isEmpty()) return
        writeGrowth({ sc -> api.confirmGrowthEntries(valid, sc) }) {
            onDone()
            notice = message
        }
    }

    LaunchedEffect(Unit) { reload(first = true) }

    // 切后台就把快照和 scope 从内存里清掉；回前台重新拉（期间不会留旧账号内容）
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

    androidx.activity.compose.BackHandler { onBack() }

    val currentOld = old
    val currentGrowth = growth
    val tabs = if (legacy || currentGrowth == null) {
        listOf("长期记忆", "设置")
    } else {
        listOf("长期记忆", "用户画像", "鱼鱼日记", "设置")
    }
    val activeTab = tab.coerceIn(0, tabs.lastIndex)

    Column(
        modifier = Modifier
            .fillMaxSize()
            .background(palette.bg)
            .statusBarsPadding()
            .navigationBarsPadding(),
    ) {
        Column(
            modifier = Modifier
                .fillMaxWidth()
                .background(
                    Brush.verticalGradient(
                        listOf(palette.pinkPale, palette.pinkMist.copy(alpha = 0.35f), palette.bg),
                    ),
                )
                .padding(start = 6.dp, end = 10.dp, top = 6.dp, bottom = 8.dp),
        ) {
            Row(verticalAlignment = Alignment.CenterVertically) {
                IconButton(onClick = onBack) {
                    Icon(
                        Icons.AutoMirrored.Rounded.ArrowBack,
                        contentDescription = "返回",
                        tint = palette.ink,
                    )
                }
                Column(modifier = Modifier.weight(1f)) {
                    Text("我的记忆", fontSize = 17.sp, color = palette.ink)
                    Text(
                        text = when {
                            currentOld == null && loading -> "正在加载…"
                            currentOld == null -> "读取失败"
                            currentGrowth != null -> {
                                val onText = if (currentOld.enabled) "已开启" else "已关闭"
                                "$onText · 长期记忆 ${currentOld.items.size} 条 · 成长 ${currentGrowth.entries.size} 条"
                            }
                            currentOld.enabled -> "已开启 · ${currentOld.items.size} / $MEMORY_MAX_ITEMS 条"
                            else -> "已关闭 · ${currentOld.items.size} / $MEMORY_MAX_ITEMS 条"
                        },
                        fontSize = 11.sp,
                        color = palette.inkSoft,
                    )
                }
                IconButton(onClick = { refreshQuietly() }, enabled = !writing) {
                    Icon(
                        Icons.Rounded.Refresh,
                        contentDescription = "刷新",
                        tint = palette.inkSoft,
                    )
                }
            }
        }

        if (currentOld != null) {
            MemoryTabRow(tabs = tabs, selected = activeTab, palette = palette) { tab = it }
        }

        // 「我的记忆 → 鱼鱼眼中的你」入口：与侧边栏「更多 → 鱼鱼眼中的你」共用同一个页面
        if (currentOld != null && onOpenCosmos != null) {
            Surface(
                onClick = onOpenCosmos,
                shape = RoundedCornerShape(12.dp),
                color = Color(0xFF0A1630),
                border = BorderStroke(1.dp, Color(0xFF22375C)),
                modifier = Modifier
                    .fillMaxWidth()
                    .padding(start = 14.dp, end = 14.dp, top = 10.dp),
            ) {
                Row(
                    verticalAlignment = Alignment.CenterVertically,
                    modifier = Modifier.padding(horizontal = 12.dp, vertical = 10.dp),
                ) {
                    Column(modifier = Modifier.weight(1f)) {
                        Text(
                            text = "鱼鱼眼中的你",
                            fontSize = 13.sp,
                            fontWeight = FontWeight.Medium,
                            color = Color(0xFFF2F6FF),
                        )
                        Text(
                            text = "记忆星海 · 偏好与习惯、跟进事项、事实与日记",
                            fontSize = 11.sp,
                            lineHeight = 15.sp,
                            color = Color(0xFFABBBD7),
                        )
                    }
                    Text("进入星海 ›", fontSize = 12.sp, color = Color(0xFF89E3F3))
                }
            }
        }

        when {
            currentOld == null && loading -> Box(
                modifier = Modifier.fillMaxSize(),
                contentAlignment = Alignment.Center,
            ) {
                CircularProgressIndicator(color = palette.accent, strokeWidth = 2.dp)
            }

            currentOld == null -> Column(
                modifier = Modifier
                    .fillMaxWidth()
                    .padding(28.dp),
                horizontalAlignment = Alignment.CenterHorizontally,
            ) {
                Icon(Icons.Rounded.ErrorOutline, contentDescription = null, tint = palette.inkSoft)
                Spacer(Modifier.height(8.dp))
                Text(error ?: "没读到记忆内容", fontSize = 13.sp, color = palette.inkSoft, textAlign = TextAlign.Center)
                Spacer(Modifier.height(12.dp))
                Surface(
                    onClick = { scope.launch { reload(first = true) } },
                    shape = RoundedCornerShape(999.dp),
                    color = palette.bubble,
                    border = BorderStroke(1.dp, palette.line),
                ) {
                    Text(
                        "重试",
                        fontSize = 12.sp,
                        color = palette.ink,
                        modifier = Modifier.padding(horizontal = 16.dp, vertical = 8.dp),
                    )
                }
            }

            else -> when (tabs[activeTab]) {
                "长期记忆" -> LongTermTab(
                    old = currentOld,
                    growth = currentGrowth,
                    palette = palette,
                    writing = writing,
                    error = error,
                    notice = notice,
                    onToggleEnabled = { want ->
                        writeOld({ api.setMemoryEnabled(want, it) })
                    },
                    onEditOld = { editingOld = it },
                    onDeleteOld = { pendingDeleteOld = it },
                    onEditGrowth = { editingGrowth = it },
                    onDeleteGrowth = { pendingDeleteGrowth = it },
                    onConfirmGrowth = { confirmOne = it },
                    onConfirmAll = { confirmBatchIds = it },
                )

                "用户画像" -> ProfileTab(
                    old = currentOld,
                    growth = currentGrowth!!,
                    palette = palette,
                    writing = writing,
                    error = error,
                    notice = notice,
                    onEditOld = { editingOld = it },
                    onDeleteOld = { pendingDeleteOld = it },
                    onEditGrowth = { editingGrowth = it },
                    onDeleteGrowth = { pendingDeleteGrowth = it },
                    onConfirmGrowth = { confirmOne = it },
                    onConfirmAll = { confirmBatchIds = it },
                )

                "鱼鱼日记" -> DiaryTab(
                    old = currentOld,
                    growth = currentGrowth!!,
                    palette = palette,
                    writing = writing,
                    error = error,
                    notice = notice,
                    onEditGrowth = { editingGrowth = it },
                    onDeleteGrowth = { pendingDeleteGrowth = it },
                )

                else -> SettingsTab(
                    old = currentOld,
                    growth = currentGrowth,
                    legacy = legacy,
                    palette = palette,
                    writing = writing,
                    error = error,
                    notice = notice,
                    reviewDays = reviewDays,
                    onReviewDays = { reviewDays = it },
                    onRequestReview = { if (reviewDays != null) confirmReview = true },
                    onClearAll = { confirmClear = true },
                )
            }
        }
    }

    // ---------------- 编辑长期记忆 ----------------
    editingOld?.let { item ->
        var draft by remember(item.id) { mutableStateOf(item.text) }
        val localError = if (draft.isEmpty()) null else memoryEditError(draft, MEMORY_MAX_CHARS)
        AlertDialog(
            onDismissRequest = { if (!writing) editingOld = null },
            containerColor = Color.White,
            title = { Text("编辑长期记忆", fontSize = 17.sp, color = palette.ink) },
            text = {
                Column {
                    OutlinedTextField(
                        value = draft,
                        onValueChange = { draft = it.take(MEMORY_MAX_CHARS) },
                        placeholder = { Text("要记住的内容", fontSize = 13.sp) },
                        colors = memoryFieldColors(palette),
                        modifier = Modifier.fillMaxWidth(),
                    )
                    Row(modifier = Modifier.fillMaxWidth().padding(top = 4.dp)) {
                        val shownError = localError ?: error
                        Text(
                            text = shownError ?: "",
                            fontSize = 11.sp,
                            color = MemoryErrorColor,
                            modifier = Modifier.weight(1f),
                        )
                        Text(
                            text = "${draft.length} / $MEMORY_MAX_CHARS",
                            fontSize = 11.sp,
                            color = if (draft.length >= MEMORY_MAX_CHARS) MemoryErrorColor else palette.inkSoft,
                        )
                    }
                }
            },
            confirmButton = {
                val text = draft.trim()
                val canSave = !writing && memoryEditError(draft, MEMORY_MAX_CHARS) == null && text != item.text
                TextButton(
                    enabled = canSave,
                    onClick = {
                        writeOld({ api.editMemory(item.id, text, it) }) { editingOld = null }
                    },
                ) {
                    Text(
                        text = if (writing) "保存中…" else "保存",
                        color = if (canSave) palette.accent else palette.inkSoft.copy(alpha = 0.5f),
                    )
                }
            },
            dismissButton = {
                TextButton(onClick = { editingOld = null }, enabled = !writing) {
                    Text("取消", color = palette.inkSoft)
                }
            },
        )
    }

    // ---------------- 编辑成长条目（画像 / 事实 / 事项 / 日记） ----------------
    editingGrowth?.let { entry ->
        val maxChars = growthMaxChars(entry.kind)
        var draft by remember(entry.id) { mutableStateOf(entry.text) }
        val localError = if (draft.isEmpty()) null else memoryEditError(draft, maxChars)
        AlertDialog(
            onDismissRequest = { if (!writing) editingGrowth = null },
            containerColor = Color.White,
            title = {
                Text(
                    text = if (entry.kind == "diary") "编辑日记" else "编辑${growthKindLabel(entry.kind)}",
                    fontSize = 17.sp,
                    color = palette.ink,
                )
            },
            text = {
                Column {
                    if (entry.basis == "inferred") {
                        Text(
                            "这是鱼鱼推断的内容，修改后标记为用户手改。",
                            fontSize = 11.sp,
                            color = palette.inkSoft,
                            modifier = Modifier.padding(bottom = 6.dp),
                        )
                    }
                    if (entry.kind == "diary") {
                        Text(
                            "手改过的日记不会自动覆盖。",
                            fontSize = 11.sp,
                            color = palette.inkSoft,
                            modifier = Modifier.padding(bottom = 6.dp),
                        )
                    }
                    OutlinedTextField(
                        value = draft,
                        onValueChange = { draft = it.take(maxChars) },
                        placeholder = { Text("内容", fontSize = 13.sp) },
                        colors = memoryFieldColors(palette),
                        modifier = Modifier.fillMaxWidth(),
                    )
                    Row(modifier = Modifier.fillMaxWidth().padding(top = 4.dp)) {
                        val shownError = localError ?: error
                        Text(
                            text = shownError ?: "",
                            fontSize = 11.sp,
                            color = MemoryErrorColor,
                            modifier = Modifier.weight(1f),
                        )
                        Text(
                            text = "${draft.length} / $maxChars",
                            fontSize = 11.sp,
                            color = if (draft.length >= maxChars) MemoryErrorColor else palette.inkSoft,
                        )
                    }
                }
            },
            confirmButton = {
                val text = draft.trim()
                val canSave = !writing && memoryEditError(draft, maxChars) == null && text != entry.text
                TextButton(
                    enabled = canSave,
                    onClick = {
                        writeGrowth({ api.editGrowthEntry(entry.id, text, it) }) { editingGrowth = null }
                    },
                ) {
                    Text(
                        text = if (writing) "保存中…" else "保存",
                        color = if (canSave) palette.accent else palette.inkSoft.copy(alpha = 0.5f),
                    )
                }
            },
            dismissButton = {
                TextButton(onClick = { editingGrowth = null }, enabled = !writing) {
                    Text("取消", color = palette.inkSoft)
                }
            },
        )
    }

    // ---------------- 删除长期记忆确认 ----------------
    pendingDeleteOld?.let { item ->
        AlertDialog(
            onDismissRequest = { if (!writing) pendingDeleteOld = null },
            containerColor = Color.White,
            title = { Text("删除这条长期记忆？", fontSize = 17.sp, color = palette.ink) },
            text = {
                Text(
                    "「${item.text}」删除后无法恢复。",
                    fontSize = 13.sp,
                    color = palette.inkSoft,
                )
            },
            confirmButton = {
                TextButton(
                    enabled = !writing,
                    onClick = {
                        writeOld({ api.deleteMemory(item.id, it) }) { pendingDeleteOld = null }
                    },
                ) { Text(if (writing) "删除中…" else "删除", color = MemoryErrorColor) }
            },
            dismissButton = {
                TextButton(onClick = { pendingDeleteOld = null }, enabled = !writing) {
                    Text("取消", color = palette.inkSoft)
                }
            },
        )
    }

    // ---------------- 删除成长条目确认 ----------------
    pendingDeleteGrowth?.let { entry ->
        val preview = if (entry.text.length > 48) entry.text.take(48) + "…" else entry.text
        AlertDialog(
            onDismissRequest = { if (!writing) pendingDeleteGrowth = null },
            containerColor = Color.White,
            title = {
                Text(
                    text = if (entry.kind == "diary") "删除这篇日记？" else "删除这条${growthKindLabel(entry.kind)}？",
                    fontSize = 17.sp,
                    color = palette.ink,
                )
            },
            text = {
                Text(
                    "「$preview」删除后无法恢复。",
                    fontSize = 13.sp,
                    color = palette.inkSoft,
                )
            },
            confirmButton = {
                TextButton(
                    enabled = !writing,
                    onClick = {
                        writeGrowth({ api.deleteGrowthEntry(entry.id, it) }) { pendingDeleteGrowth = null }
                    },
                ) { Text(if (writing) "删除中…" else "删除", color = MemoryErrorColor) }
            },
            dismissButton = {
                TextButton(onClick = { pendingDeleteGrowth = null }, enabled = !writing) {
                    Text("取消", color = palette.inkSoft)
                }
            },
        )
    }

    // ---------------- 清空确认 ----------------
    if (confirmClear && currentOld != null) {
        AlertDialog(
            onDismissRequest = { if (!writing) confirmClear = false },
            containerColor = Color.White,
            title = { Text("清空全部记忆？", fontSize = 17.sp, color = palette.ink) },
            text = {
                Text(
                    text = if (legacy) {
                        "共 ${currentOld.items.size} 条长期记忆，清空后无法恢复；开关状态会保留。"
                    } else {
                        "会清空全部长期记忆、成长记录、用户画像、日记以及待整理素材和任务，清空后无法恢复；" +
                            "不会删除聊天记录，也不会关闭开关。"
                    },
                    fontSize = 13.sp,
                    color = palette.inkSoft,
                    lineHeight = 19.sp,
                )
            },
            confirmButton = {
                TextButton(
                    enabled = !writing,
                    onClick = {
                        writeOld({ api.clearMemory(it) }) { confirmClear = false }
                    },
                ) { Text(if (writing) "清空中…" else "清空", color = MemoryErrorColor) }
            },
            dismissButton = {
                TextButton(onClick = { confirmClear = false }, enabled = !writing) {
                    Text("取消", color = palette.inkSoft)
                }
            },
        )
    }

    // ---------------- 历史回顾二次确认 ----------------
    if (confirmReview && currentGrowth != null && reviewDays != null) {
        val days = reviewDays!!
        AlertDialog(
            onDismissRequest = { if (!writing) confirmReview = false },
            containerColor = Color.White,
            title = { Text("确认回顾历史？", fontSize = 17.sp, color = palette.ink) },
            text = {
                Text(
                    "将把筛选后的历史用户文字发给独立模型整理，不含附件和工具，可能耗时、产生费用，并可能重新记住你删过的内容。确认回顾所选范围吗？",
                    fontSize = 13.sp,
                    color = palette.inkSoft,
                    lineHeight = 19.sp,
                )
            },
            confirmButton = {
                TextButton(
                    enabled = !writing,
                    onClick = {
                        writeGrowth({ api.reviewMemory(days, it) }) {
                            confirmReview = false
                            reviewDays = null
                            notice = "已提交回顾（${if (days == 0) "全部" else "$days 天"}），处理完成后点刷新查看"
                        }
                    },
                ) { Text(if (writing) "提交中…" else "确认回顾", color = palette.accent) }
            },
            dismissButton = {
                TextButton(onClick = { confirmReview = false }, enabled = !writing) {
                    Text("取消", color = palette.inkSoft)
                }
            },
        )
    }

    // ---------------- 确认单条推断 ----------------
    confirmOne?.let { entry ->
        AlertDialog(
            onDismissRequest = { if (!writing) confirmOne = null },
            containerColor = Color.White,
            title = { Text("确认这条推断？", fontSize = 17.sp, color = palette.ink) },
            text = {
                val preview = if (entry.text.length > 60) entry.text.take(60) + "…" else entry.text
                Text(
                    "「$preview」\n\n确认后标记为「已确认」，不会改动文字和日期。",
                    fontSize = 13.sp,
                    color = palette.inkSoft,
                    lineHeight = 19.sp,
                )
            },
            confirmButton = {
                TextButton(
                    enabled = !writing,
                    onClick = {
                        confirmEntries(
                            ids = listOf(entry.id),
                            onDone = { confirmOne = null },
                            message = "已确认这 1 条推断",
                        )
                    },
                ) { Text(if (writing) "确认中…" else "确认", color = palette.accent) }
            },
            dismissButton = {
                TextButton(onClick = { confirmOne = null }, enabled = !writing) {
                    Text("取消", color = palette.inkSoft)
                }
            },
        )
    }

    // ---------------- 确认当前分类全部可见推断 ----------------
    confirmBatchIds?.let { ids ->
        AlertDialog(
            onDismissRequest = { if (!writing) confirmBatchIds = null },
            containerColor = Color.White,
            title = { Text("确认全部 ${ids.size} 条推断？", fontSize = 17.sp, color = palette.ink) },
            text = {
                Text(
                    "只确认当前分类里已经显示的这 ${ids.size} 条「鱼鱼推断，待确认」，不会跨分类，也不包含尚未加载出来的新增内容。确认后标记为「已确认」，不会改动文字和日期。",
                    fontSize = 13.sp,
                    color = palette.inkSoft,
                    lineHeight = 19.sp,
                )
            },
            confirmButton = {
                TextButton(
                    enabled = !writing,
                    onClick = {
                        confirmEntries(
                            ids = ids,
                            onDone = { confirmBatchIds = null },
                            message = "已确认 ${ids.size} 条推断",
                        )
                    },
                ) { Text(if (writing) "确认中…" else "确认", color = palette.accent) }
            },
            dismissButton = {
                TextButton(onClick = { confirmBatchIds = null }, enabled = !writing) {
                    Text("取消", color = palette.inkSoft)
                }
            },
        )
    }
}

private val MemoryErrorColor = Color(0xFFD9534F)

@Composable
private fun memoryFieldColors(palette: DeckPalette) = OutlinedTextFieldDefaults.colors(
    focusedBorderColor = palette.accent,
    unfocusedBorderColor = palette.line,
    cursorColor = palette.accent,
)

@Composable
private fun MemoryTabRow(
    tabs: List<String>,
    selected: Int,
    palette: DeckPalette,
    onSelect: (Int) -> Unit,
) {
    Row(
        modifier = Modifier
            .fillMaxWidth()
            .padding(horizontal = 12.dp, vertical = 2.dp)
            .clip(RoundedCornerShape(10.dp))
            .background(palette.pinkMist.copy(alpha = 0.6f))
            .padding(3.dp),
        horizontalArrangement = Arrangement.spacedBy(2.dp),
    ) {
        tabs.forEachIndexed { index, label ->
            val isSelected = index == selected
            Box(
                contentAlignment = Alignment.Center,
                modifier = Modifier
                    .weight(1f)
                    .clip(RoundedCornerShape(8.dp))
                    .background(if (isSelected) Color.White else Color.Transparent)
                    .clickable { onSelect(index) }
                    .padding(vertical = 8.dp, horizontal = 2.dp),
            ) {
                Text(
                    text = label,
                    fontSize = 12.5.sp,
                    maxLines = 1,
                    fontWeight = if (isSelected) FontWeight.SemiBold else FontWeight.Normal,
                    color = if (isSelected) palette.accent else palette.inkSoft,
                    textAlign = TextAlign.Center,
                )
            }
        }
    }
}

/** 顶部错误 / 提示条（每个页签都放一份，避免切页后看不到操作结果）。 */
@Composable
private fun TabMessages(error: String?, notice: String?, palette: DeckPalette) {
    error?.let {
        Surface(
            shape = RoundedCornerShape(10.dp),
            color = MemoryErrorColor.copy(alpha = 0.08f),
            modifier = Modifier.fillMaxWidth(),
        ) {
            Row(
                verticalAlignment = Alignment.CenterVertically,
                modifier = Modifier.padding(horizontal = 10.dp, vertical = 8.dp),
            ) {
                Icon(
                    Icons.Rounded.ErrorOutline,
                    contentDescription = null,
                    tint = MemoryErrorColor,
                    modifier = Modifier.size(15.dp),
                )
                Spacer(Modifier.width(6.dp))
                Text(it, fontSize = 12.sp, color = MemoryErrorColor, modifier = Modifier.weight(1f))
            }
        }
    }
    notice?.let {
        Surface(
            shape = RoundedCornerShape(10.dp),
            color = palette.softFill,
            modifier = Modifier.fillMaxWidth(),
        ) {
            Text(
                text = it,
                fontSize = 12.sp,
                color = palette.ink,
                lineHeight = 17.sp,
                modifier = Modifier.padding(horizontal = 10.dp, vertical = 8.dp),
            )
        }
    }
}

@Composable
private fun IntroText(text: String, palette: DeckPalette) {
    Text(
        text = text,
        fontSize = 11.5.sp,
        color = palette.inkSoft,
        lineHeight = 17.sp,
        modifier = Modifier.padding(horizontal = 2.dp),
    )
}

@Composable
private fun SectionHeader(
    title: String,
    count: Int?,
    palette: DeckPalette,
    pendingCount: Int = 0,
    writing: Boolean = false,
    onConfirmAll: (() -> Unit)? = null,
) {
    Row(
        verticalAlignment = Alignment.CenterVertically,
        modifier = Modifier.fillMaxWidth().padding(top = 2.dp),
    ) {
        Text(
            text = title,
            fontSize = 12.5.sp,
            fontWeight = FontWeight.Medium,
            color = palette.ink,
            modifier = Modifier.weight(1f),
        )
        // 同一分类当前可见的待确认条目有 2 条及以上时，才出现「全部确认」及数量
        if (pendingCount >= 2 && onConfirmAll != null) {
            TextButton(
                onClick = onConfirmAll,
                enabled = !writing,
                contentPadding = PaddingValues(horizontal = 8.dp, vertical = 0.dp),
                modifier = Modifier.height(30.dp),
            ) {
                Text(
                    text = "全部确认（$pendingCount）",
                    fontSize = 11.5.sp,
                    color = if (writing) palette.inkSoft.copy(alpha = 0.5f) else palette.accent,
                    maxLines = 1,
                )
            }
        }
        if (count != null) {
            Text(text = count.toString(), fontSize = 11.sp, color = palette.inkSoft)
        }
    }
}

@Composable
private fun Badge(text: String, palette: DeckPalette, emphasized: Boolean = false) {
    Surface(
        shape = RoundedCornerShape(6.dp),
        color = if (emphasized) palette.pinkMist else palette.softFill,
        border = if (emphasized) BorderStroke(1.dp, palette.accent.copy(alpha = 0.35f)) else null,
    ) {
        Text(
            text = text,
            fontSize = 10.sp,
            color = if (emphasized) palette.accent else palette.inkSoft,
            maxLines = 1,
            modifier = Modifier.padding(horizontal = 6.dp, vertical = 2.dp),
        )
    }
}

@Composable
private fun EmptyHint(text: String, palette: DeckPalette) {
    Surface(
        shape = RoundedCornerShape(12.dp),
        color = palette.bubble,
        border = BorderStroke(1.dp, palette.line),
        modifier = Modifier.fillMaxWidth(),
    ) {
        Text(
            text = text,
            fontSize = 12.5.sp,
            color = palette.inkSoft,
            lineHeight = 18.sp,
            modifier = Modifier.padding(horizontal = 14.dp, vertical = 16.dp),
        )
    }
}

@Composable
private fun EnabledSwitchCard(
    enabled: Boolean,
    memoryOn: Boolean,
    growth: MemoryGrowthSnapshot?,
    writing: Boolean,
    palette: DeckPalette,
    onToggle: (Boolean) -> Unit,
) {
    Surface(
        shape = RoundedCornerShape(12.dp),
        color = palette.bubble,
        border = BorderStroke(1.dp, palette.line),
        modifier = Modifier.fillMaxWidth(),
    ) {
        Row(
            verticalAlignment = Alignment.CenterVertically,
            modifier = Modifier.fillMaxWidth().padding(horizontal = 12.dp, vertical = 10.dp),
        ) {
            Column(modifier = Modifier.weight(1f)) {
                Text("自动记忆（我的记忆总开关）", fontSize = 13.5.sp, color = palette.ink)
                Text(
                    text = "自动记忆默认关闭；手动开启后请新建会话使用，旧会话需另行确认回顾。关闭后已有记忆仍可查看、删除、清空，但不再用于对话。",
                    fontSize = 11.sp,
                    color = palette.inkSoft,
                    lineHeight = 16.sp,
                    modifier = Modifier.padding(top = 2.dp),
                )
                if (growth != null && !growth.available) {
                    Text(
                        "分析模型暂不可用，自动整理与历史回顾暂不可用。",
                        fontSize = 11.sp,
                        color = palette.accent,
                        modifier = Modifier.padding(top = 3.dp),
                    )
                }
            }
            Spacer(Modifier.width(8.dp))
            Switch(
                checked = enabled,
                onCheckedChange = onToggle,
                enabled = !writing,
                colors = SwitchDefaults.colors(
                    checkedThumbColor = Color.White,
                    checkedTrackColor = palette.accent,
                    uncheckedThumbColor = Color.White,
                    uncheckedTrackColor = palette.line,
                    uncheckedBorderColor = Color.Transparent,
                ),
            )
        }
    }
}

@Composable
private fun OldMemoryCard(
    item: MemoryItem,
    editable: Boolean,
    writing: Boolean,
    palette: DeckPalette,
    linkedProfile: Boolean = false,
    onEdit: () -> Unit,
    onDelete: () -> Unit,
) {
    Surface(
        shape = RoundedCornerShape(12.dp),
        color = palette.bubble,
        border = BorderStroke(1.dp, palette.line),
        modifier = Modifier.fillMaxWidth(),
    ) {
        Column(modifier = Modifier.padding(start = 12.dp, end = 6.dp, top = 9.dp, bottom = 4.dp)) {
            if (linkedProfile) {
                Badge("关联原话 · 已保存的长期记忆", palette)
                Spacer(Modifier.height(5.dp))
            }
            Text(
                text = item.text,
                fontSize = 13.sp,
                color = palette.ink,
                lineHeight = 19.sp,
                modifier = Modifier.fillMaxWidth().padding(end = 6.dp),
            )
            Row(
                horizontalArrangement = Arrangement.End,
                modifier = Modifier.fillMaxWidth(),
            ) {
                // 关闭状态下不能编辑（服务端也会 409），删除仍然可用
                if (editable) {
                    TextButton(
                        onClick = onEdit,
                        enabled = !writing,
                        contentPadding = PaddingValues(horizontal = 8.dp, vertical = 0.dp),
                    ) {
                        Text("编辑", fontSize = 12.sp, color = palette.accent)
                    }
                }
                TextButton(
                    onClick = onDelete,
                    enabled = !writing,
                    contentPadding = PaddingValues(horizontal = 8.dp, vertical = 0.dp),
                ) {
                    Text("删除", fontSize = 12.sp, color = MemoryErrorColor)
                }
            }
        }
    }
}

@Composable
private fun GrowthEntryCard(
    entry: MemoryGrowthEntry,
    editable: Boolean,
    writing: Boolean,
    palette: DeckPalette,
    showKind: Boolean = true,
    onEdit: () -> Unit,
    onDelete: () -> Unit,
    onConfirm: (() -> Unit)? = null,
) {
    Surface(
        shape = RoundedCornerShape(12.dp),
        color = palette.bubble,
        border = BorderStroke(1.dp, palette.line),
        modifier = Modifier.fillMaxWidth(),
    ) {
        Column(modifier = Modifier.padding(start = 12.dp, end = 6.dp, top = 9.dp, bottom = 4.dp)) {
            Row(
                verticalAlignment = Alignment.CenterVertically,
                horizontalArrangement = Arrangement.spacedBy(6.dp),
                modifier = Modifier.fillMaxWidth().padding(end = 6.dp),
            ) {
                if (showKind) Badge(growthKindLabel(entry.kind), palette)
                Badge(
                    text = growthBasisLabel(entry.basis),
                    palette = palette,
                    emphasized = entry.basis == "inferred",
                )
                if (entry.day.isNotBlank()) {
                    Text(
                        text = entry.day,
                        fontSize = 10.sp,
                        color = palette.inkSoft,
                        modifier = Modifier.weight(1f),
                        textAlign = TextAlign.End,
                    )
                } else {
                    Spacer(Modifier.weight(1f))
                }
            }
            Spacer(Modifier.height(5.dp))
            Text(
                text = entry.text,
                fontSize = 13.sp,
                color = palette.ink,
                lineHeight = if (entry.kind == "diary") 20.sp else 19.sp,
                modifier = Modifier.fillMaxWidth().padding(end = 6.dp),
            )
            Row(
                horizontalArrangement = Arrangement.End,
                verticalAlignment = Alignment.CenterVertically,
                modifier = Modifier.fillMaxWidth(),
            ) {
                // 关闭状态下不能确认 / 编辑（服务端也会 409），删除仍然可用
                if (editable && onConfirm != null && isConfirmableGrowth(entry)) {
                    TextButton(
                        onClick = onConfirm,
                        enabled = !writing,
                        contentPadding = PaddingValues(horizontal = 8.dp, vertical = 0.dp),
                    ) {
                        Text("确认", fontSize = 12.sp, color = palette.accent)
                    }
                }
                if (editable) {
                    TextButton(
                        onClick = onEdit,
                        enabled = !writing,
                        contentPadding = PaddingValues(horizontal = 8.dp, vertical = 0.dp),
                    ) {
                        Text("编辑", fontSize = 12.sp, color = palette.accent)
                    }
                }
                TextButton(
                    onClick = onDelete,
                    enabled = !writing,
                    contentPadding = PaddingValues(horizontal = 8.dp, vertical = 0.dp),
                ) {
                    Text("删除", fontSize = 12.sp, color = MemoryErrorColor)
                }
            }
        }
    }
}

private fun growthSorted(entries: List<MemoryGrowthEntry>): List<MemoryGrowthEntry> =
    entries.sortedWith(compareByDescending<MemoryGrowthEntry> { it.day }.thenByDescending { it.id })

@Composable
private fun LongTermTab(
    old: MemorySnapshot,
    growth: MemoryGrowthSnapshot?,
    palette: DeckPalette,
    writing: Boolean,
    error: String?,
    notice: String?,
    onToggleEnabled: (Boolean) -> Unit,
    onEditOld: (MemoryItem) -> Unit,
    onDeleteOld: (MemoryItem) -> Unit,
    onEditGrowth: (MemoryGrowthEntry) -> Unit,
    onDeleteGrowth: (MemoryGrowthEntry) -> Unit,
    onConfirmGrowth: (MemoryGrowthEntry) -> Unit,
    onConfirmAll: (List<Long>) -> Unit,
) {
    val memoryOn = old.enabled
    val profileIds = growth?.profileIds?.toSet().orEmpty()
    val oldItems = old.items.filterNot { it.id in profileIds }
    val linkedCount = old.items.size - oldItems.size
    val orderedGrowth = growth?.let { growthSorted(it.entries) }.orEmpty()
    val facts = orderedGrowth.filter { it.kind == "fact" }
    val tasks = orderedGrowth.filter { it.kind == "task" }
    val factsPending = confirmableDisplayedIds(facts)
    val tasksPending = confirmableDisplayedIds(tasks)

    LazyColumn(
        modifier = Modifier.fillMaxSize(),
        contentPadding = PaddingValues(start = 14.dp, end = 14.dp, top = 8.dp, bottom = 20.dp),
        verticalArrangement = Arrangement.spacedBy(10.dp),
    ) {
        item(key = "msg") { TabMessages(error, notice, palette) }

        item(key = "intro") {
            IntroText(
                text = "开启后仅分析你之后新发出的文字（去空白后最多 1000 字，忽略图片、工具、附件注入和助手回复），筛选后的文字会发给本站配置的独立模型整理；原有明确偏好仍会按原话摘录。标为「鱼鱼推断，待确认」的只是推断，确认后才会标为「已确认」。关闭后记忆保留但不再用于对话。",
                palette = palette,
            )
        }

        item(key = "switch") {
            EnabledSwitchCard(
                enabled = memoryOn,
                memoryOn = memoryOn,
                growth = growth,
                writing = writing,
                palette = palette,
                onToggle = onToggleEnabled,
            )
        }

        item(key = "oldHead") {
            SectionHeader(
                title = "长期记忆",
                count = oldItems.size,
                palette = palette,
            )
        }

        if (oldItems.isEmpty()) {
            item(key = "oldEmpty") {
                EmptyHint(
                    text = if (memoryOn) {
                        "还没有记住任何信息。在新建的会话里提到你的偏好或事实，模型会通过工具自动保存到这里。"
                    } else {
                        "还没有记住任何信息。打开上面的开关后，新建会话里提到的偏好和事实才会自动保存。"
                    },
                    palette = palette,
                )
            }
        } else {
            items(items = oldItems, key = { "old-${it.id}" }) { item ->
                OldMemoryCard(
                    item = item,
                    editable = memoryOn,
                    writing = writing,
                    palette = palette,
                    onEdit = { onEditOld(item) },
                    onDelete = { onDeleteOld(item) },
                )
            }
        }

        if (linkedCount > 0) {
            item(key = "linkedNote") {
                IntroText(
                    text = "另有 $linkedCount 条原话已关联到用户画像，展示在「用户画像」页，不在这里重复；编辑和删除仍走长期记忆。",
                    palette = palette,
                )
            }
        }

        if (facts.isNotEmpty()) {
            item(key = "factHead") {
                SectionHeader(
                    title = "事实 / 项目",
                    count = facts.size,
                    palette = palette,
                    pendingCount = factsPending.size,
                    writing = writing,
                    onConfirmAll = if (memoryOn) {
                        { onConfirmAll(factsPending) }
                    } else {
                        null
                    },
                )
            }
            items(items = facts, key = { "growth-fact-${it.id}" }) { entry ->
                GrowthEntryCard(
                    entry = entry,
                    editable = memoryOn,
                    writing = writing,
                    palette = palette,
                    onEdit = { onEditGrowth(entry) },
                    onDelete = { onDeleteGrowth(entry) },
                    onConfirm = { onConfirmGrowth(entry) },
                )
            }
        }

        if (tasks.isNotEmpty()) {
            item(key = "taskHead") {
                SectionHeader(
                    title = "待跟进事项",
                    count = tasks.size,
                    palette = palette,
                    pendingCount = tasksPending.size,
                    writing = writing,
                    onConfirmAll = if (memoryOn) {
                        { onConfirmAll(tasksPending) }
                    } else {
                        null
                    },
                )
            }
            items(items = tasks, key = { "growth-task-${it.id}" }) { entry ->
                GrowthEntryCard(
                    entry = entry,
                    editable = memoryOn,
                    writing = writing,
                    palette = palette,
                    onEdit = { onEditGrowth(entry) },
                    onDelete = { onDeleteGrowth(entry) },
                    onConfirm = { onConfirmGrowth(entry) },
                )
            }
        }
    }
}

@Composable
private fun ProfileTab(
    old: MemorySnapshot,
    growth: MemoryGrowthSnapshot,
    palette: DeckPalette,
    writing: Boolean,
    error: String?,
    notice: String?,
    onEditOld: (MemoryItem) -> Unit,
    onDeleteOld: (MemoryItem) -> Unit,
    onEditGrowth: (MemoryGrowthEntry) -> Unit,
    onDeleteGrowth: (MemoryGrowthEntry) -> Unit,
    onConfirmGrowth: (MemoryGrowthEntry) -> Unit,
    onConfirmAll: (List<Long>) -> Unit,
) {
    val memoryOn = old.enabled
    val profiles = growthSorted(growth.entries.filter { it.kind == "profile" })
    val profilesPending = confirmableDisplayedIds(profiles)
    val profileIds = growth.profileIds.toSet()
    val linkedOld = old.items.filter { it.id in profileIds }

    LazyColumn(
        modifier = Modifier.fillMaxSize(),
        contentPadding = PaddingValues(start = 14.dp, end = 14.dp, top = 8.dp, bottom = 20.dp),
        verticalArrangement = Arrangement.spacedBy(10.dp),
    ) {
        item(key = "msg") { TabMessages(error, notice, palette) }
        item(key = "intro") {
            IntroText(
                text = "用户画像由独立模型根据记忆与日记归纳。标为「鱼鱼推断，待确认」的只是推断，不是已核实事实；确认后标为「已确认」。推断不是授权，你本次的要求优先。",
                palette = palette,
            )
        }

        if (profiles.isEmpty() && linkedOld.isEmpty()) {
            item(key = "empty") {
                EmptyHint(
                    text = "还没有形成用户画像。开启自动记忆并多聊几次后，反思会在有新内容时整理近期日记与记忆。",
                    palette = palette,
                )
            }
        }

        if (profiles.isNotEmpty()) {
            item(key = "profileHead") {
                SectionHeader(
                    title = "画像结论",
                    count = profiles.size,
                    palette = palette,
                    pendingCount = profilesPending.size,
                    writing = writing,
                    onConfirmAll = if (memoryOn) {
                        { onConfirmAll(profilesPending) }
                    } else {
                        null
                    },
                )
            }
            items(items = profiles, key = { "growth-profile-${it.id}" }) { entry ->
                GrowthEntryCard(
                    entry = entry,
                    editable = memoryOn,
                    writing = writing,
                    palette = palette,
                    onEdit = { onEditGrowth(entry) },
                    onDelete = { onDeleteGrowth(entry) },
                    onConfirm = { onConfirmGrowth(entry) },
                )
            }
        }

        if (linkedOld.isNotEmpty()) {
            item(key = "linkedHead") { SectionHeader("关联原话", linkedOld.size, palette) }
            items(items = linkedOld, key = { "linked-old-${it.id}" }) { item ->
                OldMemoryCard(
                    item = item,
                    editable = memoryOn,
                    writing = writing,
                    palette = palette,
                    linkedProfile = true,
                    onEdit = { onEditOld(item) },
                    onDelete = { onDeleteOld(item) },
                )
            }
        }
    }
}

@Composable
private fun DiaryTab(
    old: MemorySnapshot,
    growth: MemoryGrowthSnapshot,
    palette: DeckPalette,
    writing: Boolean,
    error: String?,
    notice: String?,
    onEditGrowth: (MemoryGrowthEntry) -> Unit,
    onDeleteGrowth: (MemoryGrowthEntry) -> Unit,
) {
    val memoryOn = old.enabled
    val diaries = growthSorted(growth.entries.filter { it.kind == "diary" })

    LazyColumn(
        modifier = Modifier.fillMaxSize(),
        contentPadding = PaddingValues(start = 14.dp, end = 14.dp, top = 8.dp, bottom = 20.dp),
        verticalArrangement = Arrangement.spacedBy(10.dp),
    ) {
        item(key = "msg") { TabMessages(error, notice, palette) }
        item(key = "intro") {
            IntroText(
                text = "日记从次日 03:00 起汇总前一天的素材，没有素材不编写；每天最多一篇（北京时间），是回顾摘要而不是逐轮聊天备份。手改过的日记不会自动覆盖。",
                palette = palette,
            )
        }

        if (diaries.isEmpty()) {
            item(key = "empty") {
                EmptyHint(
                    text = "还没有日记。聊过天后的次日会整理成日记；服务离线后启动会补跑。",
                    palette = palette,
                )
            }
        } else {
            items(items = diaries, key = { "growth-diary-${it.id}" }) { entry ->
                GrowthEntryCard(
                    entry = entry,
                    editable = memoryOn,
                    writing = writing,
                    palette = palette,
                    showKind = false,
                    onEdit = { onEditGrowth(entry) },
                    onDelete = { onDeleteGrowth(entry) },
                )
            }
        }
    }
}

@Composable
private fun SettingsTab(
    old: MemorySnapshot,
    growth: MemoryGrowthSnapshot?,
    legacy: Boolean,
    palette: DeckPalette,
    writing: Boolean,
    error: String?,
    notice: String?,
    reviewDays: Int?,
    onReviewDays: (Int) -> Unit,
    onRequestReview: () -> Unit,
    onClearAll: () -> Unit,
) {
    val memoryOn = old.enabled
    LazyColumn(
        modifier = Modifier.fillMaxSize(),
        contentPadding = PaddingValues(start = 14.dp, end = 14.dp, top = 8.dp, bottom = 20.dp),
        verticalArrangement = Arrangement.spacedBy(10.dp),
    ) {
        item(key = "msg") { TabMessages(error, notice, palette) }

        if (legacy || growth == null) {
            item(key = "legacy") {
                EmptyHint(
                    text = "当前服务端没有提供成长记忆（用户画像 / 鱼鱼日记 / 历史回顾）接口，这里只展示和管理原有长期记忆。",
                    palette = palette,
                )
            }
        } else {
            item(key = "status") {
                Surface(
                    shape = RoundedCornerShape(12.dp),
                    color = palette.bubble,
                    border = BorderStroke(1.dp, palette.line),
                    modifier = Modifier.fillMaxWidth(),
                ) {
                    Column(modifier = Modifier.padding(horizontal = 12.dp, vertical = 10.dp)) {
                        Text("后台整理状态", fontSize = 13.sp, fontWeight = FontWeight.Medium, color = palette.ink)
                        Spacer(Modifier.height(4.dp))
                        StatusRow("分析模型", if (growth.available) "可用" else "不可用（未配置）", palette)
                        StatusRow("回顾状态", reviewStateLabel(growth.review), palette)
                        StatusRow("排队 / 运行任务", "${growth.pending} 个", palette)
                        StatusRow("待整理日记素材", "${growth.drafts} 份", palette)
                        StatusRow("累计失败任务", "${growth.failed} 个", palette)
                        Text(
                            "后台整理不是实时推送：聊天成功结束只是排队整理，稍后刷新两个列表查看即可，不会自动重提任务。",
                            fontSize = 11.sp,
                            color = palette.inkSoft,
                            lineHeight = 16.sp,
                            modifier = Modifier.padding(top = 4.dp),
                        )
                    }
                }
            }

            item(key = "review") {
                Surface(
                    shape = RoundedCornerShape(12.dp),
                    color = palette.bubble,
                    border = BorderStroke(1.dp, palette.line),
                    modifier = Modifier.fillMaxWidth(),
                ) {
                    Column(modifier = Modifier.padding(horizontal = 12.dp, vertical = 10.dp)) {
                        Text("历史回顾", fontSize = 13.sp, fontWeight = FontWeight.Medium, color = palette.ink)
                        Spacer(Modifier.height(4.dp))
                        Text(
                            "默认只整理新对话。回顾 7 天 / 30 天是从授权时刻往前滚动相应天数；「全部」处理所有仍保存的纯文字用户消息（每条最多 500 字，跳过附件、工具、内部消息、历史压缩总结、不可靠拆分及疑似敏感文本）。",
                            fontSize = 11.5.sp,
                            color = palette.inkSoft,
                            lineHeight = 17.sp,
                        )
                        Spacer(Modifier.height(8.dp))
                        Row(horizontalArrangement = Arrangement.spacedBy(8.dp), modifier = Modifier.fillMaxWidth()) {
                            ReviewChip("最近 7 天", reviewDays == 7, palette, writing, Modifier.weight(1f)) { onReviewDays(7) }
                            ReviewChip("最近 30 天", reviewDays == 30, palette, writing, Modifier.weight(1f)) { onReviewDays(30) }
                            ReviewChip("全部", reviewDays == 0, palette, writing, Modifier.weight(1f)) { onReviewDays(0) }
                        }
                        Spacer(Modifier.height(8.dp))
                        val running = growth.review == "running"
                        val canReview = !writing && !running && reviewDays != null && memoryOn && growth.available
                        Surface(
                            onClick = { if (canReview) onRequestReview() },
                            enabled = canReview,
                            shape = RoundedCornerShape(10.dp),
                            color = if (canReview) palette.accent else palette.softFill,
                            modifier = Modifier.fillMaxWidth(),
                        ) {
                            Text(
                                text = when {
                                    running -> "回顾进行中…"
                                    else -> "开始回顾"
                                },
                                fontSize = 13.sp,
                                color = if (canReview) Color.White else palette.inkSoft,
                                textAlign = TextAlign.Center,
                                modifier = Modifier.fillMaxWidth().padding(vertical = 10.dp),
                            )
                        }
                        val hint = when {
                            !memoryOn -> "先打开自动记忆开关，才能提交历史回顾。"
                            !growth.available -> "分析模型不可用，暂时无法提交回顾。"
                            running -> "回顾进行中，完成后可刷新查看。"
                            reviewDays == null -> "先选择回顾范围（7 天 / 30 天 / 全部），再开始回顾。"
                            else -> "提交前会再次确认；回顾仅入队，不是同步生成。"
                        }
                        Text(
                            hint,
                            fontSize = 11.sp,
                            color = palette.inkSoft,
                            lineHeight = 16.sp,
                            modifier = Modifier.padding(top = 5.dp),
                        )
                    }
                }
            }
        }

        item(key = "clear") {
            Surface(
                shape = RoundedCornerShape(12.dp),
                color = palette.bubble,
                border = BorderStroke(1.dp, palette.line),
                modifier = Modifier.fillMaxWidth(),
            ) {
                Column(modifier = Modifier.padding(horizontal = 12.dp, vertical = 10.dp)) {
                    Text("清空全部", fontSize = 13.sp, fontWeight = FontWeight.Medium, color = palette.ink)
                    Spacer(Modifier.height(4.dp))
                    Text(
                        text = if (legacy || growth == null) {
                            "清空会删除全部长期记忆（当前 ${old.items.size} 条），保留开关状态，不删除聊天记录。清空后无法恢复。"
                        } else {
                            "清空会删除全部长期记忆、成长记录（画像 / 事实 / 事项 / 日记）、待整理素材和任务，保留开关状态，不删除聊天记录；即使列表为空也可以清空残留素材和任务。清空后无法恢复。"
                        },
                        fontSize = 11.5.sp,
                        color = palette.inkSoft,
                        lineHeight = 17.sp,
                    )
                    Spacer(Modifier.height(8.dp))
                    Surface(
                        onClick = { if (!writing) onClearAll() },
                        enabled = !writing,
                        shape = RoundedCornerShape(10.dp),
                        color = palette.pinkMist,
                        modifier = Modifier.fillMaxWidth(),
                    ) {
                        Text(
                            text = if (writing) "处理中…" else "清空全部记忆与素材",
                            fontSize = 13.sp,
                            color = MemoryErrorColor,
                            textAlign = TextAlign.Center,
                            modifier = Modifier.fillMaxWidth().padding(vertical = 10.dp),
                        )
                    }
                }
            }
        }
    }
}

@Composable
private fun StatusRow(label: String, value: String, palette: DeckPalette) {
    Row(
        verticalAlignment = Alignment.CenterVertically,
        modifier = Modifier.fillMaxWidth().padding(vertical = 3.dp),
    ) {
        Text(label, fontSize = 11.5.sp, color = palette.inkSoft)
        Spacer(Modifier.weight(1f))
        Text(value, fontSize = 11.5.sp, color = palette.ink)
    }
}

@Composable
private fun ReviewChip(
    text: String,
    selected: Boolean,
    palette: DeckPalette,
    writing: Boolean,
    modifier: Modifier = Modifier,
    onClick: () -> Unit,
) {
    Surface(
        onClick = { if (!writing) onClick() },
        enabled = !writing,
        shape = RoundedCornerShape(9.dp),
        color = if (selected) palette.pinkMist else palette.softFill,
        border = BorderStroke(1.dp, if (selected) palette.accent else Color.Transparent),
        modifier = modifier,
    ) {
        Text(
            text = text,
            fontSize = 12.sp,
            color = if (selected) palette.accent else palette.inkSoft,
            textAlign = TextAlign.Center,
            maxLines = 1,
            modifier = Modifier.fillMaxWidth().padding(vertical = 8.dp, horizontal = 2.dp),
        )
    }
}
