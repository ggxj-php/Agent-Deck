package com.agentdeck.app.data

/** 当前身份卡（人设）的公开信息。 */
data class Persona(
    val id: String = "",
    val name: String = "Agent",
    val selfName: String = "",
    val userName: String = "",
    val avatar: String = "",
    val welcome: String = "",
    val placeholder: String = "",
    val statusOnline: String = "",
    val statusThinking: String = "",
    val theme: String = "#5b6b8c",
) {
    /**
     * 头像/图标是相对路径，拼成完整 URL 交给 Coil。
     *
     * [version] 是「换了头像」时才会变的计数：地址本身固定（`/api/persona/avatar?pid=x`），
     * 内容却会换，所以没法靠 URL 天然失效。版本号一进查询串，缓存 key 跟着换，
     * Coil 就会重新取一次；服务端只认 pid，多出来的参数会被忽略。
     */
    fun avatarUrl(baseUrl: String, version: Int = 0): String {
        // 空地址就是「没有头像」，别拼成服务器根路径（那会拿到一段 HTML，解码必失败）
        if (avatar.isEmpty()) return ""
        val url = if (avatar.startsWith("http")) avatar else baseUrl + avatar
        if (version <= 0) return url
        return if (url.contains('?')) "$url&v=$version" else "$url?v=$version"
    }
}

/** 账号下绑定的一个已验证邮箱（`user.emails[]`）。 */
data class EmailInfo(
    val id: Long = 0,
    val email: String = "",
    val verifiedAt: Double = 0.0,
    val createdAt: Double = 0.0,
    val source: String = "",
)

/** 登录用户。字段与后端 `auth.public_user()` 一一对应。 */
data class Account(
    val id: Long = 0,
    val name: String = "",
    val inviteCode: String = "",
    val isAdmin: Boolean = false,
    val banned: Boolean = false,
    /** 注册时间（Unix 秒），用于用户中心显示。 */
    val createdAt: Double = 0.0,
    /** 主邮箱（老字段，可能为空）。 */
    val email: String = "",
    /** 账号绑定的全部已验证邮箱（可能多个）。 */
    val emails: List<EmailInfo> = emptyList(),
    val hasEmail: Boolean = false,
) {
    /** 是否已绑定过邮箱：后端 `has_email` 优先，兼容只返回 `emails` 的服务端。 */
    val hasAnyEmail: Boolean get() = hasEmail || emails.isNotEmpty() || email.isNotBlank()
}

/**
 * `/api/auth/me` 的完整回包：用户 + 会话数 + 数据库是否健康。
 * 网页端用户中心就靠这三个字段（见 app.js 的 openUserModal）。
 */
data class AccountInfo(
    val account: Account = Account(),
    val sessions: Int = 0,
    val dbOk: Boolean = true,
)

/** `/api/app/latest` 返回的最新安装包信息。 */
data class ApkInfo(
    val filename: String = "",
    val version: String = "",
    val url: String = "",
    val sizeMb: Double = 0.0,
    val minAndroid: String = "",
    val updatedAt: Long = 0L,
)

/**
 * 一条个人记忆（`/api/memory` 里的 `items[]`）。
 * [text] 只会出现在「我的记忆」面板里，不往日志/外发请求里带。
 */
data class MemoryItem(
    val id: Long = 0L,
    val text: String = "",
)

/**
 * `/api/memory` 的完整快照（GET/PUT/PATCH/DELETE 的成功返回体都是它）。
 *
 * [scope] 来自响应头 `X-Memory-Scope`：写请求必须原样带回，服务端用它拦旧面板 /
 * 旧账号的写操作（不匹配返回 412）。
 */
data class MemorySnapshot(
    val enabled: Boolean = false,
    val revision: Long = 0L,
    val items: List<MemoryItem> = emptyList(),
    val scope: String = "",
)

/**
 * 成长记忆里的一条（`/api/memory/growth` 的 `entries[]`）。
 *
 * [kind]：`profile` 画像 / `fact` 事实或项目 / `task` 待跟进事项 / `diary` 日记。
 * [basis]：`explicit` 本人原话 / `inferred` 归纳推断 / `confirmed` 用户主动确认过的推断 /
 * `summary` 自动日记 / `edited` 用户手改。
 * [day] 是北京时间日期字符串（`yyyy-MM-dd`）。
 */
data class MemoryGrowthEntry(
    val id: Long = 0L,
    val kind: String = "",
    val text: String = "",
    val basis: String = "",
    val day: String = "",
)

/**
 * `/api/memory/growth` 的快照（GET 和所有成长写接口的成功返回都是它）。
 *
 * - [profileIds] 指向**旧记忆**的 id：展示在画像页，不在长期记忆页重复，编辑/删除走旧接口。
 * - [pending]/[drafts]/[failed]/[review] 只用于展示状态，客户端不自动重提任务。
 * - [scope] 同样来自响应头 `X-Memory-Scope`。
 */
data class MemoryGrowthSnapshot(
    val enabled: Boolean = false,
    val revision: Long = 0L,
    val available: Boolean = false,
    val entries: List<MemoryGrowthEntry> = emptyList(),
    val profileIds: List<Long> = emptyList(),
    val pending: Int = 0,
    val drafts: Int = 0,
    val failed: Int = 0,
    val review: String = "idle",
    val scope: String = "",
)

/** 发送邮箱验证码成功后的限频信息。 */
data class CodeSent(
    val retryAfter: Int = 60,
    val expiresIn: Int = 600,
)

/** 忘记密码第一步（按用户名查打码邮箱）的结果。 */
data class ResetHint(
    val kind: String = "",
    val hasAccount: Boolean = false,
    val masked: List<String> = emptyList(),
)

/**
 * 小鱼协作的一条事件（`GET /api/shoal` 的 `events[]`）。
 * `role`：`task` 委派 / `tool` 工具名与有限长度回执 / `assistant` 公开回复。
 * 服务端每次给的是完整快照：按顺序整组替换，不要在客户端追加。
 */
data class ShoalEvent(
    val role: String = "",
    val name: String = "",
    val text: String = "",
)

/**
 * 一条小鱼任务（`GET /api/shoal` 的 `items[]`）。
 *
 * [state]：running 执行中 / waiting 限流等待 / stopping 停止中 / stopped 已停止 /
 * done 已完成 / failed 未完成 / interrupted 服务重启中断。
 * [created] 是 Unix 秒；[cursor] 是翻历史分页用的游标（下一页传 `before`）。
 */
data class ShoalItem(
    val cursor: Long = 0L,
    val id: String = "",
    val sessionId: String = "",
    val batch: String = "",
    val slot: Int = 0,
    val title: String = "",
    val state: String = "running",
    val created: Long = 0L,
    val events: List<ShoalEvent> = emptyList(),
) {
    /** 仍在跑：卡片/详情要 1–2 秒轮询一次，到终态就停。 */
    val active: Boolean get() = state == "running" || state == "waiting" || state == "stopping"
}

/** 侧边栏的一条会话。 */
data class SessionSummary(
    val id: String,
    val title: String,
    val messages: Int = 0,
    val updatedAt: Double = 0.0,
)

/** 历史里的一条消息（后端已把工具调用过滤掉，只剩正文）。 */
/**
 * 一条历史消息。[id] 是服务端数据库 id，**只当分页游标用，不要展示**。
 *
 * 老服务端（不支持分页）不返回 id，此时是 0，[com.agentdeck.app.ui.HistoryParser]
 * 会退回「按顺序编号」的老做法。
 */
/** 用户消息记录的引用来源（历史/实时里的 `reply`）。 */
data class ReplyRef(
    val id: Long = 0L,
    val role: String = "",
    val text: String = "",
)

/** 历史里待回答的问题（`await_user`）。只有最新一条且会话空闲时才恢复选项。 */
data class AwaitUserInfo(
    val question: String = "",
    val options: List<String> = emptyList(),
    val allowCustom: Boolean = true,
)

data class HistoryItem(
    val role: String,
    val text: String,
    val id: Long = 0L,
    /** 同一轮助手回复的轮次号（可缺省；旧记录没有时逐条显示，不再跨条合并）。 */
    val turnId: String = "",
    /** 该轮内的正文段号（0 起）；缺失为 null，归组时沿用已有 id，不补 0。 */
    val segment: Int? = null,
    val reply: ReplyRef? = null,
    val memoryCount: Int = 0,
    val awaitUser: AwaitUserInfo? = null,
)

/** 一条待发送队列项（`GET /api/sessions/{sid}/queue` 的 items[]）。 */
data class QueueItem(
    val id: Long = 0L,
    val version: Long = 0L,
    val requestId: String = "",
    val message: String = "",
    val thinking: Boolean? = null,
    val replyTo: Long? = null,
    val replyTurnId: String? = null,
    val replySegment: Int? = null,
    val quote: String? = null,
)

/** 队列快照：`running` 与 `paused` 可能同时为真。 */
data class QueueSnapshot(
    val running: Boolean = false,
    val turnId: String = "",
    val paused: Boolean = false,
    val reason: String = "",
    val items: List<QueueItem> = emptyList(),
)

/** 搜索命中（`POST /api/search`）。role=title 且 messageId=null 时直接打开会话。 */
data class SearchHit(
    val sessionId: String = "",
    val title: String = "",
    val messageId: Long? = null,
    val role: String = "",
    val snippet: String = "",
)

data class SearchResult(
    val items: List<SearchHit> = emptyList(),
    val hasMore: Boolean = false,
)

/** 回答带入的记忆来源条目（`GET /api/sessions/{sid}/messages/{mid}/memories`）。 */
data class AnswerMemoryItem(
    val source: String = "",
    val id: Long = 0L,
    val kind: String = "",
    val basis: String = "",
    val day: String = "",
    val text: String = "",
)

data class AnswerMemoryTrace(
    val items: List<AnswerMemoryItem> = emptyList(),
    val scope: String = "",
)

/** 「上下文 xx%」。 */
data class ContextUsage(
    val known: Boolean = false,
    val tokens: Int = 0,
    val limit: Int = 0,
    val percent: Double = 0.0,
    val messages: Int = 0,
)

/**
 * 一次历史消息请求的结果。
 *
 * 分页协议见服务端 `pagination-history-api`：首屏 `limit=30` 拿最近一页，
 * 往前翻用 `before=<上一页 oldest_id>`（排他游标）；`has_more` 决定顶部还要不要
 * 继续给「加载更早」。
 */
data class HistoryPage(
    val sessionId: String,
    val title: String,
    val history: List<HistoryItem>,
    val context: ContextUsage,
    /** 前面还有更早的消息。 */
    val hasMore: Boolean = false,
    /** 本页最旧一条的数据库 id，下一页作为 `before` 传回去；0 表示服务端没给。 */
    val oldestId: Long = 0L,
    /** 本页最新一条的数据库 id，向下翻页作为 `after` 传回；0 表示未提供。 */
    val newestId: Long = 0L,
    /** 后面还有更新的消息（`has_newer`）。 */
    val hasNewer: Boolean = false,
)

/**
 * 一个已安装的技能（`GET /api/skills`）。
 *
 * 和网页端侧边栏「技能」同一份数据：只是「有哪些技能可以让我用」的展示，
 * 安装 / 启停都在后台做，客户端只读。
 */
data class SkillInfo(
    val name: String = "",
    val descriptionZh: String = "",
    val description: String = "",
) {
    /** 中文说明优先，没有就退回英文原文；都没有就给个占位。 */
    val summary: String
        get() = descriptionZh.ifBlank { description }.ifBlank { "暂无说明" }
}

/** 已上传的附件（服务端只回 id/名字/大小，内容按 id 引用）。 */
data class UploadedFile(
    val id: String,
    val name: String,
    val size: Long = 0,
)

/** 图形验证码（注册要填），image 是 data URL，可以直接交给 Coil 显示。 */
data class Captcha(
    val id: String = "",
    val image: String = "",
    val ttl: Int = 300,
)

/**
 * 一条视频生成任务（`GET /api/videos` 里的一项）。
 *
 * 服务端只把**自己的**任务给出来，所以这里不需要再判断归属。
 * state：queued 排队 / running 渲染 / done 出片 / failed / cancelled。
 * position 只有排队时有值（1 = 下一个），progress 是 0~1。
 */
data class VideoJob(
    val id: String = "",
    val topic: String = "",
    val title: String = "",
    val state: String = "queued",
    val stageText: String = "",
    val percent: Int = 0,
    val position: Int? = null,
    val error: String = "",
    val duration: Int = 0,
    val durationSeconds: Double = 0.0,
    val tts: Boolean = true,
    val createdAt: Double = 0.0,
    val eta: String = "",
) {
    val displayName: String get() = title.ifBlank { topic }.ifBlank { "未命名任务" }
    val active: Boolean get() = state == "queued" || state == "running"
    val canDownload: Boolean get() = state == "done"
    val canCancel: Boolean get() = state == "queued"
    val failed: Boolean get() = state == "failed"
}

/** 列表 + 顶部那几个数（服务端已经按当前用户统计过）。 */
data class VideoFeed(
    val items: List<VideoJob> = emptyList(),
    val active: Int = 0,
    val done: Int = 0,
    val total: Int = 0,
    val configured: Boolean = true,
)

/**
 * 一条用户反馈（issue）。
 *
 * status：`pending` 审核中 / `accepted` 已采纳 / `rejected` 已打回。
 * 管理员处理完会把图片删掉（服务器上不留），所以处理后的条目 images 是空的。
 */
data class IssueItem(
    val id: Long = 0,
    val title: String = "",
    val body: String = "",
    val status: String = "pending",
    val adminNote: String = "",
    val createdAt: Double = 0.0,
    val images: List<String> = emptyList(),
) {
    val statusLabel: String
        get() = when (status) {
            "accepted" -> "已采纳"
            "rejected" -> "已打回"
            else -> "审核中"
        }

    /** 还没被处理，用户能看到的提示是「等一等」。 */
    val pending: Boolean get() = status != "accepted" && status != "rejected"
}

/** 任务清单单项的状态。服务端只认这三个字符串。 */
enum class TodoStatus {
    PENDING,
    IN_PROGRESS,
    COMPLETED;

    companion object {
        /** 认不出来的状态一律当「还没做」，别因为后端多一个值就整张卡不见。 */
        fun of(raw: String): TodoStatus = when (raw.trim().lowercase()) {
            "in_progress", "inprogress", "doing", "active" -> IN_PROGRESS
            "completed", "done", "complete" -> COMPLETED
            else -> PENDING
        }
    }
}

/** `todo_write` 里的一条：一句话任务 + 当前状态。 */
data class TodoItem(
    val content: String,
    val status: TodoStatus = TodoStatus.PENDING,
)

/** SSE 事件。字段名与后端 `ask_stream` 吐出来的 JSON 一一对应。 */
sealed interface ChatEvent {
    data class Thinking(val text: String) : ChatEvent
    data class Content(val text: String) : ChatEvent
    data class ToolPending(val name: String) : ChatEvent
    data class ToolStart(val name: String, val arguments: String) : ChatEvent
    data class ToolEnd(val name: String, val result: String) : ChatEvent
    data class Sticker(val mood: String, val name: String) : ChatEvent
    /**
     * 助手画出来的图。[deliverable] 为 true 表示这是最终交付物（工具调用时传了
     * `deliverable=true`），要留在执行过程组外直接显示；false 是过程草图，收进总组。
     *
     * [key] 是交付槽位（`deliverable_key`，一般是题号 Q1/Q2…）。同一道题重画时复用同一个
     * key，新版会把旧版从界面上顶掉（APP-workdoc-v4）。旧服务端没有这个字段 → 空串，
     * 走原来的逻辑（多张图并排保留）。
     */
    data class Artifact(
        val id: String,
        val title: String,
        val deliverable: Boolean = false,
        val key: String = "",
    ) : ChatEvent

    /**
     * 同一槽位出现了新最终版，服务端在**新 artifact 事件之前**发这条通知旧卡让位。
     *
     * [replacedBy] 是新图 id，目前只用于日志/排查，界面上不去找它——新卡紧跟其后由
     * [Artifact] 事件补上，这里只负责把 [id] 那张撤掉。
     */
    data class ArtifactSuperseded(
        val id: String,
        val title: String,
        val key: String = "",
        val replacedBy: String = "",
    ) : ChatEvent

    /** 服务端让用户拍板：弹选择卡（网页端 ask_user 的 SSE 事件）。 */
    data class AwaitUser(
        val question: String,
        val options: List<String>,
        val allowCustom: Boolean,
    ) : ChatEvent
    /**
     * 显式任务清单（`todo_write` 之后服务端发的 SSE）。
     *
     * [items] 永远是**完整列表**：一轮里可能来很多次，每次都整表替换，
     * 客户端在原地更新同一张卡，不能一张张往上加。
     */
    data class Todo(val items: List<TodoItem>) : ChatEvent

    /**
     * 小鱼协作批次事件：`{"type":"shoal","session_id":"s1","batch":"b1"}`，
     * 同一批结束时再发一条带 `"finished":true`。客户端按 session_id + batch 去重。
     */
    data class Shoal(
        val sessionId: String,
        val batch: String,
        val finished: Boolean = false,
    ) : ChatEvent

    /**
     * 服务端停止收尾确认（`{"type":"stopped","turn_id":"...","saved":true}`）。
     *
     * 只有同一轮、`saved=true` 且随后收到 `[DONE]`，同时本机停止请求明确
     * `ok:true`，才允许把「插嘴」的补充发出去。
     */
    data class Stopped(val turnId: String, val saved: Boolean) : ChatEvent

    /**
     * 本轮消息编号通知（`{"type":"message_ids","turn_id":..,"user_id":..,
     * "assistant_id":..,"assistant_ids":[..],"memory_count":N}`）。
     * 编号可缺省；`assistant_ids` 按本轮可见回答顺序排列，排除思考、工具卡。
     */
    data class MessageIds(
        val turnId: String = "",
        val userId: Long? = null,
        val assistantId: Long? = null,
        val assistantIds: List<Long> = emptyList(),
        val memoryCount: Int = 0,
    ) : ChatEvent

    /** 只分隔当前轮正文段，仍属同一 turn_id：下一次可见正文另起一段。 */
    data object AnswerBreak : ChatEvent

    data class Cut(val reason: String) : ChatEvent
    data class Compressed(val dropped: Int, val beforeTokens: Int, val afterTokens: Int) : ChatEvent

    /**
     * 最终回答锚点：服务端在最终正文之后、`done` 之前发一条。
     * 收到它说明「此刻最后一个正文块就是最终回答」，收尾时把它留在执行过程组外。
     * 旧后端不发这个事件，App 会退回「最后一段正文」的兜底判断。
     */
    data object Answer : ChatEvent

    /**
     * 系统提示条（不是助手说的话）：限速排队、工具熔断、后台关了某组工具……
     * 网页端对应 `noticeBubble()`，以前 App 把它当 Unknown 丢掉，用户什么都看不到。
     */
    data class Notice(val text: String) : ChatEvent
    data class Done(val context: ContextUsage?) : ChatEvent
    data class Error(val message: String) : ChatEvent
    data class Unknown(val type: String) : ChatEvent
}
