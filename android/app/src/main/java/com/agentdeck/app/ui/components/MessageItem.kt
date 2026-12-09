package com.agentdeck.app.ui.components
import androidx.compose.foundation.BorderStroke
import androidx.compose.material3.OutlinedTextField
import androidx.compose.material3.TextButton

import androidx.compose.ui.graphics.asImageBitmap
import androidx.compose.ui.input.pointer.pointerInput

import androidx.compose.animation.core.animateFloatAsState
import androidx.compose.ui.draw.alpha
import kotlinx.coroutines.delay

import androidx.compose.material.icons.rounded.ContentCopy
import androidx.compose.material.icons.rounded.Check
import androidx.compose.material.icons.rounded.Checklist
import androidx.compose.runtime.LaunchedEffect


import android.content.Intent
import android.net.Uri
import androidx.compose.foundation.background
import androidx.compose.foundation.border
import androidx.compose.foundation.clickable
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.Spacer
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.fillMaxHeight
import androidx.compose.foundation.layout.height
import androidx.compose.foundation.layout.heightIn
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.size
import androidx.compose.foundation.layout.width
import androidx.compose.foundation.layout.widthIn
import androidx.compose.foundation.shape.CircleShape
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.foundation.text.selection.SelectionContainer
import androidx.compose.material.icons.Icons
import androidx.compose.material.icons.rounded.Description
import androidx.compose.material.icons.rounded.ExpandLess
import androidx.compose.material.icons.rounded.ExpandMore
import androidx.compose.material.icons.rounded.Image
import androidx.compose.material.icons.rounded.Psychology
import androidx.compose.material.icons.rounded.Refresh
import androidx.compose.material.icons.rounded.ReportProblem
import androidx.compose.material.icons.rounded.Terminal
import androidx.compose.material3.Icon
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.Surface
import androidx.compose.material3.Text
import androidx.compose.runtime.Composable
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.saveable.rememberSaveable
import androidx.compose.runtime.setValue
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.draw.clip
import androidx.compose.ui.draw.rotate
import androidx.compose.ui.draw.shadow
import androidx.compose.ui.graphics.Brush
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.layout.ContentScale
import androidx.compose.ui.platform.LocalConfiguration
import androidx.compose.ui.platform.LocalContext
import androidx.compose.ui.text.font.FontFamily
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.text.style.TextDecoration
import androidx.compose.ui.unit.dp
import androidx.compose.ui.unit.sp
import coil.compose.AsyncImage
import coil.request.ImageRequest
import com.agentdeck.app.ui.Block
import com.agentdeck.app.ui.Role
import com.agentdeck.app.ui.TurnOutcome
import com.agentdeck.app.data.TodoItem
import com.agentdeck.app.data.TodoStatus
import com.agentdeck.app.ui.resolveTodoExpanded
import com.agentdeck.app.ui.todoTitle
import com.agentdeck.app.ui.UiMessage
import com.agentdeck.app.ui.HistoryParser
import com.agentdeck.app.ui.StickerPart
import com.agentdeck.app.ui.splitStickerMarksKeepingInline
import com.agentdeck.app.ui.theme.DeckPalette
import com.agentdeck.app.ui.theme.TodoActiveColor
import com.agentdeck.app.ui.theme.TodoDoneColor

fun resolveUrl(baseUrl: String, raw: String): String =
    // data: 是本地图片（刚发出去还没上传的那张），不能拼服务器地址，否则整条 URL 作废
    if (
        raw.startsWith("http://") || raw.startsWith("https://") ||
        raw.startsWith("data:") || raw.startsWith("content:") || raw.startsWith("file:")
    ) {
        raw
    } else {
        baseUrl + raw
    }

/** 一条消息：用户是右侧渐变气泡，助手是左侧头像 + 白底气泡，尺寸和网页端对齐。 */
@Composable
fun MessageItem(
    message: UiMessage,
    baseUrl: String,
    palette: DeckPalette,
    avatarUrl: String,
    onPreview: (String) -> Unit = {},
    onAskPick: (Long, Int, String) -> Unit = { _, _, _ -> },
    /** 提示条下面那个「继续」按钮：出错/截断后让模型接着讲。 */
    onContinue: () -> Unit = {},
    /** 用户消息上的「重新发送」。 */
    onResend: (UiMessage) -> Unit = {},
    /** 点任务清单的标题栏：展开 / 收起（按消息 id 记，由 ViewModel 存用户的选择）。 */
    onTodoToggle: (Long) -> Unit = {},
) {
    when (message.role) {
        Role.USER -> UserMessage(message, baseUrl, palette, onPreview, onResend)
        Role.ASSISTANT -> AssistantMessage(
            message = message,
            baseUrl = baseUrl,
            palette = palette,
            avatarUrl = avatarUrl,
            onPreview = onPreview,
            onAskPick = onAskPick,
            onContinue = onContinue,
            onTodoToggle = onTodoToggle,
        )
    }
}

@Composable
private fun UserMessage(
    message: UiMessage,
    baseUrl: String,
    palette: DeckPalette,
    onPreview: (String) -> Unit,
    onResend: (UiMessage) -> Unit,
) {
    val text = (message.blocks.filterIsInstance<Block.Text>().firstOrNull()?.markdown).orEmpty()
    Column(
        modifier = Modifier
            .fillMaxWidth()
            .padding(vertical = 14.dp),
        horizontalAlignment = Alignment.End,
    ) {
        Row(
            modifier = Modifier.fillMaxWidth(),
            horizontalArrangement = Arrangement.End,
        ) {
            Column(
                modifier = Modifier
                    .widthIn(max = 310.dp)
                    // 同助手气泡：这里也别 clip（会生成图层，消息一长下半截就点不动了），
                    // 直接按形状画渐变背景
                    .background(
                        Brush.linearGradient(listOf(palette.accent, palette.userBubbleEnd)),
                        RoundedCornerShape(topStart = 16.dp, topEnd = 5.dp, bottomEnd = 16.dp, bottomStart = 16.dp),
                    )
                    .padding(horizontal = 13.dp, vertical = 10.dp),
            ) {
                message.images.forEach { raw ->
                    val url = resolveUrl(baseUrl, raw)
                    // 刚发出去的图片是 data URI，Coil 解不了，先自己解成 Bitmap
                    val localBitmap = remember(url) {
                        if (isDataUri(url)) decodeDataUri(url) else null
                    }
                    val request = rememberDeckImageRequest(url, widthFactor = 1.0f)
                    if (localBitmap != null) {
                        androidx.compose.foundation.Image(
                            bitmap = localBitmap.asImageBitmap(),
                            contentDescription = "发送的图片",
                            contentScale = ContentScale.FillWidth,
                            modifier = Modifier
                                .fillMaxWidth()
                                .heightIn(max = 240.dp)
                                .clip(RoundedCornerShape(12.dp))
                                .clickable { onPreview(url) },
                        )
                        return@forEach
                    }
                    DeckAsyncImage(
                        model = request,
                        contentDescription = "发送的图片",
                        contentScale = ContentScale.FillWidth,
                        shape = RoundedCornerShape(12.dp),
                        maxHeight = 240.dp,
                        modifier = Modifier.fillMaxWidth(),
                        onClick = { onPreview(url) },
                    )
                    Spacer(Modifier.height(6.dp))
                }
                message.files.forEach { file -> UserFileChip(file.name, file.size) }
                if (text.isNotBlank()) {
                    Text(
                        text = text,
                        fontSize = 15.sp,
                        lineHeight = 22.sp,
                        color = Color.White,
                    )
                }
            }
        }
        // 没文字的消息（纯图 / 纯文件）没得复制，重发也只在有内容时给
        if (text.isNotBlank() || message.images.isNotEmpty() || message.files.isNotEmpty()) {
            UserActionRow(message, text, palette, onResend)
        }
    }
}

/** 用户消息下面那排小按钮：复制全文 / 重新发送。样式和助手消息的「复制」保持一致。 */
@Composable
private fun UserActionRow(
    message: UiMessage,
    plain: String,
    palette: DeckPalette,
    onResend: (UiMessage) -> Unit,
) {
    val clipboard = androidx.compose.ui.platform.LocalClipboardManager.current
    var copied by remember(message.id) { mutableStateOf(false) }

    Row(
        verticalAlignment = Alignment.CenterVertically,
        horizontalArrangement = Arrangement.End,
        modifier = Modifier
            .fillMaxWidth()
            .padding(top = 2.dp),
    ) {
        if (plain.isNotBlank()) {
            Surface(
                onClick = {
                    clipboard.setText(androidx.compose.ui.text.AnnotatedString(plain))
                    copied = true
                },
                color = Color.Transparent,
                shape = RoundedCornerShape(6.dp),
            ) {
                Row(
                    verticalAlignment = Alignment.CenterVertically,
                    modifier = Modifier.padding(horizontal = 4.dp, vertical = 2.dp),
                ) {
                    Icon(
                        Icons.Rounded.ContentCopy,
                        contentDescription = null,
                        modifier = Modifier.size(12.dp),
                        tint = if (copied) palette.accent else palette.inkSoft,
                    )
                    Spacer(Modifier.width(4.dp))
                    Text(
                        text = if (copied) "已复制" else "复制",
                        fontSize = 10.5.sp,
                        color = if (copied) palette.accent else palette.inkSoft,
                    )
                }
            }
        }
        Spacer(Modifier.width(6.dp))
        Surface(
            onClick = { onResend(message) },
            color = Color.Transparent,
            shape = RoundedCornerShape(6.dp),
        ) {
            Row(
                verticalAlignment = Alignment.CenterVertically,
                modifier = Modifier.padding(horizontal = 4.dp, vertical = 2.dp),
            ) {
                Icon(
                    Icons.Rounded.Refresh,
                    contentDescription = null,
                    modifier = Modifier.size(12.dp),
                    tint = palette.inkSoft,
                )
                Spacer(Modifier.width(4.dp))
                Text("重新发送", fontSize = 10.5.sp, color = palette.inkSoft)
            }
        }
    }
    LaunchedEffect(copied) {
        if (copied) {
            kotlinx.coroutines.delay(1500)
            copied = false
        }
    }
}

@Composable
private fun UserFileChip(name: String, size: Long) {
    Surface(
        color = Color.White.copy(alpha = 0.20f),
        shape = RoundedCornerShape(10.dp),
        modifier = Modifier
            .fillMaxWidth()
            .padding(bottom = 6.dp),
    ) {
        Row(
            verticalAlignment = Alignment.CenterVertically,
            modifier = Modifier.padding(horizontal = 9.dp, vertical = 7.dp),
        ) {
            Icon(
                Icons.Rounded.Description,
                contentDescription = null,
                modifier = Modifier.size(15.dp),
                tint = Color.White,
            )
            Spacer(Modifier.width(7.dp))
            Column(modifier = Modifier.weight(1f)) {
                Text(
                    text = name,
                    fontSize = 12.sp,
                    color = Color.White,
                    maxLines = 1,
                    overflow = androidx.compose.ui.text.style.TextOverflow.Ellipsis,
                )
                Text(
                    text = when {
                        size <= 0 -> "附件"
                        size < 1024 * 1024 -> "${size / 1024} KB"
                        else -> String.format("%.1f MB", size / 1024.0 / 1024.0)
                    },
                    fontSize = 10.sp,
                    color = Color.White.copy(alpha = 0.85f),
                )
            }
        }
    }
}

/** 消息里的一块，外加它在原始 blocks 里的下标（Ask 回传选项、正文合并都要靠它）。 */
internal data class TurnBlock(val index: Int, val block: Block)

/**
 * 一条助手消息拆成两堆：[process] 是「执行过程」总组里的东西，
 * [outside] 是最终回答、最终产物、错误提示、选择卡这些必须留着的。
 */
internal data class TurnLayout(
    val process: List<TurnBlock>,
    val outside: List<TurnBlock>,
    val toolCount: Int,
    val artifactCount: Int,
) {
    /**
     * 组里只有文字 / 表情、没有思考、工具、产物时，不建组——
     * 普通聊天回复不该变成「执行过程 已完成」下面再套一段文字。
     */
    val hasProcess: Boolean
        get() = process.any {
            it.block is Block.Thinking || it.block is Block.Tool || it.block is Block.Artifact
        }
}

/**
 * 把一轮回复拆成「执行过程总组 + 组外内容」。
 *
 * 关键在最终回答怎么认：服务端在最终正文之后发一条 `answer`，[answerIndex] 就是
 * 那一刻最后一个正文块的位置。没有这个锚点（旧后端）就退回「最后一段非空正文」，
 * 但只在回合已经结束、也就是正文不会再变长的时候才敢这么猜。
 *
 * 报错 / 中断的回合干脆不切：全部留在组里，组保持展开，用户能顺着看到卡在哪一步。
 */
internal fun buildTurnLayout(
    blocks: List<Block>,
    answerIndex: Int,
    streaming: Boolean,
    outcome: TurnOutcome,
): TurnLayout {
    val failed = outcome == TurnOutcome.FAILED || outcome == TurnOutcome.INTERRUPTED
    val finalIndex = when {
        failed -> -1
        answerIndex in blocks.indices && blocks[answerIndex] is Block.Text -> answerIndex
        // 旧后端不发 answer：收尾时按「最后一段正文」兜底（运行中不能这么猜，
        // 否则每一段流式正文都会被当成最终答案扔出组外）
        !streaming -> blocks.indexOfLast { it is Block.Text && it.markdown.isNotBlank() }
        else -> -1
    }

    val process = ArrayList<TurnBlock>(blocks.size)
    val outside = ArrayList<TurnBlock>(blocks.size)
    blocks.forEachIndexed { index, block ->
        // 系统提示 / 错误 / 选择卡永远在组外，折叠起来用户就看不到失败原因了
        val forcedOutside = block is Block.Notice || block is Block.Ask
        // 最终交付物（工具调了 deliverable=true）也必须在组外：成品图被折进
        // 「执行过程」里，用户看到的就是「答完了但图没了」。
        val isDeliverable = block is Block.Artifact && block.deliverable
        val afterAnswer = finalIndex >= 0 && index > finalIndex
        if (forcedOutside || isDeliverable || index == finalIndex || afterAnswer) {
            outside += TurnBlock(index, block)
        } else {
            process += TurnBlock(index, block)
        }
    }

    val tools = process.count { it.block is Block.Tool }
    val artifacts = process.count { it.block is Block.Artifact }
    val hasTrace = process.any {
        it.block is Block.Thinking || it.block is Block.Tool || it.block is Block.Artifact
    }
    if (!hasTrace) {
        // 纯聊天：不建组，原顺序铺开
        return TurnLayout(
            process = emptyList(),
            outside = blocks.mapIndexed { index, block -> TurnBlock(index, block) },
            toolCount = 0,
            artifactCount = 0,
        )
    }
    return TurnLayout(process, outside, tools, artifacts)
}

/**
 * 任务清单卡：一轮只有一张，钉在气泡顶部。
 *
 * 状态分三种走法（和网页端一致）：运行中默认展开、正常结束收起、失败/中断展开。
 * 用户手动点过就记下来，后面来的新清单事件不再改回去——不然刚收起又被弹开。
 *
 * 容器照旧不用 `Modifier.clip`：超长内容下会生成裁剪图层，触摸会被吃掉（见气泡注释）。
 */
@Composable
private fun TodoCard(
    items: List<TodoItem>,
    running: Boolean,
    outcome: TurnOutcome,
    snapshot: Boolean,
    userExpanded: Boolean?,
    palette: DeckPalette,
    onToggle: () -> Unit,
) {
    val total = items.size
    val done = items.count { it.status == TodoStatus.COMPLETED }
    // 历史快照没有回合状态可用：还有没做完的就按「进行中」算，
    // 和网页端 loadTodoSnapshot 里 active > 0 ? 'running' : 'done' 一个意思
    val active = running || (snapshot && done < total)
    val expanded = resolveTodoExpanded(userExpanded, active, outcome)
    val shape = RoundedCornerShape(12.dp)
    val accent = palette.accent
    val arrow by animateFloatAsState(
        targetValue = if (expanded) 180f else 0f,
        label = "todoArrow",
    )

    Box(
        modifier = Modifier
            .fillMaxWidth()
            .padding(bottom = 6.dp)
            .background(palette.bubble, shape)
            .border(1.dp, accent.copy(alpha = 0.30f), shape),
    ) {
        Column {
            Row(
                modifier = Modifier
                    .fillMaxWidth()
                    .clickable { onToggle() }
                    .padding(horizontal = 10.dp, vertical = 8.dp),
                verticalAlignment = Alignment.CenterVertically,
            ) {
                Icon(
                    Icons.Rounded.Checklist,
                    contentDescription = null,
                    modifier = Modifier.size(14.dp),
                    tint = accent,
                )
                Spacer(Modifier.width(5.dp))
                Text(
                    text = todoTitle(done, total, active, outcome),
                    fontSize = 12.sp,
                    fontWeight = FontWeight.Medium,
                    color = palette.ink,
                    modifier = Modifier.weight(1f),
                )
                Text(
                    // 写全「已完成 d/t」（v3 §3.2）：只写 2/5 会被读成「两个蓝点是完成」，
                    // 网页端 todo-chip 也是这个文案
                    text = "已完成 $done/$total",
                    fontSize = 10.5.sp,
                    color = accent,
                    modifier = Modifier
                        .background(accent.copy(alpha = 0.10f), RoundedCornerShape(20.dp))
                        .padding(horizontal = 6.dp, vertical = 1.dp),
                )
                Spacer(Modifier.width(3.dp))
                Icon(
                    imageVector = Icons.Rounded.ExpandMore,
                    contentDescription = null,
                    modifier = Modifier
                        .size(16.dp)
                        .rotate(arrow),
                    tint = palette.inkSoft,
                )
            }
            // 细进度条：收起时也能一眼看到进度，不用点开
            Box(
                modifier = Modifier
                    .fillMaxWidth()
                    .padding(horizontal = 10.dp)
                    .height(3.dp)
                    .background(palette.trackFill, RoundedCornerShape(2.dp)),
            ) {
                if (done > 0) {
                    Box(
                        modifier = Modifier
                            .fillMaxWidth(done.toFloat() / total.toFloat())
                            .fillMaxHeight()
                            .background(accent, RoundedCornerShape(2.dp)),
                    )
                }
            }
            if (expanded) {
                Column(modifier = Modifier.padding(start = 6.dp, end = 6.dp, top = 6.dp, bottom = 7.dp)) {
                    items.forEach { item -> TodoRow(item, palette) }
                }
            } else {
                Spacer(Modifier.height(8.dp))
            }
        }
    }
}

/** 清单里的一行：三种状态的圆点 + 文字。完成项划掉，当前项高亮。 */
@Composable
private fun TodoRow(item: TodoItem, palette: DeckPalette) {
    val active = item.status == TodoStatus.IN_PROGRESS
    Row(
        modifier = Modifier
            .fillMaxWidth()
            .then(
                if (active) {
                    Modifier.background(palette.accent.copy(alpha = 0.07f), RoundedCornerShape(7.dp))
                } else {
                    Modifier
                }
            )
            .padding(horizontal = 4.dp, vertical = 3.dp),
        verticalAlignment = Alignment.CenterVertically,
    ) {
        TodoBullet(item.status, palette)
        Spacer(Modifier.width(7.dp))
        Text(
            text = item.content,
            fontSize = 12.5.sp,
            lineHeight = 17.sp,
            color = when (item.status) {
                TodoStatus.COMPLETED -> palette.inkSoft.copy(alpha = 0.65f)
                TodoStatus.IN_PROGRESS -> palette.ink
                TodoStatus.PENDING -> palette.inkSoft
            },
            fontWeight = if (active) FontWeight.Medium else FontWeight.Normal,
            textDecoration = if (item.status == TodoStatus.COMPLETED) TextDecoration.LineThrough else null,
            modifier = Modifier.weight(1f),
        )
    }
}

/**
 * ○ 待办 / ◐ 进行中 / ✓ 完成。
 *
 * 三个状态必须一眼分得开（v3 §3.3）：完成是绿色对勾、进行中是橙色、待办是灰色空心圆。
 * 以前三者都用主题色，同屏看着像「三个都一样」，用户分不清哪步在做、哪步做完了。
 */
@Composable
private fun TodoBullet(status: TodoStatus, palette: DeckPalette) {
    Box(modifier = Modifier.size(14.dp), contentAlignment = Alignment.Center) {
        when (status) {
            TodoStatus.COMPLETED -> Icon(
                Icons.Rounded.Check,
                contentDescription = null,
                modifier = Modifier.size(14.dp),
                tint = TodoDoneColor,
            )

            TodoStatus.IN_PROGRESS -> {
                // 橙点 + 一圈淡橙外环：和「实心完成点」区分开，看久了也不容易认错
                Box(
                    modifier = Modifier
                        .size(13.dp)
                        .background(TodoActiveColor.copy(alpha = 0.18f), CircleShape),
                    contentAlignment = Alignment.Center,
                ) {
                    Box(
                        modifier = Modifier
                            .size(7.dp)
                            .background(TodoActiveColor, CircleShape)
                    )
                }
            }

            TodoStatus.PENDING -> Box(
                modifier = Modifier
                    .size(14.dp)
                    .border(1.2.dp, palette.line, CircleShape)
            )
        }
    }
}

/**
 * 「执行过程」折叠组：运行中展开给人看正在干什么，回合结束自动收起。
 *
 * 状态用 [rememberSaveable] 存：切后台被系统回收、Activity 重建回来，
 * 展开过的组不会莫名其妙弹回默认值——这正是一堆「点了没反应」的来源。
 */
@Composable
private fun ProcessGroup(
    items: List<TurnBlock>,
    running: Boolean,
    outcome: TurnOutcome,
    toolCount: Int,
    artifactCount: Int,
    palette: DeckPalette,
    baseUrl: String,
    onPreview: (String) -> Unit,
) {
    var expanded by rememberSaveable { mutableStateOf(true) }

    // 收尾规则：正常跑完收成一行；报错 / 中断保持展开，方便看卡在哪。
    // 运行中不动它——用户自己收起了就别因为新事件再弹开，新回合才重置。
    LaunchedEffect(running, outcome) {
        when {
            running -> Unit
            outcome == TurnOutcome.FAILED || outcome == TurnOutcome.INTERRUPTED -> expanded = true
            else -> expanded = false
        }
    }
    val summary = when {
        // 运行中就要能看到「跑了几个工具、出了几张图」，和网页端 meta 一致
        running -> buildString {
            append("执行中")
            if (toolCount > 0) append(" · $toolCount 个工具调用")
            if (artifactCount > 0) append(" · $artifactCount 个产物")
            if (toolCount == 0 && artifactCount == 0) append("…")
        }
        outcome == TurnOutcome.FAILED -> "处理失败"
        outcome == TurnOutcome.INTERRUPTED -> "已中断"
        else -> buildString {
            append("已完成")
            if (toolCount > 0) append(" · $toolCount 个工具调用")
            if (artifactCount > 0) append(" · $artifactCount 个产物")
        }
    }
    val arrow by animateFloatAsState(
        targetValue = if (expanded) 180f else 0f,
        label = "traceArrow",
    )

    // 不用 Material3 Surface：它内部会 clip(shape) 生成图层，而这个组在长任务里能有上万像素高，
    // 一超过阈值，组里靠后的卡片就点不动了（同气泡那处注释）。这里直接按形状画背景和边框。
    Box(
        modifier = Modifier
            .fillMaxWidth()
            .padding(vertical = 4.dp)
            .background(palette.softFill, RoundedCornerShape(10.dp))
            .border(1.dp, palette.line, RoundedCornerShape(10.dp)),
    ) {
        Column {
            // 摘要行整个都是点击区：不靠 Surface 的 onClick，
            // 免得内容一重组、点击水波纹和手势就被打断。
            Row(
                modifier = Modifier
                    .fillMaxWidth()
                    .clickable { expanded = !expanded }
                    .padding(horizontal = 10.dp, vertical = 9.dp),
                verticalAlignment = Alignment.CenterVertically,
            ) {
                Icon(
                    Icons.Rounded.Psychology,
                    contentDescription = null,
                    modifier = Modifier.size(14.dp),
                    tint = palette.inkSoft,
                )
                Spacer(Modifier.width(5.dp))
                Text(
                    text = "执行过程",
                    fontSize = 12.sp,
                    fontWeight = FontWeight.Medium,
                    color = palette.inkSoft,
                    modifier = Modifier.weight(1f),
                )
                Text(text = summary, fontSize = 11.5.sp, color = palette.inkSoft)
                Spacer(Modifier.width(3.dp))
                Icon(
                    imageVector = Icons.Rounded.ExpandMore,
                    contentDescription = null,
                    modifier = Modifier
                        .size(16.dp)
                        .rotate(arrow),
                    tint = palette.inkSoft,
                )
            }
            if (expanded) {
                Column(
                    modifier = Modifier
                        .padding(start = 6.dp, end = 6.dp, bottom = 6.dp)
                ) {
                    items.forEach { item ->
                        when (val block = item.block) {
                            // 单卡默认收起：一轮几十个工具时，全摊开会把屏幕淹了
                            is Block.Thinking -> ThinkingCard(block, palette, running = running)
                            is Block.Tool -> ToolCard(block, palette, running = running)
                            is Block.Artifact -> ArtifactBlock(block, baseUrl, palette, onPreview)
                            is Block.Text -> MarkdownWithStickers(
                                markdown = block.markdown,
                                palette = palette,
                                baseUrl = baseUrl,
                                onPreview = onPreview,
                                // 流式期间不套选择容器：内容一直在变，选区清不掉会把点击吃掉
                                selectable = !running,
                            )

                            is Block.Sticker -> if (block.url.isNotBlank()) {
                                StickerImage(block.url, onPreview)
                            }

                            // Notice / Ask 永远被拆到组外，走不到这里
                            is Block.Notice, is Block.Ask -> Unit
                        }
                    }
                }
            }
        }
    }
}

@Composable
private fun AssistantMessage(
    message: UiMessage,
    baseUrl: String,
    palette: DeckPalette,
    avatarUrl: String,
    onPreview: (String) -> Unit,
    onAskPick: (Long, Int, String) -> Unit,
    onContinue: () -> Unit,
    onTodoToggle: (Long) -> Unit,
) {
    val bubbleShape = RoundedCornerShape(
        topStart = 5.dp,
        topEnd = 16.dp,
        bottomEnd = 16.dp,
        bottomStart = 16.dp,
    )
    Row(
        modifier = Modifier
            .fillMaxWidth()
            .padding(vertical = 14.dp),
        verticalAlignment = Alignment.Top,
    ) {
        DeckAvatar(
            url = avatarUrl,
            modifier = Modifier
                .size(32.dp)
                .shadow(4.dp, CircleShape)
                .clip(CircleShape)
                .border(1.5.dp, Color.White, CircleShape),
        )
        Spacer(Modifier.width(8.dp))
        Column(
            modifier = Modifier
                .widthIn(max = 320.dp)
                // 注意：这里不能用 Modifier.clip() 收圆角。
                // clip 会生成 graphicsLayer，一轮长任务能把气泡撑到近万像素高，
                // 一旦超过某个高度，下半截（也就是靠后的工具/思考卡片）就再也收不到触摸——
                // 表现正是「前面的能点开，后面的怎么点都没反应」，而网页端没有这个问题。
                // background(color, shape) / border(..., shape) 是直接按形状画，不生成图层。
                .background(palette.bubble, bubbleShape)
                .border(1.dp, palette.line, bubbleShape)
                .padding(horizontal = 13.dp, vertical = 10.dp),
        ) {
            // 任务清单钉在气泡最上面、执行过程组外面：
            // 折进组里的话，收尾一合上用户就看不到「还剩几步」了。
            if (message.todo.isNotEmpty()) {
                TodoCard(
                    items = message.todo,
                    running = message.streaming,
                    outcome = message.outcome,
                    snapshot = message.todoSnapshot,
                    userExpanded = message.todoExpanded,
                    palette = palette,
                    onToggle = { onTodoToggle(message.id) },
                )
            }
            // 一轮只有一个「执行过程」总组：思考、工具、中间图卡、中间正文、表情全在里头；
            // 最终回答 / 最终产物 / 错误 / 选择卡在外面。分组只在相关字段变化时重算。
            val layout = remember(
                message.blocks,
                message.answerIndex,
                message.streaming,
                message.outcome,
            ) {
                buildTurnLayout(
                    blocks = message.blocks,
                    answerIndex = message.answerIndex,
                    streaming = message.streaming,
                    outcome = message.outcome,
                )
            }
            if (layout.hasProcess) {
                ProcessGroup(
                    items = layout.process,
                    running = message.streaming,
                    outcome = message.outcome,
                    toolCount = layout.toolCount,
                    artifactCount = layout.artifactCount,
                    palette = palette,
                    baseUrl = baseUrl,
                    onPreview = onPreview,
                )
            }
            layout.outside.forEach { item ->
                when (val block = item.block) {
                    is Block.Text -> {
                        // 选择容器下沉到 MarkdownText 内部：下载卡片 / 图片不参与选中，
                        // 否则「选中过文字」时点卡片按钮只清选区，按钮像坏了一样。
                        MarkdownWithStickers(
                            markdown = block.markdown,
                            palette = palette,
                            baseUrl = baseUrl,
                            onPreview = onPreview,
                            selectable = !message.streaming,
                        )
                    }

                    is Block.Sticker -> {
                        if (block.url.isNotBlank()) {
                            Spacer(Modifier.height(4.dp))
                            StickerImage(block.url, onPreview)
                            Spacer(Modifier.height(4.dp))
                        }
                    }

                    is Block.Notice -> NoticeRow(
                        text = block.text,
                        isError = block.isError,
                        canContinue = block.canContinue,
                        palette = palette,
                        onContinue = onContinue,
                    )

                    is Block.Artifact -> ArtifactBlock(block, baseUrl, palette, onPreview)

                    is Block.Ask -> AskCard(
                        block = block,
                        palette = palette,
                        // 回传用的是原始 blocks 下标，分组之后也不能变
                        onPick = { option -> onAskPick(message.id, item.index, option) },
                    )

                    is Block.Thinking, is Block.Tool -> Unit
                }
            }
            if (message.waiting) {
                LoadingBubble(
                    palette = palette,
                    since = message.waitingSince,
                    label = message.waitingLabel,
                )
            }
            CopyWholeRow(message, palette)
        }
    }
}

@Composable
private fun StickerImage(url: String, onPreview: (String) -> Unit) {
    // 加载失败就整块收起来，别留一块空白占着版面
    var failed by remember(url) { mutableStateOf(false) }
    if (failed) return
    val context = LocalContext.current
    val request = remember(url) {
        ImageRequest.Builder(context).data(url).size(360, 360).build()
    }
    DeckAsyncImage(
        model = request,
        contentDescription = "表情包",
        contentScale = ContentScale.Fit,
        shape = RoundedCornerShape(12.dp),
        placeholderAspectRatio = 1f,
        onError = { failed = true },
        modifier = Modifier
            .heightIn(max = 132.dp)
            .widthIn(max = 160.dp),
        onClick = { onPreview(url) },
    )
}

/**
 * 带表情包的正文。
 *
 * 流式时表情包是以 `[sticker:心情:文件名]` 的形式留在正文里的（不是独立的一块），
 * 所以这里能像网页端 `hydrateStickers` 那样：先把标记挪到句子边界，再按标记切段渲染。
 * 之前表情包是直接往消息末尾追加一个块，位置一定下来就再也没法纠正，
 * 落在括号中间只能认了——这就是「表情包插在奇怪地方」的由来。
 */
@Composable
private fun MarkdownWithStickers(
    markdown: String,
    palette: DeckPalette,
    baseUrl: String,
    onPreview: (String) -> Unit,
    selectable: Boolean = true,
) {
    val parts = remember(markdown) {
        // 先挪到句末，再在切点补平衡行内标记：标记夹在 `**` 中间时直接切，
        // 两段各剩半个 `**`，屏幕上就是一堆字面量、加粗也没了
        splitStickerMarksKeepingInline(HistoryParser.snapStickersToBoundaries(markdown))
    }
    if (parts.none { it is StickerPart.Mark }) {
        MarkdownText(
            text = markdown,
            palette = palette,
            baseUrl = baseUrl,
            onPreview = onPreview,
            selectable = selectable,
        )
        return
    }
    Column {
        parts.forEach { part ->
            when (part) {
                is StickerPart.Text -> {
                    val body = part.value.trim('\n')
                    if (body.isNotBlank()) {
                        MarkdownText(
                            text = body,
                            palette = palette,
                            baseUrl = baseUrl,
                            onPreview = onPreview,
                            selectable = selectable,
                        )
                    }
                }

                is StickerPart.Mark -> {
                    val name = part.name
                    if (name.isNotBlank()) {
                        Spacer(Modifier.height(4.dp))
                        StickerImage("$baseUrl/api/persona/sticker/$name", onPreview)
                        Spacer(Modifier.height(4.dp))
                    }
                }
            }
        }
    }
}

@Composable
private fun ThinkingCard(block: Block.Thinking, palette: DeckPalette, running: Boolean = true) {
    // 总组本身是展开的，单卡就默认收起：一轮几十条思考时全摊开根本没法看。
    // 用 rememberSaveable：切后台被回收、Activity 重建回来，状态不会弹回默认值。
    var expanded by rememberSaveable { mutableStateOf(false) }
    // 回合收尾时把所有单卡收起来（和网页端 collapseProcess 里 details.open=false 一致）；
    // settled 保证只收这一次，收尾后用户自己点开的卡不会被再次折叠
    var settled by rememberSaveable { mutableStateOf(false) }
    LaunchedEffect(running) {
        if (!running && !settled) {
            expanded = false
            settled = true
        }
    }
    Surface(
        color = palette.softFill,
        shape = RoundedCornerShape(10.dp),
        border = BorderStroke(1.dp, palette.line),
        modifier = Modifier
            .fillMaxWidth()
            .padding(vertical = 4.dp)
            .clip(RoundedCornerShape(10.dp))
            // 点击挂在外层而不是 Surface(onClick)：内容一重组就把手势打断的情况，
            // 在「切后台回来正在补历史」的时候最容易出现，用户感知就是「点了没反应」。
            .clickable { expanded = !expanded },
    ) {
        Column(modifier = Modifier.padding(horizontal = 10.dp, vertical = 8.dp)) {
            Row(verticalAlignment = Alignment.CenterVertically) {
                Icon(
                    Icons.Rounded.Psychology,
                    contentDescription = null,
                    modifier = Modifier.size(14.dp),
                    tint = palette.inkSoft,
                )
                Spacer(Modifier.width(5.dp))
                Text(
                    text = if (block.done) "已深度思考" else "思考中…",
                    fontSize = 12.sp,
                    color = palette.inkSoft,
                    modifier = Modifier.weight(1f),
                )
                Icon(
                    imageVector = if (expanded) Icons.Rounded.ExpandLess else Icons.Rounded.ExpandMore,
                    contentDescription = null,
                    modifier = Modifier.size(16.dp),
                    tint = palette.inkSoft,
                )
            }
            if (expanded && block.text.isNotBlank()) {
                Spacer(Modifier.height(6.dp))
                SelectionContainer {
                    Text(
                        text = block.text,
                        fontSize = 12.sp,
                        lineHeight = 18.sp,
                        color = palette.inkSoft,
                    )
                }
            }
        }
    }
}

@Composable
private fun ToolCard(tool: Block.Tool, palette: DeckPalette, running: Boolean = true) {
    // 同上：单卡默认收起，点开再看参数和结果
    var expanded by rememberSaveable { mutableStateOf(false) }
    var settled by rememberSaveable { mutableStateOf(false) }
    LaunchedEffect(running) {
        if (!running && !settled) {
            expanded = false
            settled = true
        }
    }
    Surface(
        color = Color.White,
        shape = RoundedCornerShape(10.dp),
        border = BorderStroke(1.dp, palette.line),
        modifier = Modifier
            .fillMaxWidth()
            .padding(vertical = 4.dp)
            .clip(RoundedCornerShape(10.dp))
            .clickable { expanded = !expanded },
    ) {
        Column(modifier = Modifier.padding(horizontal = 10.dp, vertical = 8.dp)) {
            Row(verticalAlignment = Alignment.CenterVertically) {
                Icon(
                    Icons.Rounded.Terminal,
                    contentDescription = null,
                    modifier = Modifier.size(14.dp),
                    tint = palette.accent,
                )
                Spacer(Modifier.width(5.dp))
                Text(
                    text = tool.name,
                    fontSize = 12.5.sp,
                    fontWeight = FontWeight.Medium,
                    color = palette.ink,
                    modifier = Modifier.weight(1f),
                )
                Text(
                    // 结束但没拿到回执（断流、报错、被中断），别写成「完成」骗人
                    text = when {
                        !tool.done -> "运行中…"
                        tool.result == null -> "已中断"
                        else -> "完成"
                    },
                    fontSize = 11.5.sp,
                    color = if (tool.done && tool.result != null) palette.pinkDeep else palette.inkSoft,
                )
                Spacer(Modifier.width(3.dp))
                Icon(
                    imageVector = if (expanded) Icons.Rounded.ExpandLess else Icons.Rounded.ExpandMore,
                    contentDescription = null,
                    modifier = Modifier.size(16.dp),
                    tint = palette.inkSoft,
                )
            }
            if (expanded) {
                if (tool.args.isNotBlank()) {
                    Spacer(Modifier.height(6.dp))
                    FieldLabel("参数", palette)
                    MonoBlock(tool.args, palette)
                }
                if (tool.result != null) {
                    Spacer(Modifier.height(6.dp))
                    FieldLabel("结果", palette)
                    MonoBlock(tool.result, palette)
                }
            }
        }
    }
}

@Composable
private fun FieldLabel(text: String, palette: DeckPalette) {
    Text(text = text, fontSize = 10.5.sp, color = palette.inkSoft)
    Spacer(Modifier.height(3.dp))
}

@Composable
private fun MonoBlock(text: String, palette: DeckPalette) {
    Surface(
        color = Color(0xFF23252F),
        shape = RoundedCornerShape(8.dp),
        modifier = Modifier.fillMaxWidth(),
    ) {
        SelectionContainer {
            Text(
                text = text.take(20_000),
                fontFamily = FontFamily.Monospace,
                fontSize = 11.sp,
                lineHeight = 16.sp,
                color = Color(0xFFE6E6EE),
                modifier = Modifier
                    .padding(8.dp)
                    .heightIn(max = 240.dp),
            )
        }
    }
}

@Composable
private fun NoticeRow(
    text: String,
    isError: Boolean,
    canContinue: Boolean,
    palette: DeckPalette,
    onContinue: () -> Unit,
) {
    val color = if (isError) MaterialTheme.colorScheme.error else palette.inkSoft
    Column(modifier = Modifier
        .fillMaxWidth()
        .padding(vertical = 3.dp)) {
        Row(verticalAlignment = Alignment.CenterVertically) {
            Icon(
                imageVector = if (isError) Icons.Rounded.ReportProblem else Icons.Rounded.Psychology,
                contentDescription = null,
                modifier = Modifier.size(13.dp),
                tint = color,
            )
            Spacer(Modifier.width(5.dp))
            Text(text = text, fontSize = 12.sp, lineHeight = 17.sp, color = color)
        }
        // 网页端 noticeBubble(turn, text, canContinue) 的第三个参数：
        // 断流 / 截断 / 报错之后给个按钮，点一下自动发「继续」，不用用户自己打字
        if (canContinue) {
            var sent by remember(text) { mutableStateOf(false) }
            Surface(
                onClick = {
                    if (sent) return@Surface
                    sent = true
                    onContinue()
                },
                color = Color.Transparent,
                shape = RoundedCornerShape(7.dp),
                border = androidx.compose.foundation.BorderStroke(1.dp, palette.accent.copy(alpha = 0.5f)),
                modifier = Modifier.padding(top = 5.dp),
            ) {
                Text(
                    text = if (sent) "已继续" else "接着讲",
                    fontSize = 11.5.sp,
                    color = if (sent) palette.inkSoft else palette.accent,
                    modifier = Modifier.padding(horizontal = 10.dp, vertical = 4.dp),
                )
            }
        }
    }
}

/** 「最终交付」标记：正文里的成品图和过程草图长得一样，不标一下就分不出哪个是要交的。 */
@Composable
private fun DeliverableBadge() {
    Row(
        verticalAlignment = Alignment.CenterVertically,
        modifier = Modifier
            .padding(bottom = 5.dp)
            .background(TodoDoneColor.copy(alpha = 0.12f), RoundedCornerShape(999.dp))
            .padding(horizontal = 7.dp, vertical = 2.dp),
    ) {
        Icon(
            Icons.Rounded.Check,
            contentDescription = null,
            modifier = Modifier.size(11.dp),
            tint = TodoDoneColor,
        )
        Spacer(Modifier.width(3.dp))
        Text(
            text = "最终交付",
            fontSize = 10.5.sp,
            fontWeight = FontWeight.Medium,
            color = TodoDoneColor,
        )
    }
}

@Composable
private fun ArtifactBlock(
    block: Block.Artifact,
    baseUrl: String,
    palette: DeckPalette,
    onPreview: (String) -> Unit,
) {
    // App 端优先取服务端栅格化好的 PNG：
    // 1) androidsvg 解析 SVG 时会把 `&gt;` / `&lt;` 吃掉，流程图里的 `X>0` 变成 `X0`；
    // 2) SVG 源码保存到相册是空白图。
    // PNG 是服务端用 Chromium 渲的（跟网页端同一个引擎），显示和保存都跟网页一模一样。
    // 拿不到 PNG（老产物/服务端渲染失败）再退回原来的 SVG，最后才是卡片。
    var stage by remember(block.id) { mutableStateOf(0) }
    if (stage >= 2) {
        ArtifactCard(block, baseUrl, palette)
        return
    }
    val url = if (stage == 0) {
        // v=2：早期服务端渲染被产物的自适应脚本缩过，缓存里留了一批几十像素宽的糊图。
        // 换个查询串让 Coil 重新拉，别继续吃旧缓存。
        "$baseUrl/api/artifact/${block.id}/png?v=2"
    } else {
        "$baseUrl/api/artifact/${block.id}/svg"
    }
    // 按屏幕宽度定分辨率：产物图常常是 1:3、1:4 的长图，固定 1600×1600 的框会把宽度压
    // 到 400px，铺满屏宽就是 2.7 倍放大，糊得看不清字。
    val request = rememberDeckImageRequest(url, widthFactor = 1.15f)
    // 内联最多占到七成屏高，再长就顶部对齐裁掉，点开看完整
    val maxInline = with(LocalConfiguration.current) { (screenHeightDp * 0.72f).dp }
    Column(modifier = Modifier.padding(vertical = 4.dp)) {
        // 成品要和过程里的草图、废稿区分开（v3 §4.2）。标识放在标题上面，
        // 图本身不挡——用户第一眼看到的还是内容。
        if (block.deliverable) DeliverableBadge()
        if (block.title.isNotBlank()) {
            Text(
                text = block.title,
                fontSize = 12.5.sp,
                color = palette.inkSoft,
                modifier = Modifier.padding(bottom = 4.dp),
            )
        }
        // 产物本来就是图，用 Coil 解码后直接显示；点一下能全屏放大
        DeckAsyncImage(
            model = request,
            contentDescription = block.title.ifBlank { "生成的图" },
            contentScale = ContentScale.FillWidth,
            shape = RoundedCornerShape(10.dp),
            placeholderAspectRatio = 4f / 3f,
            placeholderLabel = "正在渲染…",
            errorLabel = "图片没渲染出来",
            maxHeight = maxInline,
            longImageHint = "长图 · 点一下看完整",
            onError = { stage += 1 },
            modifier = Modifier
                .fillMaxWidth()
                .background(Color.White),
            onClick = { onPreview(url) },
        )
    }
}

@Composable
private fun ArtifactCard(block: Block.Artifact, baseUrl: String, palette: DeckPalette) {
    val context = LocalContext.current
    Surface(
        onClick = {
            val intent = Intent(Intent.ACTION_VIEW, Uri.parse("$baseUrl/api/artifact/${block.id}"))
                .addFlags(Intent.FLAG_ACTIVITY_NEW_TASK)
            runCatching { context.startActivity(intent) }
        },
        color = palette.pinkMist,
        shape = RoundedCornerShape(10.dp),
        modifier = Modifier
            .fillMaxWidth()
            .padding(vertical = 4.dp),
    ) {
        Row(
            verticalAlignment = Alignment.CenterVertically,
            modifier = Modifier.padding(horizontal = 10.dp, vertical = 9.dp),
        ) {
            Icon(
                Icons.Rounded.Image,
                contentDescription = null,
                modifier = Modifier.size(16.dp),
                tint = palette.accent,
            )
            Spacer(Modifier.width(7.dp))
            Column {
                if (block.deliverable) DeliverableBadge()
                Text(
                    text = block.title.ifBlank { "查看生成的图" },
                    fontSize = 12.5.sp,
                    fontWeight = FontWeight.Medium,
                    color = palette.ink,
                )
                Text(
                    text = "在浏览器里打开",
                    fontSize = 10.5.sp,
                    color = palette.inkSoft,
                )
            }
        }
    }
}

/** 每條回复顶部：一键复制整条正文（贴纸/工具卡片不参与）。 */
@Composable
private fun CopyWholeRow(message: UiMessage, palette: DeckPalette) {
    val clipboard = androidx.compose.ui.platform.LocalClipboardManager.current
    var copied by remember(message.id) { mutableStateOf(false) }
    // 不能只按 id 记忆：流式消息第一次组合时 blocks 是空的，
    // 记住空串之后就永远不显示「复制」了（刚生成完的消息没复制键就是这个原因）。
    val plain = remember(message.blocks) {
        message.blocks.filterIsInstance<Block.Text>()
            .joinToString("\n\n") { it.markdown }
            .trim()
    }
    if (plain.isEmpty()) return
    Row(
        horizontalArrangement = Arrangement.Start,
        modifier = Modifier
            .fillMaxWidth()
            .padding(top = 2.dp),
    ) {
        Surface(
            onClick = {
                clipboard.setText(androidx.compose.ui.text.AnnotatedString(plain))
                copied = true
            },
            color = Color.Transparent,
            shape = RoundedCornerShape(6.dp),
        ) {
            Row(
                verticalAlignment = Alignment.CenterVertically,
                modifier = Modifier.padding(horizontal = 4.dp, vertical = 2.dp),
            ) {
                Icon(
                    Icons.Rounded.ContentCopy,
                    contentDescription = null,
                    modifier = Modifier.size(12.dp),
                    tint = if (copied) palette.accent else palette.inkSoft,
                )
                Spacer(Modifier.width(4.dp))
                Text(
                    text = if (copied) "已复制" else "复制",
                    fontSize = 10.5.sp,
                    color = if (copied) palette.accent else palette.inkSoft,
                )
            }
        }
        LaunchedEffect(copied) {
            if (copied) {
                kotlinx.coroutines.delay(1500)
                copied = false
            }
        }
    }
}

/**
 * 发出消息后、第一个事件回来之前：三个跳动的点 + 「正在思考… N 秒」。
 * 和网页端 `showLoading()` 一致——想很久的时候也能看出它没卡死。
 */
@Composable
private fun LoadingBubble(palette: DeckPalette, since: Long, label: String) {
    val start = remember(since) {
        if (since > 0) since else System.currentTimeMillis()
    }
    var seconds by remember { mutableStateOf(0) }
    LaunchedEffect(start) {
        while (true) {
            delay(1000)
            seconds = ((System.currentTimeMillis() - start) / 1000).toInt()
        }
    }

    Row(verticalAlignment = Alignment.CenterVertically) {
        repeat(3) { index ->
            val alpha by animateFloatAsState(
                targetValue = if (seconds % 3 == index) 1f else 0.35f,
                label = "dot$index",
            )
            Box(
                modifier = Modifier
                    .padding(end = 4.dp)
                    .size(6.dp)
                    .alpha(alpha)
                    .background(palette.accent, CircleShape),
            )
        }
        Spacer(Modifier.width(4.dp))
        Text(
            text = "$label ${seconds}s",
            fontSize = 12.5.sp,
            color = palette.inkSoft,
        )
    }
}


/**
 * ask_user 选择卡：模型要用户拍板时用。
 * 和网页端 showAskCard 一致——点选项/自己输入后，发一条「我选择：X」继续。
 */
@Composable
private fun AskCard(
    block: Block.Ask,
    palette: DeckPalette,
    onPick: (String) -> Unit,
) {
    var custom by remember(block.question) { mutableStateOf("") }
    val answered = block.chosen != null

    Surface(
        color = palette.softFill,
        shape = RoundedCornerShape(12.dp),
        border = BorderStroke(1.dp, palette.line),
        modifier = Modifier
            .fillMaxWidth()
            .padding(vertical = 6.dp),
    ) {
        Column(modifier = Modifier.padding(12.dp)) {
            Text(
                text = block.question,
                fontSize = 13.5.sp,
                color = palette.ink,
                fontWeight = FontWeight.SemiBold,
                lineHeight = 20.sp,
            )
            Spacer(Modifier.height(8.dp))

            block.options.forEach { option ->
                val picked = answered && block.chosen == option
                Surface(
                    onClick = { if (!answered) onPick(option) },
                    enabled = !answered,
                    shape = RoundedCornerShape(10.dp),
                    color = if (picked) palette.activeFill else palette.bubble,
                    border = BorderStroke(1.dp, if (picked) palette.accent else palette.line),
                    modifier = Modifier
                        .fillMaxWidth()
                        .padding(vertical = 3.dp),
                ) {
                    Text(
                        text = option,
                        fontSize = 13.sp,
                        color = palette.accent,
                        modifier = Modifier.padding(horizontal = 10.dp, vertical = 9.dp),
                    )
                }
            }

            if (block.allowCustom && !answered) {
                Spacer(Modifier.height(8.dp))
                Row(verticalAlignment = Alignment.CenterVertically) {
                    OutlinedTextField(
                        value = custom,
                        onValueChange = { custom = it },
                        singleLine = true,
                        placeholder = { Text("也可以自己输入…", fontSize = 12.sp, color = palette.inkSoft) },
                        textStyle = androidx.compose.ui.text.TextStyle(fontSize = 13.sp),
                        shape = RoundedCornerShape(10.dp),
                        modifier = Modifier.weight(1f),
                    )
                    Spacer(Modifier.width(8.dp))
                    TextButton(
                        enabled = custom.isNotBlank(),
                        onClick = { onPick(custom.trim()) },
                    ) {
                        Text("确定", color = palette.accent, fontSize = 13.sp)
                    }
                }
            }

            if (answered) {
                Text(
                    text = "已选择：${block.chosen}",
                    fontSize = 11.5.sp,
                    color = palette.accent,
                    modifier = Modifier.padding(top = 8.dp),
                )
            }
        }
    }
}
