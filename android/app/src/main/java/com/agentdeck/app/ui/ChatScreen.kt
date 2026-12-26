package com.agentdeck.app.ui
import android.os.SystemClock
import androidx.compose.ui.input.pointer.pointerInput

import androidx.compose.ui.platform.LocalContext

import androidx.compose.ui.graphics.Color

import androidx.compose.foundation.interaction.collectIsDraggedAsState


import androidx.compose.animation.AnimatedVisibility
import androidx.compose.animation.fadeIn
import androidx.compose.animation.fadeOut
import androidx.compose.animation.scaleIn
import androidx.compose.animation.scaleOut
import androidx.compose.foundation.background
import androidx.compose.foundation.border
import androidx.compose.foundation.clickable
import androidx.compose.foundation.gestures.animateScrollBy
import androidx.compose.foundation.gestures.scrollBy
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.PaddingValues
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.Spacer
import androidx.compose.foundation.layout.fillMaxHeight
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.height
import androidx.compose.foundation.layout.heightIn
import androidx.compose.foundation.layout.imePadding
import androidx.compose.foundation.layout.navigationBarsPadding
import androidx.compose.foundation.layout.offset
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.size
import androidx.compose.foundation.layout.statusBarsPadding
import androidx.compose.foundation.layout.width
import androidx.compose.foundation.layout.widthIn
import androidx.compose.foundation.lazy.LazyColumn
import androidx.compose.foundation.lazy.items
import androidx.compose.foundation.lazy.rememberLazyListState
import androidx.compose.foundation.rememberScrollState
import androidx.compose.foundation.verticalScroll
import androidx.compose.foundation.shape.CircleShape
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.material.icons.Icons
import androidx.compose.material.icons.rounded.Add
import androidx.compose.material.icons.rounded.DeleteOutline
import androidx.compose.material.icons.rounded.ExpandLess
import androidx.compose.material.icons.rounded.ExpandMore
import androidx.compose.material.icons.rounded.Memory
import androidx.compose.material.icons.rounded.MoreHoriz
import androidx.compose.material.icons.rounded.Movie
import androidx.compose.material.icons.rounded.KeyboardArrowDown
import androidx.compose.material.icons.rounded.KeyboardArrowUp
import androidx.compose.material.icons.rounded.Menu
import androidx.compose.material3.AlertDialog
import androidx.compose.material3.CircularProgressIndicator
import androidx.compose.material3.DrawerValue
import androidx.compose.material3.ExperimentalMaterial3Api
import androidx.compose.material3.Icon
import androidx.compose.material3.IconButton
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.ModalDrawerSheet
import androidx.compose.material3.ModalNavigationDrawer
import androidx.compose.material3.OutlinedTextField
import androidx.compose.material3.OutlinedTextFieldDefaults
import androidx.compose.material3.Scaffold
import androidx.compose.material3.SnackbarHost
import androidx.compose.material3.SnackbarHostState
import androidx.compose.material3.Surface
import androidx.compose.material3.Text
import androidx.compose.material3.TextButton
import androidx.compose.material3.rememberDrawerState
import androidx.compose.runtime.Composable
import androidx.compose.runtime.LaunchedEffect
import androidx.compose.runtime.derivedStateOf
import androidx.compose.runtime.getValue
import androidx.compose.runtime.key
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.rememberCoroutineScope
import androidx.compose.runtime.rememberUpdatedState
import androidx.compose.runtime.saveable.rememberSaveable
import androidx.compose.runtime.setValue
import androidx.compose.runtime.snapshotFlow
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.draw.clip
import androidx.compose.ui.draw.shadow
import androidx.compose.ui.graphics.Brush
import androidx.compose.ui.graphics.vector.ImageVector
import androidx.compose.ui.layout.ContentScale
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.text.input.PasswordVisualTransformation
import androidx.compose.ui.text.style.TextOverflow
import androidx.compose.ui.unit.dp
import androidx.compose.ui.unit.sp
import coil.compose.AsyncImage
import com.agentdeck.app.BuildConfig
import com.agentdeck.app.data.SessionSummary
import com.agentdeck.app.ui.components.Composer
import com.agentdeck.app.ui.components.DownloadCenterScreen
import com.agentdeck.app.ui.components.MessageItem
import com.agentdeck.app.ui.components.DeckAvatar
import com.agentdeck.app.ui.components.ImagePreview
import com.agentdeck.app.ui.theme.LocalPalette
import kotlinx.coroutines.delay
import kotlinx.coroutines.isActive
import kotlinx.coroutines.launch
import java.text.SimpleDateFormat
import java.util.Date
import java.util.Locale

@OptIn(ExperimentalMaterial3Api::class)
@Composable
fun ChatScreen(state: ChatUiState, viewModel: ChatViewModel) {
    val palette = LocalPalette.current
    val drawerState = rememberDrawerState(DrawerValue.Closed)
    val scope = rememberCoroutineScope()
    val snackbar = remember { SnackbarHostState() }
    var pendingDelete by remember { mutableStateOf<SessionSummary?>(null) }
    var showPasswordDialog by remember { mutableStateOf(false) }
    var showAccount by remember { mutableStateOf(false) }
    var showDownloads by remember { mutableStateOf(false) }
    var showVideos by remember { mutableStateOf(false) }
    var showMemory by remember { mutableStateOf(false) }
    var showCosmos by remember { mutableStateOf(false) }
    var showShoal by remember { mutableStateOf(false) }
    // 从「我的记忆」进入星海时，返回要回到记忆中心；从侧边栏进入则回聊天
    var cosmosFromMemory by remember { mutableStateOf(false) }
    var showBindEmail by remember { mutableStateOf(false) }
    var showEmailReset by remember { mutableStateOf(false) }
    var showIssues by remember { mutableStateOf(false) }
    var showSkills by remember { mutableStateOf(false) }
    var showTakeover by remember { mutableStateOf(false) }
    var confirmExit by remember { mutableStateOf(false) }
    val activity = LocalContext.current as? android.app.Activity

    // 返回键：抽屉开着先收抽屉；否则问一句再退出（和网页端 close 确认一个意思）
    androidx.activity.compose.BackHandler(
        enabled = !showDownloads && !showVideos && !showMemory && !showCosmos && !showShoal &&
            !showIssues && !showSkills && !showTakeover,
    ) {
        if (drawerState.isOpen) {
            scope.launch { drawerState.close() }
        } else {
            confirmExit = true
        }
    }

    if (confirmExit) {
        AlertDialog(
            onDismissRequest = { confirmExit = false },
            containerColor = Color.White,
            title = { Text("退出应用", fontSize = 17.sp, color = palette.ink) },
            text = {
                Text(
                    "确定要退出 Agent Deck 吗？",
                    fontSize = 13.sp,
                    color = palette.inkSoft,
                )
            },
            confirmButton = {
                androidx.compose.material3.TextButton(
                    onClick = {
                        confirmExit = false
                        activity?.finish()
                    },
                ) { Text("退出", color = palette.accent) }
            },
            dismissButton = {
                androidx.compose.material3.TextButton(onClick = { confirmExit = false }) {
                    Text("取消", color = palette.inkSoft)
                }
            },
        )
    }

    if (showDownloads) {
        DownloadCenterScreen(palette) { showDownloads = false }
        return
    }

    if (showVideos) {
        VideosScreen(palette) { showVideos = false }
        return
    }

    if (showCosmos) {
        CosmosScreen(
            account = state.account,
            onBack = {
                showCosmos = false
                if (cosmosFromMemory) {
                    cosmosFromMemory = false
                    showMemory = true
                }
            },
            onOpenMemory = {
                cosmosFromMemory = false
                showCosmos = false
                showMemory = true
            },
        )
        return
    }

    if (showMemory) {
        MemoryScreen(
            palette = palette,
            onBack = { showMemory = false },
            onOpenCosmos = {
                showMemory = false
                cosmosFromMemory = true
                showCosmos = true
            },
        )
        return
    }

    if (showShoal) {
        val currentSession = state.sessions.firstOrNull { it.id == state.currentSessionId }
        ShoalRecordScreen(
            palette = palette,
            sessionId = state.currentSessionId,
            sessionTitle = currentSession?.title.orEmpty(),
            onBack = { showShoal = false },
        )
        return
    }

    if (showIssues) {
        IssueScreen(palette) { showIssues = false }
        return
    }

    if (showSkills) {
        SkillsScreen(palette) { showSkills = false }
        return
    }

    if (showTakeover) {
        TakeoverScreen(palette) { showTakeover = false }
        return
    }

    LaunchedEffect(state.toast) {
        state.toast?.let { message ->
            snackbar.showSnackbar(message)
            viewModel.dismissToast()
        }
    }

    ModalNavigationDrawer(
        drawerState = drawerState,
        gesturesEnabled = !state.busy,
        drawerContent = {
            ModalDrawerSheet(
                drawerState = drawerState,
                drawerContainerColor = palette.bubble,
                modifier = Modifier.width(300.dp),
            ) {
                DrawerContent(
                    state = state,
                    palette = palette,
                    onNewSession = {
                        scope.launch { drawerState.close() }
                        viewModel.newSession()
                    },
                    onOpenSession = { id ->
                        scope.launch { drawerState.close() }
                        viewModel.openSession(id)
                    },
                    onDeleteSession = { pendingDelete = it },
                    onLogout = viewModel::logout,
                    onChangePassword = { showPasswordDialog = true },
                    // 这几个都会切到整页，或者弹提示条：抽屉不收起来的话，回来时抽屉还开着，
                    // 「已是最新版本」这种提示条又会被抽屉压在下面看不见
                    onOpenDownloads = {
                        scope.launch { drawerState.close() }
                        showDownloads = true
                    },
                    onOpenIssues = {
                        scope.launch { drawerState.close() }
                        showIssues = true
                    },
                    onOpenSkills = {
                        scope.launch { drawerState.close() }
                        showSkills = true
                    },
                    onOpenVideos = {
                        scope.launch { drawerState.close() }
                        showVideos = true
                    },
                    onOpenMemory = {
                        scope.launch { drawerState.close() }
                        showMemory = true
                    },
                    onOpenCosmos = {
                        scope.launch { drawerState.close() }
                        cosmosFromMemory = false
                        showCosmos = true
                    },
                    onOpenShoal = {
                        scope.launch { drawerState.close() }
                        showShoal = true
                    },
                    onOpenTakeover = {
                        scope.launch { drawerState.close() }
                        showTakeover = true
                    },
                    onCheckUpdate = {
                        scope.launch { drawerState.close() }
                        viewModel.checkForUpdate(manual = true)
                    },
                    onOpenAccount = { showAccount = true },
                    onBindEmail = {
                        scope.launch { drawerState.close() }
                        showBindEmail = true
                    },
                )
            }
        },
    ) {
        Scaffold(
            containerColor = palette.bg,
            snackbarHost = { SnackbarHost(snackbar) },
            topBar = {
                ChatHeader(
                    state = state,
                    palette = palette,
                    onMenu = { scope.launch { drawerState.open() } },
                    onNewSession = viewModel::newSession,
                    onToggleThinking = viewModel::toggleThinking,
                )
            },
            bottomBar = {
                Column(
                    modifier = Modifier
                        .background(palette.bubble)
                        .navigationBarsPadding()
                        .imePadding(),
                ) {
                    ContextBar(state, palette)
                    // 切换会话、新建会话、删除当前会话都会改 currentSessionId。
                    // 用会话 id 当组合键重建 Composer，把上一个会话的图片、文件、
                    // 上传中的附件和输入框文字一起销毁，避免旧附件被发给新会话。
                    key(state.currentSessionId) {
                        Composer(
                            busy = state.busy,
                            persona = state.persona,
                            palette = palette,
                            onSend = { text, images, files -> viewModel.send(text, images, files) },
                            onStop = viewModel::stop,
                        )
                    }
                }
            },
        ) { padding ->
            MessageList(
                state = state,
                palette = palette,
                modifier = Modifier.padding(padding),
                onPreview = { ImagePreview.show(it) },
                onAskPick = viewModel::pickAsk,
                onContinue = viewModel::continueGeneration,
                onResend = viewModel::resend,
                onTodoToggle = viewModel::toggleTodo,
                onLoadOlder = viewModel::loadOlder,
            )
        }
    }

    pendingDelete?.let { session ->
        AlertDialog(
            onDismissRequest = { pendingDelete = null },
            containerColor = palette.bubble,
            title = { Text("删掉这条会话？") },
            text = { Text("「${session.title}」的历史会一起删掉，删了找不回来。") },
            confirmButton = {
                TextButton(onClick = { viewModel.deleteSession(session.id); pendingDelete = null }) {
                    Text("删除", color = MaterialTheme.colorScheme.error)
                }
            },
            dismissButton = {
                TextButton(onClick = { pendingDelete = null }) { Text("留着", color = palette.inkSoft) }
            },
        )
    }

    if (showPasswordDialog) {
        PasswordDialog(
            palette = palette,
            onDismiss = { showPasswordDialog = false },
            onSubmit = { oldPassword, newPassword ->
                viewModel.changePassword(oldPassword, newPassword)
                showPasswordDialog = false
            },
        )
    }

    // 用户中心：对齐网页端 #user-modal（邀请码复制 / 注册时间 / 会话数 / 改密码 / 退出）
    if (showAccount) {
        AccountSheet(
            state = state,
            palette = palette,
            onDismiss = { showAccount = false },
            onRefresh = viewModel::refreshAccount,
            onChangePassword = {
                showAccount = false
                showPasswordDialog = true
            },
            onLogout = {
                showAccount = false
                viewModel.logout()
            },
            onSetServer = viewModel::setServerUrl,
            onBindEmail = {
                showAccount = false
                showBindEmail = true
            },
            onResetByEmail = {
                showAccount = false
                showEmailReset = true
            },
        )
    }

    if (showBindEmail) {
        BindEmailDialog(
            palette = palette,
            onDismiss = { showBindEmail = false },
            onBound = viewModel::updateAccount,
        )
    }

    if (showEmailReset) {
        ResetByEmailDialog(
            palette = palette,
            emails = state.account?.emails?.map { it.email }.orEmpty(),
            onDismiss = { showEmailReset = false },
        )
    }

    state.update?.let { info ->
        UpdateDialog(info, palette, onDismiss = viewModel::dismissUpdate)
    }
}

@Composable
private fun UpdateDialog(
    info: com.agentdeck.app.data.UpdateInfo,
    palette: com.agentdeck.app.ui.theme.DeckPalette,
    onDismiss: () -> Unit,
) {
    val context = androidx.compose.ui.platform.LocalContext.current
    AlertDialog(
        onDismissRequest = onDismiss,
        containerColor = palette.bubble,
        title = { Text("发现新版本 v${info.versionName}") },
        text = {
            Column {
                Text(
                    text = info.notes.ifBlank { "修复了一些问题，建议更新。" },
                    fontSize = 13.sp,
                    lineHeight = 19.sp,
                    color = palette.ink,
                )
                Spacer(Modifier.height(10.dp))
                Text(
                    text = "更新包从服务器下载",
                    fontSize = 11.sp,
                    color = palette.inkSoft,
                )
            }
        },
        confirmButton = {
            TextButton(
                onClick = {
                    val intent = android.content.Intent(
                        android.content.Intent.ACTION_VIEW,
                        android.net.Uri.parse(info.url),
                    ).addFlags(android.content.Intent.FLAG_ACTIVITY_NEW_TASK)
                    runCatching { context.startActivity(intent) }
                    onDismiss()
                },
            ) { Text("去服务器下载", color = palette.accent) }
        },
        dismissButton = {
            TextButton(onClick = onDismiss) { Text("稍后", color = palette.inkSoft) }
        },
    )
}

/** 改密码：旧密码 + 新密码 + 确认，和网页端「改密码」一致（至少 8 位）。 */
@Composable
private fun PasswordDialog(
    palette: com.agentdeck.app.ui.theme.DeckPalette,
    onDismiss: () -> Unit,
    onSubmit: (String, String) -> Unit,
) {
    var oldPassword by remember { mutableStateOf("") }
    var newPassword by remember { mutableStateOf("") }
    var repeatPassword by remember { mutableStateOf("") }
    var localError by remember { mutableStateOf<String?>(null) }

    AlertDialog(
        onDismissRequest = onDismiss,
        containerColor = palette.bubble,
        title = { Text("修改密码") },
        text = {
            Column {
                OutlinedTextField(
                    value = oldPassword,
                    onValueChange = { oldPassword = it.take(128) },
                    label = { Text("当前密码", fontSize = 12.5.sp) },
                    singleLine = true,
                    visualTransformation = PasswordVisualTransformation(),
                    colors = OutlinedTextFieldDefaults.colors(
                        focusedBorderColor = palette.accent,
                        unfocusedBorderColor = palette.line,
                        focusedLabelColor = palette.accent,
                        cursorColor = palette.accent,
                    ),
                    modifier = Modifier.fillMaxWidth(),
                )
                Spacer(Modifier.height(8.dp))
                OutlinedTextField(
                    value = newPassword,
                    onValueChange = { newPassword = it.take(128) },
                    label = { Text("新密码（至少 8 位）", fontSize = 12.5.sp) },
                    singleLine = true,
                    visualTransformation = PasswordVisualTransformation(),
                    colors = OutlinedTextFieldDefaults.colors(
                        focusedBorderColor = palette.accent,
                        unfocusedBorderColor = palette.line,
                        focusedLabelColor = palette.accent,
                        cursorColor = palette.accent,
                    ),
                    modifier = Modifier.fillMaxWidth(),
                )
                Spacer(Modifier.height(8.dp))
                OutlinedTextField(
                    value = repeatPassword,
                    onValueChange = { repeatPassword = it.take(128) },
                    label = { Text("再输一次新密码", fontSize = 12.5.sp) },
                    singleLine = true,
                    visualTransformation = PasswordVisualTransformation(),
                    colors = OutlinedTextFieldDefaults.colors(
                        focusedBorderColor = palette.accent,
                        unfocusedBorderColor = palette.line,
                        focusedLabelColor = palette.accent,
                        cursorColor = palette.accent,
                    ),
                    modifier = Modifier.fillMaxWidth(),
                )
                localError?.let {
                    Spacer(Modifier.height(6.dp))
                    Text(it, fontSize = 11.5.sp, color = MaterialTheme.colorScheme.error)
                }
            }
        },
        confirmButton = {
            TextButton(
                onClick = {
                    localError = when {
                        oldPassword.isEmpty() -> "当前密码得填"
                        newPassword.length < 8 -> "新密码至少 8 位"
                        newPassword != repeatPassword -> "两次输入的新密码不一样"
                        else -> null
                    }
                    if (localError == null) onSubmit(oldPassword, newPassword)
                },
            ) { Text("确认修改", color = palette.accent) }
        },
        dismissButton = {
            TextButton(onClick = onDismiss) { Text("取消", color = palette.inkSoft) }
        },
    )
}

/* ---------------- 用户中心（网页端 #user-modal 的移动版） ---------------- */

@OptIn(ExperimentalMaterial3Api::class)
@Composable
private fun AccountSheet(
    state: ChatUiState,
    palette: com.agentdeck.app.ui.theme.DeckPalette,
    onDismiss: () -> Unit,
    onRefresh: () -> Unit,
    onChangePassword: () -> Unit,
    onLogout: () -> Unit,
    onSetServer: (String) -> Unit,
    onBindEmail: () -> Unit,
    onResetByEmail: () -> Unit,
) {
    val sheetState = androidx.compose.material3.rememberModalBottomSheetState(skipPartiallyExpanded = true)
    val clipboard = androidx.compose.ui.platform.LocalClipboardManager.current
    val context = LocalContext.current
    var copied by remember { mutableStateOf(false) }
    var editingServer by remember { mutableStateOf(false) }
    var serverInput by remember(state.serverUrl) { mutableStateOf(state.serverUrl) }

    LaunchedEffect(Unit) { onRefresh() }
    LaunchedEffect(copied) {
        if (copied) {
            delay(1600)
            copied = false
        }
    }

    androidx.compose.material3.ModalBottomSheet(
        onDismissRequest = onDismiss,
        sheetState = sheetState,
        containerColor = palette.bubble,
    ) {
        Column(
            modifier = Modifier
                .fillMaxWidth()
                .navigationBarsPadding()
                .padding(horizontal = 18.dp)
                .padding(bottom = 16.dp),
        ) {
            Row(verticalAlignment = Alignment.CenterVertically) {
                DeckAvatar(
                    url = state.persona.avatarUrl(state.serverUrl, state.avatarVersion),
                    modifier = Modifier
                        .size(54.dp)
                        .shadow(6.dp, CircleShape)
                        .clip(CircleShape),
                )
                Spacer(Modifier.width(12.dp))
                Column(modifier = Modifier.weight(1f)) {
                    Text(
                        text = state.account?.name ?: "未登录",
                        fontSize = 17.sp,
                        fontWeight = FontWeight.Bold,
                        color = palette.ink,
                    )
                    Text(
                        text = if (state.account?.isAdmin == true) "管理员 · 用户中心" else "用户中心",
                        fontSize = 12.sp,
                        color = palette.inkSoft,
                    )
                }
            }

            Spacer(Modifier.height(16.dp))

            // 邀请码：点一下复制（网页端 #user-invite 也是这个交互，方便发给朋友注册）
            val invite = state.account?.inviteCode.orEmpty()
            if (invite.isNotEmpty()) {
                Surface(
                    onClick = {
                        clipboard.setText(androidx.compose.ui.text.AnnotatedString(invite))
                        copied = true
                    },
                    color = palette.softFill,
                    shape = RoundedCornerShape(10.dp),
                    modifier = Modifier.fillMaxWidth(),
                ) {
                    Row(
                        verticalAlignment = Alignment.CenterVertically,
                        modifier = Modifier.padding(horizontal = 12.dp, vertical = 10.dp),
                    ) {
                        Column(modifier = Modifier.weight(1f)) {
                            Text("我的邀请码", fontSize = 11.sp, color = palette.inkSoft)
                            Spacer(Modifier.height(2.dp))
                            Text(
                                text = invite,
                                fontSize = 15.sp,
                                fontWeight = FontWeight.SemiBold,
                                color = palette.ink,
                            )
                        }
                        Text(
                            text = if (copied) "已复制" else "点击复制",
                            fontSize = 11.5.sp,
                            color = palette.accent,
                        )
                    }
                }
                Spacer(Modifier.height(12.dp))
            }

            // 我的邮箱：列出后端返回的全部已验证邮箱，没有时给绑定入口
            Text(
                text = "我的邮箱",
                fontSize = 12.5.sp,
                fontWeight = FontWeight.Medium,
                color = palette.ink,
            )
            Spacer(Modifier.height(6.dp))
            val emails = state.account?.emails.orEmpty()
            if (emails.isEmpty()) {
                Text(
                    text = if (!state.account?.email.isNullOrBlank()) {
                        state.account?.email.orEmpty()
                    } else {
                        "还没有绑定邮箱，绑定后可用邮箱登录和找回密码"
                    },
                    fontSize = 12.sp,
                    color = palette.inkSoft,
                    lineHeight = 17.sp,
                )
            } else {
                emails.forEach { info ->
                    Surface(
                        color = palette.softFill,
                        shape = RoundedCornerShape(9.dp),
                        modifier = Modifier.fillMaxWidth().padding(bottom = 5.dp),
                    ) {
                        Row(
                            verticalAlignment = Alignment.CenterVertically,
                            modifier = Modifier.padding(horizontal = 10.dp, vertical = 7.dp),
                        ) {
                            Column(modifier = Modifier.weight(1f)) {
                                Text(
                                    text = info.email,
                                    fontSize = 12.5.sp,
                                    color = palette.ink,
                                    maxLines = 1,
                                    overflow = TextOverflow.Ellipsis,
                                )
                                val sourceLabel = when (info.source) {
                                    "register" -> "注册邮箱"
                                    "bind" -> "绑定邮箱"
                                    else -> info.source.ifBlank { "已验证" }
                                }
                                Text(
                                    text = sourceLabel + " · 已验证",
                                    fontSize = 10.sp,
                                    color = palette.inkSoft,
                                )
                            }
                        }
                    }
                }
            }
            TextButton(
                onClick = onBindEmail,
                contentPadding = androidx.compose.foundation.layout.PaddingValues(horizontal = 0.dp, vertical = 4.dp),
            ) {
                Text("＋ 绑定新邮箱", fontSize = 12.5.sp, color = palette.accent)
            }

            Spacer(Modifier.height(6.dp))
            AccountInfoRow("注册时间", formatAccountDate(state.account?.createdAt ?: 0.0), palette)
            AccountInfoRow("我的会话", "${state.accountSessions} 条", palette)
            if (BuildConfig.ALLOW_SERVER_SWITCH) {
                AccountInfoRow(
                    label = "服务器",
                    value = state.serverUrl.ifBlank { "未配置" },
                    palette = palette,
                    trailing = "切换",
                    onTrailing = {
                        serverInput = state.serverUrl
                        editingServer = !editingServer
                    },
                )

                if (editingServer) {
                    Spacer(Modifier.height(8.dp))
                    OutlinedTextField(
                        value = serverInput,
                        onValueChange = { serverInput = it.take(200) },
                        singleLine = true,
                        label = { Text("服务器地址（如 https://你的域名）", fontSize = 11.5.sp) },
                        colors = OutlinedTextFieldDefaults.colors(
                            focusedBorderColor = palette.accent,
                            unfocusedBorderColor = palette.line,
                            focusedLabelColor = palette.accent,
                            cursorColor = palette.accent,
                        ),
                        modifier = Modifier.fillMaxWidth(),
                    )
                    Spacer(Modifier.height(6.dp))
                    Row(horizontalArrangement = Arrangement.spacedBy(8.dp)) {
                        TextButton(onClick = {
                            val url = serverInput.trim()
                            if (url.isNotEmpty()) {
                                editingServer = false
                                onDismiss()
                                onSetServer(url)
                            }
                        }) { Text("保存并重连", color = palette.accent, fontSize = 13.sp) }
                        TextButton(onClick = { editingServer = false }) {
                            Text("取消", color = palette.inkSoft, fontSize = 13.sp)
                        }
                    }
                }
            } else {
                // 上线的私有包：地址写死，只读展示，没有「切换」
                AccountInfoRow(
                    label = "服务器",
                    value = state.serverUrl.ifBlank { "已内置" },
                    palette = palette,
                )
            }

            Spacer(Modifier.height(14.dp))

            Row(horizontalArrangement = Arrangement.spacedBy(8.dp)) {
                AccountAction("改密码", palette, onChangePassword, Modifier.weight(1f))
                AccountAction("用邮箱改密码", palette, onResetByEmail, Modifier.weight(1f))
            }
            if (state.account?.isAdmin == true) {
                Spacer(Modifier.height(8.dp))
                AccountAction(
                    text = "管理员后台",
                    palette = palette,
                    onClick = {
                        val intent = android.content.Intent(
                            android.content.Intent.ACTION_VIEW,
                            android.net.Uri.parse(state.serverUrl.trimEnd('/') + "/admin"),
                        ).addFlags(android.content.Intent.FLAG_ACTIVITY_NEW_TASK)
                        runCatching { context.startActivity(intent) }
                    },
                    modifier = Modifier.fillMaxWidth(),
                )
            }
            Spacer(Modifier.height(8.dp))
            AccountAction(
                text = "退出登录",
                palette = palette,
                onClick = onLogout,
                modifier = Modifier.fillMaxWidth(),
                danger = true,
            )
        }
    }
}

@Composable
private fun AccountInfoRow(
    label: String,
    value: String,
    palette: com.agentdeck.app.ui.theme.DeckPalette,
    trailing: String? = null,
    onTrailing: (() -> Unit)? = null,
) {
    Row(
        verticalAlignment = Alignment.CenterVertically,
        modifier = Modifier
            .fillMaxWidth()
            .padding(vertical = 7.dp),
    ) {
        Text(label, fontSize = 12.5.sp, color = palette.inkSoft)
        Spacer(Modifier.weight(1f))
        Text(
            text = value,
            fontSize = 12.5.sp,
            color = palette.ink,
            maxLines = 1,
            overflow = TextOverflow.Ellipsis,
            modifier = Modifier.widthIn(max = 210.dp),
        )
        if (trailing != null && onTrailing != null) {
            Spacer(Modifier.width(8.dp))
            Text(
                text = trailing,
                fontSize = 12.sp,
                color = palette.accent,
                modifier = Modifier
                    .clip(RoundedCornerShape(6.dp))
                    .clickable(onClick = onTrailing)
                    .padding(horizontal = 4.dp, vertical = 2.dp),
            )
        }
    }
}

@Composable
private fun AccountAction(
    text: String,
    palette: com.agentdeck.app.ui.theme.DeckPalette,
    onClick: () -> Unit,
    modifier: Modifier = Modifier,
    danger: Boolean = false,
) {
    Surface(
        onClick = onClick,
        shape = RoundedCornerShape(10.dp),
        color = if (danger) palette.pinkMist else palette.softFill,
        modifier = modifier,
    ) {
        Text(
            text = text,
            fontSize = 13.sp,
            color = if (danger) MaterialTheme.colorScheme.error else palette.ink,
            textAlign = androidx.compose.ui.text.style.TextAlign.Center,
            modifier = Modifier
                .fillMaxWidth()
                .padding(vertical = 11.dp),
        )
    }
}

/** 注册时间只显示到天：`2026-10-31`。 */
private fun formatAccountDate(epochSeconds: Double): String {
    if (epochSeconds <= 0) return "—"
    return runCatching {
        SimpleDateFormat("yyyy-MM-dd", Locale.getDefault()).format(Date((epochSeconds * 1000).toLong()))
    }.getOrDefault("—")
}

/* ---------------- 顶栏 ---------------- */

@Composable
private fun ChatHeader(
    state: ChatUiState,
    palette: com.agentdeck.app.ui.theme.DeckPalette,
    onMenu: () -> Unit,
    onNewSession: () -> Unit,
    onToggleThinking: () -> Unit,
) {
    Column(
        modifier = Modifier
            .fillMaxWidth()
            .background(Brush.linearGradient(listOf(palette.pinkPale, palette.pinkMist)))
            .statusBarsPadding(),
    ) {
        Row(
            verticalAlignment = Alignment.CenterVertically,
            modifier = Modifier
                .fillMaxWidth()
                .padding(start = 14.dp, end = 14.dp, top = 8.dp, bottom = 8.dp),
        ) {
            // 汉堡按钮：半透明白圆，和网页端 #side-toggle 一致
            Surface(
                onClick = onMenu,
                shape = CircleShape,
                color = android.graphics.Color.WHITE.let { androidx.compose.ui.graphics.Color(it) }
                    .copy(alpha = 0.55f),
                modifier = Modifier.size(34.dp),
            ) {
                Box(contentAlignment = Alignment.Center) {
                    Icon(
                        Icons.Rounded.Menu,
                        contentDescription = "会话",
                        modifier = Modifier.size(18.dp),
                        tint = palette.ink,
                    )
                }
            }
            Spacer(Modifier.width(10.dp))

            DeckAvatar(
                url = state.persona.avatarUrl(state.serverUrl, state.avatarVersion),
                modifier = Modifier
                    .size(38.dp)
                    .shadow(6.dp, CircleShape)
                    .clip(CircleShape)
                    .border(2.dp, androidx.compose.ui.graphics.Color.White, CircleShape),
            )
            Spacer(Modifier.width(10.dp))

            Column(modifier = Modifier.weight(1f)) {
                Text(
                    text = state.persona.name,
                    fontSize = 15.sp,
                    fontWeight = FontWeight.Bold,
                    color = palette.ink,
                    maxLines = 1,
                    overflow = TextOverflow.Ellipsis,
                )
                Text(
                    text = when {
                        state.busy -> state.persona.statusThinking.ifBlank { "正在思考…" }
                        else -> state.persona.statusOnline.ifBlank { "在线" }
                    },
                    fontSize = 12.sp,
                    color = palette.pinkDeep,
                    maxLines = 1,
                    overflow = TextOverflow.Ellipsis,
                )
            }

            ThinkToggle(enabled = state.thinking, palette = palette, onToggle = onToggleThinking)
            Spacer(Modifier.width(8.dp))
            Surface(
                onClick = onNewSession,
                enabled = !state.busy,
                shape = RoundedCornerShape(999.dp),
                color = androidx.compose.ui.graphics.Color.Transparent,
                modifier = Modifier
                    .shadow(3.dp, RoundedCornerShape(999.dp))
                    .background(
                        Brush.linearGradient(listOf(palette.accent, palette.pinkDeep)),
                        RoundedCornerShape(999.dp),
                    ),
            ) {
                Text(
                    text = "新会话",
                    fontSize = 13.sp,
                    color = androidx.compose.ui.graphics.Color.White,
                    modifier = Modifier.padding(horizontal = 14.dp, vertical = 8.dp),
                )
            }
        }
        Box(
            modifier = Modifier
                .fillMaxWidth()
                .height(1.dp)
                .background(palette.line),
        )
    }
}

@Composable
private fun ThinkToggle(
    enabled: Boolean,
    palette: com.agentdeck.app.ui.theme.DeckPalette,
    onToggle: () -> Unit,
) {
    Row(
        verticalAlignment = Alignment.CenterVertically,
        modifier = Modifier
            .clip(RoundedCornerShape(999.dp))
            .background(androidx.compose.ui.graphics.Color.White.copy(alpha = 0.65f))
            .clickable(onClick = onToggle)
            .padding(horizontal = 9.dp, vertical = 5.dp),
    ) {
        Text(
            text = "思考",
            fontSize = 11.sp,
            color = if (enabled) palette.accent else palette.inkSoft,
        )
        Spacer(Modifier.width(5.dp))
        Box(
            modifier = Modifier
                .size(width = 26.dp, height = 14.dp)
                .clip(CircleShape)
                .background(if (enabled) palette.accent else palette.line),
        ) {
            Box(
                modifier = Modifier
                    .offset(x = if (enabled) 13.dp else 2.dp, y = 2.dp)
                    .size(10.dp)
                    .clip(CircleShape)
                    .background(androidx.compose.ui.graphics.Color.White),
            )
        }
    }
}

/* ---------------- 上下文条（在输入框上方，和网页端一致） ---------------- */

@Composable
private fun ContextBar(state: ChatUiState, palette: com.agentdeck.app.ui.theme.DeckPalette) {
    val usage = state.context
    if (!usage.known || usage.limit <= 0) return
    val ratio = (usage.percent / 100.0).toFloat().coerceIn(0f, 1f)
    Row(
        verticalAlignment = Alignment.CenterVertically,
        modifier = Modifier
            .fillMaxWidth()
            .background(palette.bubble)
            .padding(start = 12.dp, end = 12.dp, top = 7.dp),
    ) {
        Text("上下文", fontSize = 11.5.sp, color = palette.inkSoft)
        Spacer(Modifier.width(8.dp))
        Box(
            modifier = Modifier
                .weight(1f)
                .height(5.dp)
                .clip(RoundedCornerShape(999.dp))
                .background(palette.trackFill),
        ) {
            Box(
                modifier = Modifier
                    .fillMaxWidth(ratio)
                    .height(5.dp)
                    .clip(RoundedCornerShape(999.dp))
                    .background(Brush.horizontalGradient(listOf(palette.pink, palette.accent))),
            )
        }
        Spacer(Modifier.width(8.dp))
        Text(
            text = "${"%.1f".format(usage.percent)}% · ${usage.tokens / 1000}k / ${usage.limit / 1000}k",
            fontSize = 11.5.sp,
            color = palette.inkSoft,
        )
    }
}

/* ---------------- 消息列表 ---------------- */

@Composable
private fun MessageList(
    state: ChatUiState,
    palette: com.agentdeck.app.ui.theme.DeckPalette,
    modifier: Modifier = Modifier,
    onPreview: (String) -> Unit,
    onAskPick: (Long, Int, String) -> Unit,
    onContinue: () -> Unit,
    onResend: (UiMessage) -> Unit,
    onTodoToggle: (Long) -> Unit,
    onLoadOlder: () -> Unit,
) {
    val listState = rememberLazyListState()
    val scope = rememberCoroutineScope()
    val latestMessages by rememberUpdatedState(state.messages)
    val streaming by rememberUpdatedState(state.busy)

    // 是否贴着底部：最后一条完整露出、且离底不超过 120px 才算「跟随中」
    fun pinned(): Boolean {
        val info = listState.layoutInfo
        val last = info.visibleItemsInfo.lastOrNull() ?: return true
        return last.index == info.totalItemsCount - 1 &&
            (last.offset + last.size - info.viewportEndOffset) <= 120
    }

    val showJump by remember {
        derivedStateOf {
            latestMessages.isNotEmpty() && !pinned()
        }
    }

    // 列表是否停在最顶上（第一条消息就是首条）。翻页入口只在此时露出来。
    val atTop by remember {
        derivedStateOf {
            listState.firstVisibleItemIndex == 0 && listState.firstVisibleItemScrollOffset == 0
        }
    }

    // 自动跟随：生成期间默认贴着底部；用户拖动就停，不抢。
    // 以前用 pinned() 当前置条件，内容一长就被判成「没贴底」从而再也不滚，所以改成开关模型。
    var following by remember { mutableStateOf(true) }
    // 最近一次手指落屏的时间。自动跟随要躲开这个时刻：
    // scrollToItem 和点击同一帧发生的话，Compose 会把这次 tap 当成为滚动让路直接取消，
    // 表现出来就是「点了没反应」——切后台回来正在补历史、列表自己还在滚的时候最常见。
    var touchAt by remember { mutableStateOf(0L) }
    val dragging by listState.interactionSource.collectIsDraggedAsState()
    LaunchedEffect(dragging) {
        if (dragging) following = false
    }
    LaunchedEffect(state.currentSessionId) {
        following = true
    }
    LaunchedEffect(state.busy) {
        if (state.busy) following = true
    }

    // 打开会话 / 新消息到达：直接贴到最新一条，不用用户自己滑。
    // 一次到位（scrollOffset 超大会被夹到最大滚动量），别先落到消息开头再跳到底。
    //
    // key 用「最后一条的 id」而不是「消息条数」：往上翻旧页是往头部插，
    // 条数变了但最后一条没变，这时候绝不能把人拽到底部去。
    LaunchedEffect(state.currentSessionId, latestMessages.lastOrNull()?.id) {
        val messages = latestMessages
        if (following && messages.isNotEmpty()) {
            listState.scrollToItem(messages.lastIndex, scrollOffset = 1_000_000)
        }
    }

    // 分页游标失效、整段换成了全量历史：列表被整体替换，key 全变了，滚动位置会飘。
    // 按 ViewModel 算好的偏移把用户原来在读的地方锚回去。
    LaunchedEffect(state.historyResetToken) {
        if (state.historyResetToken == 0) return@LaunchedEffect
        val target = state.historyResetAnchor
            .coerceIn(0, (latestMessages.size - 1).coerceAtLeast(0))
        if (latestMessages.isNotEmpty()) listState.scrollToItem(target)
    }

    // 滚到顶自动翻页。只在「用户自己滑上来」时触发：打开会话时列表也会先停在顶部，
    // 那会儿 following 还是 true，不该顺手多拉一页；翻完页列表会锚在原来的第一条消息上
    // （index 变成 30 左右），也就不会再连着触发。
    //
    // 这里必须把「是否正在拖动」一起观察：只盯 firstVisibleItemIndex 的话，一旦某次到顶
    // 恰好被 busy / loadingOlder 挡掉（比如任务还在跑），索引就停在 0 不再变化，
    // 用户再怎么往上滑都不会再触发——看起来就是「翻页彻底失效」，只有退出去重进才恢复。
    // 盯着 (index, dragging) 这个二元组，每次松手在顶部都会重新给一次机会。
    LaunchedEffect(listState, state.currentSessionId) {
        snapshotFlow { listState.firstVisibleItemIndex to listState.isScrollInProgress }
            .collect { (index, scrolling) ->
                if (index == 0 && !scrolling && !following) onLoadOlder()
            }
    }

    // 长任务跑完那一刻，用户可能正停在顶部等着翻页（刚才被 busy 挡了）。
    // 任务一结束补一次，不用他再滑一下。
    val latestState by rememberUpdatedState(state)
    LaunchedEffect(state.busy) {
        if (state.busy) return@LaunchedEffect
        if (latestState.hasMoreHistory && !following && listState.firstVisibleItemIndex == 0) {
            onLoadOlder()
        }
    }

    // 只有正在流式输出、且用户没有接管时才跟随；空闲时这个循环什么都不做。
    LaunchedEffect(listState, following, streaming) {
        while (isActive) {
            delay(80)
            if (!streaming || !following) continue
            // 手指刚碰过屏幕：这一会儿不滚，把点击让给子元素
            if (SystemClock.uptimeMillis() - touchAt < 700L) continue
            val messages = latestMessages
            if (messages.isEmpty()) continue
            if (listState.isScrollInProgress) continue
            // 贴底只做一步：以前是 scrollToItem(lastIndex) + scrollBy(1e6)，
            // 等于每 80ms 先跳到「最后一条消息的开头」再跳到底。长消息时这一跳会
            // 把内容在顶部和底部之间来回抖（一帧里看不出来，但输入事件正好落在这两段
            // 之间时，手指下的卡片就被抖走了，点击被判成越界取消——「点了没反应」）。
            val info = listState.layoutInfo
            val last = info.visibleItemsInfo.lastOrNull() ?: continue
            if (last.index != info.totalItemsCount - 1) {
                // 最后一条还没露出来：一次跳到底（scrollOffset 会被夹到最大滚动量）
                listState.scrollToItem(info.totalItemsCount - 1, scrollOffset = 1_000_000)
            } else {
                // 已经贴着了：只补「还差多少像素」，不动别的
                val overflow = last.offset + last.size - info.viewportEndOffset
                if (overflow > 0) listState.scrollBy(overflow.toFloat())
            }
        }
    }

    Box(modifier = modifier.fillMaxSize()) {
        if (state.messages.isEmpty()) EmptyHero(state, palette)
        LazyColumn(
            state = listState,
            modifier = Modifier
                .fillMaxSize()
                .pointerInput(Unit) {
                    // 只记触屏时刻，交给上面的自动跟随去避让。
                    // 以前这里是「任何一次触摸就 following = false」，结果点一下工具卡片，
                    // 后面整轮回复都不再自动贴底了；真正的接管交给拖动判定。
                    awaitPointerEventScope {
                        while (true) {
                            awaitPointerEvent(androidx.compose.ui.input.pointer.PointerEventPass.Initial)
                            touchAt = SystemClock.uptimeMillis()
                        }
                    }
                },
            contentPadding = PaddingValues(horizontal = 12.dp, vertical = 2.dp),
        ) {
            items(
                items = state.messages,
                // 带上 role/开始时间兜底，万一外层 id 撞了也不至于整页崩
                key = { "${it.id}:${it.role}:${it.startedAt}" },
                contentType = { it.role.name },
            ) { message ->
                MessageItem(
                    message = message,
                    baseUrl = state.serverUrl,
                    palette = palette,
                    avatarUrl = state.persona.avatarUrl(state.serverUrl, state.avatarVersion),
                    onPreview = onPreview,
                    onAskPick = onAskPick,
                    onContinue = onContinue,
                    onResend = onResend,
                    onTodoToggle = onTodoToggle,
                )
            }
            item { Spacer(Modifier.height(8.dp)) }
        }

        // 翻旧页的入口浮在顶部，不占列表。
        // 放进 LazyColumn 当第一行会踩一个坑：列表滚动锚点会钉在那一行上，
        // 旧消息插在它后面，用户正在读的内容就被整屏顶掉了。
        //
        // 只在列表真停在顶部时才露出来：常驻会把正文盖住，用户读中间那段时很碍事。
        // 到了顶部就有明确入口（和网页端那颗按钮等价），自动加载被 busy 挡掉也不至于没路走。
        if (atTop && (state.loadingOlder || state.olderError != null || state.hasMoreHistory)) {
            OlderTip(
                loading = state.loadingOlder,
                error = state.olderError,
                busy = state.busy,
                palette = palette,
                onClick = onLoadOlder,
                modifier = Modifier
                    .align(Alignment.TopCenter)
                    .padding(top = 6.dp),
            )
        }

        // 和网页端右下角那个「↓」一样：翻上去了就冒出来，点一下回到最新
        AnimatedVisibility(
            visible = showJump,
            enter = fadeIn() + scaleIn(initialScale = 0.8f),
            exit = fadeOut() + scaleOut(targetScale = 0.8f),
            modifier = Modifier
                .align(Alignment.BottomEnd)
                .padding(end = 14.dp, bottom = 18.dp),
        ) {
            Surface(
                onClick = {
                    following = true
                    scope.launch {
                        val messages = latestMessages
                        if (messages.isEmpty()) return@launch
                        listState.animateScrollToItem(messages.lastIndex)
                        listState.animateScrollBy(500_000f)
                    }
                },
                shape = CircleShape,
                color = palette.bubble,
                shadowElevation = 8.dp,
                border = androidx.compose.foundation.BorderStroke(1.dp, palette.line),
                modifier = Modifier.size(36.dp),
            ) {
                Box(contentAlignment = Alignment.Center) {
                    Icon(
                        Icons.Rounded.KeyboardArrowDown,
                        contentDescription = "回到底部",
                        tint = palette.accent,
                        modifier = Modifier.size(20.dp),
                    )
                }
            }
        }
    }
}

/**
 * 翻旧页的入口：还有更早的消息时是一颗「加载更早」按钮，加载中转圈，失败可点重试。
 *
 * 它是浮在列表上的，不是列表的一行 —— 列表行会成为滚动锚点，旧消息插进来时
 * 用户正在读的位置会被顶掉一屏。
 */
@Composable
private fun OlderTip(
    loading: Boolean,
    error: String?,
    busy: Boolean,
    palette: com.agentdeck.app.ui.theme.DeckPalette,
    onClick: () -> Unit,
    modifier: Modifier = Modifier,
) {
    // 正在回复时不让翻：流式追加和往上翻同时改列表，容易把正在生成的那条合坏。
    // 这里明确显示成灰色不可点，比「点了一下什么也没发生」清楚。
    val enabled = !loading && !busy
    Surface(
        color = palette.bubble,
        shape = RoundedCornerShape(999.dp),
        border = androidx.compose.foundation.BorderStroke(1.dp, palette.line),
        shadowElevation = 4.dp,
        modifier = modifier.then(
            if (enabled) Modifier.clickable(onClick = onClick) else Modifier,
        ),
    ) {
        Row(
            modifier = Modifier.padding(horizontal = 12.dp, vertical = 6.dp),
            verticalAlignment = Alignment.CenterVertically,
        ) {
            when {
                loading -> {
                    CircularProgressIndicator(
                        modifier = Modifier.size(12.dp),
                        strokeWidth = 1.5.dp,
                        color = palette.accent,
                    )
                    Spacer(Modifier.width(6.dp))
                    Text("正在加载更早的消息…", fontSize = 11.5.sp, color = palette.inkSoft)
                }

                error != null -> Text(
                    text = "${error}，点此重试",
                    fontSize = 11.5.sp,
                    color = MaterialTheme.colorScheme.error,
                )

                busy -> Text(
                    text = "回复结束后可加载更早",
                    fontSize = 11.5.sp,
                    color = palette.inkSoft.copy(alpha = 0.55f),
                )

                else -> {
                    Icon(
                        Icons.Rounded.KeyboardArrowUp,
                        contentDescription = null,
                        tint = palette.inkSoft,
                        modifier = Modifier.size(14.dp),
                    )
                    Spacer(Modifier.width(4.dp))
                    Text("加载更早", fontSize = 11.5.sp, color = palette.inkSoft)
                }
            }
        }
    }
}

@Composable
private fun EmptyHero(state: ChatUiState, palette: com.agentdeck.app.ui.theme.DeckPalette) {
    Column(
        modifier = Modifier
            .fillMaxSize()
            .padding(horizontal = 32.dp),
        horizontalAlignment = Alignment.CenterHorizontally,
        verticalArrangement = Arrangement.Center,
    ) {
        DeckAvatar(
            url = state.persona.avatarUrl(state.serverUrl, state.avatarVersion),
            modifier = Modifier
                .size(84.dp)
                .shadow(10.dp, CircleShape)
                .clip(CircleShape)
                .border(2.dp, androidx.compose.ui.graphics.Color.White, CircleShape),
        )
        Spacer(Modifier.height(14.dp))
        Text(
            text = state.persona.welcome.ifBlank { "有什么想聊的？" },
            fontSize = 15.sp,
            color = palette.ink,
        )
        Spacer(Modifier.height(6.dp))
        Text(
            text = "发条消息开始吧",
            fontSize = 12.sp,
            color = palette.inkSoft,
        )
    }
}

/* ---------------- 抽屉 ---------------- */

/**
 * 侧栏（20261219 文档 §2 改版）：
 *
 *   1. 身份区（头像 / 名字 / 邀请码点按复制）
 *   2. 唯一的主色实心按钮「新会话」
 *   3. 快捷入口一行：我的视频 | 我的记忆（并排等宽）
 *   4. 历史会话：占满剩余高度、独立纵向滚动
 *   5. 底部「更多」：默认折叠一行，点开把管理员后台 / 接管浏览器 / 技能 / 下载管理 /
 *      检查更新 / 意见反馈 / 改密码 / 退出登录收进去
 *
 * 除「新会话」外不再用高饱和实心卡片，低频入口全在「更多」里，历史区能明显变高。
 */
@Composable
private fun DrawerContent(
    state: ChatUiState,
    palette: com.agentdeck.app.ui.theme.DeckPalette,
    onNewSession: () -> Unit,
    onOpenSession: (String) -> Unit,
    onDeleteSession: (SessionSummary) -> Unit,
    onLogout: () -> Unit,
    onChangePassword: () -> Unit,
    onOpenDownloads: () -> Unit,
    onOpenVideos: () -> Unit,
    onOpenMemory: () -> Unit,
    onOpenCosmos: () -> Unit,
    onOpenShoal: () -> Unit,
    onOpenIssues: () -> Unit,
    onOpenSkills: () -> Unit,
    onOpenTakeover: () -> Unit,
    onCheckUpdate: () -> Unit,
    onOpenAccount: () -> Unit,
    onBindEmail: () -> Unit,
) {
    val clipboard = androidx.compose.ui.platform.LocalClipboardManager.current
    val context = LocalContext.current
    var inviteCopied by remember { mutableStateOf(false) }
    var moreOpen by rememberSaveable { mutableStateOf(false) }
    var confirmLogout by remember { mutableStateOf(false) }
    LaunchedEffect(inviteCopied) {
        if (inviteCopied) {
            delay(1600)
            inviteCopied = false
        }
    }

    Column(
        modifier = Modifier
            .fillMaxHeight()
            .background(palette.bubble)
            .statusBarsPadding()
            .padding(horizontal = 12.dp, vertical = 14.dp),
    ) {
        // 1. 身份区：点头像这一块进用户中心（网页端左侧栏顶部也是这个交互）
        Row(
            verticalAlignment = Alignment.CenterVertically,
            modifier = Modifier
                .fillMaxWidth()
                .clip(RoundedCornerShape(10.dp))
                .clickable(onClick = onOpenAccount)
                .padding(vertical = 2.dp),
        ) {
            DeckAvatar(
                url = state.persona.avatarUrl(state.serverUrl, state.avatarVersion),
                modifier = Modifier
                    .size(44.dp)
                    .clip(CircleShape),
            )
            Spacer(Modifier.width(12.dp))
            Column(modifier = Modifier.weight(1f)) {
                Text(
                    text = state.account?.name ?: "未登录",
                    fontSize = 15.sp,
                    fontWeight = FontWeight.Bold,
                    color = palette.ink,
                    maxLines = 1,
                    overflow = TextOverflow.Ellipsis,
                )
                val invite = state.account?.inviteCode.orEmpty()
                if (invite.isEmpty()) {
                    Text("点这里看账号信息", fontSize = 11.sp, color = palette.inkSoft)
                } else {
                    Text(
                        text = if (inviteCopied) "邀请码已复制" else "邀请码 $invite",
                        fontSize = 11.sp,
                        color = if (inviteCopied) palette.accent else palette.inkSoft,
                        maxLines = 1,
                        overflow = TextOverflow.Ellipsis,
                        modifier = Modifier
                            .clip(RoundedCornerShape(5.dp))
                            .clickable {
                                clipboard.setText(androidx.compose.ui.text.AnnotatedString(invite))
                                inviteCopied = true
                            }
                            .padding(vertical = 1.dp),
                    )
                }
            }
        }

        Spacer(Modifier.height(12.dp))
        // 2. 全侧栏唯一的主色实心按钮
        DrawerPrimaryButton(onClick = onNewSession)

        Spacer(Modifier.height(10.dp))
        // 3. 快捷入口：我的视频｜我的记忆，并排等宽、轻描边
        Row(
            horizontalArrangement = Arrangement.spacedBy(8.dp),
            modifier = Modifier.fillMaxWidth(),
        ) {
            DrawerQuickButton("我的视频", Icons.Rounded.Movie, palette, onOpenVideos, Modifier.weight(1f))
            DrawerQuickButton("我的记忆", Icons.Rounded.Memory, palette, onOpenMemory, Modifier.weight(1f))
        }

        // 没绑定邮箱时显示绑定入口；绑定后隐藏
        if (state.account?.hasAnyEmail != true) {
            Spacer(Modifier.height(8.dp))
            Surface(
                onClick = onBindEmail,
                shape = RoundedCornerShape(10.dp),
                color = palette.softFill,
                border = androidx.compose.foundation.BorderStroke(1.dp, palette.line),
                modifier = Modifier.fillMaxWidth(),
            ) {
                Row(
                    verticalAlignment = Alignment.CenterVertically,
                    modifier = Modifier.padding(horizontal = 10.dp, vertical = 8.dp),
                ) {
                    Text(
                        text = "还没有绑定邮箱",
                        fontSize = 12.sp,
                        color = palette.inkSoft,
                        modifier = Modifier.weight(1f),
                    )
                    Text("绑定邮箱 ›", fontSize = 12.sp, color = palette.accent)
                }
            }
        }

        Spacer(Modifier.height(10.dp))
        // 4. 历史会话：占满剩余高度，自己滚动
        if (state.sessions.isEmpty()) {
            Box(
                modifier = Modifier
                    .weight(1f)
                    .fillMaxWidth(),
                contentAlignment = Alignment.Center,
            ) {
                Text(
                    "还没有会话，点上面「新会话」开始",
                    fontSize = 12.sp,
                    color = palette.inkSoft.copy(alpha = 0.75f),
                )
            }
        } else {
            LazyColumn(
                modifier = Modifier
                    .weight(1f)
                    .fillMaxWidth(),
            ) {
                items(items = state.sessions, key = { it.id }) { session ->
                    SessionRow(
                        session = session,
                        selected = session.id == state.currentSessionId,
                        palette = palette,
                        onClick = { onOpenSession(session.id) },
                        onDelete = { onDeleteSession(session) },
                    )
                }
            }
        }

        // 5. 底部「更多」：默认收起一行，点开是低频入口面板
        Column(modifier = Modifier.fillMaxWidth().padding(top = 4.dp)) {
            Row(
                verticalAlignment = Alignment.CenterVertically,
                modifier = Modifier
                    .fillMaxWidth()
                    .clip(RoundedCornerShape(10.dp))
                    .clickable { moreOpen = !moreOpen }
                    .padding(horizontal = 4.dp, vertical = 8.dp),
            ) {
                Icon(
                    Icons.Rounded.MoreHoriz,
                    contentDescription = null,
                    modifier = Modifier.size(18.dp),
                    tint = palette.inkSoft,
                )
                Spacer(Modifier.width(3.dp))
                Text(
                    text = "更多",
                    fontSize = 12.5.sp,
                    color = palette.inkSoft,
                    modifier = Modifier.weight(1f),
                )
                Icon(
                    imageVector = if (moreOpen) Icons.Rounded.ExpandLess else Icons.Rounded.ExpandMore,
                    contentDescription = if (moreOpen) "收起更多" else "展开更多",
                    modifier = Modifier.size(18.dp),
                    tint = palette.inkSoft,
                )
            }
            AnimatedVisibility(visible = moreOpen) {
                // 面板自身可滚：屏幕矮的时候「更多」仍能完整操作，不会把侧栏撑离屏幕
                Column(
                    modifier = Modifier
                        .fillMaxWidth()
                        .heightIn(max = 330.dp)
                        .verticalScroll(rememberScrollState())
                        .padding(bottom = 2.dp),
                ) {
                    // 管理员入口只给管理员看；占满一行排在最上面，
                    // 免得下面两列网格被挤成半行空洞
                    if (state.account?.isAdmin == true) {
                        DrawerWideButton(
                            text = "管理员后台",
                            palette = palette,
                            onClick = {
                                val intent = android.content.Intent(
                                    android.content.Intent.ACTION_VIEW,
                                    android.net.Uri.parse(state.serverUrl.trimEnd('/') + "/admin"),
                                ).addFlags(android.content.Intent.FLAG_ACTIVITY_NEW_TASK)
                                runCatching { context.startActivity(intent) }
                            },
                        )
                        Spacer(Modifier.height(6.dp))
                    }
                    Row(
                        horizontalArrangement = Arrangement.spacedBy(6.dp),
                        modifier = Modifier.fillMaxWidth(),
                    ) {
                        DrawerFootButton("接管浏览器", palette, onOpenTakeover, Modifier.weight(1f))
                        DrawerFootButton("技能", palette, onOpenSkills, Modifier.weight(1f))
                    }
                    Row(
                        horizontalArrangement = Arrangement.spacedBy(6.dp),
                        modifier = Modifier
                            .fillMaxWidth()
                            .padding(top = 6.dp),
                    ) {
                        DrawerFootButton("下载管理", palette, onOpenDownloads, Modifier.weight(1f))
                        DrawerFootButton("检查更新", palette, onCheckUpdate, Modifier.weight(1f))
                    }
                    Row(
                        horizontalArrangement = Arrangement.spacedBy(6.dp),
                        modifier = Modifier
                            .fillMaxWidth()
                            .padding(top = 6.dp),
                    ) {
                        DrawerFootButton("意见反馈", palette, onOpenIssues, Modifier.weight(1f))
                        DrawerFootButton("改密码", palette, onChangePassword, Modifier.weight(1f))
                    }
                    Row(
                        horizontalArrangement = Arrangement.spacedBy(6.dp),
                        modifier = Modifier
                            .fillMaxWidth()
                            .padding(top = 6.dp),
                    ) {
                        DrawerFootButton("小鱼协作记录", palette, onOpenShoal, Modifier.weight(1f))
                        DrawerFootButton("鱼鱼眼中的你", palette, onOpenCosmos, Modifier.weight(1f))
                    }
                    Spacer(Modifier.height(6.dp))
                    DrawerWideButton(
                        text = "退出登录",
                        palette = palette,
                        danger = true,
                        onClick = { confirmLogout = true },
                    )
                }
            }
        }
        Text(
            text = "Agent Deck v${BuildConfig.VERSION_NAME}",
            fontSize = 10.sp,
            color = palette.inkSoft.copy(alpha = 0.7f),
            modifier = Modifier
                .fillMaxWidth()
                .padding(top = 6.dp),
            textAlign = androidx.compose.ui.text.style.TextAlign.Center,
        )
    }

    if (confirmLogout) {
        AlertDialog(
            onDismissRequest = { confirmLogout = false },
            containerColor = Color.White,
            title = { Text("退出登录", fontSize = 17.sp, color = palette.ink) },
            text = {
                Text(
                    "退出后需要重新输入账号密码，确定退出吗？",
                    fontSize = 13.sp,
                    color = palette.inkSoft,
                )
            },
            confirmButton = {
                androidx.compose.material3.TextButton(
                    onClick = {
                        confirmLogout = false
                        onLogout()
                    },
                ) { Text("退出", color = palette.accent) }
            },
            dismissButton = {
                androidx.compose.material3.TextButton(onClick = { confirmLogout = false }) {
                    Text("取消", color = palette.inkSoft)
                }
            },
        )
    }
}

/** 侧栏唯一的主按钮：实心主色渐变（新会话）。 */
@Composable
private fun DrawerPrimaryButton(onClick: () -> Unit) {
    val palette = LocalPalette.current
    val shape = RoundedCornerShape(12.dp)
    Surface(
        onClick = onClick,
        shape = shape,
        color = Color.Transparent,
        modifier = Modifier
            .fillMaxWidth()
            .shadow(4.dp, shape)
            .clip(shape)
            .background(
                Brush.linearGradient(listOf(palette.accent, palette.pinkDeep)),
                shape,
            ),
    ) {
        Row(
            verticalAlignment = Alignment.CenterVertically,
            horizontalArrangement = Arrangement.Center,
            modifier = Modifier
                .fillMaxWidth()
                .padding(vertical = 11.dp),
        ) {
            Icon(
                Icons.Rounded.Add,
                contentDescription = null,
                modifier = Modifier.size(18.dp),
                tint = Color.White,
            )
            Spacer(Modifier.width(6.dp))
            Text(
                text = "新会话",
                fontSize = 14.sp,
                fontWeight = FontWeight.Medium,
                color = Color.White,
            )
        }
    }
}

/** 快捷入口：轻描边 + 小图标，和视频/记忆并排等宽。 */
@Composable
private fun DrawerQuickButton(
    text: String,
    icon: ImageVector,
    palette: com.agentdeck.app.ui.theme.DeckPalette,
    onClick: () -> Unit,
    modifier: Modifier = Modifier,
) {
    Surface(
        onClick = onClick,
        shape = RoundedCornerShape(10.dp),
        color = palette.bubble,
        border = androidx.compose.foundation.BorderStroke(1.dp, palette.line),
        modifier = modifier,
    ) {
        Row(
            verticalAlignment = Alignment.CenterVertically,
            horizontalArrangement = Arrangement.Center,
            modifier = Modifier
                .fillMaxWidth()
                .padding(vertical = 9.dp, horizontal = 6.dp),
        ) {
            Icon(
                icon,
                contentDescription = null,
                modifier = Modifier.size(15.dp),
                tint = palette.accent,
            )
            Spacer(Modifier.width(5.dp))
            Text(
                text = text,
                fontSize = 12.5.sp,
                color = palette.ink,
                maxLines = 1,
                overflow = TextOverflow.Ellipsis,
            )
        }
    }
}

/** 「更多」里的小按钮（两列网格用）。 */
@Composable
private fun DrawerFootButton(
    text: String,
    palette: com.agentdeck.app.ui.theme.DeckPalette,
    onClick: () -> Unit,
    modifier: Modifier = Modifier,
) {
    Surface(
        onClick = onClick,
        shape = RoundedCornerShape(10.dp),
        color = palette.softFill,
        modifier = modifier,
    ) {
        Text(
            text = text,
            fontSize = 12.5.sp,
            color = palette.inkSoft,
            textAlign = androidx.compose.ui.text.style.TextAlign.Center,
            maxLines = 1,
            overflow = TextOverflow.Ellipsis,
            modifier = Modifier
                .fillMaxWidth()
                .padding(vertical = 9.dp, horizontal = 4.dp),
        )
    }
}

/** 「更多」里占满一行的入口（管理员后台 / 退出登录）。 */
@Composable
private fun DrawerWideButton(
    text: String,
    palette: com.agentdeck.app.ui.theme.DeckPalette,
    onClick: () -> Unit,
    danger: Boolean = false,
) {
    Surface(
        onClick = onClick,
        shape = RoundedCornerShape(10.dp),
        color = if (danger) palette.pinkMist else palette.softFill,
        modifier = Modifier.fillMaxWidth(),
    ) {
        Text(
            text = text,
            fontSize = 12.5.sp,
            color = if (danger) MaterialTheme.colorScheme.error else palette.inkSoft,
            textAlign = androidx.compose.ui.text.style.TextAlign.Center,
            maxLines = 1,
            overflow = TextOverflow.Ellipsis,
            modifier = Modifier
                .fillMaxWidth()
                .padding(vertical = 9.dp),
        )
    }
}

@Composable
private fun SessionRow(
    session: SessionSummary,
    selected: Boolean,
    palette: com.agentdeck.app.ui.theme.DeckPalette,
    onClick: () -> Unit,
    onDelete: () -> Unit,
) {
    Row(
        verticalAlignment = Alignment.CenterVertically,
        modifier = Modifier
            .fillMaxWidth()
            .padding(vertical = 1.dp)
            .clip(RoundedCornerShape(9.dp))
            .background(if (selected) palette.activeFill else androidx.compose.ui.graphics.Color.Transparent)
            .clickable(onClick = onClick)
            .padding(start = 6.dp, end = 2.dp, top = 7.dp, bottom = 7.dp),
    ) {
        Column(modifier = Modifier.weight(1f)) {
            Text(
                text = session.title,
                fontSize = 13.5.sp,
                fontWeight = if (selected) FontWeight.SemiBold else FontWeight.Normal,
                color = if (selected) palette.activeText else palette.ink,
                maxLines = 1,
                overflow = TextOverflow.Ellipsis,
            )
            Text(
                text = "${session.messages} 条 · ${formatTime(session.updatedAt)}",
                fontSize = 10.sp,
                color = palette.inkSoft,
            )
        }
        IconButton(onClick = onDelete, modifier = Modifier.size(26.dp)) {
            Icon(
                Icons.Rounded.DeleteOutline,
                contentDescription = "删除会话",
                modifier = Modifier.size(14.dp),
                tint = palette.inkSoft.copy(alpha = 0.7f),
            )
        }
    }
}

private fun formatTime(epochSeconds: Double): String {
    if (epochSeconds <= 0) return ""
    return runCatching {
        SimpleDateFormat("MM-dd HH:mm", Locale.getDefault()).format(Date((epochSeconds * 1000).toLong()))
    }.getOrDefault("")
}
