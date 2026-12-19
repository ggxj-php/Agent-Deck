package com.agentdeck.app.ui

import android.widget.Toast
import androidx.compose.foundation.BorderStroke
import androidx.compose.foundation.background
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
import com.agentdeck.app.data.MemoryItem
import com.agentdeck.app.data.MemorySnapshot
import com.agentdeck.app.ui.theme.DeckPalette
import kotlinx.coroutines.launch

/** 单条记忆字数上限 / 每人最多条数（和服务端校验保持一致）。 */
internal const val MEMORY_MAX_CHARS = 160
internal const val MEMORY_MAX_ITEMS = 200

/**
 * 编辑框提交前的校验：返回要显示的错误，没问题返回 null。
 * 空内容 / 超长在本地就挡住，不白跑一趟服务端。
 */
internal fun memoryEditError(draft: String): String? {
    val text = draft.trim()
    return when {
        text.isEmpty() -> "内容不能为空"
        text.length > MEMORY_MAX_CHARS -> "单条最多 $MEMORY_MAX_CHARS 字"
        else -> null
    }
}

/**
 * 「我的记忆」面板（20261219 文档 §5）。
 *
 * 要点：
 * - 打开先 `GET /api/memory`，把响应头 `X-Memory-Scope` 存下来，之后所有写请求都带上它
 *   和 `X-Memory-Action: 1`（服务端用来挡旧面板 / 旧账号的写入）；
 * - 写操作同一时间只允许一个在途（[writing]），返回的快照就是界面数据，不本地猜；
 * - 401 / 412：立刻清空内存里的旧条目和开关并关闭面板，提示重新打开/登录；
 * - 关闭状态下列表仍可查看、删除、清空，只是不能编辑（隐藏编辑按钮；
 *   服务端也会以 409 拒绝）；
 * - 切后台（ON_STOP）把快照和 scope 从内存里清掉，回前台重新拉取；
 * - 面板销毁（退出 / 换账号 / 返回）时快照随组合一起丢弃，不落盘。
 */
@Composable
fun MemoryScreen(palette: DeckPalette, onBack: () -> Unit) {
    val scope = rememberCoroutineScope()
    val context = LocalContext.current
    val api = DeckApp.instance.api
    val lifecycleOwner = LocalLifecycleOwner.current

    var loading by remember { mutableStateOf(true) }
    var snapshot by remember { mutableStateOf<MemorySnapshot?>(null) }
    var error by remember { mutableStateOf<String?>(null) }
    var writing by remember { mutableStateOf(false) }
    var editing by remember { mutableStateOf<MemoryItem?>(null) }
    var pendingDelete by remember { mutableStateOf<MemoryItem?>(null) }
    var confirmClear by remember { mutableStateOf(false) }

    // 每次清空本地快照（切后台 / 401 / 412）都 +1；请求发出时记下 epoch，
    // 回来对不上就丢掉——迟到的响应不能覆盖已经清空或重新拉取的新状态
    var epoch by remember { mutableStateOf(0) }
    var reloadOnResume by remember { mutableStateOf(false) }
    var alive by remember { mutableStateOf(true) }
    DisposableEffect(Unit) { onDispose { alive = false } }

    fun toast(text: String) = Toast.makeText(context, text, Toast.LENGTH_SHORT).show()

    fun clearLocal() {
        epoch += 1
        snapshot = null
        writing = false
        error = null
    }

    /** 身份 / 作用域失效：清空旧内容、关掉面板，绝不让旧账号的数据留在界面上。 */
    fun expire(message: String) {
        clearLocal()
        toast(message)
        onBack()
    }

    suspend fun reload(first: Boolean) {
        val myEpoch = epoch
        if (first) loading = true
        try {
            val fresh = api.memory()
            if (!alive || myEpoch != epoch) return
            snapshot = fresh
            error = null
        } catch (e: DeckException) {
            if (!alive || myEpoch != epoch) return
            when (e.code) {
                401 -> expire("登录已失效，请重新登录")
                412 -> expire("登录状态变了，请重新打开「我的记忆」")
                else -> error = e.message.orEmpty().ifBlank { "加载失败（${e.code}）" }
            }
        } catch (_: Exception) {
            if (!alive || myEpoch != epoch) return
            error = "网络异常，请稍后重试"
        } finally {
            if (alive && myEpoch == epoch) loading = false
        }
    }

    /**
     * 发一个写请求。同一时间只允许一个在途；成功后一律用服务端返回的最新快照重绘。
     * 失败时保留当前列表，只显示错误原因，不展示虚假成功。
     */
    fun write(action: suspend (MemorySnapshot) -> MemorySnapshot, onDone: () -> Unit = {}) {
        if (writing) return
        val base = snapshot ?: return
        if (base.scope.isEmpty()) {
            error = "会话状态不完整，请返回后重新打开「我的记忆」"
            return
        }
        val myEpoch = epoch
        writing = true
        error = null
        scope.launch {
            try {
                val next = action(base)
                if (!alive || myEpoch != epoch) return@launch
                snapshot = next
                onDone()
            } catch (e: DeckException) {
                if (!alive || myEpoch != epoch) return@launch
                when (e.code) {
                    401 -> expire("登录已失效，请重新登录")
                    412 -> expire("登录状态变了，请重新打开「我的记忆」")
                    404 -> {
                        // 条目不见了（或不属于当前账号）：刷新列表，提示用户重新看
                        error = "这条记忆已经不在了，已刷新列表"
                        runCatching { api.memory() }.onSuccess { if (alive && myEpoch == epoch) snapshot = it }
                    }
                    409 -> error = e.message.orEmpty().ifBlank { "记忆当前已关闭，不能编辑" }
                    else -> error = e.message.orEmpty().ifBlank { "操作失败（${e.code}）" }
                }
            } catch (_: Exception) {
                if (alive && myEpoch == epoch) error = "网络异常，这次没有保存成功，请重试"
            } finally {
                if (alive && myEpoch == epoch) writing = false
            }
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
                        scope.launch { reload(first = snapshot == null) }
                    }
                }
                else -> Unit
            }
        }
        lifecycleOwner.lifecycle.addObserver(observer)
        onDispose { lifecycleOwner.lifecycle.removeObserver(observer) }
    }

    androidx.activity.compose.BackHandler { onBack() }

    val current = snapshot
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
                .padding(start = 6.dp, end = 10.dp, top = 6.dp, bottom = 14.dp),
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
                            current == null && loading -> "正在加载…"
                            current == null -> "读取失败"
                            current.enabled -> "已开启 · ${current.items.size} / $MEMORY_MAX_ITEMS 条"
                            else -> "已关闭 · ${current.items.size} / $MEMORY_MAX_ITEMS 条"
                        },
                        fontSize = 11.sp,
                        color = palette.inkSoft,
                    )
                }
                IconButton(
                    onClick = { if (!writing) scope.launch { reload(first = snapshot == null) } },
                    enabled = !writing,
                ) {
                    Icon(
                        Icons.Rounded.Refresh,
                        contentDescription = "刷新",
                        tint = palette.inkSoft,
                    )
                }
            }
        }

        when {
            current == null && loading -> Box(
                modifier = Modifier.fillMaxSize(),
                contentAlignment = Alignment.Center,
            ) {
                CircularProgressIndicator(color = palette.accent, strokeWidth = 2.dp)
            }

            current == null -> Column(
                modifier = Modifier
                    .fillMaxWidth()
                    .padding(28.dp),
                horizontalAlignment = Alignment.CenterHorizontally,
            ) {
                Icon(Icons.Rounded.ErrorOutline, contentDescription = null, tint = palette.inkSoft)
                Spacer(Modifier.height(8.dp))
                Text(error ?: "没读到记忆内容", fontSize = 13.sp, color = palette.inkSoft)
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

            else -> MemoryBody(
                snapshot = current,
                writing = writing,
                error = error,
                palette = palette,
                onToggleEnabled = { want ->
                    write({ api.setMemoryEnabled(want, it.scope) })
                },
                onEdit = { editing = it },
                onDelete = { pendingDelete = it },
                onClearAll = { confirmClear = true },
            )
        }
    }

    // ---------------- 编辑弹窗 ----------------
    editing?.let { item ->
        var draft by remember(item.id) { mutableStateOf(item.text) }
        val localError = if (draft.isEmpty()) null else memoryEditError(draft)
        AlertDialog(
            onDismissRequest = { if (!writing) editing = null },
            containerColor = Color.White,
            title = { Text("编辑记忆", fontSize = 17.sp, color = palette.ink) },
            text = {
                Column {
                    OutlinedTextField(
                        value = draft,
                        onValueChange = { draft = it.take(MEMORY_MAX_CHARS) },
                        placeholder = { Text("要记住的内容", fontSize = 13.sp) },
                        colors = OutlinedTextFieldDefaults.colors(
                            focusedBorderColor = palette.accent,
                            unfocusedBorderColor = palette.line,
                            cursorColor = palette.accent,
                        ),
                        modifier = Modifier.fillMaxWidth(),
                    )
                    Row(modifier = Modifier.fillMaxWidth().padding(top = 4.dp)) {
                        val shownError = localError ?: error
                        Text(
                            text = shownError ?: "",
                            fontSize = 11.sp,
                            color = MaterialThemeError,
                            modifier = Modifier.weight(1f),
                        )
                        Text(
                            text = "${draft.length} / $MEMORY_MAX_CHARS",
                            fontSize = 11.sp,
                            color = if (draft.length >= MEMORY_MAX_CHARS) MaterialThemeError else palette.inkSoft,
                        )
                    }
                }
            },
            confirmButton = {
                val text = draft.trim()
                val canSave = !writing && memoryEditError(draft) == null && text != item.text
                TextButton(
                    enabled = canSave,
                    onClick = {
                        write({ api.editMemory(item.id, text, it.scope) }) { editing = null }
                    },
                ) {
                    Text(
                        text = if (writing) "保存中…" else "保存",
                        color = if (canSave) palette.accent else palette.inkSoft.copy(alpha = 0.5f),
                    )
                }
            },
            dismissButton = {
                TextButton(onClick = { editing = null }, enabled = !writing) {
                    Text("取消", color = palette.inkSoft)
                }
            },
        )
    }

    // ---------------- 删除确认 ----------------
    pendingDelete?.let { item ->
        AlertDialog(
            onDismissRequest = { if (!writing) pendingDelete = null },
            containerColor = Color.White,
            title = { Text("删除这条记忆？", fontSize = 17.sp, color = palette.ink) },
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
                        write({ api.deleteMemory(item.id, it.scope) }) { pendingDelete = null }
                    },
                ) { Text(if (writing) "删除中…" else "删除", color = MaterialThemeError) }
            },
            dismissButton = {
                TextButton(onClick = { pendingDelete = null }, enabled = !writing) {
                    Text("取消", color = palette.inkSoft)
                }
            },
        )
    }

    // ---------------- 清空确认 ----------------
    if (confirmClear && current != null) {
        AlertDialog(
            onDismissRequest = { if (!writing) confirmClear = false },
            containerColor = Color.White,
            title = { Text("清空全部记忆？", fontSize = 17.sp, color = palette.ink) },
            text = {
                Text(
                    "共 ${current.items.size} 条，清空后无法恢复；开关状态会保留。",
                    fontSize = 13.sp,
                    color = palette.inkSoft,
                )
            },
            confirmButton = {
                TextButton(
                    enabled = !writing,
                    onClick = {
                        write({ api.clearMemory(it.scope) }) { confirmClear = false }
                    },
                ) { Text(if (writing) "清空中…" else "清空", color = MaterialThemeError) }
            },
            dismissButton = {
                TextButton(onClick = { confirmClear = false }, enabled = !writing) {
                    Text("取消", color = palette.inkSoft)
                }
            },
        )
    }
}

private val MaterialThemeError = Color(0xFFD9534F)

@Composable
private fun MemoryBody(
    snapshot: MemorySnapshot,
    writing: Boolean,
    error: String?,
    palette: DeckPalette,
    onToggleEnabled: (Boolean) -> Unit,
    onEdit: (MemoryItem) -> Unit,
    onDelete: (MemoryItem) -> Unit,
    onClearAll: () -> Unit,
) {
    LazyColumn(
        modifier = Modifier.fillMaxSize(),
        contentPadding = PaddingValues(start = 14.dp, end = 14.dp, top = 4.dp, bottom = 20.dp),
        verticalArrangement = Arrangement.spacedBy(10.dp),
    ) {
        item(key = "intro") {
            Text(
                text = "开启后仅自动记录你之后新发出的偏好和事实，单条最多 $MEMORY_MAX_CHARS 字、" +
                    "最多保留 $MEMORY_MAX_ITEMS 条；关闭后记忆保留但不再用于对话；删除单条和清空全部无法恢复。",
                fontSize = 11.5.sp,
                color = palette.inkSoft,
                modifier = Modifier.padding(horizontal = 2.dp),
            )
        }

        item(key = "switch") {
            Surface(
                shape = RoundedCornerShape(12.dp),
                color = palette.bubble,
                border = BorderStroke(1.dp, palette.line),
                modifier = Modifier.fillMaxWidth(),
            ) {
                Row(
                    verticalAlignment = Alignment.CenterVertically,
                    modifier = Modifier
                        .fillMaxWidth()
                        .padding(horizontal = 12.dp, vertical = 10.dp),
                ) {
                    Column(modifier = Modifier.weight(1f)) {
                        Text("自动记住关于我的信息", fontSize = 13.5.sp, color = palette.ink)
                        Text(
                            "关闭后已有条目保留，但不再召回、也不会再自动保存",
                            fontSize = 11.sp,
                            color = palette.inkSoft,
                            modifier = Modifier.padding(top = 2.dp),
                        )
                    }
                    Spacer(Modifier.width(8.dp))
                    Switch(
                        checked = snapshot.enabled,
                        onCheckedChange = onToggleEnabled,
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

        if (error != null) {
            item(key = "error") {
                Surface(
                    shape = RoundedCornerShape(10.dp),
                    color = MaterialThemeError.copy(alpha = 0.08f),
                    modifier = Modifier.fillMaxWidth(),
                ) {
                    Row(
                        verticalAlignment = Alignment.CenterVertically,
                        modifier = Modifier.padding(horizontal = 10.dp, vertical = 8.dp),
                    ) {
                        Icon(
                            Icons.Rounded.ErrorOutline,
                            contentDescription = null,
                            tint = MaterialThemeError,
                            modifier = Modifier.size(15.dp),
                        )
                        Spacer(Modifier.width(6.dp))
                        Text(error, fontSize = 12.sp, color = MaterialThemeError)
                    }
                }
            }
        }

        item(key = "listHead") {
            Row(
                verticalAlignment = Alignment.CenterVertically,
                modifier = Modifier
                    .fillMaxWidth()
                    .padding(top = 2.dp),
            ) {
                Text(
                    text = "已记住的条目",
                    fontSize = 12.5.sp,
                    fontWeight = FontWeight.Medium,
                    color = palette.ink,
                    modifier = Modifier.weight(1f),
                )
                Text(
                    text = "${snapshot.items.size} / $MEMORY_MAX_ITEMS",
                    fontSize = 11.sp,
                    color = palette.inkSoft,
                )
                if (snapshot.items.isNotEmpty()) {
                    Spacer(Modifier.width(4.dp))
                    TextButton(
                        onClick = onClearAll,
                        enabled = !writing,
                        contentPadding = PaddingValues(horizontal = 8.dp, vertical = 0.dp),
                    ) {
                        Text("清空全部", fontSize = 12.sp, color = MaterialThemeError)
                    }
                }
            }
        }

        if (snapshot.items.isEmpty()) {
            item(key = "empty") {
                Surface(
                    shape = RoundedCornerShape(12.dp),
                    color = palette.bubble,
                    border = BorderStroke(1.dp, palette.line),
                    modifier = Modifier.fillMaxWidth(),
                ) {
                    Column(modifier = Modifier.padding(horizontal = 14.dp, vertical = 18.dp)) {
                        Text(
                            text = if (snapshot.enabled) "还没有记住任何信息" else "还没有记住任何信息",
                            fontSize = 13.sp,
                            color = palette.ink,
                        )
                        Text(
                            text = if (snapshot.enabled) {
                                "在聊天里提到你的偏好或事实，模型会通过工具自动保存到这里。"
                            } else {
                                "打开上面的开关后，新对话里提到的偏好和事实才会自动保存。"
                            },
                            fontSize = 11.5.sp,
                            color = palette.inkSoft,
                            modifier = Modifier.padding(top = 4.dp),
                        )
                    }
                }
            }
        }

        items(items = snapshot.items, key = { it.id }) { item ->
            MemoryRow(
                item = item,
                enabled = snapshot.enabled,
                writing = writing,
                palette = palette,
                onEdit = { onEdit(item) },
                onDelete = { onDelete(item) },
            )
        }
    }
}

@Composable
private fun MemoryRow(
    item: MemoryItem,
    enabled: Boolean,
    writing: Boolean,
    palette: DeckPalette,
    onEdit: () -> Unit,
    onDelete: () -> Unit,
) {
    Surface(
        shape = RoundedCornerShape(12.dp),
        color = palette.bubble,
        border = BorderStroke(1.dp, palette.line),
        modifier = Modifier.fillMaxWidth(),
    ) {
        Column(modifier = Modifier.padding(start = 12.dp, end = 6.dp, top = 10.dp, bottom = 4.dp)) {
            Text(
                text = item.text,
                fontSize = 13.sp,
                color = palette.ink,
                modifier = Modifier.padding(end = 6.dp),
            )
            Row(
                horizontalArrangement = Arrangement.End,
                modifier = Modifier.fillMaxWidth(),
            ) {
                // 关闭状态下不能编辑（服务端也会 409），删除/清空仍然可用
                if (enabled) {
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
                    Text("删除", fontSize = 12.sp, color = MaterialThemeError)
                }
            }
        }
    }
}
