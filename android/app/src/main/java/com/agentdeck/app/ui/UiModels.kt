package com.agentdeck.app.ui

import androidx.compose.runtime.Immutable

import com.agentdeck.app.data.Account
import com.agentdeck.app.data.ReplyRef
import com.agentdeck.app.data.Captcha
import com.agentdeck.app.data.ContextUsage
import com.agentdeck.app.data.Persona
import com.agentdeck.app.data.QueueSnapshot
import com.agentdeck.app.data.SessionSummary
import com.agentdeck.app.data.TodoItem
import com.agentdeck.app.data.UpdateInfo
import com.agentdeck.app.data.UploadedFile

/** 一条助手消息里的内容块，顺序就是流式输出的顺序。 */
@Immutable
sealed interface Block {
    /**
     * 助手正文的一段。[messageId] 是这一段保存后的服务端消息编号（未保存为 0），
     * [segment] 是本轮内从 0 起的段号（旧历史缺段号时为 -1）。
     */
    data class Text(
        val markdown: String,
        val messageId: Long = 0L,
        val segment: Int = -1,
    ) : Block

    data class Tool(
        val name: String,
        val args: String,
        val result: String? = null,
        val done: Boolean = false,
    ) : Block

    data class Thinking(val text: String, val done: Boolean = false) : Block

    data class Sticker(val url: String) : Block

    /**
     * 系统提示（压缩上下文、网络中断、报错、限速排队……）。
     *
     * [canContinue] 对应网页端 `noticeBubble(turn, text, canContinue)` 的第三个参数：
     * 断流/截断/报错这类「接着再讲一次就行」的场景，下面会挂一个「继续」按钮。
     */
    data class Notice(
        val text: String,
        val isError: Boolean = false,
        val canContinue: Boolean = false,
    ) : Block

    /**
     * 助手画出来的图/卡片，点开用浏览器看。
     *
     * [deliverable] 由服务端的 `artifact` 事件给出（工具调用时传了 `deliverable=true`）：
     * 这类是「最终交付物」，必须留在执行过程组外直接显示；没标记的是过程草图，
     * 收进已折叠的总组里，不占版面。
     *
     * [key] 是交付槽位（`deliverable_key`）。历史正文的标记里没有这一层——后端在旧版被
     * 顶掉时会把正文标记的第三段摘掉，历史刷新后天然只剩一个「最终交付」。所以它只对
     * 实时流有意义：同一个 key 的新版到达时，靠它认出该撤哪张旧卡。
     */
    data class Artifact(
        val id: String,
        val title: String,
        val deliverable: Boolean = false,
        val key: String = "",
    ) : Block

    /**
     * 小鱼协作卡（SSE `shoal` 事件）。同一批（session + batch）只保留一张：
     * 开始事件建卡，结束事件把 [finished] 置真。卡片自己拉 `/api/shoal` 并轮询，小鱼不列为普通聊天。
     */
    data class Shoal(
        val sessionId: String,
        val batch: String,
        val finished: Boolean = false,
    ) : Block

    /**
     * ask_user 选择卡：模型要用户拍板时弹出来。
     * 点选项后照常发一条「我选择：X」，服务端接着跑下一轮。
     */
    data class Ask(
        val question: String,
        val options: List<String>,
        val allowCustom: Boolean = true,
        val chosen: String? = null,
        /** 只有最新历史且会话空闲时才为 true；旧页/旧问题只展示文字。 */
        val interactive: Boolean = true,
        val messageId: Long = 0L,
        val segment: Int = -1,
    ) : Block
}

enum class Role { USER, ASSISTANT }

/**
 * 找到同名里还没有回执的那张工具卡：按出现顺序配对（先开始的先收尾）。
 * 用「最后一张未完成」会让后一张把前一张顶掉，前一张永远停在「运行中…」。
 */
internal fun List<Block>.pendingToolIndex(name: String): Int =
    indexOfFirst { it is Block.Tool && it.name == name && !it.done }

/** 一个回合最后是怎么结束的：决定「执行过程」收尾时要不要保持展开。 */
enum class TurnOutcome {
    RUNNING,

    /** 正常跑完（收到过 done / 流自然结束）。 */
    DONE,

    /** 报错：执行过程保持展开，方便看卡在哪。 */
    FAILED,

    /** 断流 / 用户按了停止：同样保持展开。 */
    INTERRUPTED,
}

/** 登录页的页签：登录 / 注册 / 忘记密码。 */
enum class AuthMode { LOGIN, REGISTER, FORGOT }

// ---------------- 任务清单（Todo） ----------------
//
// 这东西不属于 blocks：它不按输出顺序排，而是整轮更新、固定钉在气泡最上面，
// 而且要留在「执行过程」组外面（折进去用户就看不到进度了）。所以单独挂在消息上。

/** 清单头部的标题：运行中看进度，正常结束看「完成」，失败/中断看「未完成」。 */
internal fun todoTitle(done: Int, total: Int, running: Boolean, outcome: TurnOutcome): String = when {
    running -> "任务进度 $done/$total"
    outcome == TurnOutcome.FAILED || outcome == TurnOutcome.INTERRUPTED -> "任务未完成 $done/$total"
    // 和网页端 _renderTodoCard 完全一致：结束就叫「任务完成 done/total」，
    // 即使模型自己收工时还剩几步也不改成别的说法，两边文案必须对得上
    else -> "任务完成 $done/$total"
}

/**
 * 默认展开还是收起。
 *
 * 运行中必须展开（用户就是来看「做到哪一步」的）；正常结束收起；
 * 失败 / 中断展开，让人一眼看到停在哪。
 */
internal fun todoAutoExpanded(running: Boolean, outcome: TurnOutcome): Boolean = when {
    running -> true
    outcome == TurnOutcome.FAILED || outcome == TurnOutcome.INTERRUPTED -> true
    else -> false
}

/** 实际的展开状态：用户手动点过就听用户的，没点过就跟着回合状态走。 */
internal fun resolveTodoExpanded(
    userChoice: Boolean?,
    running: Boolean,
    outcome: TurnOutcome,
): Boolean = userChoice ?: todoAutoExpanded(running, outcome)

@Immutable
data class UiMessage(
    val id: Long,
    val role: Role,
    val blocks: List<Block> = emptyList(),
    val images: List<String> = emptyList(),
    val files: List<UploadedFile> = emptyList(),
    val streaming: Boolean = false,
    /** 流式回复的开始时间。 */
    val startedAt: Long = 0L,
    /** 正在等首 token（或等工具/下一轮），要显示「思考中」占位。 */
    val waiting: Boolean = false,
    val waitingLabel: String = "正在思考…",
    val waitingSince: Long = 0L,
    /**
     * 收到服务端 `answer` 事件时，最后一个正文块在 [blocks] 里的下标（-1 = 还没收到）。
     * 「执行过程」靠它精确切出最终回答，而不是猜「最后一段正文」——模型最后一段
     * 完全可能还是进度说明。
     */
    val answerIndex: Int = -1,
    /** 回合结局，收尾时用来决定执行过程折叠还是保持展开。 */
    val outcome: TurnOutcome = TurnOutcome.RUNNING,
    /**
     * 这一轮的任务清单。每次 `todo` 事件整表替换；空表示这轮没有清单（小任务不建卡）。
     * 它固定在气泡顶部、执行过程组之外，不参与 [com.agentdeck.app.ui.components.buildTurnLayout]。
     */
    val todo: List<TodoItem> = emptyList(),
    /**
     * 用户手动点过标题栏之后的选择（null = 没点过，跟着运行/结束状态自动走）。
     * 存下来是为了「用户收起了，新事件别又给弹开」。
     */
    val todoExpanded: Boolean? = null,
    /**
     * 这张卡是从历史快照（`GET /sessions/{id}/todo`）补出来的。
     * 只是让实时事件知道该把它撤掉，避免上下各一张。
     */
    val todoSnapshot: Boolean = false,
    /** 实时助手气泡绑定的轮次号（`X-Turn-Id` / 历史 `turn_id`）。 */
    val turnId: String = "",
    /** 服务端消息编号：用户气泡由 `message_ids.user_id` 绑定；历史里即数据库 id。 */
    val serverId: Long = 0L,
    /** 本轮最后一段回答的带入记忆数（只在最后一段显示一次）。 */
    val memoryCount: Int = 0,
    val memoryMessageId: Long = 0L,
    /** 用户消息记录的被引用原文（点它定位）。 */
    val reply: ReplyRef? = null,
)

data class ChatUiState(
    val booting: Boolean = true,
    val account: Account? = null,
    val persona: Persona = Persona(),
    /**
     * 头像缓存版本。地址固定、内容会换，靠这个数字进查询串换 Coil 的缓存 key；
     * 只有「用户主动刷新人设」时才 +1，平时不动，这样才能吃到本地缓存。
     */
    val avatarVersion: Int = 0,
    /** 当前生效的后端地址（用户填的优先，没填就用构建时注入的）。 */
    val serverUrl: String = "",
    /** 还没配服务器（占位地址）——登录页要把地址输入框摆出来。 */
    val needsServer: Boolean = true,
    /** 用户中心要显示的会话总数（`/api/auth/me` 的 sessions 字段）。 */
    val accountSessions: Int = 0,
    val sessions: List<SessionSummary> = emptyList(),
    val currentSessionId: String? = null,
    val messages: List<UiMessage> = emptyList(),
    /**
     * 交付槽位当前指向哪张图：`deliverable_key -> artifact id`（APP-workdoc-v4）。
     *
     * 只对实时流有效，且只在本会话内有效：切会话 / 新建会话要清空。历史刷新不清——历史里的
     * 标记本来就不带 key，后端已经把被顶掉的旧版降级成了普通产物，不需要客户端再去重。
     */
    val finalArtifacts: Map<String, String> = emptyMap(),
    /** 前面还有更早的消息（服务端 `has_more`），顶部给「加载更早」。 */
    val hasMoreHistory: Boolean = false,
    /** 正在往前翻页；按钮/自动触发都要靠它防连点。 */
    val loadingOlder: Boolean = false,
    /** 翻页失败的提示，显示在顶部那一行，重试后清掉。 */
    val olderError: String? = null,
    /** 下一页的 `before` 游标（服务端 `oldest_id`，排他）。 */
    val oldestHistoryId: Long = 0L,
    /**
     * 游标失效、整段换成全量历史后自增。聊天列表盯着它把滚动位置锚回来，
     * 否则整表替换会把用户正在读的地方甩到别处。
     */
    val historyResetToken: Int = 0,
    /** 换成全量后，原先列表第一条在新列表里的下标（多出来的就是前面补的那段）。 */
    val historyResetAnchor: Int = 0,
    val context: ContextUsage = ContextUsage(),
    val busy: Boolean = false,
    /** 当前回复已绑定轮次编号（`X-Turn-Id`），此时才开放停止/插嘴。 */
    val turnReady: Boolean = false,
    /** 已点停止/插嘴，或补充请求等待新轮编号：输入区暂时只读。 */
    val interruptLocked: Boolean = false,
    /** 显示「停止中」并禁用主按钮（点下停止/插嘴后持续到本轮结束）。 */
    val stoppingLabel: Boolean = false,
    /** 每自增一次，输入区按补充确认清空草稿（草稿以输入区本地文字为准）。 */
    val draftClearToken: Int = 0,
    val thinking: Boolean = true,
    val authMode: AuthMode = AuthMode.LOGIN,
    val captcha: Captcha? = null,
    val captchaLoading: Boolean = false,
    val update: UpdateInfo? = null,
    val loggingIn: Boolean = false,
    /** 发送验证码 / 找回密码等轻量认证请求在途。 */
    val authBusy: Boolean = false,
    /** 验证码已发送、重置邮件已发送等非错误提示。 */
    val authNotice: String? = null,
    /** 429 限频后的可再次操作时刻（毫秒时间戳，0 = 没有倒计时）。 */
    val authCooldownUntil: Long = 0L,
    /** 忘记密码：1 = 输入用户名或邮箱；2 = 按用户名补全完整邮箱。 */
    val forgotStep: Int = 1,
    val forgotIdentifier: String = "",
    val forgotMasked: List<String> = emptyList(),
    val loginError: String? = null,
    val toast: String? = null,
    /** 输入区当前引用预览；发送/插嘴成功后清除。 */
    val quote: QuoteDraft? = null,
    /** 输入区草稿恢复（发送在拿到响应头前失败时把文字还回去）。 */
    val draftRestoreToken: Int = 0,
    val draftRestoreText: String = "",
    /** 正在创建分支（防重复点击）。 */
    val branchBusy: Boolean = false,
    /** 当前会话待发送队列快照。 */
    val queue: QueueSnapshot = QueueSnapshot(),
    val queueLoaded: Boolean = false,
    val queueNotice: String? = null,
    val queueWriting: Boolean = false,
    /** 向下翻页（定位/双向翻页）。 */
    val hasNewerHistory: Boolean = false,
    val newestHistoryId: Long = 0L,
    val loadingNewer: Boolean = false,
    /** 搜索定位目标：>0 时列表不自动跟随到底部。 */
    val locatingMessageId: Long = 0L,
    val highlightMessageId: Long = 0L,
    /** 历史定位失败提示（原消息已失效/搜索目标失效）。 */
    val historyNotice: String? = null,
    /** 搜索面板状态。 */
    val search: SearchUiState = SearchUiState(),
    /** 回答带入的记忆来源面板（null=未打开）。 */
    val trace: MemoryTraceUi? = null,
)
