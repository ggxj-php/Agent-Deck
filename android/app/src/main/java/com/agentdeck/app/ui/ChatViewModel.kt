package com.agentdeck.app.ui

import androidx.lifecycle.ViewModel
import androidx.lifecycle.ViewModelProvider
import androidx.lifecycle.viewModelScope
import androidx.lifecycle.viewmodel.initializer
import androidx.lifecycle.viewmodel.viewModelFactory
import com.agentdeck.app.BuildConfig
import com.agentdeck.app.DeckApp
import com.agentdeck.app.data.Account
import com.agentdeck.app.data.AccountInfo
import com.agentdeck.app.data.AppSettings
import com.agentdeck.app.data.BootCache
import com.agentdeck.app.data.ChatEvent
import com.agentdeck.app.data.ContextUsage
import com.agentdeck.app.data.DeckApi
import com.agentdeck.app.data.DeckException
import com.agentdeck.app.data.HistoryItem
import com.agentdeck.app.data.HistoryPage
import com.agentdeck.app.data.LiveState
import com.agentdeck.app.data.Persona
import com.agentdeck.app.data.SessionSummary
import com.agentdeck.app.data.TodoItem
import com.agentdeck.app.data.TurnMismatchException
import com.agentdeck.app.data.UpdateChecker
import com.agentdeck.app.data.UploadedFile
import com.agentdeck.app.data.AnswerMemoryItem
import com.agentdeck.app.data.QueueSnapshot
import com.agentdeck.app.data.ReplyRef
import com.agentdeck.app.data.StopResult
import com.agentdeck.app.service.ChatForeground
import kotlinx.coroutines.CancellationException
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.Job
import kotlinx.coroutines.Deferred
import kotlinx.coroutines.async
import kotlinx.coroutines.coroutineScope
import kotlinx.coroutines.delay
import kotlinx.coroutines.withTimeoutOrNull
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.StateFlow
import kotlinx.coroutines.flow.asStateFlow
import kotlinx.coroutines.flow.update
import kotlinx.coroutines.launch
import kotlinx.coroutines.withContext
import java.util.concurrent.atomic.AtomicBoolean
import java.util.concurrent.atomic.AtomicInteger
import org.json.JSONObject

/**
 * 聊天页的全部状态与动作。
 *
 * 事件流的归并规则跟网页端一致：思考块打头、正文按到达顺序追加、工具按「同名未收尾」配对、
 * 正文一来就把思考块标成已完成。
 */
class ChatViewModel(private val api: DeckApi) : ViewModel() {

    private val _state = MutableStateFlow(
        // 头像版本要跟着进程一起读回来，否则重启后 URL 退回不带 v 的形式，
        // 又会命中换头像之前那份缓存
        ChatUiState(avatarVersion = AppSettings.avatarVersion(DeckApp.instance)),
    )
    val state: StateFlow<ChatUiState> = _state.asStateFlow()

    private var nextId = 1L
    private var stickerLib: Map<String, List<String>> = emptyMap()
    private var sendJob: Job? = null

    /** App 是否在前台：切后台停止队列轮询，回前台立即核对。 */
    @Volatile
    private var foreground = true

    /** 队列轮询任务与读请求序号（写操作先推进序号，使旧读取失效）。 */
    private var queuePollJob: Job? = null
    private var queueSeq = 0

    /** 一次结果未确认的入队请求：用户重试沿用同一 request_id 与完整请求体。 */
    private data class PendingEnqueue(
        val sessionId: String,
        val turnId: String,
        val requestId: String,
        val text: String,
        val quote: QuoteDraft?,
        val body: String,
    )
    private var pendingEnqueue: PendingEnqueue? = null

    /** 搜索/记忆来源请求代次：旧响应回来时丢弃。 */
    private var searchSeq = 0
    private var traceSeq = 0

    /** 正在创建分支：防重复点击（创建没有幂等键）。 */
    private var branching = false

    /** 退后台被隐藏的记忆来源面板；回前台重新打开时恢复（会重新请求，不保留旧内容）。 */
    private var hiddenTrace: Pair<Long, Int>? = null

    /**
     * 这条流最近一次收到字节的时间。
     *
     * 进程在后台被系统冻结时，socket 那头就算断了，这边的读也不会立刻抛异常；
     * 等切回前台再抛，用户看到的就是一句莫名其妙的「超时」，而服务器上任务还在跑。
     * 服务端空闲时 10 秒一次心跳，所以这个时间超过半分钟就说明连接已经死了。
     */
    @Volatile
    private var lastReadAt = 0L

    /** 正在把画面接回服务器上那一轮：两边同时接管会画出两条气泡。 */
    private var attaching = false

    /** 最近一次从服务端拉到的首屏原文：写缓存用它，不拿渲染后的内容块反推。 */
    private var lastHistory: List<HistoryItem> = emptyList()

    /** 旧版「按停止就掐本地流」的标记：新流程只发停止请求、等 stopped 回执，保留作兜底。 */
    private var stopping = false

    /** 登录态代次：登录 / 登出 / 失效 / 换服务器时 +1，用来让旧账号的在途响应失效。 */
    private var sessionEpoch = 0

    /** 本轮回复的绑定信息与中断/插嘴状态（空闲为 null）。 */
    @Volatile
    private var activeTurn: ActiveTurn? = null

    /** 输入区当前草稿（Composer 每次变化同步过来），用于核对「草稿仍与点击时一致」。 */
    @Volatile
    private var composerDraft: String = ""

    /** 本机一次停止/插嘴操作。 */
    private class InterruptIntent(
        val kind: InterruptKind,
        val text: String,
        val targetTurnId: String,
        val sessionId: String,
        val accountEpoch: Int,
        /** 点击时冻结的引用（不可变副本；等待期间编号落库也不改这份）。 */
        val quote: QuoteDraft?,
    ) {
        /** 原子消费标记：同一次操作最多自动追加一次补充。 */
        val consumed = AtomicBoolean(false)

        @Volatile
        var accepted: Boolean? = null

        @Volatile
        var reason: String = ""

        @Volatile
        var ack: Deferred<StopResult>? = null

        @Volatile
        var watchdog: Job? = null
    }

    /** 当前回复这一轮的状态（从创建气泡起挂着，直到收尾完成）。 */
    private class ActiveTurn(val sessionId: String, val epoch: Int) {
        @Volatile var turnId: String = ""
        @Volatile var stopping: Boolean = false
        @Volatile var locked: Boolean = false
        @Volatile var intent: InterruptIntent? = null
        @Volatile var stopped: ChatEvent.Stopped? = null
        @Volatile var doneSeen: Boolean = false
        @Volatile var streamError: Boolean = false
        @Volatile var closed: Boolean = false
        /** 本轮用户气泡的本地 id 与服务端编号。 */
        @Volatile var userLocalId: Long = -1L
        @Volatile var userServerId: Long = -1L
        /** 本轮助手气泡的本地 id（一个轮次只有一个气泡）。 */
        @Volatile var assistantLocalId: Long = -1L
        @Volatile var followup: Boolean = false
        @Volatile var refreshAfter: Boolean = false
        /** 需要回头拉最新历史校准（编号对不上/保存未确认/放弃补充等）。 */
        @Volatile var needsReconcile: Boolean = false
        /** 已拿到响应头：草稿可视为已发出，补充可清草稿。 */
        @Volatile var headerSeen: Boolean = false
        /** 普通发送时未保留的草稿文字：发送在拿到响应头前失败要还回输入框。 */
        @Volatile var originalText: String = ""
        @Volatile var restoreDraftOnFail: Boolean = false
        @Volatile var keepQuote: Boolean = false
        /** 本次发送携带的引用（成功后只清仍匹配的那份）。 */
        @Volatile var sentQuote: QuoteDraft? = null
        /** 当前正文段结束：下一次可见正文另起一段（answer_break / tool_start）。 */
        @Volatile var splitPending: Boolean = false
        /** 当前正在写的段号（-1 = 还没开始）。 */
        @Volatile var segment: Int = -1
        /** 本轮已绑定到的最后一条助手消息编号（用于记忆入口）。 */
        @Volatile var assistantServerId: Long = 0L
        /** 本轮内存里已经收到过 stopped 回执（避免重复提示）。 */
        @Volatile var stoppedNoticeShown: Boolean = false
        /** 本轮收尾后重拉历史仍要保留的本地提示（已停止 / 补充未发送等）。 */
        val tailNotices = java.util.concurrent.CopyOnWriteArrayList<String>()
        val finished = AtomicBoolean(false)
        val lastEventId = AtomicInteger(-1)
    }

    init {
        // 受保护接口返回 401（登录态过期或被重置密码撤销）→ 清理旧账号并回登录页。
        // 登录接口自己的密码错误 401 不会走到这里（DeckApi 已按路径排除）。
        api.onAuthLost = { onSessionExpired() }
        // 通知栏「停止」与页面按钮走同一条流程：只发停止请求、保留原流等 stopped 回执。
        ChatForeground.onNotificationStop = {
            if (activeTurn != null && !activeTurn!!.closed) stop()
        }
        boot()
    }

    /** 在后台线程被 DeckApi 调用：切主线程后只处理一次。 */
    private fun onSessionExpired() {
        viewModelScope.launch {
            if (_state.value.account == null) return@launch
            expireSession()
        }
    }

    /**
     * 登录态失效：清掉凭据、旧账号页面与磁盘缓存，停在登录页；在途旧响应靠 [sessionEpoch] 失效。
     * 多个接口同时 401 时只会走到这里一次（状态已被置成未登录）。
     */
    private fun expireSession() {
        sessionEpoch += 1
        api.cancelChat()
        sendJob?.cancel()
        attaching = false
        stopping = false
        resetInterruptState()
        stopQueuePolling()
        resetConversationUi()
        api.clearSession()
        clearCache()
        _state.value = ChatUiState(
            booting = false,
            persona = _state.value.persona,
            serverUrl = api.baseUrl,
            needsServer = api.needsServer,
            thinking = _state.value.thinking,
            avatarVersion = AppSettings.avatarVersion(DeckApp.instance),
            loginError = "登录已失效，请重新登录",
        )
    }

    // ---------------- 启动 ----------------

    /** 一次启动要拿的四样东西（并行拉回来的）。 */
    private class BootSnapshot(
        val info: AccountInfo,
        val persona: Persona?,
        val stickers: Map<String, List<String>>,
        val sessions: List<SessionSummary>,
    )

    private fun boot() {
        viewModelScope.launch {
            val epoch = sessionEpoch
            // 还没配服务器（开源版默认是占位地址）：先把登录页放出来让用户填，
            // 不然所有请求都打到 example.com，只能看到一句莫名其妙的网络错误。
            if (api.needsServer) {
                _state.update {
                    it.copy(
                        booting = false,
                        account = null,
                        needsServer = true,
                        serverUrl = api.baseUrl,
                    )
                }
                return@launch
            }

            // 1) 先把上次的界面铺出来：第二次打开不用盯着转圈（缓存只用于显示）
            val cached = loadCache()
            if (epoch != sessionEpoch) return@launch
            if (cached != null) restoreCache(cached)

            // 2) me / persona / stickers / sessions 一起发。串着发的话每多一个 RTT
            //    就多等一截，而它们之间没有任何依赖。
            val result = fetchBoot()
            if (epoch != sessionEpoch) return@launch
            val data = result.getOrNull()
            if (data == null) {
                onBootFailed(result.exceptionOrNull(), cached != null)
                return@launch
            }

            // 3) 网络的回来了就替换掉缓存；停在同一个会话上，不重复拉正文
            val keep = _state.value.currentSessionId
                ?.takeIf { id -> data.sessions.any { it.id == id } }
            if (data.stickers.isNotEmpty()) stickerLib = data.stickers
            api.syncWebViewCookie()
            _state.update {
                it.copy(
                    booting = false,
                    account = data.info.account,
                    accountSessions = data.info.sessions,
                    persona = data.persona ?: it.persona,
                    sessions = data.sessions,
                    currentSessionId = keep ?: data.sessions.firstOrNull()?.id,
                    serverUrl = api.baseUrl,
                    needsServer = false,
                    loginError = null,
                )
            }
            val target = keep ?: data.sessions.firstOrNull()?.id
            if (target != null) {
                // 缓存已经把正文摆出来了：这一趟是静默替换，失败就继续用缓存
                openSession(target, silent = keep != null)
            } else if (keep == null) {
                // 一个会话都没有（新账号 / 全删了）：缓存里的正文不能留在屏幕上
                lastHistory = emptyList()
                _state.update {
                    it.copy(
                        messages = emptyList(),
                        context = ContextUsage(),
                        hasMoreHistory = false,
                        loadingOlder = false,
                        olderError = null,
                        oldestHistoryId = 0L,
                    )
                }
            }
            startQueuePolling()
            checkForUpdate()
        }
    }

    /**
     * 四个启动请求并行发。
     *
     * persona / stickers 是公开接口、sessions 只是列表、me 才带登录校验，彼此没有先后关系；
     * 只有 `me` 的异常要往上抛（401 要回登录页），其余失败都按「少一块就少一块」处理。
     */
    private suspend fun fetchBoot(): Result<BootSnapshot> = runCatching {
        coroutineScope {
            val me = async { api.me() }
            val persona = async { runCatching { api.persona() }.getOrNull() }
            val stickers = async { runCatching { api.stickers() }.getOrDefault(emptyMap()) }
            val sessions = async { runCatching { api.sessions() }.getOrDefault(emptyList()) }
            BootSnapshot(
                info = me.await(),
                persona = persona.await(),
                stickers = stickers.await(),
                sessions = sessions.await(),
            )
        }
    }

    /**
     * 启动请求失败。
     *
     * 三种走法：登录态失效 → 清缓存回登录页；有缓存 → 留着缓存，状态栏说一句；
     * 什么都没有 → 老老实实把错误摆在登录页上。
     */
    private suspend fun onBootFailed(error: Throwable?, hasCache: Boolean) {
        if (error is DeckException && error.code == 401) {
            api.clearSession()
            clearCache()
            _state.update {
                it.copy(
                    booting = false,
                    account = null,
                    sessions = emptyList(),
                    currentSessionId = null,
                    messages = emptyList(),
                    // 从没登录过（没有上次缓存）直接进登录页时不吓人；有缓存才说明是登录态失效
                    loginError = if (hasCache) "登录已失效，请重新登录" else null,
                )
            }
            return
        }
        if (hasCache && _state.value.account != null) {
            _state.update { it.copy(booting = false, toast = "连不上服务器，先显示上次的内容") }
            return
        }
        val message = when (error) {
            is DeckException -> error.message ?: "启动失败"
            else -> "连不上服务器：${error?.message ?: error?.javaClass?.simpleName ?: "网络异常"}"
        }
        _state.update { it.copy(booting = false, account = null, loginError = message) }
    }

    /**
     * 把缓存摆上界面。
     *
     * 正文是服务端原文（`[sticker:...]` 之类的标记还在里面），所以照常过一遍
     * [HistoryParser]；表情清单要先就位，否则历史里的表情包会挑不到图。
     */
    private fun restoreCache(cached: BootCache.Snapshot) {
        if (cached.stickers.isNotEmpty()) stickerLib = cached.stickers
        lastHistory = cached.history
        val messages = HistoryParser.toMessages(cached.history) { mood, name ->
            stickerUrl(name, mood)
        }
        syncNextId(messages)
        val sessionId = cached.sessionId.ifEmpty { cached.sessions.firstOrNull()?.id.orEmpty() }
        _state.update {
            it.copy(
                booting = false,
                account = Account(id = cached.accountId, name = cached.accountName),
                persona = cached.persona,
                sessions = cached.sessions,
                currentSessionId = sessionId.ifEmpty { null },
                messages = messages,
                context = cached.context,
                hasMoreHistory = cached.hasMore && cached.oldestId > 0L,
                loadingOlder = false,
                olderError = null,
                oldestHistoryId = cached.oldestId,
                serverUrl = api.baseUrl,
                needsServer = false,
            )
        }
    }

    private suspend fun loadCache(): BootCache.Snapshot? = withContext(Dispatchers.IO) {
        BootCache.load(DeckApp.instance, api.baseUrl)
    }

    /** 把当前界面写回缓存。正文用最近一次拉到的服务端原文，不拿渲染后的块反推。 */
    private fun saveCache() {
        val state = _state.value
        val sessionId = state.currentSessionId ?: return
        val snapshot = BootCache.Snapshot(
            baseUrl = api.baseUrl,
            accountId = state.account?.id ?: 0L,
            accountName = state.account?.name.orEmpty(),
            persona = state.persona,
            sessions = state.sessions,
            stickers = stickerLib,
            sessionId = sessionId,
            history = lastHistory,
            context = state.context,
            hasMore = state.hasMoreHistory,
            oldestId = state.oldestHistoryId,
        )
        viewModelScope.launch(Dispatchers.IO) {
            runCatching { BootCache.save(DeckApp.instance, snapshot) }
        }
    }

    /** 退出登录 / 换服务器 / 换账号 / 失效：界面缓存和图片缓存一起清，别把上一个人的内容留下。 */
    private fun clearCache() {
        stickerLib = emptyMap()
        AppSettings.resetAvatarVersion(DeckApp.instance)
        lastHistory = emptyList()
        pendingContent.setLength(0)
        queuedStickers.clear()
        attaching = false
        resetInterruptState()
        resetConversationUi()
        api.clearHttpCache()
        viewModelScope.launch(Dispatchers.IO) {
            // 图片是「加载过就一直留着」，这里不清就会把上一个人的图留在磁盘上
            runCatching { DeckApp.instance.clearImageCaches() }
            runCatching { BootCache.clear(DeckApp.instance) }
        }
    }

    /**
     * 换服务器：存下新地址、清掉旧的登录态，然后重新走一遍启动流程。
     * 登录页那个「服务器地址」输入框和用户中心的「切换服务器」都走这里。
     */
    fun setServerUrl(raw: String) {
        val saved = api.saveServerUrl(raw)
        if (saved.isEmpty()) {
            _state.update { it.copy(loginError = "服务器地址不能为空") }
            return
        }
        viewModelScope.launch {
            sessionEpoch += 1
            runCatching { api.logout() }
            // 换了服务器，上一个站的人设/会话/图片一张都不能留
            clearCache()
            api.syncWebViewCookie()
            _state.value = ChatUiState(
                booting = true,
                persona = _state.value.persona,
                serverUrl = saved,
                needsServer = false,
                thinking = _state.value.thinking,
            )
            boot()
        }
    }

    // ---------------- 登录 / 登出 ----------------

    /**
     * 登录：`identifier` 可以是用户名或邮箱（含 `@` 由服务端按已绑定邮箱查）。
     * 密码错误的 401 由 DeckApi 按路径排除，不会触发「登录态失效」跳转。
     */
    fun login(name: String, password: String) {
        val identifier = name.trim()
        if (identifier.isEmpty() || password.isEmpty()) {
            _state.update { it.copy(loginError = "用户名 / 邮箱和密码都得填") }
            return
        }
        if (identifier.length > 254) {
            _state.update { it.copy(loginError = "用户名 / 邮箱太长了") }
            return
        }
        if (_state.value.loggingIn) return
        viewModelScope.launch {
            val epoch = sessionEpoch
            _state.update { it.copy(loggingIn = true, loginError = null, authNotice = null) }
            try {
                api.login(identifier, password)
                if (epoch != sessionEpoch) return@launch
                afterAuth()
            } catch (error: DeckException) {
                if (epoch != sessionEpoch) return@launch
                _state.update { it.copy(loggingIn = false, loginError = error.message) }
            } catch (error: Exception) {
                if (epoch != sessionEpoch) return@launch
                _state.update {
                    it.copy(loggingIn = false, loginError = "登录失败：${error.message ?: "网络异常"}")
                }
            }
        }
    }

    /** 切换登录 / 注册 / 忘记密码；切到注册就顺手拿一张验证码。 */
    fun switchAuthMode(mode: AuthMode) {
        _state.update {
            it.copy(
                authMode = mode,
                loginError = null,
                authNotice = null,
                authBusy = false,
                forgotStep = 1,
                forgotIdentifier = "",
                forgotMasked = emptyList(),
            )
        }
        if (mode == AuthMode.REGISTER && _state.value.captcha == null) refreshCaptcha()
    }

    fun refreshCaptcha() {
        viewModelScope.launch {
            val epoch = sessionEpoch
            _state.update { it.copy(captchaLoading = true, loginError = null) }
            try {
                val captcha = api.captcha()
                if (epoch != sessionEpoch) return@launch
                _state.update { it.copy(captcha = captcha, captchaLoading = false) }
            } catch (error: Exception) {
                if (epoch != sessionEpoch) return@launch
                _state.update {
                    it.copy(
                        captchaLoading = false,
                        loginError = if (error is DeckException) error.message else "验证码加载失败",
                    )
                }
            }
        }
    }

    fun register(name: String, password: String, invite: String, answer: String) {
        val user = name.trim()
        if (user.length < 3 || user.length > 20) {
            _state.update { it.copy(loginError = "用户名要 3~20 个字") }
            return
        }
        if (password.length < 8) {
            _state.update { it.copy(loginError = "密码至少 8 位") }
            return
        }
        if (invite.isBlank()) {
            _state.update { it.copy(loginError = "邀请码得填") }
            return
        }
        if (answer.isBlank()) {
            _state.update { it.copy(loginError = "验证码得填") }
            return
        }
        val captchaId = _state.value.captcha?.id.orEmpty()
        if (captchaId.isEmpty()) {
            _state.update { it.copy(loginError = "验证码过期了，点图换一张") }
            refreshCaptcha()
            return
        }
        if (_state.value.loggingIn) return
        viewModelScope.launch {
            val epoch = sessionEpoch
            _state.update { it.copy(loggingIn = true, loginError = null, authNotice = null) }
            try {
                api.register(user, password, invite.trim(), captchaId, answer.trim())
                if (epoch != sessionEpoch) return@launch
                afterAuth()
            } catch (error: DeckException) {
                if (epoch != sessionEpoch) return@launch
                _state.update { it.copy(loggingIn = false, loginError = error.message) }
                refreshCaptcha()
            } catch (error: Exception) {
                if (epoch != sessionEpoch) return@launch
                _state.update {
                    it.copy(loggingIn = false, loginError = "注册失败：${error.message ?: "网络异常"}")
                }
                refreshCaptcha()
            }
        }
    }

    // ---------------- 邮箱注册 / 忘记密码 ----------------

    private fun authCooldown(e: DeckException): Long {
        val seconds = e.retryAfter ?: 0
        return if (seconds > 0) System.currentTimeMillis() + seconds * 1000L else _state.value.authCooldownUntil
    }

    private fun authMessage(e: Exception, fallback: String): String = when (e) {
        is DeckException -> e.message.orEmpty().ifBlank { fallback }
        else -> "$fallback：${e.message ?: "网络异常"}"
    }

    private fun validEmail(raw: String): Boolean {
        val addr = raw.trim()
        val at = addr.indexOf('@')
        return addr.length in 3..254 && at > 0 && at < addr.length - 1 && !addr.any { it.isWhitespace() } &&
            addr.substring(at + 1).contains('.')
    }

    /** 发送邮箱注册验证码（6 位数字，10 分钟内有效）。 */
    fun sendRegisterEmailCode(email: String) {
        val addr = email.trim()
        if (!validEmail(addr)) {
            _state.update { it.copy(loginError = "请填写正确的邮箱地址", authNotice = null) }
            return
        }
        if (_state.value.authBusy) return
        if (System.currentTimeMillis() < _state.value.authCooldownUntil) return
        _state.update { it.copy(authBusy = true, loginError = null, authNotice = null) }
        viewModelScope.launch {
            try {
                val sent = api.sendEmailCode(addr)
                _state.update {
                    it.copy(
                        authBusy = false,
                        authNotice = "验证码已发送到 $addr，10 分钟内有效",
                        authCooldownUntil = System.currentTimeMillis() + sent.retryAfter.coerceAtLeast(1) * 1000L,
                    )
                }
            } catch (e: DeckException) {
                _state.update {
                    it.copy(authBusy = false, loginError = authMessage(e, "发送失败"), authCooldownUntil = authCooldown(e))
                }
            } catch (e: Exception) {
                _state.update {
                    it.copy(authBusy = false, loginError = "发送失败：${e.message ?: "网络异常"}")
                }
            }
        }
    }

    /** 邮箱验证码注册：用户名 + 密码 + 邮箱 + 验证码；不需要邀请码和图形验证码。 */
    fun registerWithEmail(name: String, password: String, email: String, code: String) {
        val user = name.trim()
        val addr = email.trim()
        val answer = code.trim()
        if (user.length < 3 || user.length > 20) {
            _state.update { it.copy(loginError = "用户名要 3~20 个字", authNotice = null) }
            return
        }
        if (password.length < 8) {
            _state.update { it.copy(loginError = "密码至少 8 位", authNotice = null) }
            return
        }
        if (!validEmail(addr)) {
            _state.update { it.copy(loginError = "请填写正确的邮箱地址", authNotice = null) }
            return
        }
        if (answer.isEmpty()) {
            _state.update { it.copy(loginError = "邮箱验证码得填", authNotice = null) }
            return
        }
        if (_state.value.loggingIn || _state.value.authBusy) return
        viewModelScope.launch {
            val epoch = sessionEpoch
            _state.update { it.copy(loggingIn = true, loginError = null, authNotice = null) }
            try {
                api.registerWithEmail(user, password, addr, answer)
                if (epoch != sessionEpoch) return@launch
                afterAuth()
            } catch (error: DeckException) {
                if (epoch != sessionEpoch) return@launch
                _state.update {
                    it.copy(
                        loggingIn = false,
                        loginError = error.message,
                        authCooldownUntil = if (error.code == 429) authCooldown(error) else it.authCooldownUntil,
                    )
                }
            } catch (error: Exception) {
                if (epoch != sessionEpoch) return@launch
                _state.update {
                    it.copy(loggingIn = false, loginError = "注册失败：${error.message ?: "网络异常"}")
                }
            }
        }
    }

    /**
     * 忘记密码第一步：输入含 `@` 直接发重置链接；否则按用户名查打码邮箱。
     */
    fun submitForgot(input: String) {
        val value = input.trim()
        if (value.isEmpty()) {
            _state.update { it.copy(loginError = "请输入用户名或邮箱", authNotice = null) }
            return
        }
        if (value.length > 254) {
            _state.update { it.copy(loginError = "输入内容太长了", authNotice = null) }
            return
        }
        if (_state.value.authBusy) return
        if (System.currentTimeMillis() < _state.value.authCooldownUntil) return
        _state.update { it.copy(authBusy = true, loginError = null, authNotice = null) }
        viewModelScope.launch {
            try {
                if (value.contains('@')) {
                    val sent = api.requestPasswordReset(value, null)
                    _state.update {
                        it.copy(
                            authBusy = false,
                            authNotice = "如果该邮箱已绑定账号，重置链接已发送，请查收邮件（15 分钟内有效）",
                            authCooldownUntil = System.currentTimeMillis() + sent.retryAfter.coerceAtLeast(1) * 1000L,
                        )
                    }
                } else {
                    val hint = api.passwordResetHint(value)
                    when {
                        !hint.hasAccount -> _state.update {
                            it.copy(authBusy = false, authNotice = "没有找到这个用户名，请检查是否输入正确")
                        }
                        hint.masked.isEmpty() -> _state.update {
                            it.copy(authBusy = false, authNotice = "这个账号还没有绑定邮箱，请先登录后在用户中心绑定邮箱")
                        }
                        else -> _state.update {
                            it.copy(
                                authBusy = false,
                                forgotStep = 2,
                                forgotIdentifier = value,
                                forgotMasked = hint.masked,
                            )
                        }
                    }
                }
            } catch (e: DeckException) {
                _state.update {
                    it.copy(
                        authBusy = false,
                        loginError = authMessage(e, "发送失败"),
                        authCooldownUntil = if (e.code == 429) authCooldown(e) else it.authCooldownUntil,
                    )
                }
            } catch (e: Exception) {
                _state.update {
                    it.copy(authBusy = false, loginError = "发送失败：${e.message ?: "网络异常"}")
                }
            }
        }
    }

    /** 忘记密码第二步：按用户名补全完整邮箱，服务端校验归属后才发链接。 */
    fun completeForgot(email: String) {
        val addr = email.trim()
        val identifier = _state.value.forgotIdentifier
        if (identifier.isBlank()) {
            _state.update { it.copy(forgotStep = 1, loginError = "请重新输入用户名") }
            return
        }
        if (!validEmail(addr)) {
            _state.update { it.copy(loginError = "请填写完整邮箱地址", authNotice = null) }
            return
        }
        if (_state.value.authBusy) return
        if (System.currentTimeMillis() < _state.value.authCooldownUntil) return
        _state.update { it.copy(authBusy = true, loginError = null, authNotice = null) }
        viewModelScope.launch {
            try {
                val sent = api.requestPasswordReset(addr, identifier)
                _state.update {
                    it.copy(
                        authBusy = false,
                        forgotStep = 1,
                        forgotIdentifier = "",
                        forgotMasked = emptyList(),
                        authNotice = "重置链接已发送到 $addr，请查收邮件（15 分钟内有效）",
                        authCooldownUntil = System.currentTimeMillis() + sent.retryAfter.coerceAtLeast(1) * 1000L,
                    )
                }
            } catch (e: DeckException) {
                _state.update {
                    it.copy(
                        authBusy = false,
                        loginError = authMessage(e, "发送失败"),
                        authCooldownUntil = if (e.code == 429) authCooldown(e) else it.authCooldownUntil,
                    )
                }
            } catch (e: Exception) {
                _state.update {
                    it.copy(authBusy = false, loginError = "发送失败：${e.message ?: "网络异常"}")
                }
            }
        }
    }

    fun backToForgotStep1() {
        _state.update {
            it.copy(
                forgotStep = 1,
                forgotIdentifier = "",
                forgotMasked = emptyList(),
                loginError = null,
                authNotice = null,
            )
        }
    }

    /** 登录或注册成功后的共同收尾：并行拉人设、会话、表情包，并把 cookie 同步给 WebView。 */
    private suspend fun afterAuth() {
        sessionEpoch += 1
        val epoch = sessionEpoch
        // 新登录态开始：上一轮登录态迟到的 401 不再影响这次会话
        api.beginSession()
        // 换了账号：上一个账号的界面缓存、图片缓存都不能留
        clearCache()
        val boot = fetchBoot()
        val data = boot.getOrNull()
        if (data == null) {
            if (epoch == sessionEpoch) {
                val error = boot.exceptionOrNull()
                if (error is DeckException && error.code == 401) api.clearSession()
                _state.update {
                    it.copy(
                        loggingIn = false,
                        authBusy = false,
                        loginError = when (error) {
                            is DeckException -> error.message.orEmpty().ifBlank { "登录后加载账号信息失败" }
                            else -> "登录成功但加载账号信息失败：${error?.message ?: "网络异常"}"
                        },
                    )
                }
            }
            return
        }
        if (epoch != sessionEpoch) return
        if (data.stickers.isNotEmpty()) stickerLib = data.stickers
        api.syncWebViewCookie()
        _state.update {
            it.copy(
                loggingIn = false,
                authBusy = false,
                account = data.info.account,
                accountSessions = data.info.sessions,
                persona = data.persona ?: it.persona,
                sessions = data.sessions,
                currentSessionId = null,
                messages = emptyList(),
                // 换了账号：上一个人的交付槽位不能留，否则同题号会把新图撤掉
                finalArtifacts = emptyMap(),
                context = ContextUsage(),
                hasMoreHistory = false,
                loadingOlder = false,
                olderError = null,
                oldestHistoryId = 0L,
                captcha = null,
                authMode = AuthMode.LOGIN,
                authNotice = null,
                authCooldownUntil = 0L,
                forgotStep = 1,
                forgotIdentifier = "",
                forgotMasked = emptyList(),
                serverUrl = api.baseUrl,
                needsServer = false,
                loginError = null,
                quote = null,
                queue = QueueSnapshot(),
                queueLoaded = false,
                queueNotice = null,
                search = SearchUiState(),
                trace = null,
                locatingMessageId = 0L,
                highlightMessageId = 0L,
                historyNotice = null,
            )
        }
        startQueuePolling()
        data.sessions.firstOrNull()?.let { openSession(it.id) }
        // 后台对一下头像的 ETag：换了就静默换掉，没换不打扰
        runCatching { syncAvatarTag() }
        checkForUpdate()
    }

    /** 绑定邮箱成功后把服务端返回的最新用户对象直接落到界面。 */
    fun updateAccount(account: Account) {
        _state.update { it.copy(account = account) }
    }

    fun logout() {
        viewModelScope.launch {
            sessionEpoch += 1
            api.cancelChat()
            sendJob?.cancel()
            attaching = false
            api.logout()
            api.syncWebViewCookie()
            stopQueuePolling()
            clearCache()
            ChatForeground.reset()
            _state.update {
                ChatUiState(
                    booting = false,
                    persona = it.persona,
                    serverUrl = api.baseUrl,
                    // 已经配过的服务器不该再让用户填一遍，退出登录 ≠ 忘掉地址
                    needsServer = api.needsServer,
                    thinking = it.thinking,
                )
            }
        }
    }

    /** 重新拉一次 `/api/auth/me`：用户中心打开时刷一下会话数、邮箱和注册时间。 */
    fun refreshAccount() {
        viewModelScope.launch {
            val epoch = sessionEpoch
            // 顺手把人设也拉一次：改过欢迎语、换过头像，在用户中心刷新最能立刻看到
            val persona = runCatching { api.persona() }.getOrNull()
            if (epoch != sessionEpoch) return@launch
            runCatching { api.me() }.onSuccess { info ->
                if (epoch != sessionEpoch) return@onSuccess
                _state.update {
                    it.copy(
                        account = info.account,
                        accountSessions = info.sessions,
                        persona = persona ?: it.persona,
                    )
                }
            }
            if (epoch != sessionEpoch) return@launch
            // 头像真的换了才换缓存 key；没换就别为了一张圆图再下一次
            syncAvatarTag()
        }
    }

    /**
     * 头像有没有被换掉。
     *
     * 头像地址是固定的（`/api/persona/avatar?pid=x`），缓存又要留 30 天，唯一靠得住
     * 的失效信号是服务端给出的 ETag。这里只取 1 个字节比对，变了才 bump 版本号——
     * 版本号进了 URL，Coil 的缓存 key 跟着换，各处头像重新取一次；没变则一切照旧。
     *
     * 失败（断网、服务端不支持 Range）就什么都不做，继续用缓存，下次再试。
     */
    private suspend fun syncAvatarTag() {
        val epoch = sessionEpoch
        val state = _state.value
        // 不带版本号的原始地址：带版本的话拿到的永远是「当前这份」的标记，比不出变化
        val url = state.persona.avatarUrl(state.serverUrl)
        if (url.isEmpty()) return
        val tag = api.avatarTag(url) ?: return
        if (epoch != sessionEpoch) return
        val saved = AppSettings.avatarTag(DeckApp.instance)
        if (saved.isNullOrEmpty()) {
            // 第一次记下来：磁盘里那张就是当前的，不用重取
            AppSettings.setAvatarTag(DeckApp.instance, tag)
            return
        }
        if (saved == tag) return
        AppSettings.setAvatarTag(DeckApp.instance, tag)
        val version = AppSettings.bumpAvatarVersion(DeckApp.instance)
        _state.update { it.copy(avatarVersion = version) }
    }

    // ---------------- 版本检查 ----------------

    fun checkForUpdate(manual: Boolean = false) {
        viewModelScope.launch {
            val epoch = sessionEpoch
            val info = runCatching { UpdateChecker.check(api.baseUrl) { api.latestApk() } }.getOrNull()
            if (epoch != sessionEpoch) return@launch
            if (info != null) {
                _state.update { it.copy(update = info) }
            } else if (manual) {
                _state.update { it.copy(toast = "已经是最新版本 v${BuildConfig.VERSION_NAME}") }
            }
        }
    }

    fun dismissUpdate() {
        _state.update { it.copy(update = null) }
    }

    fun changePassword(oldPassword: String, newPassword: String) {
        if (oldPassword.isEmpty()) {
            _state.update { it.copy(toast = "旧密码得填") }
            return
        }
        if (newPassword.length < 8) {
            _state.update { it.copy(toast = "新密码至少 8 位") }
            return
        }
        viewModelScope.launch {
            val epoch = sessionEpoch
            try {
                api.changePassword(oldPassword, newPassword)
                if (epoch != sessionEpoch) return@launch
                _state.update { it.copy(toast = "密码改好了，下次用新密码登录") }
            } catch (error: DeckException) {
                if (epoch != sessionEpoch) return@launch
                _state.update { it.copy(toast = error.message) }
            } catch (error: Exception) {
                if (epoch != sessionEpoch) return@launch
                _state.update { it.copy(toast = "改密码失败：${error.message ?: "网络异常"}") }
            }
        }
    }

    // ---------------- 会话 ----------------

    fun refreshSessions() {
        viewModelScope.launch {
            val epoch = sessionEpoch
            runCatching { api.sessions() }.onSuccess { list ->
                if (epoch != sessionEpoch) return@onSuccess
                _state.update { it.copy(sessions = list) }
            }
        }
    }

    private fun resetConversationUi() {
        queueSeq += 1
        pendingEnqueue = null
        searchSeq += 1
        traceSeq += 1
        branching = false
        _state.update {
            it.copy(
                quote = null,
                queue = QueueSnapshot(),
                queueLoaded = false,
                queueNotice = null,
                queueWriting = false,
                search = SearchUiState(generation = searchSeq),
                trace = null,
                locatingMessageId = 0L,
                highlightMessageId = 0L,
                historyNotice = null,
                hasNewerHistory = false,
                newestHistoryId = 0L,
                loadingNewer = false,
                loadingOlder = false,
                branchBusy = false,
            )
        }
    }

    private fun stopQueuePolling() {
        queuePollJob?.cancel()
        queuePollJob = null
    }

    /** 前台轮询队列：运行中/有待发项/操作不确定约 2 秒，空闲约 8 秒；切后台不发请求。 */
    private fun startQueuePolling() {
        if (queuePollJob?.isActive == true) return
        queuePollJob = viewModelScope.launch {
            while (true) {
                val s = _state.value
                val active = s.account != null && s.currentSessionId != null
                if (foreground && active) refreshQueue()
                val cur = _state.value
                val busyish = cur.busy || cur.queue.running || cur.queue.paused || cur.queue.items.isNotEmpty() ||
                    cur.queueWriting || !cur.queueLoaded || pendingEnqueue != null
                delay(if (foreground && busyish) 2200L else 8000L)
            }
        }
    }

    /** 拉一次当前会话队列（同会话写操作会推进 queueSeq，旧读取自动作废）。 */
    private fun refreshQueue() {
        val s = _state.value
        val sid = s.currentSessionId ?: return
        val epoch = sessionEpoch
        val seq = ++queueSeq
        viewModelScope.launch {
            val snap = runCatching { api.queue(sid) }.getOrNull() ?: return@launch
            if (epoch != sessionEpoch || seq != queueSeq) return@launch
            if (_state.value.currentSessionId != sid) return@launch
            applyQueueSnapshot(sid, snap)
        }
    }

    private fun applyQueueSnapshot(sid: String, snap: QueueSnapshot) {
        val pending = pendingEnqueue
        val accepted = pending != null && pending.sessionId == sid &&
            snap.items.any { it.requestId == pending.requestId }
        if (accepted && pending != null) {
            pendingEnqueue = null
            acceptEnqueued(pending, snap)
        } else {
            _state.update { cur ->
                if (cur.currentSessionId != sid) cur
                else cur.copy(queue = snap, queueLoaded = true)
            }
        }
        if (snap.running && snap.turnId.isNotBlank()) followRunningTurn(sid, snap.turnId)
    }

    /** 入队确认后才清除仍与入队内容匹配的草稿和引用。 */
    private fun acceptEnqueued(p: PendingEnqueue, snap: QueueSnapshot) {
        _state.update { cur ->
            if (cur.currentSessionId != p.sessionId) return@update cur
            var next = cur.copy(queue = snap, queueLoaded = true, queueNotice = null, queueWriting = false)
            if (composerDraft.trim() == p.text) {
                composerDraft = ""
                next = next.copy(draftClearToken = next.draftClearToken + 1)
                val q = next.quote
                if (p.quote != null && q != null && q.quote == p.quote.quote && sameQuoteIntent(p.quote, q)) {
                    next = next.copy(quote = null)
                }
            }
            next
        }
    }

    fun newSession() {
        if (_state.value.busy) return
        composerDraft = ""
        resetInterruptState()
        resetConversationUi()
        viewModelScope.launch {
            val epoch = sessionEpoch
            runCatching { api.createSession() }
                .onSuccess { session ->
                    if (epoch != sessionEpoch) return@onSuccess
                    _state.update {
                        it.copy(
                            sessions = listOf(session) + it.sessions,
                            currentSessionId = session.id,
                            turnReady = false,
                            interruptLocked = false,
                            stoppingLabel = false,
                            messages = emptyList(),
                            finalArtifacts = emptyMap(),
                            context = ContextUsage(),
                            hasMoreHistory = false,
                            hasNewerHistory = false,
                            newestHistoryId = 0L,
                            loadingOlder = false,
                            olderError = null,
                            oldestHistoryId = 0L,
                        )
                    }
                    refreshQueue()
                }
                .onFailure { report(it) }
        }
    }

    /** 把历史页转成界面消息；若末尾是待回答问题且会话空闲，只恢复最后这一张选择卡。 */
    private fun parseHistory(page: HistoryPage): List<UiMessage> {
        val loaded = HistoryParser.toMessages(page.history) { mood, name ->
            stickerUrl(name, mood)
        }
        return enableLatestAsk(loaded, page.history)
    }

    private fun enableLatestAsk(messages: List<UiMessage>, raw: List<HistoryItem>): List<UiMessage> {
        val last = raw.lastOrNull() ?: return messages
        if (last.awaitUser == null || messages.isEmpty()) return messages
        val tail = messages.last()
        if (tail.role != Role.ASSISTANT) return messages
        val activated = tail.blocks.map { block ->
            if (block is Block.Ask && block.messageId == last.id && block.chosen == null) {
                block.copy(interactive = true)
            } else block
        }
        if (activated == tail.blocks) return messages
        return messages.dropLast(1) + tail.copy(blocks = activated)
    }

    /** 更新历史游标与消息列表（定位/回到最新共用）。 */
    private fun applyHistoryPage(sessionId: String, page: HistoryPage, anchor: Long, switching: Boolean) {
        val loaded = parseHistory(page)
        syncNextId(loaded)
        lastHistory = page.history
        _state.update { state ->
            state.copy(
                messages = loaded,
                context = if (page.context.known) page.context else if (switching) ContextUsage() else state.context,
                currentSessionId = sessionId,
                finalArtifacts = if (switching) emptyMap() else state.finalArtifacts,
                hasMoreHistory = page.hasMore && page.oldestId > 0L,
                oldestHistoryId = page.oldestId,
                hasNewerHistory = page.hasNewer,
                newestHistoryId = page.newestId,
                loadingOlder = false,
                loadingNewer = false,
                olderError = null,
                locatingMessageId = anchor,
                highlightMessageId = anchor,
            )
        }
        saveCache()
    }

    /**
     * 打开 / 切到一个会话，只拉最近一页；带 [anchor] 时按消息定位（居中且包含目标）。
     *
     * [silent] 为 true 表示缓存已画在屏幕上，只是静默换成新的。
     */
    fun openSession(id: String, silent: Boolean = false, anchor: Long = 0L) {
        if (_state.value.busy) {
            if (anchor > 0L) _state.update { it.copy(toast = "请等当前回复结束后再定位消息") }
            return
        }
        val switching = _state.value.currentSessionId != id
        if (switching) {
            composerDraft = ""
            resetInterruptState()
            resetConversationUi()
        }
        val epoch = sessionEpoch
        viewModelScope.launch {
            try {
                if (!silent) _state.update {
                    it.copy(
                        currentSessionId = id,
                        turnReady = false,
                        interruptLocked = false,
                        stoppingLabel = false,
                        historyNotice = null,
                        locatingMessageId = anchor,
                        highlightMessageId = anchor,
                    )
                }
                var failedAnchor = false
                var page = try {
                    api.history(
                        id = id,
                        limit = HISTORY_PAGE,
                        withContext = false,
                        anchor = anchor,
                        wholeTurns = true,
                    )
                } catch (error: DeckException) {
                    if (anchor > 0L && error.code == 404) {
                        failedAnchor = true
                        api.history(id = id, limit = HISTORY_PAGE, withContext = false, wholeTurns = true)
                    } else throw error
                }
                if (epoch != sessionEpoch) return@launch
                val effectiveAnchor = if (failedAnchor) 0L else anchor
                applyHistoryPage(id, page, effectiveAnchor, switching)
                if (failedAnchor) {
                    _state.update {
                        it.copy(
                            locatingMessageId = 0L,
                            highlightMessageId = 0L,
                            historyNotice = "这条消息已失效，已回到最新消息",
                        )
                    }
                }
                if (effectiveAnchor > 0L) {
                    val target = effectiveAnchor
                    viewModelScope.launch {
                        delay(6000)
                        if (epoch == sessionEpoch && _state.value.highlightMessageId == target) {
                            _state.update { it.copy(highlightMessageId = 0L) }
                        }
                    }
                }
                if (epoch != sessionEpoch) return@launch
                applyHistoryTodo(id, api.sessionTodo(id))
                if (epoch != sessionEpoch) return@launch
                refreshQueue()
                // 定位旧消息期间不接实时流（避免把画面拉回底部/插进新气泡），回到最新再接
                if (effectiveAnchor <= 0L) {
                    runCatching { reattachIfRunning(reloadIfCutOff = false) }
                }
            } catch (error: Exception) {
                if (epoch != sessionEpoch) return@launch
                if (silent && _state.value.messages.isNotEmpty()) {
                    _state.update { it.copy(toast = "刷新消息失败，先显示上次的内容") }
                } else {
                    report(error)
                }
            }
        }
    }

    /**
     * 往前翻一页（顶部按钮 / 滚到顶自动触发）。
     */
    fun loadOlder() {
        val current = _state.value
        val sessionId = current.currentSessionId ?: return
        if (current.busy || current.loadingOlder || !current.hasMoreHistory) return
        val cursor = current.oldestHistoryId
        if (cursor <= 0L) {
            _state.update { it.copy(loadingOlder = true, olderError = null) }
            viewModelScope.launch { reloadAllHistory(sessionId) }
            return
        }
        _state.update { it.copy(loadingOlder = true, olderError = null) }
        val epoch = sessionEpoch
        viewModelScope.launch {
            try {
                val page = api.history(
                    id = sessionId,
                    limit = HISTORY_PAGE,
                    before = cursor,
                    withContext = false,
                    wholeTurns = true,
                )
                if (epoch != sessionEpoch) return@launch
                val older = parseHistory(page)
                val base = _state.value
                if (base.currentSessionId != sessionId) return@launch
                val merged = HistoryParser.prependOlder(older, base.messages)
                if (HistoryParser.freshCount(older, base.messages) == 0) {
                    reloadAllHistory(sessionId)
                    return@launch
                }
                lastHistory = mergeHistoryRaw(page.history, lastHistory, prepend = true)
                _state.update { state ->
                    if (state.currentSessionId != sessionId) return@update state
                    state.copy(
                        messages = merged,
                        hasMoreHistory = page.hasMore && page.oldestId > 0L,
                        oldestHistoryId = if (page.oldestId > 0L) page.oldestId else state.oldestHistoryId,
                        loadingOlder = false,
                        olderError = null,
                    )
                }
            } catch (error: Exception) {
                if (epoch != sessionEpoch) return@launch
                _state.update {
                    if (it.currentSessionId != sessionId) return@update it
                    it.copy(
                        loadingOlder = false,
                        olderError = if (error is DeckException) error.message else "加载更早的消息失败",
                    )
                }
            }
        }
    }

    /** 往下翻一页（定位/双向翻页用）：`after=newest_id`，合并同轮接缝。 */
    fun loadNewer() {
        val current = _state.value
        val sessionId = current.currentSessionId ?: return
        if (current.busy || current.loadingNewer || !current.hasNewerHistory) return
        val cursor = current.newestHistoryId
        if (cursor <= 0L) return
        _state.update { it.copy(loadingNewer = true) }
        val epoch = sessionEpoch
        viewModelScope.launch {
            try {
                val page = api.history(
                    id = sessionId,
                    limit = HISTORY_PAGE,
                    withContext = false,
                    after = cursor,
                    wholeTurns = true,
                )
                if (epoch != sessionEpoch) return@launch
                val newer = parseHistory(page)
                val base = _state.value
                if (base.currentSessionId != sessionId) return@launch
                val merged = HistoryParser.appendNewer(newer, base.messages)
                lastHistory = mergeHistoryRaw(lastHistory, page.history, prepend = false)
                _state.update { state ->
                    if (state.currentSessionId != sessionId) return@update state
                    state.copy(
                        messages = merged,
                        hasNewerHistory = page.hasNewer,
                        newestHistoryId = if (page.newestId > 0L) page.newestId else state.newestHistoryId,
                        loadingNewer = false,
                    )
                }
            } catch (error: Exception) {
                if (epoch != sessionEpoch) return@launch
                _state.update {
                    if (it.currentSessionId != sessionId) return@update it
                    it.copy(
                        loadingNewer = false,
                        toast = if (error is DeckException) error.message else "加载更新消息失败",
                    )
                }
            }
        }
    }

    /** 回到最新：清定位态重新拉最新一页，并接上当前还在跑的一轮。 */
    fun returnToLatest() {
        val sid = _state.value.currentSessionId ?: return
        _state.update {
            it.copy(locatingMessageId = 0L, highlightMessageId = 0L, historyNotice = null)
        }
        openSession(sid)
    }

    private fun mergeHistoryRaw(a: List<HistoryItem>, b: List<HistoryItem>, prepend: Boolean): List<HistoryItem> {
        val seen = HashSet<Long>()
        val out = ArrayList<HistoryItem>()
        val first = if (prepend) a else b
        val second = if (prepend) b else a
        for (item in first + second) {
            if (item.id > 0L && !seen.add(item.id)) continue
            out.add(item)
        }
        return out
    }

    /** 兜底：一次把这条会话的历史全拉回来（老服务端无分页游标时用）。 */
    private suspend fun reloadAllHistory(sessionId: String) {
        val epoch = sessionEpoch
        try {
            val page = api.history(sessionId)
            if (epoch != sessionEpoch) return
            val full = parseHistory(page)
            syncNextId(full)
            lastHistory = page.history
            _state.update { state ->
                if (state.currentSessionId != sessionId) return@update state
                val anchor = (full.size - state.messages.size).coerceAtLeast(0)
                state.copy(
                    messages = full,
                    context = page.context,
                    hasMoreHistory = false,
                    hasNewerHistory = page.hasNewer,
                    newestHistoryId = page.newestId,
                    oldestHistoryId = 0L,
                    loadingOlder = false,
                    olderError = null,
                    historyResetToken = state.historyResetToken + 1,
                    historyResetAnchor = anchor.coerceIn(0, (full.size - 1).coerceAtLeast(0)),
                )
            }
            saveCache()
        } catch (error: Exception) {
            if (epoch != sessionEpoch) return
            _state.update {
                if (it.currentSessionId != sessionId) return@update it
                it.copy(
                    loadingOlder = false,
                    olderError = if (error is DeckException) error.message else "更早的消息取不回来，稍后再试",
                )
            }
        }
    }

    fun deleteSession(id: String) {
        viewModelScope.launch {
            val epoch = sessionEpoch
            runCatching { api.deleteSession(id) }
                .onSuccess {
                    if (epoch != sessionEpoch) return@onSuccess
                    val deletingCurrent = _state.value.currentSessionId == id
                    if (deletingCurrent) {
                        resetInterruptState()
                        resetConversationUi()
                    }
                    _state.update { current ->
                        val remaining = current.sessions.filterNot { it.id == id }
                        val nextId = if (current.currentSessionId == id) remaining.firstOrNull()?.id else current.currentSessionId
                        current.copy(
                            sessions = remaining,
                            currentSessionId = nextId,
                            turnReady = if (deletingCurrent) false else current.turnReady,
                            interruptLocked = if (deletingCurrent) false else current.interruptLocked,
                            stoppingLabel = if (deletingCurrent) false else current.stoppingLabel,
                            messages = if (deletingCurrent) emptyList() else current.messages,
                            hasMoreHistory = false,
                            hasNewerHistory = false,
                            newestHistoryId = 0L,
                            loadingOlder = false,
                            olderError = null,
                            oldestHistoryId = 0L,
                        )
                    }
                    _state.value.currentSessionId?.let { openSession(it) }
                }
                .onFailure { report(it) }
        }
    }

    /** 历史消息用的是 1..N，自增 id 必须跳过它们，否则 LazyColumn 的 key 会重复。 */
    private fun syncNextId(messages: List<UiMessage>) {
        val max = messages.maxOfOrNull { it.id } ?: 0L
        if (max >= nextId) nextId = max + 1
    }

    // ---------------- 发送 / 停止 / 插嘴 ----------------

    /** 输入区草稿变化同步进来（不进 StateFlow，避免每次敲字都重算整屏）。 */
    fun onDraftChanged(text: String) {
        composerDraft = text
    }

    /** 还没选会话时先建一个（老逻辑保留）。 */
    private suspend fun ensureSession(epoch: Int = sessionEpoch): String? {
        _state.value.currentSessionId?.let { return it }
        return runCatching { api.createSession() }
            .onSuccess { session ->
                if (epoch != sessionEpoch) return@onSuccess
                _state.update {
                    it.copy(sessions = listOf(session) + it.sessions, currentSessionId = session.id)
                }
            }
            .onFailure { if (epoch == sessionEpoch) report(it) }
            .getOrNull()
            ?.id
    }

    /** 重发一条用户消息（历史里的图片是服务器路径带不上，只带内存里的 data URI）。 */
    fun resend(message: UiMessage) {
        if (_state.value.busy) {
            _state.update { it.copy(toast = "上一条还在回，等它说完再重发") }
            return
        }
        val text = message.blocks
            .filterIsInstance<Block.Text>()
            .joinToString("\n\n") { it.markdown }
            .trim()
        val images = message.images.filter { it.startsWith("data:") }
        val files = message.files.filter { it.id.isNotBlank() }
        if (text.isEmpty() && images.isEmpty() && files.isEmpty()) {
            _state.update { it.copy(toast = "这条消息没有能重发的内容") }
            return
        }
        send(text = text, images = images, files = files)
    }

    fun toggleThinking() {
        _state.update { it.copy(thinking = !it.thinking) }
    }

    /** 新消息发出前，旧的待回答问题不再可点（只有最新且空闲的那一张能恢复）。 */
    private fun deactivateAsks() {
        _state.update { current ->
            if (current.messages.none { msg -> msg.blocks.any { it is Block.Ask && it.interactive } }) return@update current
            current.copy(
                messages = current.messages.map { msg ->
                    if (msg.blocks.none { it is Block.Ask && it.interactive }) msg
                    else msg.copy(
                        blocks = msg.blocks.map { block ->
                            if (block is Block.Ask && block.interactive) block.copy(interactive = false) else block
                        }
                    )
                }
            )
        }
    }

    private fun resetInterruptState() {
        activeTurn?.let { turn ->
            turn.closed = true
            turn.intent?.watchdog?.cancel()
            turn.intent = null
        }
        activeTurn = null
        composerDraft = ""
        ChatForeground.turnId = ""
    }

    /** 把当前回复的绑定情况同步到界面（只读锁、停止中、能否停止/插嘴）。 */
    private fun syncInterruptState() {
        val turn = activeTurn
        val ready = turn != null && !turn.closed && turn.turnId.isNotEmpty()
        val locked = turn != null && !turn.closed && turn.locked
        val stoppingNow = turn != null && !turn.closed && turn.stopping
        val busyNow = turn != null && !turn.closed
        _state.update {
            it.copy(
                busy = if (busyNow) true else it.busy,
                turnReady = ready,
                interruptLocked = locked,
                stoppingLabel = stoppingNow,
            )
        }
    }

    private fun addNotice(text: String, isError: Boolean = false) {
        if (text.isBlank()) return
        updateLastAssistant { msg ->
            msg.copy(blocks = msg.blocks + Block.Notice(text, isError = isError))
        }
    }

    private fun removeMessageIds(vararg ids: Long) {
        val targets = ids.filter { it >= 0L }.toSet()
        if (targets.isEmpty()) return
        _state.update { current ->
            current.copy(messages = current.messages.filterNot { it.id in targets })
        }
    }

    private fun previewRef(quote: QuoteDraft?): ReplyRef? {
        if (quote == null || quote.quote.isBlank()) return null
        return ReplyRef(id = quote.messageId, role = quote.role, text = quote.quote)
    }

    /** 新回复一开始就挂上「用户气泡 + 助手占位气泡」，并记下 id 供补充失败时撤回。 */
    private fun appendTurnBubbles(
        turn: ActiveTurn,
        message: String,
        images: List<String>,
        files: List<UploadedFile>,
        quote: QuoteDraft? = null,
    ) {
        val userId = nextId++
        val assistantId = nextId++
        turn.userLocalId = userId
        turn.assistantLocalId = assistantId
        val now = System.currentTimeMillis()
        _state.update { current ->
            current.copy(
                messages = current.messages.map { old ->
                    if (old.todoSnapshot) {
                        old.copy(todo = emptyList(), todoSnapshot = false, todoExpanded = null)
                    } else {
                        old
                    }
                } + listOf(
                    UiMessage(
                        id = userId,
                        role = Role.USER,
                        blocks = listOf(Block.Text(message)),
                        images = images,
                        files = files,
                        reply = previewRef(quote),
                    ),
                    UiMessage(
                        id = assistantId,
                        role = Role.ASSISTANT,
                        streaming = true,
                        startedAt = now,
                        waiting = true,
                        waitingLabel = "正在思考…",
                        waitingSince = now,
                        turnId = turn.turnId,
                    ),
                ),
                busy = true,
                toast = null,
            )
        }
        syncInterruptState()
    }

    /**
     * 发一条消息（普通发送 / 回答选择卡 / 继续生成共用）。
     *
     * [keepDraft] 为真时不清空输入框草稿与引用（回答选择卡、用户点「继续」）；
     * [plain] 为真时不附带引用字段（协议回答、继续）。
     */
    fun send(
        text: String,
        images: List<String> = emptyList(),
        files: List<UploadedFile> = emptyList(),
        thinking: Boolean = true,
        keepDraft: Boolean = false,
        keepQuote: Boolean = false,
        plain: Boolean = false,
    ) {
        if (_state.value.busy) return
        val message = text.trim()
        if (message.isEmpty() && images.isEmpty() && files.isEmpty()) return
        val useThinking = thinking && _state.value.thinking
        val targetSessionId = _state.value.currentSessionId
        val quote = if (plain) null else _state.value.quote?.takeIf {
            targetSessionId == null || it.sessionId == targetSessionId
        }
        val epoch = sessionEpoch
        deactivateAsks()

        sendJob = viewModelScope.launch {
            val sessionId = targetSessionId ?: ensureSession(epoch) ?: return@launch
            if (epoch != sessionEpoch) return@launch
            ChatForeground.start(DeckApp.instance, sessionId)
            ChatForeground.turnId = ""
            stopping = false
            ChatForeground.userStopped = false
            val turn = ActiveTurn(sessionId, epoch)
            turn.originalText = message
            turn.restoreDraftOnFail = !keepDraft
            turn.keepQuote = keepQuote
            turn.sentQuote = quote
            activeTurn = turn
            appendTurnBubbles(turn, message, images, files, quote)
            runReply(
                turn = turn,
                sessionId = sessionId,
                message = message,
                images = images,
                files = files,
                useThinking = useThinking,
                afterTurnId = null,
                quote = quote,
            )
        }
    }

    /** 一条回复的发送/收流主流程（普通发送、「插嘴」补充共用）。 */
    private suspend fun runReply(
        turn: ActiveTurn,
        sessionId: String,
        message: String,
        images: List<String>,
        files: List<UploadedFile>,
        useThinking: Boolean,
        afterTurnId: String?,
        quote: QuoteDraft?,
    ) {
        val epoch = turn.epoch
        if (epoch != sessionEpoch || activeTurn !== turn) return
        ChatForeground.start(DeckApp.instance, sessionId)
        if (turn.turnId.isNotEmpty()) ChatForeground.turnId = turn.turnId
        lastReadAt = System.currentTimeMillis()
        val qf = quoteFields(quote, sessionId)
        var failure: Exception? = null
        try {
            api.streamChat(
                sessionId = sessionId,
                message = message,
                images = images,
                thinking = useThinking,
                files = files.map { it.id },
                afterTurnId = afterTurnId,
                replyTo = qf?.replyTo,
                replyTurnId = qf?.replyTurnId,
                replySegment = qf?.replySegment,
                quote = qf?.quote,
                onTurnId = { header -> onTurnHeader(turn, header, afterTurnId) },
                onEvent = { event ->
                    if (epoch == sessionEpoch && activeTurn === turn) handle(event)
                },
                onEventId = { id ->
                    if (epoch == sessionEpoch && activeTurn === turn) {
                        val prev = turn.lastEventId.get()
                        if (id > prev) turn.lastEventId.set(id)
                    }
                },
                onDone = { if (epoch == sessionEpoch && activeTurn === turn) turn.doneSeen = true },
                onTick = { lastReadAt = System.currentTimeMillis() },
            )
        } catch (cancel: CancellationException) {
            throw cancel
        } catch (error: Exception) {
            failure = error
        }
        if (epoch != sessionEpoch || activeTurn !== turn) return
        if (failure != null) {
            val handedOff = handleStreamFailure(turn, sessionId, failure, afterTurnId)
            if (handedOff || epoch != sessionEpoch || activeTurn !== turn) return
        }
        finishActiveTurn(turn, sessionId, failure)
    }

    /** 把没保留的草稿在发送被拒时还给输入区。 */
    private fun restoreDraft(turn: ActiveTurn) {
        if (!turn.restoreDraftOnFail || turn.headerSeen || turn.originalText.isEmpty()) return
        _state.update {
            it.copy(draftRestoreText = turn.originalText, draftRestoreToken = it.draftRestoreToken + 1)
        }
    }

    /** 发送成功（拿到响应头）后，只清仍与发送时一致的那份引用。 */
    private fun clearSentQuote(sent: QuoteDraft?) {
        if (sent == null) return
        _state.update { cur ->
            val q = cur.quote
            if (q != null && q.quote == sent.quote && sameQuoteIntent(sent, q)) {
                cur.copy(quote = null)
            } else cur
        }
    }

    /**
     * 流异常时的分流。返回 true 表示已把画面交给续流（那边负责收尾）。
     */
    private suspend fun handleStreamFailure(
        turn: ActiveTurn,
        sessionId: String,
        error: Exception,
        afterTurnId: String?,
    ): Boolean {
        val epoch = turn.epoch
        // 断流先撤销自动补充意图：解锁并保留草稿，之后只核对 live / 历史 / 队列
        turn.intent?.let { intent ->
            turn.intent = null
            intent.watchdog?.cancel()
            turn.locked = false
            if (intent.kind == InterruptKind.INTERJECT && intent.text.isNotEmpty()) {
                addNotice("补充未发送，已保留草稿。")
            }
            syncInterruptState()
        }
        if (afterTurnId != null && !turn.headerSeen) {
            handleFollowupFailure(turn, error)
            return false
        }
        // 普通发送在拿到响应头前被明确拒绝（4xx）：请求没有开始，撤回乐观气泡并还回草稿
        if (afterTurnId == null && !turn.headerSeen && error is DeckException &&
            error.code in 400..499 && error.code != 401
        ) {
            turn.streamError = true
            removeMessageIds(turn.userLocalId, turn.assistantLocalId)
            restoreDraft(turn)
            turn.closed = true
            activeTurn = null
            ChatForeground.turnId = ""
            ChatForeground.stop(DeckApp.instance)
            syncInterruptState()
            _state.update {
                it.copy(
                    busy = false,
                    turnReady = false,
                    interruptLocked = false,
                    stoppingLabel = false,
                    toast = error.message ?: "发送失败",
                )
            }
            if (error.code == 409) {
                refreshQueue()
                viewModelScope.launch { reconcileHistory(sessionId) }
            }
            return false
        }
        if (wasStopped()) {
            handle(ChatEvent.Notice("已停止"))
            updateLastAssistant { it.copy(outcome = TurnOutcome.INTERRUPTED) }
            return false
        }
        val takeOver = if (isRecoverableDrop(error)) {
            takeOverStream(sessionId, epoch, turn)
        } else {
            TakeOverResult.UNKNOWN
        }
        if (epoch != sessionEpoch) return true
        if (takeOver == TakeOverResult.ATTACHED) return true
        turn.streamError = true
        val reason: String = when {
            takeOver == TakeOverResult.NEVER_ARRIVED ->
                "这条消息没发出去（服务器没收到这一轮），再发一次试试"
            error is DeckException -> error.message ?: "请求失败"
            else -> "这条回复断在半路了：${error.message ?: "网络波动"}"
        }
        if (!turn.headerSeen) restoreDraft(turn)
        handle(ChatEvent.Error(reason))
        return false
    }

    /** 收到 `POST /api/chat` 成功的响应头：绑定本轮编号。 */
    private fun onTurnHeader(turn: ActiveTurn, header: String, afterTurnId: String?) {
        if (activeTurn !== turn || turn.closed) return
        val id = header.trim()
        if (afterTurnId != null) {
            if (!validFollowupTurnId(id, afterTurnId)) return
            turn.turnId = id
            turn.stopping = false
            turn.locked = false
            turn.headerSeen = true
            ChatForeground.turnId = id
            if (!turn.keepQuote) clearSentQuote(turn.sentQuote)
            composerDraft = ""
            _state.update { it.copy(draftClearToken = it.draftClearToken + 1) }
            syncInterruptState()
            return
        }
        turn.headerSeen = true
        turn.turnId = id
        turn.stopping = false
        turn.locked = false
        if (id.isNotEmpty()) ChatForeground.turnId = id
        if (id.isNotEmpty()) {
            _state.update { cur ->
                cur.copy(
                    messages = cur.messages.map { msg ->
                        if (msg.id == turn.assistantLocalId && msg.turnId.isEmpty()) msg.copy(turnId = id) else msg
                    }
                )
            }
        }
        if (!turn.keepQuote) clearSentQuote(turn.sentQuote)
        syncInterruptState()
    }

    /** 补充请求失败（还没拿到有效新编号）。409/404 撤气泡并刷新；其它按结果未知处理。 */
    private fun handleFollowupFailure(turn: ActiveTurn, error: Exception) {
        turn.intent?.watchdog?.cancel()
        turn.intent = null
        turn.stopping = false
        turn.locked = false
        turn.streamError = true
        val conflict = error is DeckException && (error.code == 409 || error.code == 404)
        if (conflict) {
            removeMessageIds(turn.userLocalId, turn.assistantLocalId)
            turn.refreshAfter = true
            val fallback = if (error is DeckException && error.code == 404) {
                "会话不存在或已失效，补充未发送，请核对会话"
            } else {
                "上一轮状态已变，补充未发送，请核对会话"
            }
            val message = (error as? DeckException)?.message?.takeIf { it.isNotBlank() } ?: fallback
            _state.update { it.copy(toast = message) }
        } else if (error is DeckException && error.code == 401) {
            removeMessageIds(turn.userLocalId, turn.assistantLocalId)
        } else {
            removeMessageIds(turn.userLocalId)
            val detail = if (error is DeckException) error.message ?: "请求失败" else error.message ?: "网络异常"
            val assistantId = turn.assistantLocalId
            _state.update { current ->
                current.copy(
                    messages = current.messages.map { msg ->
                        if (msg.id == assistantId) {
                            msg.copy(
                                streaming = false,
                                waiting = false,
                                outcome = TurnOutcome.FAILED,
                                blocks = listOf(
                                    Block.Notice(
                                        "补充发送结果未知：$detail。请先核对会话，草稿已保留。",
                                        isError = true,
                                    )
                                ),
                            )
                        } else msg
                    }
                )
            }
            turn.refreshAfter = true
        }
        syncInterruptState()
    }

    /** 点「停止」（草稿为空时）：只发停止请求，等 stopped 回执收尾。 */
    fun stop() {
        beginInterrupt(InterruptKind.STOP, "")
    }

    /** 点「插嘴」：记录草稿/引用与目标轮次，确认保存后自动追加一次补充。 */
    fun interject(text: String) {
        val message = text.trim()
        if (message.isEmpty()) {
            stop()
            return
        }
        beginInterrupt(InterruptKind.INTERJECT, message)
    }

    private fun beginInterrupt(kind: InterruptKind, text: String) {
        val turn = activeTurn ?: return
        val current = _state.value
        if (!current.busy || turn.closed || turn.sessionId != current.currentSessionId) return
        if (turn.turnId.isEmpty()) return
        if (turn.intent != null || turn.stopping) return
        if (kind == InterruptKind.INTERJECT && text.isBlank()) return
        val quote = current.quote?.takeIf { it.sessionId == turn.sessionId }
        val epoch = sessionEpoch
        val intent = InterruptIntent(kind, text, turn.turnId, turn.sessionId, epoch, quote)
        turn.intent = intent
        turn.stopping = true
        turn.locked = true
        if (kind == InterruptKind.INTERJECT) composerDraft = text
        ChatForeground.update("正在停止…")
        syncInterruptState()

        val ack = viewModelScope.async {
            runCatching {
                withTimeoutOrNull(STOP_REQUEST_TIMEOUT_MS) {
                    api.requestStop(turn.sessionId, intent.targetTurnId)
                } ?: StopResult(false, "")
            }.getOrDefault(StopResult(false, ""))
        }
        intent.ack = ack

        viewModelScope.launch {
            val result = ack.await()
            if (epoch != sessionEpoch || activeTurn !== turn) return@launch
            intent.accepted = result.ok
            intent.reason = result.reason.trim()
            if (turn.intent !== intent) {
                if (!result.ok) {
                    turn.stopping = false
                    turn.locked = false
                    syncInterruptState()
                }
                return@launch
            }
            if (!result.ok) {
                turn.intent = null
                turn.stopping = false
                turn.locked = false
                val notice = when {
                    intent.reason.isNotBlank() -> intent.reason
                    kind == InterruptKind.INTERJECT -> "未确认停止，补充已留在输入框。"
                    else -> "未确认停止，请核对回复状态。"
                }
                addNotice(notice)
                syncInterruptState()
                return@launch
            }
            ChatForeground.update("停止中…")
            intent.watchdog = viewModelScope.launch {
                delay(INTERRUPT_ACCEPT_WAIT_MS)
                if (epoch != sessionEpoch || activeTurn !== turn || turn.intent !== intent) return@launch
                turn.intent = null
                turn.locked = false
                addNotice(
                    if (kind == InterruptKind.INTERJECT) "还在等待停止，补充已留在输入框。"
                    else "正在等待当前操作结束…"
                )
                syncInterruptState()
            }
        }
    }

    /** 一轮收尾：保留已显示正文、清掉加载动画、收起过程区；结果决定状态与是否追加补充。 */
    private suspend fun finishActiveTurn(turn: ActiveTurn, sessionId: String, failure: Throwable?) {
        if (!turn.finished.compareAndSet(false, true)) return
        val epoch = turn.epoch
        if (epoch != sessionEpoch || activeTurn !== turn) return
        val clean = failure == null && turn.doneSeen && !turn.streamError
        val outcome = when {
            failure != null -> TurnOutcome.FAILED
            turn.stopped != null -> TurnOutcome.INTERRUPTED
            else -> TurnOutcome.DONE
        }
        settleTurnUi(turn.assistantLocalId, outcome)
        var followupText: String? = null
        var followupQuote: QuoteDraft? = null
        var notice: String? = null
        var needsReconcile = turn.needsReconcile || turn.refreshAfter ||
            (turn.stopped != null && !turn.stopped!!.saved)
        val intent = turn.intent
        if (intent != null) {
            turn.intent = null
            val result = if (intent.accepted != null) StopResult(intent.accepted == true, intent.reason)
            else runCatching { intent.ack?.await() }.getOrNull() ?: StopResult(false, "")
            intent.accepted = result.ok
            val stopped = turn.stopped
            val ok = canFollowup(
                FollowupCheck(
                    kind = intent.kind,
                    accepted = result.ok,
                    consumed = intent.consumed.get(),
                    targetMatchesTurn = intent.targetTurnId == turn.turnId && turn.turnId.isNotEmpty(),
                    stoppedTurnMatches = stopped != null &&
                        stoppedMatchesTurn(stopped, turn.turnId) &&
                        stopped.turnId == intent.targetTurnId,
                    saved = stopped?.saved == true,
                    doneSeen = turn.doneSeen,
                    cleanStream = clean,
                    sameAccountSession = intent.accountEpoch == sessionEpoch &&
                        intent.sessionId == sessionId &&
                        _state.value.currentSessionId == sessionId,
                    draftUnchanged = composerDraft.trim() == intent.text &&
                        sameQuoteIntent(intent.quote, _state.value.quote?.takeIf { it.sessionId == sessionId }),
                )
            )
            if (ok && intent.kind == InterruptKind.INTERJECT && intent.consumed.compareAndSet(false, true)) {
                followupText = intent.text
                followupQuote = intent.quote
            } else {
                intent.watchdog?.cancel()
                if (intent.kind == InterruptKind.INTERJECT && intent.text.isNotEmpty()) {
                    notice = result.reason.ifBlank { "补充未发送，已保留草稿。" }
                } else if (result.reason.isNotBlank() && !result.ok) {
                    notice = result.reason
                } else if (stopped == null && failure == null) {
                    notice = "未确认停止，请核对回复状态。"
                }
                if (intent.kind == InterruptKind.INTERJECT) needsReconcile = true
            }
        }
        notice?.let {
            addNotice(it)
            turn.tailNotices.add(it)
        }
        if (followupText != null) {
            dispatchFollowup(sessionId, epoch, turn.turnId, followupText, followupQuote)
            return
        }
        activeTurn = null
        ChatForeground.turnId = ""
        endTurnUi(sessionId)
        refreshQueue()
        // 一轮结束（含只点停止）：核对最新历史、队列与 live，下一轮或重连靠它对齐
        val keepNotices = turn.tailNotices.toList()
        // 被停止的轮次：保留本地气泡（半句、未回执工具卡与「已停止」提示），历史只用来补编号
        val preserveTurnId = if (turn.stopped != null) turn.turnId else ""
        viewModelScope.launch {
            reconcileHistory(
                sessionId,
                thenReattach = false,
                keepNotices = keepNotices,
                preserveTurnId = preserveTurnId,
            )
        }
    }

    private fun dispatchFollowup(
        sessionId: String,
        epoch: Int,
        afterTurnId: String,
        text: String,
        quote: QuoteDraft?,
    ) {
        if (epoch != sessionEpoch || _state.value.currentSessionId != sessionId) return
        val next = ActiveTurn(sessionId, epoch)
        next.followup = true
        next.stopping = true
        next.locked = true
        next.originalText = text
        next.restoreDraftOnFail = false
        next.keepQuote = false
        next.sentQuote = quote
        activeTurn = next
        ChatForeground.start(DeckApp.instance, sessionId)
        appendTurnBubbles(next, text, emptyList(), emptyList(), quote)
        val thinking = _state.value.thinking
        sendJob = viewModelScope.launch {
            runReply(
                turn = next,
                sessionId = sessionId,
                message = text,
                images = emptyList(),
                files = emptyList(),
                useThinking = thinking,
                afterTurnId = afterTurnId,
                quote = quote,
            )
        }
    }

    /** 是「用户按了停止」而不是网络出问题吗（旧通知栏兜底）。 */
    private fun wasStopped(): Boolean {
        val stopped = stopping || ChatForeground.userStopped
        stopping = false
        ChatForeground.userStopped = false
        return stopped
    }

    // ---------------- 稍后发送队列 ----------------

    /** 有纯文字草稿时点「稍后发送」：只入队，不打断当前轮；超时不自动重发。 */
    fun enqueueLater(text: String) {
        val current = _state.value
        val turn = activeTurn ?: return
        val sid = current.currentSessionId ?: return
        val message = text.trim()
        if (!current.busy || turn.closed || turn.turnId.isEmpty() || turn.locked ||
            turn.stopping || message.isEmpty()
        ) return
        if (current.queueWriting) return
        val quote = current.quote?.takeIf { it.sessionId == sid }
        val epoch = sessionEpoch
        val previous = pendingEnqueue
        val pending = if (previous != null && previous.sessionId == sid && previous.turnId == turn.turnId &&
            previous.text == message && sameQuoteIntent(previous.quote, quote)
        ) previous
        else {
            val requestId = newRequestId()
            val body = JSONObject()
                .put("request_id", requestId)
                .put("turn_id", turn.turnId)
                .put("message", message)
                .put("thinking", current.thinking)
            val qf = quoteFields(quote, sid)
            if (qf != null) {
                if (qf.replyTo != null) body.put("reply_to", qf.replyTo)
                if (!qf.replyTurnId.isNullOrBlank()) {
                    body.put("reply_turn_id", qf.replyTurnId)
                    if (qf.replySegment != null) body.put("reply_segment", qf.replySegment)
                }
                if (!qf.quote.isNullOrBlank()) body.put("quote", qf.quote)
            }
            PendingEnqueue(sid, turn.turnId, requestId, message, quote, body.toString())
        }
        pendingEnqueue = pending
        _state.update { it.copy(queueWriting = true, queueNotice = null) }
        // 推进队列读取序号：入队写操作之后，旧的轮询读取结果回来会被丢弃
        queueSeq += 1
        viewModelScope.launch {
            try {
                val snap = api.enqueueQueue(sid, pending.body)
                if (epoch != sessionEpoch) return@launch
                if (_state.value.currentSessionId != sid) return@launch
                if (pendingEnqueue?.requestId == pending.requestId) pendingEnqueue = null
                acceptEnqueued(pending, snap)
            } catch (cancel: CancellationException) {
                throw cancel
            } catch (error: Exception) {
                if (epoch != sessionEpoch || _state.value.currentSessionId != sid) return@launch
                val code = (error as? DeckException)?.code ?: 0
                val detail = (error as? DeckException)?.message ?: ""
                if (code in 400..499) {
                    // 明确拒绝：同编号同请求也无效，清掉待确认，按服务端说明展示
                    pendingEnqueue = null
                    _state.update {
                        it.copy(queueNotice = detail.ifBlank { "队列操作失败，请核对后重试" })
                    }
                    if (code == 409) refreshQueue()
                } else {
                    // 超时 / 5xx / 断网：结果未确认，保留同一请求号，等用户确认重试或队列快照核对
                    _state.update {
                        it.copy(queueNotice = "未确认是否已入队，请先核对队列和历史消息")
                    }
                    refreshQueue()
                }
            } finally {
                if (epoch == sessionEpoch && _state.value.currentSessionId == sid) {
                    _state.update { it.copy(queueWriting = false) }
                }
            }
        }
    }

    /** 仅修改待发正文（带用户核对过的版本号；冲突刷新核对）。 */
    fun editQueueItem(itemId: Long, version: Long, text: String) {
        val message = text.trim()
        if (message.isEmpty()) {
            _state.update { it.copy(toast = "待发消息不能为空") }
            return
        }
        queueWrite { sid -> api.editQueueItem(sid, itemId, message, version) }
    }

    fun deleteQueueItem(itemId: Long, version: Long) {
        queueWrite { sid -> api.deleteQueueItem(sid, itemId, version) }
    }

    /** 恢复暂停的队列：只提交队首 id + 版本，由服务端核对后发送。 */
    fun resumeQueue() {
        val q = _state.value.queue
        val head = q.items.firstOrNull() ?: return
        if (!q.paused || q.running || _state.value.busy || _state.value.queueWriting) return
        queueWrite { sid -> api.resumeQueue(sid, head.id, head.version) }
    }

    private fun queueWrite(action: suspend (String) -> QueueSnapshot) {
        val current = _state.value
        val sid = current.currentSessionId ?: return
        if (current.queueWriting) return
        val epoch = sessionEpoch
        queueSeq += 1
        _state.update { it.copy(queueWriting = true, queueNotice = null) }
        viewModelScope.launch {
            try {
                val snap = action(sid)
                if (epoch != sessionEpoch || _state.value.currentSessionId != sid) return@launch
                val pending = pendingEnqueue
                val accepted = pending != null && pending.sessionId == sid &&
                    snap.items.any { it.requestId == pending.requestId }
                if (accepted && pending != null) {
                    pendingEnqueue = null
                    acceptEnqueued(pending, snap)
                } else {
                    _state.update { it.copy(queue = snap, queueLoaded = true, queueNotice = null) }
                }
                if (snap.running && snap.turnId.isNotBlank()) followRunningTurn(sid, snap.turnId)
            } catch (cancel: CancellationException) {
                throw cancel
            } catch (error: Exception) {
                if (epoch != sessionEpoch || _state.value.currentSessionId != sid) return@launch
                val code = (error as? DeckException)?.code ?: 0
                val detail = (error as? DeckException)?.message.orEmpty()
                val notice = when {
                    code == 409 -> detail.ifBlank { "队列已变化，请刷新后再试" }
                    code in 400..499 -> detail.ifBlank { "队列操作失败，请核对后重试" }
                    else -> "操作结果未确认，请核对队列"
                }
                _state.update { it.copy(queueNotice = notice) }
                if (code == 409 || code == 404 || code >= 500 || code == 0) refreshQueue()
            } finally {
                if (epoch == sessionEpoch && _state.value.currentSessionId == sid) {
                    _state.update { it.copy(queueWriting = false) }
                }
            }
        }
    }

    // ---------------- 引用、分支、搜索、记忆来源 ----------------

    /** 点某条消息/某段正文的引用入口：校验并生成输入区引用预览。 */
    fun quoteSegment(uiMessageId: Long, segment: Int, selected: String? = null) {
        val current = _state.value
        val sid = current.currentSessionId ?: return
        if (current.busy && (current.stoppingLabel || current.interruptLocked)) return
        val message = current.messages.firstOrNull { it.id == uiMessageId } ?: return
        val source: String
        val role = if (message.role == Role.USER) "user" else "assistant"
        val messageId: Long
        val turnId: String
        val seg: Int?
        if (message.role == Role.USER) {
            source = message.blocks.filterIsInstance<Block.Text>().joinToString("\n\n") { it.markdown }
            messageId = message.serverId
            turnId = ""
            seg = null
        } else {
            val blocks = message.blocks.filter { block ->
                when (block) {
                    is Block.Text -> segment < 0 || block.segment == segment
                    is Block.Ask -> segment < 0 || block.segment == segment
                    else -> false
                }
            }
            if (blocks.isEmpty()) {
                _state.update { it.copy(toast = "这条消息没有可引用的文字") }
                return
            }
            val textBlocks = blocks.filterIsInstance<Block.Text>()
            val ask = blocks.filterIsInstance<Block.Ask>().firstOrNull()
            source = if (ask != null) ask.question else textBlocks.joinToString("\n") { it.markdown }
            messageId = blocks.mapNotNull { block ->
                when (block) {
                    is Block.Text -> block.messageId.takeIf { it > 0L }
                    is Block.Ask -> block.messageId.takeIf { it > 0L }
                    else -> null
                }
            }.firstOrNull() ?: 0L
            turnId = message.turnId
            seg = blocks.mapNotNull { block ->
                when (block) {
                    is Block.Text -> block.segment.takeIf { it >= 0 }
                    is Block.Ask -> block.segment.takeIf { it >= 0 }
                    else -> null
                }
            }.firstOrNull()
        }
        val built = buildQuote(
            sessionId = sid,
            role = role,
            messageId = messageId,
            turnId = turnId,
            segment = seg,
            source = source,
            selected = selected,
        )
        if (built.draft == null) {
            _state.update { it.copy(toast = built.error ?: "无法引用这条消息") }
            return
        }
        _state.update { it.copy(quote = built.draft, toast = null) }
    }

    /** 引用某段原文（带选区弹窗确认后传入所选文字；null 表示整段）。 */
    fun quotePlainTextOf(uiMessageId: Long, segment: Int): String {
        val message = _state.value.messages.firstOrNull { it.id == uiMessageId } ?: return ""
        return if (message.role == Role.USER) {
            quotePlainText(message.blocks.filterIsInstance<Block.Text>().joinToString("\n\n") { it.markdown })
        } else {
            val blocks = message.blocks.filter { block ->
                when (block) {
                    is Block.Text -> segment < 0 || block.segment == segment
                    is Block.Ask -> segment < 0 || block.segment == segment
                    else -> false
                }
            }
            val ask = blocks.filterIsInstance<Block.Ask>().firstOrNull()
            if (ask != null) ask.question
            else quotePlainText(blocks.filterIsInstance<Block.Text>().joinToString("\n") { it.markdown })
        }
    }

    fun clearQuote() {
        _state.update { it.copy(quote = null) }
    }

    fun dismissToast() {
        _state.update { it.copy(toast = null) }
    }

    fun dismissHistoryNotice() {
        _state.update { it.copy(historyNotice = null) }
    }

    /** 点用户气泡里的引用：定位原消息（当前页内直接高亮；不在当前页按 anchor 拉取）。 */
    fun locateReply(replyId: Long) {
        if (replyId <= 0L) {
            _state.update { it.copy(toast = "引用原文已失效") }
            return
        }
        val sid = _state.value.currentSessionId ?: return
        val localIndex = _state.value.messages.indexOfFirst { message ->
            message.serverId == replyId || message.blocks.any { block ->
                (block is Block.Text && block.messageId == replyId) ||
                    (block is Block.Ask && block.messageId == replyId)
            }
        }
        if (localIndex >= 0) {
            _state.update { it.copy(highlightMessageId = replyId, locatingMessageId = replyId) }
            return
        }
        openSession(sid, anchor = replyId)
    }

    /** 从这里开分支：成功刷新会话列表并进入新会话；已切走时不强制跳转。 */
    fun createBranch(messageId: Long) {
        if (messageId <= 0L) {
            _state.update { it.copy(toast = "这条消息还未保存，不能建分支") }
            return
        }
        if (_state.value.busy) {
            _state.update { it.copy(toast = "请等当前回复结束后再创建分支。") }
            return
        }
        if (branching) return
        val sid = _state.value.currentSessionId ?: return
        val epoch = sessionEpoch
        branching = true
        _state.update { it.copy(branchBusy = true) }
        viewModelScope.launch {
            var createdId: String? = null
            try {
                val branch = api.branch(sid, messageId)
                createdId = branch.id
            } catch (error: DeckException) {
                if (epoch != sessionEpoch) return@launch
                if (error.code == 404) {
                    _state.update { it.copy(toast = "原消息已失效") }
                } else {
                    _state.update { it.copy(toast = "未能确认创建结果，请先查看会话列表") }
                }
                refreshSessions()
            } catch (cancel: CancellationException) {
                throw cancel
            } catch (error: Exception) {
                if (epoch != sessionEpoch) return@launch
                _state.update { it.copy(toast = "未能确认创建结果，请先查看会话列表") }
                refreshSessions()
            } finally {
                branching = false
                if (epoch == sessionEpoch) _state.update { it.copy(branchBusy = false) }
            }
            val newId = createdId ?: return@launch
            if (epoch != sessionEpoch) return@launch
            refreshSessions()
            if (_state.value.currentSessionId == sid && !_state.value.busy) {
                openSession(newId)
            } else {
                _state.update { it.copy(toast = "分支已创建，可在会话列表中打开") }
            }
        }
    }

    /** 全局搜索：词只进请求体；换词清零并丢弃旧响应。 */
    fun search(query: String, append: Boolean = false) {
        val q = query.trim()
        val current = _state.value.search
        if (q.isEmpty()) {
            searchSeq += 1
            _state.update { it.copy(search = SearchUiState(generation = searchSeq)) }
            return
        }
        if (codePointLength(q) > 100) {
            searchSeq += 1
            _state.update {
                it.copy(
                    search = SearchUiState(
                        query = q,
                        error = "搜索文字最多 100 字。",
                        generation = searchSeq,
                        loaded = true,
                    )
                )
            }
            return
        }
        if (append && (current.loading || !current.hasMore || current.query != q)) return
        val gen = if (append) current.generation else {
            searchSeq += 1
            searchSeq
        }
        if (append) {
            _state.update { it.copy(search = it.search.copy(loading = true, error = null)) }
        } else {
            _state.update {
                it.copy(search = SearchUiState(query = q, loading = true, generation = gen))
            }
        }
        val offset = if (append) current.results.size else 0
        val epoch = sessionEpoch
        viewModelScope.launch {
            try {
                val result = api.search(q, limit = 20, offset = offset)
                if (epoch != sessionEpoch) return@launch
                val cur = _state.value.search
                if (cur.generation != gen || cur.query != q) return@launch
                _state.update {
                    it.copy(
                        search = cur.copy(
                            results = if (append) cur.results + result.items else result.items,
                            hasMore = result.hasMore,
                            loading = false,
                            error = null,
                            loaded = true,
                        )
                    )
                }
            } catch (cancel: CancellationException) {
                throw cancel
            } catch (error: Exception) {
                if (epoch != sessionEpoch) return@launch
                val cur = _state.value.search
                if (cur.generation != gen || cur.query != q) return@launch
                _state.update {
                    it.copy(
                        search = cur.copy(
                            loading = false,
                            loaded = true,
                            error = (error as? DeckException)?.message ?: "未能加载搜索结果。",
                        )
                    )
                }
            }
        }
    }

    fun clearSearch() {
        searchSeq += 1
        _state.update { it.copy(search = SearchUiState(generation = searchSeq)) }
    }

    /** 打开「本次带入的记忆」面板。 */
    fun openTrace(messageId: Long, total: Int) {
        val sid = _state.value.currentSessionId ?: return
        if (messageId <= 0L) return
        val gen = ++traceSeq
        val epoch = sessionEpoch
        _state.update { it.copy(trace = MemoryTraceUi(messageId = messageId, total = total, loading = true)) }
        viewModelScope.launch {
            try {
                val trace = api.answerMemories(sid, messageId)
                if (epoch != sessionEpoch || gen != traceSeq) return@launch
                _state.update { cur ->
                    if (cur.trace?.messageId != messageId) cur
                    else cur.copy(
                        trace = MemoryTraceUi(
                            messageId = messageId,
                            total = total,
                            loading = false,
                            items = trace.items,
                            scope = trace.scope,
                        )
                    )
                }
            } catch (cancel: CancellationException) {
                throw cancel
            } catch (error: Exception) {
                if (epoch != sessionEpoch || gen != traceSeq) return@launch
                if ((error as? DeckException)?.code == 401) return@launch
                _state.update { cur ->
                    if (cur.trace?.messageId != messageId) cur
                    else cur.copy(
                        trace = cur.trace?.copy(
                            loading = false,
                            error = if ((error as? DeckException)?.code == 404) "当前没有可查看的记忆"
                            else (error as? DeckException)?.message ?: "这些记忆暂时不可用，请稍后重试。",
                        )
                    )
                }
            }
        }
    }

    fun closeTrace() {
        traceSeq += 1
        _state.update { it.copy(trace = null) }
    }

    /** 纠正一条来源记忆：成功重新请求该回答的来源再展示；412 关闭面板。 */
    fun editTraceItem(source: String, id: Long, text: String) {
        val cur = _state.value
        val trace = cur.trace ?: return
        val sid = cur.currentSessionId ?: return
        if (trace.loading || trace.saving) return
        if (source != "memory" && source != "growth") return
        if (trace.scope.isBlank()) return
        val message = text.trim()
        val limit = if (source == "growth" && trace.items.any { it.source == source && it.id == id && it.kind == "diary" }) 600 else 160
        val count = codePointLength(message)
        if (count < 1 || count > limit) {
            _state.update { it.copy(trace = trace.copy(message = "请输入 1 到 $limit 字。")) }
            return
        }
        val scope = trace.scope
        val messageId = trace.messageId
        val epoch = sessionEpoch
        val gen = traceSeq
        _state.update { it.copy(trace = trace.copy(saving = true, message = null)) }
        viewModelScope.launch {
            try {
                api.editAnswerMemory(source, id, message, scope)
                if (epoch != sessionEpoch) return@launch
                val fresh = api.answerMemories(sid, messageId)
                if (epoch != sessionEpoch || gen != traceSeq) return@launch
                _state.update { state ->
                    val t = state.trace ?: return@update state
                    if (t.messageId != messageId) return@update state
                    state.copy(
                        trace = t.copy(
                            items = fresh.items,
                            scope = fresh.scope.ifEmpty { t.scope },
                            saving = false,
                            message = null,
                            error = null,
                        )
                    )
                }
            } catch (cancel: CancellationException) {
                throw cancel
            } catch (error: Exception) {
                if (epoch != sessionEpoch || gen != traceSeq) return@launch
                val code = (error as? DeckException)?.code ?: 0
                val detail = (error as? DeckException)?.message.orEmpty()
                when (code) {
                    412 -> {
                        traceSeq += 1
                        _state.update {
                            it.copy(trace = null, toast = "登录会话已变化，请重新打开记忆面板")
                        }
                    }
                    400, 422 -> _state.update { state ->
                        val t = state.trace ?: return@update state
                        state.copy(trace = t.copy(saving = false, message = detail.ifBlank { "请修正内容后重试。" }))
                    }
                    404, 409 -> {
                        // 可用条目已变化：刷新可用条目，不重放旧内容
                        val fresh = runCatching { api.answerMemories(sid, messageId) }.getOrNull()
                        _state.update { state ->
                            val t = state.trace ?: return@update state
                            state.copy(
                                trace = if (fresh != null) t.copy(
                                    items = fresh.items,
                                    scope = fresh.scope.ifEmpty { t.scope },
                                    saving = false,
                                    message = detail.ifBlank { "记忆已变化，已刷新可用条目。" },
                                ) else t.copy(saving = false, message = "这条记忆已不可用，请重新打开面板。")
                            )
                        }
                    }
                    else -> _state.update { state ->
                        val t = state.trace ?: return@update state
                        state.copy(trace = t.copy(saving = false, message = detail.ifBlank { "未能保存，请稍后重试。" }))
                    }
                }
            }
        }
    }

    /** 正文里的表情/产物标记：判断「有没有可见文字」时先去掉它们。 */
    private val SEGMENT_MARK = Regex("""\[sticker:[^\]]*]|\[\[artifact:[0-9a-fA-F]{8,32}\|[^\]\n]*]]""")

    /** 流式正文先攒 60ms 再合并成一次更新，别让每个 token 都触发一次整段重排。 */
    private val pendingContent = StringBuilder()
    private var contentJob: kotlinx.coroutines.Job? = null

    private fun appendContentChunk(text: String) {
        pendingContent.append(text)
        if (contentJob?.isActive == true) return
        contentJob = viewModelScope.launch {
            kotlinx.coroutines.delay(60)
            flushContent()
        }
    }

    /** 正文里有没有「可见文字」（去掉表情/产物标记后仍非空）。 */
    private fun hasVisibleText(markdown: String): Boolean {
        val plain = SEGMENT_MARK.replace(markdown, "")
        return plain.isNotBlank()
    }

    /**
     * 把攒着的正文合并进当前助手气泡。
     *
     * 同一轮里只有一段可见正文时不新起段；`answer_break` 或「已有正文后的 tool_start」
     * 会先把 [ActiveTurn.splitPending] 置真，下一段正文到达时才在原气泡里新增一段。
     * 工具卡/产物/思考夹在中间也不拆段：仍往本轮当前段的那块正文后面追加。
     */
    private fun flushContent() {
        if (pendingContent.isEmpty()) return
        val text = pendingContent.toString()
        pendingContent.setLength(0)
        val turn = activeTurn
        val canTurn = turn != null && !turn.closed
        var newSegment = -1
        updateLastAssistant { msg ->
            val blocks = settleThinking(msg.blocks).toMutableList()
            val lastTextIdx = blocks.indexOfLast { it is Block.Text }
            val lastVisibleIdx = blocks.indexOfLast { it is Block.Text || it is Block.Ask }
            val lastText = blocks.getOrNull(lastTextIdx) as? Block.Text
            val split = canTurn && turn!!.splitPending
            val continueSame = lastText != null && lastVisibleIdx == lastTextIdx && !split &&
                (!canTurn || lastText.segment == turn!!.segment || lastText.segment < 0)
            if (continueSame && lastText != null) {
                var seg = lastText.segment
                if (canTurn && seg < 0) {
                    seg = nextSegment(blocks)
                    turn!!.segment = seg
                    newSegment = seg
                }
                blocks[lastTextIdx] = lastText.copy(
                    markdown = lastText.markdown + text,
                    segment = seg,
                )
            } else {
                val seg = if (canTurn) {
                    val s = nextSegment(blocks)
                    turn!!.segment = s
                    turn.splitPending = false
                    newSegment = s
                    s
                } else -1
                blocks.add(Block.Text(text, messageId = 0L, segment = seg))
            }
            msg.copy(blocks = blocks)
        }
        if (newSegment >= 0) bindQuoteForSegment(turn, newSegment)
        // 通知栏上跟着显示正在写的内容，切在别的应用里也能瞄一眼
        ChatForeground.update("正在写：" + tailText(text))
        flushStickers()
    }

    /** 当前气泡里下一个可用段号（跳过只有表情/产物标记的空段，按已有最大段号 +1）。 */
    private fun nextSegment(blocks: List<Block>): Int {
        val max = blocks.maxOfOrNull { block ->
            when (block) {
                is Block.Text -> block.segment
                is Block.Ask -> block.segment
                else -> -1
            }
        } ?: -1
        return max + 1
    }

    /** 新段落出现时，如果输入区正引用这轮的这个段，记下来（等消息编号落库再补编号）。 */
    private fun bindQuoteForSegment(turn: ActiveTurn?, segment: Int) {
        if (turn == null || segment < 0) return
        // 暂时还没有消息编号：只确保引用草稿冻结了轮次/段号（由 quoteSegment 完成）
    }

    /** 从内容块里提取「可见回答段」的段号顺序（按首次出现；含 await_user 问题）。 */
    private fun visibleSegments(blocks: List<Block>): List<Int>? {
        val out = LinkedHashSet<Int>()
        for (block in blocks) {
            val isVisible: Boolean
            val seg: Int
            when (block) {
                is Block.Text -> {
                    isVisible = hasVisibleText(block.markdown)
                    seg = block.segment
                }
                is Block.Ask -> {
                    isVisible = true
                    seg = block.segment
                }
                else -> continue
            }
            if (!isVisible) continue
            if (seg < 0) return null
            out.add(seg)
        }
        return out.toList()
    }

    /** 把本轮 [segments] → [ids] 的绑定写到气泡里的正文/问题块上。 */
    private fun applySegmentIds(message: UiMessage, segments: List<Int>, ids: List<Long>, memoryCount: Int, turnId: String): UiMessage {
        val mapping = segments.zip(ids).toMap()
        val blocks = message.blocks.map { block ->
            when (block) {
                is Block.Text -> mapping[block.segment]?.let { block.copy(messageId = it) } ?: block
                is Block.Ask -> mapping[block.segment]?.let { block.copy(messageId = it) } ?: block
                else -> block
            }
        }
        val lastId = ids.lastOrNull() ?: message.serverId
        return message.copy(
            blocks = blocks,
            serverId = lastId,
            turnId = message.turnId.ifBlank { turnId },
            memoryCount = memoryCount,
            memoryMessageId = if (memoryCount > 0) lastId else 0L,
        )
    }

    /**
     * 处理一轮消息编号通知（实时 `message_ids` 或 live 状态里的同一份字段）。
     *
     * 只有段数、顺序核对无误且 `assistant_ids` 末项等于 `assistant_id` 才绑定；
     * 对不上（或漏收事件）时先记下来，等这一轮结束/停下后用历史核对。
     */
    private fun bindTurnIds(turn: ActiveTurn, userId: Long?, assistantId: Long?, assistantIds: List<Long>, memoryCount: Int, eventTurnId: String) {
        if (turn.closed) return
        if (eventTurnId.isNotBlank() && turn.turnId.isNotBlank() && eventTurnId != turn.turnId) return
        val effectiveTurnId = eventTurnId.ifBlank { turn.turnId }
        if (userId != null && userId > 0L && userId != turn.userServerId) {
            turn.userServerId = userId
            val local = turn.userLocalId
            if (local > 0L) {
                _state.update { cur ->
                    cur.copy(messages = cur.messages.map { msg ->
                        if (msg.id == local && msg.role == Role.USER) msg.copy(serverId = userId) else msg
                    })
                }
            }
        }
        val ids = assistantIds.filter { it > 0L }
        val lastId = assistantId?.takeIf { it > 0L }
        val msg = _state.value.messages.firstOrNull { it.id == turn.assistantLocalId && it.role == Role.ASSISTANT } ?: return
        val segments = visibleSegments(msg.blocks)
        val canBind = when {
            ids.isNotEmpty() -> segments != null && lastId != null && segments.size == ids.size && ids.last() == lastId
            lastId != null -> segments != null && segments.size == 1
            else -> false
        }
        if (!canBind) {
            // 有编号却对不上段数/末项（或漏收过事件）：先记下，本轮结束后用历史核对
            if (ids.isNotEmpty() || lastId != null) turn.needsReconcile = true
            return
        }
        val bindIds = if (ids.isNotEmpty()) ids else listOf(lastId!!)
        val bindSegs = segments!!
        val newCount = if (lastId != null) memoryCount.coerceAtLeast(0) else memoryCount.coerceAtLeast(0)
        if (bindSegs.isNotEmpty()) {
            _state.update { cur ->
                val msgs = cur.messages.toMutableList()
                val index = msgs.indexOfFirst { it.id == turn.assistantLocalId }
                if (index < 0) return@update cur
                msgs[index] = applySegmentIds(msgs[index], bindSegs, bindIds, newCount, effectiveTurnId)
                cur.copy(messages = msgs)
            }
            turn.assistantServerId = bindIds.last()
            // 输入区里正引用这轮的草稿段：补上编号（只改跳转目标，保留轮次/段号）
            if (effectiveTurnId.isNotBlank()) {
                _state.update { cur ->
                    val q = cur.quote ?: return@update cur
                    var next = q
                    for ((seg, id) in bindSegs.zip(bindIds)) {
                        next = bindQuoteToSaved(next, effectiveTurnId, seg, id) ?: next
                    }
                    if (next === q) cur else cur.copy(quote = next)
                }
            }
        }
    }

    private fun applyLiveBinding(turn: ActiveTurn, live: LiveState) {
        if (live.turnId.isBlank()) return
        bindTurnIds(turn, live.userId, live.assistantId, live.assistantIds, live.memoryCount, live.turnId)
    }

    /** 通知栏只放得下几十个字，取正文尾巴，换行压成空格。 */
    private fun tailText(text: String, limit: Int = 40): String {
        val flat = text.replace(Regex("\\s+"), " ").trim()
        return if (flat.length <= limit) flat else "…" + flat.takeLast(limit)
    }

    /**
     * 排队中的表情包标记（`[sticker:心情:文件名]`），和网页端的 queuedStickers 一样：
     * 先收着，等正文出现句末标点/换行再插，避免把一句话从中间劈开。
     *
     * 存标记而不是图片地址，是为了让它**留在正文里**——这样渲染时还能统一往后挪
     * 到句子边界。之前它是作为独立块追加到消息末尾的，位置一旦定下就再也动不了，
     * 落在括号中间也只能认了。
     */
    private val queuedStickers = ArrayDeque<String>()

    /** 最后一段正文里 $$ 的数量是奇数，说明公式还没收尾。 */
    private fun mathStillOpen(): Boolean {
        val message = _state.value.messages.lastOrNull { it.role == Role.ASSISTANT } ?: return false
        val text = message.blocks.lastOrNull { it is Block.Text } as? Block.Text ?: return false
        return Regex("\\$\\$").findAll(text.markdown).count() % 2 == 1
    }

    private fun lastAssistantText(): String? {
        val message = _state.value.messages.lastOrNull { it.role == Role.ASSISTANT } ?: return null
        return (message.blocks.lastOrNull { it is Block.Text } as? Block.Text)?.markdown
    }

    /**
     * 把排队的表情包放出来。force=false 时只有正文刚好停在句子边界才插，
     * 判断规则和网页端 flushQueuedStickers 一致（句末标点 / 换行 / 没在代码块里）。
     */
    private fun flushStickers(force: Boolean = false) {
        if (queuedStickers.isEmpty()) return
        if (!force) {
            val text = lastAssistantText()
            if (text.isNullOrEmpty()) {
                // 回复一开头就是表情包：立刻显示，别让气泡空着
            } else {
                if (mathStillOpen()) return
                val fences = Regex("```").findAll(text).count()
                if (fences % 2 == 1) return
                if (!endsAtSentenceBoundary(text)) return
            }
        }
        if (force) {
            while (queuedStickers.isNotEmpty()) appendStickerMark(queuedStickers.removeFirst())
        } else {
            appendStickerMark(queuedStickers.removeFirst())
        }
    }

    /**
     * 把表情包标记接在正文末尾（和网页端的 `contentChunk('@@sticker:0@@')` 一个意思）。
     *
     * 接在正文里而不是新起一个块：渲染时会统一做一次 snapStickersToBoundaries，
     * 万一标记落在句子/括号中间，还能被挪到真正的句末去。
     */
    private fun appendStickerMark(mark: String) {
        if (mark.isBlank()) return
        updateLastAssistant { msg ->
            val blocks = settleThinking(msg.blocks).toMutableList()
            val last = blocks.lastOrNull()
            if (last is Block.Text) {
                blocks[blocks.size - 1] = last.copy(markdown = last.markdown + mark)
            } else {
                blocks.add(Block.Text(mark))
            }
            msg.copy(blocks = blocks)
        }
    }

    /**
     * 用户点了选择卡：把这张卡标记成已选，然后照常发一条「我选择：X」。
     * 服务端会接着原来的任务跑下一轮（网页端也是这么做的）。
     */
    fun pickAsk(messageId: Long, blockIndex: Int, option: String) {
        val text = option.trim()
        if (text.isEmpty()) return
        if (_state.value.busy) {
            _state.update { it.copy(toast = "请等当前回复结束后再回答") }
            return
        }
        val target = _state.value.messages.firstOrNull { it.id == messageId } ?: return
        val block = target.blocks.getOrNull(blockIndex) as? Block.Ask ?: return
        if (!block.interactive || block.chosen != null) return
        _state.update { current ->
            current.copy(
                messages = current.messages.map { message ->
                    if (message.id != messageId) {
                        message
                    } else {
                        message.copy(
                            blocks = message.blocks.mapIndexed { index, b ->
                                if (index == blockIndex && b is Block.Ask && b.chosen == null) {
                                    b.copy(chosen = text, interactive = false)
                                } else if (b is Block.Ask) {
                                    b.copy(interactive = false)
                                } else {
                                    b
                                }
                            },
                        )
                    }
                },
            )
        }
        // 保留输入框原草稿与引用；回答选择卡不带引用/附件
        send("我选择：$text", keepDraft = true, keepQuote = true, plain = true)
    }

    /** 把最新一条助手消息的「等待首 token」占位状态更新一下。 */
    private fun setWaiting(label: String) {
        val now = System.currentTimeMillis()
        updateLastAssistant { it.copy(waiting = true, waitingLabel = label, waitingSince = now) }
        ChatForeground.update(label)
    }

    private fun clearWaiting() {
        updateLastAssistant { it.copy(waiting = false) }
    }

    // ---------------- 事件归并 ----------------

    /** 记录分段标记：只有当前段里已经有可见正文时才生效，连续标记只算一次。 */
    private fun markSegmentBreak(turn: ActiveTurn) {
        val msg = _state.value.messages.lastOrNull { it.id == turn.assistantLocalId } ?: return
        val segs = visibleSegments(msg.blocks) ?: return
        if (turn.segment >= 0 && segs.contains(turn.segment)) {
            turn.splitPending = true
        }
    }

    /** 取消当前尚未完成的停止/插嘴意图（断流、报错、轮次不符等），解锁并保留草稿。 */
    private fun cancelInterruptIntent(turn: ActiveTurn, notice: String?) {
        val intent = turn.intent ?: return
        turn.intent = null
        intent.watchdog?.cancel()
        turn.locked = false
        if (intent.kind == InterruptKind.INTERJECT && intent.text.isNotEmpty() && notice != null) {
            addNotice(notice)
        }
        syncInterruptState()
    }

    private fun handle(event: ChatEvent) {
        val turn = activeTurn
        // 和网页端 handleEvent() 一样：除 sticker 外，任何事件都先撤掉「思考中」占位；
        // 表情包不算，因为模型常先甩一张图再去跑十几秒的工具。
        if (event !is ChatEvent.Sticker) clearWaiting()
        // 正文是攒着批量刷的（和网页端 RENDER_MIN_MS 一个意思），
        // 其它事件到来前先落盘，避免工具卡片/表情包插到文字前面
        if (event !is ChatEvent.Content) flushContent()

        when (event) {
            is ChatEvent.Thinking -> updateLastAssistant { msg ->
                val blocks = msg.blocks.toMutableList()
                val last = blocks.lastOrNull()
                if (last is Block.Thinking && !last.done) {
                    blocks[blocks.size - 1] = last.copy(text = last.text + event.text)
                } else {
                    blocks.add(Block.Thinking(event.text))
                }
                msg.copy(blocks = blocks)
            }

            is ChatEvent.Content -> {
                appendContentChunk(event.text)
            }

            is ChatEvent.MessageIds -> {
                if (turn != null && !turn.closed) {
                    bindTurnIds(
                        turn = turn,
                        userId = event.userId,
                        assistantId = event.assistantId,
                        assistantIds = event.assistantIds,
                        memoryCount = event.memoryCount,
                        eventTurnId = event.turnId,
                    )
                }
            }

            ChatEvent.AnswerBreak -> {
                if (turn != null && !turn.closed) markSegmentBreak(turn)
            }

            is ChatEvent.ToolPending -> setWaiting("正在准备 ${event.name}…")

            is ChatEvent.ToolStart -> {
                // 已有正文后再开始工具：下一次可见正文另起一段（含 delegate_fish / send_sticker）
                if (turn != null && !turn.closed) markSegmentBreak(turn)
                // send_sticker 不用画工具卡片：紧接着的 sticker 事件就是它的样子。
                // 网页端 handleEvent 里也有这一句，不然每条表情包会多一张空卡片。
                if (event.name == "send_sticker") return
                flushStickers(force = true)
                updateLastAssistant { msg ->
                    val blocks = settleThinking(msg.blocks).toMutableList()
                    blocks.add(Block.Tool(event.name, event.arguments, null, false))
                    msg.copy(blocks = blocks)
                }
                ChatForeground.update("正在运行 ${event.name}")
            }

            is ChatEvent.ToolEnd -> updateLastAssistant { msg ->
                val blocks = msg.blocks.toMutableList()
                // 同名工具一轮里可能调好几次：按出现顺序配对（先开始的先收尾），
                // 用「最后一张未完成」会让后一张把前一张顶掉，前一张永远停在「运行中…」
                val index = blocks.pendingToolIndex(event.name)
                if (index >= 0) {
                    val tool = blocks[index] as Block.Tool
                    blocks[index] = tool.copy(result = event.result, done = true)
                }
                // 工具跑完还要等模型下一轮，先挂个「正在思考…」，别让界面空着
                msg.copy(blocks = blocks, waiting = true, waitingLabel = "正在思考…", waitingSince = System.currentTimeMillis())
            }

            is ChatEvent.Sticker -> {
                // 文件名在这一刻就定死（随机挑的那张），刷新后还是同一张
                val file = stickerFilename(event.name, event.mood)
                if (file.isNotEmpty()) {
                    queuedStickers.addLast("[sticker:" + event.mood + ":" + file + "]")
                    // 正文还没开始（或刚好停在句子边界）就立刻显示
                    flushStickers()
                }
            }

            // 显式任务清单：整表替换本轮那张卡（不新增），并撤掉历史快照
            is ChatEvent.Shoal -> applyShoal(event)

            is ChatEvent.Todo -> applyTodo(event.items)

            is ChatEvent.AwaitUser -> updateLastAssistant { msg ->
                val blocks = settleThinking(msg.blocks).toMutableList()
                val seg = nextSegment(blocks)
                if (turn != null && !turn.closed) {
                    turn.segment = seg
                    turn.splitPending = false
                }
                blocks.add(
                    Block.Ask(
                        question = event.question.ifBlank { "要我怎么做？" },
                        options = event.options,
                        allowCustom = event.allowCustom,
                        interactive = true,
                        messageId = 0L,
                        segment = seg,
                    )
                )
                msg.copy(blocks = blocks)
            }

            is ChatEvent.Artifact -> {
                flushStickers(force = true)
                applyArtifact(event)
            }

            // 旧最终版让位：先撤旧卡，新卡紧跟其后的 artifact 事件补上。
            // 不弹提示、不报错——用户只会看到「同一道题的图换成了新的一版」。
            is ChatEvent.ArtifactSuperseded -> {
                _state.update { current ->
                    current.copy(
                        messages = removeArtifactCard(current.messages, event.id),
                        finalArtifacts = dropSupersededSlot(current.finalArtifacts, event.key, event.id),
                    )
                }
            }

            // 最终回答锚点：此刻最后一个正文块就是答案，收尾时把它留在执行过程组外。
            // 顺便把最终交付卡沉到气泡底部（v5）：锚点到达说明正文基本写完，
            // 画图那一刻插进来的卡片不能继续卡在正文中间。
            is ChatEvent.Answer -> updateLastAssistant { msg ->
                val index = msg.blocks.indexOfLast {
                    it is Block.Text && it.markdown.isNotBlank()
                }
                sinkDeliverableCards(msg.copy(answerIndex = index))
            }

            is ChatEvent.Cut -> {
                if (turn != null && !turn.closed) turn.streamError = true
                updateLastAssistant { msg ->
                    msg.copy(
                        outcome = TurnOutcome.INTERRUPTED,
                        blocks = msg.blocks + Block.Notice(
                            text = "回复被中断：${event.reason.ifEmpty { "网络中断" }}",
                            // 截断/断流都能靠「继续」接着讲，和网页端 noticeBubble(..., true) 一致
                            canContinue = true,
                        )
                    )
                }
            }

            is ChatEvent.Compressed -> updateLastAssistant { msg ->
                val before = event.beforeTokens / 1000
                val after = event.afterTokens / 1000
                msg.copy(
                    blocks = msg.blocks + Block.Notice(
                        "聊得太长啦，前面 ${event.dropped} 条旧记录被压成摘要（上下文 ${before}k → ${after}k）"
                    )
                )
            }

            // 限速排队 / 工具熔断 / 工具组被关掉：网页端会画一条灰色提示，App 以前直接丢了
            is ChatEvent.Notice -> updateLastAssistant { msg ->
                msg.copy(blocks = msg.blocks + Block.Notice(event.text))
            }

            is ChatEvent.Done -> event.context?.let { usage ->
                _state.update { it.copy(context = usage) }
            }

            is ChatEvent.Stopped -> {
                val t = turn ?: return
                if (t.closed) return
                // 只认属于本轮的回执（编号不符的迟到帧忽略）
                if (t.turnId.isNotEmpty() && !stoppedMatchesTurn(event, t.turnId)) return
                t.stopped = event
                if (!t.stoppedNoticeShown) {
                    t.stoppedNoticeShown = true
                    val text = if (event.saved) "已停止" else "已停止，但未确认完整保存"
                    t.tailNotices.add(text)
                    addNotice(text)
                }
                if (!event.saved) t.needsReconcile = true
                syncInterruptState()
            }

            is ChatEvent.Error -> {
                if (turn != null && !turn.closed) {
                    turn.streamError = true
                    cancelInterruptIntent(turn, "补充未发送，已保留草稿。")
                }
                updateLastAssistant { msg ->
                    msg.copy(
                        // 出错的回合，执行过程保持展开，方便看卡在哪一步
                        outcome = TurnOutcome.FAILED,
                        blocks = msg.blocks + Block.Notice(
                            text = "喵呜…出错了：${event.message}",
                            isError = true,
                            // 报错后大多能靠「继续」重试一次，网页端 errorBubble(turn, msg, true)
                            canContinue = true,
                        )
                    )
                }
            }

            is ChatEvent.Unknown -> Unit
        }
    }

    /**
     * 从后台切回前台：先看本地这条流还活着没，再探一次活。
     *
     * 手机切走几分钟，进程会被系统冻结、网络会换、NAT 会把空闲连接悄悄回收——
     * socket 那头早断了，这边的阻塞读却要等切回前台才抛异常。等它自己抛，用户看到的
     * 就是一句「超时」，而服务器上任务其实还在跑。所以这里按「多久没收到字节」主动判断：
     * 一旦半死就掐掉本地连接，让它的 catch 走统一接管流程，接回服务器上那一轮。
     */
    fun onAppResume() {
        ChatForeground.inForeground = true
        foreground = true
        if (_state.value.account == null) return
        startQueuePolling()
        // 退后台时隐藏了记忆来源面板：回前台重新请求（不保留旧内容）
        val pendingTrace = hiddenTrace
        hiddenTrace = null
        if (pendingTrace != null && _state.value.trace == null) {
            openTrace(pendingTrace.first, pendingTrace.second)
        }

        val sessionId = _state.value.currentSessionId
        val turn = activeTurn
        if (_state.value.busy) {
            // 本地流半死（心跳断超过半分钟）就掐掉本地连接，让它走统一接管流程；否则继续等
            if (turn != null && turn.turnId.isNotEmpty() && sessionId != null &&
                streamLooksDead(System.currentTimeMillis(), lastReadAt)
            ) {
                api.cancelChat()
            }
            refreshQueue()
            return
        }
        viewModelScope.launch {
            val epoch = sessionEpoch
            // 回前台刷一次用户信息：刷新邮箱列表，也顺便发现「密码被邮件重置后旧登录态失效」
            runCatching { api.me() }.onSuccess { info ->
                if (epoch == sessionEpoch) {
                    _state.update { it.copy(account = info.account, accountSessions = info.sessions) }
                }
            }
            if (epoch != sessionEpoch) return@launch
            refreshQueue()
            // 切回来先看看服务器上是不是还挂着一轮（App 被杀掉、或者流断在别处时）
            runCatching { reattachIfRunning(reloadIfCutOff = true) }
            if (epoch != sessionEpoch) return@launch
            val ok = api.ping()
            if (epoch != sessionEpoch) return@launch
            if (!ok) {
                _state.update { it.copy(toast = "连不上服务器，检查一下网络或服务器地址") }
            }
        }
    }

    /** 切到后台：停止队列轮询、隐藏记忆来源内容；跑完要不要弹「回复完成了」看这个标记。 */
    fun onAppBackground() {
        ChatForeground.inForeground = false
        foreground = false
        stopQueuePolling()
        _state.value.trace?.let { trace ->
            hiddenTrace = trace.messageId to trace.total
            traceSeq += 1
            _state.update { it.copy(trace = null) }
        }
    }

    /**
     * 服务器上这个会话还在跑的话，把画面接回去。
     *
     * [onlyRunning] 为真时只接仍在运行的轮次（对账后调用，不重放刚结束留在缓冲里的整轮）。
     * [reloadIfCutOff]：服务器已经不在跑、但本地还留着半截/报错气泡时，重拉历史补全。
     */
    private suspend fun reattachIfRunning(
        reloadIfCutOff: Boolean = true,
        onlyRunning: Boolean = false,
    ): Boolean {
        val sessionId = _state.value.currentSessionId ?: return false
        val epoch = sessionEpoch
        if (_state.value.locatingMessageId > 0L) return false
        val live = runCatching { api.liveState(sessionId) }.getOrNull() ?: return false
        if (epoch != sessionEpoch || _state.value.currentSessionId != sessionId) return false
        if (activeTurn != null && !activeTurn!!.closed) return false
        if (live.running) {
            attachLive(sessionId, live)
            return true
        }
        if (!onlyRunning && live.chunks > 0) {
            attachLive(sessionId, live)
            return true
        }
        if (live.turnId.isNotBlank() && liveNeedsReconcile(sessionId, live)) {
            reconcileHistory(sessionId, thenReattach = false)
            return true
        }
        if (!reloadIfCutOff) return false
        // 断线期间这一轮已经跑完了：本地还停在「断在半路了」的红字上，重拉历史补上结果
        val last = _state.value.messages.lastOrNull()
        return if (last != null && last.role == Role.ASSISTANT && isCutOff(last)) {
            reconcileHistory(sessionId, thenReattach = false)
            true
        } else {
            false
        }
    }

    /** 本地列表里是否已经有服务端这个轮次的完整落库结果。 */
    private fun liveNeedsReconcile(sessionId: String, live: LiveState): Boolean {
        if (live.turnId.isBlank()) return false
        val msgs = _state.value.messages
        if (msgs.isEmpty()) return true
        val bound = msgs.any { msg ->
            msg.role == Role.ASSISTANT && msg.turnId == live.turnId && !isCutOff(msg) &&
                msg.blocks.any { b ->
                    (b is Block.Text && b.messageId > 0L) || (b is Block.Ask && b.messageId > 0L)
                }
        }
        return !bound
    }

    /**
     * 断流后试着接回服务器上的那一轮：还在跑/缓冲还在就续读同一轮（或从 0 重放），
     * 缓冲过期就重拉历史补齐。只查不到 live 才交给报错逻辑。
     */
    private suspend fun takeOverStream(sessionId: String, epoch: Int, turn: ActiveTurn): TakeOverResult {
        repeat(TAKEOVER_ATTEMPTS) { attempt ->
            if (epoch != sessionEpoch) return TakeOverResult.UNKNOWN
            val live = runCatching { api.liveState(sessionId) }.getOrNull()
            if (epoch != sessionEpoch) return TakeOverResult.UNKNOWN
            if (live != null) {
                if (live.running || live.chunks > 0) {
                    if (live.turnId.isNotBlank() && turn.turnId.isNotBlank() && live.turnId != turn.turnId) {
                        // 已经换到新轮：关掉旧轮，重新对账后从 0 接新轮
                        abandonTurnForReconcile(turn)
                        reconcileHistory(sessionId, thenReattach = true)
                        return TakeOverResult.ATTACHED
                    }
                    attachLive(sessionId, live, reuse = turn)
                    return TakeOverResult.ATTACHED
                }
                // 服务端没有保留这一轮了：重拉历史，拿落库结果补上
                abandonTurnForReconcile(turn)
                return when (reloadHistory(sessionId)) {
                    ReloadResult.REPLACED -> TakeOverResult.ATTACHED
                    // 服务器上没有这一轮：请求根本没送到（比如刚发出去就断网）
                    ReloadResult.NO_MATCH -> TakeOverResult.NEVER_ARRIVED
                    ReloadResult.FAILED -> TakeOverResult.UNKNOWN
                }
            }
            if (attempt < TAKEOVER_ATTEMPTS - 1) {
                // 先让界面说清楚在干什么：用户看到的是「正在接回」，而不是一条红字
                setWaiting("连接断了，正在接回…")
                delay(TAKEOVER_DELAY_MS * (attempt + 1))
            }
        }
        return TakeOverResult.UNKNOWN
    }

    /** 放弃当前轮（交给对账/新轮接管），清掉它的意图与界面锁定。 */
    private fun abandonTurnForReconcile(turn: ActiveTurn) {
        turn.intent?.watchdog?.cancel()
        turn.intent = null
        turn.closed = true
        turn.stopping = false
        turn.locked = false
        if (activeTurn === turn) activeTurn = null
        ChatForeground.turnId = ""
        _state.update {
            it.copy(
                busy = false,
                turnReady = false,
                interruptLocked = false,
                stoppingLabel = false,
            )
        }
    }

    /**
     * 把画面接回服务器上的这一轮（运行中或刚结束仍在缓冲期）。
     *
     * - 同一轮（已有本地进度）从 `lastEventId + 1` 续读；没有进度从 0 重放并清空临时内容；
     * - 新轮单独建气泡，从 0 接流；重放前先移除确认属于本轮、已部分保存的助手气泡；
     * - 历史缺本轮用户消息或 `user_id` 暂为 null 时，先再拉一次最新历史。
     */
    private fun attachLive(sessionId: String, live: LiveState, reuse: ActiveTurn? = null) {
        if (attaching) return
        val epoch = sessionEpoch
        if (epoch != sessionEpoch || _state.value.currentSessionId != sessionId) return
        if (_state.value.locatingMessageId > 0L) return
        attaching = true
        ChatForeground.start(DeckApp.instance, sessionId)
        sendJob = viewModelScope.launch {
            var owned = true
            var turnRef: ActiveTurn? = null
            try {
                var currentLive = live
                // 新轮正在运行但历史里缺本轮用户消息 / user_id 暂为 null：先再拉一次最新历史
                if (currentLive.running && currentLive.turnId.isNotBlank() && needsHistoryBeforeAttach(sessionId, currentLive, reuse)) {
                    val page = runCatching {
                        api.history(sessionId, limit = HISTORY_PAGE, withContext = false, wholeTurns = true)
                    }.getOrNull()
                    if (epoch != sessionEpoch || _state.value.currentSessionId != sessionId) return@launch
                    if (page != null && activeTurn == null) applyQuietHistory(sessionId, page)
                    val fresh = runCatching { api.liveState(sessionId) }.getOrNull()
                    if (epoch != sessionEpoch || _state.value.currentSessionId != sessionId) return@launch
                    if (fresh != null) currentLive = fresh
                    if (!currentLive.running && currentLive.chunks == 0) {
                        owned = false
                        attaching = false
                        reconcileHistory(sessionId, thenReattach = true)
                        return@launch
                    }
                }

                val existing = when {
                    reuse != null && !reuse.closed && reuse.sessionId == sessionId &&
                        reuse.turnId == currentLive.turnId -> reuse
                    activeTurn != null && !activeTurn!!.closed &&
                        activeTurn!!.sessionId == sessionId && activeTurn!!.turnId == currentLive.turnId -> activeTurn!!
                    else -> null
                }
                val turn: ActiveTurn
                var since: Int
                if (existing != null) {
                    turn = existing
                    if (turn.turnId.isBlank() && currentLive.turnId.isNotBlank()) turn.turnId = currentLive.turnId
                    since = resumeSince(turn.lastEventId.get())
                    if (since == 0) resetTurnContent(turn)
                } else {
                    activeTurn?.let { old -> if (!old.closed) abandonTurnForReconcile(old) }
                    turn = ActiveTurn(sessionId, epoch)
                    turn.turnId = currentLive.turnId
                    since = 0
                    prepareBubbleForLive(sessionId, currentLive, turn)
                    activeTurn = turn
                }
                turnRef = turn
                turn.stopped = null
                turn.doneSeen = false
                turn.streamError = false
                turn.splitPending = false
                turn.stopping = currentLive.cancelled && currentLive.running
                turn.locked = false
                if (currentLive.turnId.isNotBlank()) ChatForeground.turnId = currentLive.turnId
                stopping = false
                ChatForeground.userStopped = false
                _state.update {
                    it.copy(
                        busy = true,
                        turnReady = turn.turnId.isNotBlank(),
                        interruptLocked = false,
                        stoppingLabel = turn.stopping,
                    )
                }
                syncInterruptState()
                if (since > 0) applyLiveBinding(turn, currentLive)
                val expectedTurn = currentLive.turnId
                val baseLive = currentLive
                var retries = 0
                while (true) {
                    if (epoch != sessionEpoch || activeTurn !== turn || turn.closed) return@launch
                    val from = if (retries == 0) since else resumeSince(turn.lastEventId.get())
                    lastReadAt = System.currentTimeMillis()
                    var failure: Exception? = null
                    try {
                        api.streamLive(
                            sessionId = sessionId,
                            since = from,
                            expectedTurnId = expectedTurn,
                            onEvent = { event ->
                                if (epoch == sessionEpoch && activeTurn === turn) handle(event)
                            },
                            onEventId = { id ->
                                if (epoch == sessionEpoch && activeTurn === turn) {
                                    val prev = turn.lastEventId.get()
                                    if (id > prev) turn.lastEventId.set(id)
                                }
                            },
                            onDone = {
                                if (epoch == sessionEpoch && activeTurn === turn) turn.doneSeen = true
                            },
                            onTick = { lastReadAt = System.currentTimeMillis() },
                        )
                    } catch (cancel: CancellationException) {
                        throw cancel
                    } catch (error: Exception) {
                        failure = error
                    }
                    if (epoch != sessionEpoch || activeTurn !== turn) return@launch
                    if (failure == null) {
                        // 事件里一直没带编号：用 live 的编号补一次
                        if (turn.assistantServerId <= 0L) applyLiveBinding(turn, baseLive)
                        if (!turn.doneSeen) {
                            // 缺少 [DONE]：取消自动补充，按未确认保存处理
                            cancelInterruptIntent(turn, "补充未发送，已保留草稿。")
                            turn.streamError = true
                            turn.needsReconcile = true
                        }
                        finishActiveTurn(turn, sessionId, null)
                        return@launch
                    }
                    val e = failure
                    val code = (e as? DeckException)?.code ?: 0
                    if (e is TurnMismatchException || code == 404 || code == 409) {
                        // 换轮 / 续流失效：取消自动补充，重新核对历史；有新轮再另起气泡接流
                        cancelInterruptIntent(turn, "补充未发送，已保留草稿。")
                        abandonTurnForReconcile(turn)
                        owned = false
                        attaching = false
                        reconcileHistory(sessionId, thenReattach = true)
                        return@launch
                    }
                    if (isRecoverableDrop(e) && retries < MAX_REATTACH) {
                        retries++
                        cancelInterruptIntent(turn, "补充未发送，已保留草稿。")
                        delay(REATTACH_DELAY_MS * retries)
                        if (epoch != sessionEpoch || activeTurn !== turn) return@launch
                        val fresh = runCatching { api.liveState(sessionId) }.getOrNull()
                        if (epoch != sessionEpoch) return@launch
                        if (fresh == null) continue
                        if (fresh.running && fresh.turnId == expectedTurn) {
                            if (fresh.cancelled && !turn.stopping) {
                                turn.stopping = true
                                syncInterruptState()
                            }
                            continue
                        }
                        // 轮次已变或已结束：交给对账与新轮接管
                        abandonTurnForReconcile(turn)
                        owned = false
                        attaching = false
                        reconcileHistory(sessionId, thenReattach = true)
                        return@launch
                    }
                    // 彻底失败
                    cancelInterruptIntent(turn, "补充未发送，已保留草稿。")
                    turn.streamError = true
                    turn.needsReconcile = true
                    val reason = if (e is DeckException) {
                        e.message ?: "请求失败"
                    } else {
                        "接回后台的回复失败：${e.message ?: "网络波动"}"
                    }
                    handle(ChatEvent.Error(reason))
                    finishActiveTurn(turn, sessionId, e)
                    return@launch
                }
            } finally {
                if (owned) {
                    attaching = false
                    val turn = turnRef
                    if (epoch == sessionEpoch && turn != null && activeTurn === turn &&
                        !turn.finished.get() && !turn.closed
                    ) {
                        finishActiveTurn(turn, sessionId, null)
                    }
                }
            }
        }
    }

    /** 接流前是否需要再拉一次历史：新轮运行、历史缺本轮用户消息或 user_id 暂为 null。 */
    private fun needsHistoryBeforeAttach(sessionId: String, live: LiveState, reuse: ActiveTurn?): Boolean {
        if (reuse != null && !reuse.closed && reuse.sessionId == sessionId && reuse.turnId == live.turnId) return false
        val cur = activeTurn
        if (cur != null && !cur.closed && cur.sessionId == sessionId && cur.turnId == live.turnId) return false
        if (live.turnId.isBlank() || !live.running) return false
        if (live.userId == null) return true
        return _state.value.messages.none { it.role == Role.USER && it.serverId == live.userId }
    }

    /** 悄悄用最新历史换掉列表（接流前的补拉；不改变忙碌/定位状态）。 */
    private fun applyQuietHistory(sessionId: String, page: HistoryPage) {
        if (_state.value.currentSessionId != sessionId) return
        val loaded = parseHistory(page)
        syncNextId(loaded)
        lastHistory = page.history
        _state.update { state ->
            if (state.currentSessionId != sessionId) state
            else state.copy(
                messages = loaded,
                context = if (page.context.known) page.context else state.context,
                hasMoreHistory = page.hasMore && page.oldestId > 0L,
                oldestHistoryId = page.oldestId,
                hasNewerHistory = page.hasNewer,
                newestHistoryId = page.newestId,
            )
        }
        saveCache()
    }

    /** 清空本轮气泡里的临时内容，准备从 0 重放。 */
    private fun resetTurnContent(turn: ActiveTurn) {
        turn.segment = -1
        turn.splitPending = false
        turn.stopped = null
        turn.stoppedNoticeShown = false
        turn.doneSeen = false
        turn.streamError = false
        turn.assistantServerId = 0L
        turn.lastEventId.set(-1)
        updateMessage(turn.assistantLocalId) { msg ->
            msg.copy(
                blocks = emptyList(),
                streaming = true,
                waiting = true,
                waitingLabel = "正在接回后台的回复…",
                waitingSince = System.currentTimeMillis(),
                outcome = TurnOutcome.RUNNING,
                memoryCount = 0,
                memoryMessageId = 0L,
            )
        }
    }

    /**
     * 为新接的一轮准备气泡：移除确认属于本轮、已部分保存的助手气泡（重放会按编号和轮次重建），
     * 绑定或补建本轮用户气泡，再在原位放一张新的助手气泡。
     */
    private fun prepareBubbleForLive(sessionId: String, live: LiveState, turn: ActiveTurn) {
        val now = System.currentTimeMillis()
        val assistantId = nextId++
        val uidCandidate = nextId++
        var userLocal = -1L
        var userServer = live.userId ?: -1L
        _state.update { current ->
            val list = current.messages.toMutableList()
            val hadTurnAssistant = if (live.turnId.isNotBlank()) {
                list.removeAll { it.role == Role.ASSISTANT && it.turnId == live.turnId }
            } else false
            if (!hadTurnAssistant) {
                val last = list.lastOrNull()
                if (last != null && last.role == Role.ASSISTANT && last.turnId.isEmpty() && isCutOff(last)) {
                    list.removeAt(list.size - 1)
                }
            }
            // 旧的待回答问题不再可点
            for (i in list.indices) {
                val m = list[i]
                if (m.blocks.any { it is Block.Ask && it.interactive }) {
                    list[i] = m.copy(blocks = m.blocks.map { b ->
                        if (b is Block.Ask && b.interactive) b.copy(interactive = false) else b
                    })
                }
            }
            // 找本轮用户消息：先按 serverId，再退回最后一条用户消息
            var userIndex = if (userServer > 0L) {
                list.indexOfFirst { it.role == Role.USER && it.serverId == userServer }
            } else -1
            if (userIndex < 0 && userServer <= 0L) {
                val lastUser = list.indexOfLast { it.role == Role.USER }
                if (lastUser >= 0 && list.drop(lastUser + 1).none { it.role == Role.ASSISTANT }) {
                    userIndex = lastUser
                }
            }
            if (userIndex >= 0) {
                val u = list[userIndex]
                userLocal = u.id
                if (userServer > 0L && u.serverId != userServer) {
                    list[userIndex] = u.copy(serverId = userServer)
                } else if (u.serverId > 0L) {
                    userServer = u.serverId
                }
            } else if (live.message.isNotBlank()) {
                userLocal = uidCandidate
                userServer = if (userServer > 0L) userServer else -1L
                list.add(
                    UiMessage(
                        id = uidCandidate,
                        role = Role.USER,
                        blocks = listOf(Block.Text(live.message)),
                        serverId = if (userServer > 0L) userServer else 0L,
                        reply = live.reply,
                    )
                )
            }
            list.add(
                UiMessage(
                    id = assistantId,
                    role = Role.ASSISTANT,
                    streaming = true,
                    startedAt = now,
                    waiting = true,
                    waitingLabel = if (live.cancelled) "正在停止…" else "正在接回后台的回复…",
                    waitingSince = now,
                    turnId = live.turnId,
                )
            )
            current.copy(messages = list, busy = true)
        }
        turn.assistantLocalId = assistantId
        turn.userLocalId = userLocal
        turn.userServerId = if (userServer > 0L) userServer else -1L
        syncNextId(_state.value.messages)
    }

    /**
     * 用服务端落库的历史补齐/校准当前会话（一轮结束、断线、回前台、定位失败等）。
     *
     * 正在运行/流式接收中只记下待对账，不覆盖界面；定位旧消息期间不动列表。
     */
    private suspend fun reconcileHistory(
        sessionId: String,
        thenReattach: Boolean = true,
        keepNotices: List<String> = emptyList(),
        preserveTurnId: String = "",
    ) {
        if (sessionEpoch < 0) return
        val epoch = sessionEpoch
        if (_state.value.currentSessionId != sessionId) return
        val cur = activeTurn
        if (cur != null && !cur.closed) {
            cur.needsReconcile = true
            return
        }
        if (_state.value.locatingMessageId > 0L) return
        val page = runCatching {
            api.history(sessionId, limit = HISTORY_PAGE, withContext = false, wholeTurns = true)
        }.getOrNull() ?: return
        if (epoch != sessionEpoch || _state.value.currentSessionId != sessionId) return
        val running = activeTurn
        if (running != null && !running.closed) {
            running.needsReconcile = true
            return
        }
        if (_state.value.locatingMessageId > 0L) return
        val loaded = parseHistory(page)
        val merged = if (preserveTurnId.isNotBlank()) {
            preserveStoppedBubble(loaded, keepNotices, preserveTurnId)
        } else {
            withTailNotices(loaded, keepNotices)
        }
        syncNextId(merged)
        lastHistory = page.history
        _state.update { state ->
            if (state.currentSessionId != sessionId) state
            else state.copy(
                messages = merged,
                context = if (page.context.known) page.context else state.context,
                hasMoreHistory = page.hasMore && page.oldestId > 0L,
                oldestHistoryId = page.oldestId,
                hasNewerHistory = page.hasNewer,
                newestHistoryId = page.newestId,
                loadingOlder = false,
                loadingNewer = false,
                olderError = null,
                busy = false,
                turnReady = false,
                interruptLocked = false,
                stoppingLabel = false,
            )
        }
        saveCache()
        if (thenReattach && epoch == sessionEpoch && _state.value.currentSessionId == sessionId) {
            runCatching { reattachIfRunning(reloadIfCutOff = false, onlyRunning = true) }
        }
    }

    /** 历史重拉后把本轮本地提示补回最后一条助手消息（避免刚显示的「已停止」被刷掉）。 */
    private fun withTailNotices(messages: List<UiMessage>, notices: List<String>): List<UiMessage> {
        val extra = notices.map { it.trim() }.filter { it.isNotEmpty() }.distinct()
        if (extra.isEmpty()) return messages
        val last = messages.lastOrNull()
        if (last != null && last.role == Role.ASSISTANT) {
            val existing = last.blocks.filterIsInstance<Block.Notice>().map { it.text }.toSet()
            val add = extra.filterNot { it in existing }
            if (add.isEmpty()) return messages
            return messages.dropLast(1) + last.copy(blocks = last.blocks + add.map { Block.Notice(it) })
        }
        // 首字前就停下的轮次历史里只有提问：只挂一条提示气泡，不补造正文
        return messages + UiMessage(
            id = messages.maxOfOrNull { it.id }?.plus(1L) ?: 1L,
            role = Role.ASSISTANT,
            blocks = extra.map { Block.Notice(it) },
            outcome = TurnOutcome.INTERRUPTED,
        )
    }

    /**
     * 停止后的核对：历史里属于本轮的半句只用来补编号与记忆数，
     * 本地气泡保留（含未回执的工具卡与「已停止」提示），避免一刷新就把半句/工具卡刷没。
     */
    private fun preserveStoppedBubble(
        loaded: List<UiMessage>,
        notices: List<String>,
        turnId: String,
    ): List<UiMessage> {
        val live = _state.value.messages.lastOrNull { it.role == Role.ASSISTANT && it.turnId == turnId }
            ?: return withTailNotices(loaded, notices)
        val last = loaded.lastOrNull()
        val histSame = last != null && last.role == Role.ASSISTANT && last.turnId == turnId
        if (last != null && last.role == Role.ASSISTANT && !histSame) {
            // 历史末尾不是本轮（极少见）：不保留旧气泡，免得错序或重复
            return withTailNotices(loaded, notices)
        }
        val prefix = if (histSame) loaded.dropLast(1) else loaded
        val histBubble = if (histSame) last else null
        val mergedBubble = mergeStoppedBubble(live, histBubble, notices)
            .let { it.copy(id = (prefix.maxOfOrNull { m -> m.id } ?: 0L) + 1L) }
        return prefix + mergedBubble
    }

    /** 把历史里本轮的段编号/记忆数补到本地被停止的气泡上，并补回本地提示。 */
    private fun mergeStoppedBubble(live: UiMessage, hist: UiMessage?, notices: List<String>): UiMessage {
        val histIds: Map<Int, Long> = buildMap {
            hist?.blocks?.forEach { block ->
                val seg = when (block) {
                    is Block.Text -> block.segment
                    is Block.Ask -> block.segment
                    else -> -1
                }
                val id = when (block) {
                    is Block.Text -> block.messageId
                    is Block.Ask -> block.messageId
                    else -> 0L
                }
                if (seg >= 0 && id > 0L && (block !is Block.Text || hasVisibleText(block.markdown))) {
                    put(seg, id)
                }
            }
        }
        var blocks = live.blocks
        if (histIds.isNotEmpty()) {
            blocks = blocks.map { block ->
                when (block) {
                    is Block.Text -> histIds[block.segment]?.let { block.copy(messageId = it) } ?: block
                    is Block.Ask -> histIds[block.segment]?.let { block.copy(messageId = it) } ?: block
                    else -> block
                }
            }
        }
        val existing = blocks.filterIsInstance<Block.Notice>().map { it.text }.toSet()
        val extra = notices.map { it.trim() }.filter { it.isNotEmpty() && it !in existing }.distinct()
        val serverId = hist?.serverId?.takeIf { it > 0L } ?: live.serverId
        val memoryCount = hist?.memoryCount ?: live.memoryCount
        val memoryMessageId = when {
            memoryCount <= 0 -> 0L
            hist != null && hist.memoryMessageId > 0L -> hist.memoryMessageId
            serverId > 0L -> serverId
            else -> live.memoryMessageId
        }
        return live.copy(
            blocks = blocks + extra.map { Block.Notice(it) },
            serverId = serverId,
            turnId = live.turnId.ifBlank { hist?.turnId.orEmpty() },
            memoryCount = memoryCount,
            memoryMessageId = memoryMessageId,
        )
    }

    /**
     * 队列/其它端看到的运行轮次：与本地不一致时按轮次换流/接流。
     * 本地已有流在跑同一轮就直接复用；本地还在等响应头也不抢。
     */
    private fun followRunningTurn(sessionId: String, runningTurnId: String) {
        if (runningTurnId.isBlank()) return
        val cur = _state.value
        if (cur.currentSessionId != sessionId) return
        if (cur.locatingMessageId > 0L) return
        val local = activeTurn
        if (local != null && !local.closed && local.sessionId == sessionId) {
            if (local.turnId == runningTurnId) return
            if (local.turnId.isEmpty()) return
            if (local.turnId != runningTurnId) {
                // 同一会话已经换到下一轮：断开旧流本地读取，留给接管流程对账并接新轮
                if (!attaching) api.cancelChat()
            }
            return
        }
        if (attaching) return
        viewModelScope.launch {
            val epoch = sessionEpoch
            val live = runCatching { api.liveState(sessionId) }.getOrNull() ?: return@launch
            if (epoch != sessionEpoch || _state.value.currentSessionId != sessionId) return@launch
            if (_state.value.locatingMessageId > 0L) return@launch
            val nowTurn = activeTurn
            if (nowTurn != null && !nowTurn.closed) return@launch
            if (live.running && live.turnId.isNotBlank()) {
                attachLive(sessionId, live)
            } else if (live.turnId.isNotBlank()) {
                // 队列说在跑，但 live 已经结束：可能刚跑完，核对历史补齐
                reconcileHistory(sessionId, thenReattach = true)
            }
        }
    }

    /**
     * 用服务端落库的历史悄悄换掉本地这份（断线期间这一轮已经跑完时用）。
     *
     * 换之前确认历史里真有这一轮：拿本地最后一句提问去对历史里最后一句提问；
     * 对不上说明消息压根没送到服务器，不能把用户刚发的那句话弄丢。
     */
    private suspend fun reloadHistory(sessionId: String): ReloadResult {
        val epoch = sessionEpoch
        val localPrompt = _state.value.messages.lastOrNull { it.role == Role.USER }?.promptText()
        val page = runCatching {
            api.history(sessionId, limit = HISTORY_PAGE, withContext = false, wholeTurns = true)
        }.getOrNull() ?: return ReloadResult.FAILED
        if (epoch != sessionEpoch) return ReloadResult.FAILED
        if (_state.value.currentSessionId != sessionId) return ReloadResult.FAILED
        val loaded = parseHistory(page)
        if (loaded.isEmpty()) return ReloadResult.FAILED
        // 历史最后必须是助手回复（含 await_user 的可见问题），否则这一轮根本没落库
        if (loaded.lastOrNull()?.role != Role.ASSISTANT) return ReloadResult.NO_MATCH
        val serverPrompt = loaded.lastOrNull { it.role == Role.USER }?.promptText()
        if (localPrompt.isNullOrBlank() || localPrompt != serverPrompt) return ReloadResult.NO_MATCH
        syncNextId(loaded)
        lastHistory = page.history
        _state.update {
            if (it.currentSessionId != sessionId) it
            else it.copy(
                messages = loaded,
                context = if (page.context.known) page.context else it.context,
                currentSessionId = sessionId,
                hasMoreHistory = page.hasMore && page.oldestId > 0L,
                oldestHistoryId = page.oldestId,
                hasNewerHistory = page.hasNewer,
                newestHistoryId = page.newestId,
                busy = false,
                turnReady = false,
                interruptLocked = false,
                stoppingLabel = false,
            )
        }
        saveCache()
        return ReloadResult.REPLACED
    }

    /** 一条消息里正文部分，用来跟历史比对是不是同一次提问。 */
    private fun UiMessage.promptText(): String = blocks
        .filterIsInstance<Block.Text>()
        .joinToString("\n") { it.markdown }
        .trim()

    /** 这条助手消息是不是「没说完就断了」——只有这种才该被重放顶掉。 */
    private fun isCutOff(message: UiMessage): Boolean {
        if (message.streaming) return true
        val last = message.blocks.lastOrNull() as? Block.Notice ?: return false
        return last.isError || last.canContinue
    }

    /** 点了提示条下面的「继续」：照常发一条纯文字「继续」，不带引用/附件，也不清另写的草稿。 */
    fun continueGeneration() {
        if (_state.value.busy) return
        send("继续", keepDraft = true, plain = true)
    }

    /** 只对指定本地 id 的消息做变换（收尾/编号绑定都只动本轮气泡，不误伤上一轮）。 */
    private fun updateMessage(localId: Long, transform: (UiMessage) -> UiMessage) {
        if (localId <= 0L) return
        _state.update { current ->
            val list = current.messages.toMutableList()
            val index = list.indexOfFirst { it.id == localId }
            if (index < 0) return@update current
            list[index] = transform(list[index])
            current.copy(messages = list)
        }
    }

    /** 收尾本轮界面：落盘正文/表情，把未收尾的思考/工具标结束，停掉加载动画。 */
    private fun settleTurnUi(assistantId: Long, outcome: TurnOutcome) {
        flushContent()
        flushStickers(force = true)
        updateMessage(assistantId) { msg ->
            sinkDeliverableCards(
                msg.copy(
                    blocks = settleBlocks(msg.blocks),
                    streaming = false,
                    waiting = false,
                    outcome = outcome,
                )
            )
        }
    }

    /** 结束本轮状态：解除忙碌/按钮状态，收掉前台服务，刷新上下文与会话列表。 */
    private fun endTurnUi(sessionId: String) {
        _state.update {
            it.copy(
                busy = false,
                turnReady = false,
                interruptLocked = false,
                stoppingLabel = false,
            )
        }
        ChatForeground.finished(DeckApp.instance, lastAssistantText().orEmpty())
        val epoch = sessionEpoch
        viewModelScope.launch {
            runCatching { api.contextUsage(sessionId) }.onSuccess { usage ->
                if (epoch == sessionEpoch) _state.update { it.copy(context = usage) }
            }
            runCatching { api.sessions() }.onSuccess { list ->
                if (epoch == sessionEpoch) _state.update { it.copy(sessions = list) }
            }
        }
    }

    private fun settleThinking(blocks: List<Block>): List<Block> =
        blocks.map { if (it is Block.Thinking && !it.done) it.copy(done = true) else it }

    /**
     * 回合收尾：思考当「已深度思考」，工具当「结束」。
     * 工具的 result 可能为空（断线没等到回执），界面上会显示「已中断」。
     */
    private fun settleBlocks(blocks: List<Block>): List<Block> = blocks.map {
        when {
            it is Block.Thinking && !it.done -> it.copy(done = true)
            it is Block.Tool && !it.done -> it.copy(done = true)
            else -> it
        }
    }

    /**
     * 历史快照：把一个会话最新的清单挂到最后一条助手消息上。
     *
     * 只在「屏幕上还没有实时清单」时才补——两边都画就是上下各一张卡，
     * 用户会以为有两件事在做。
     */
    private fun applyHistoryTodo(sessionId: String, items: List<TodoItem>) {
        if (items.isEmpty()) return
        _state.update { current ->
            if (current.currentSessionId != sessionId) return@update current
            // 已经有实时卡（这一轮正在跑）：历史卡不要插进来，交给实时事件更新
            val hasLive = current.messages.any { it.todo.isNotEmpty() && !it.todoSnapshot }
            if (hasLive) return@update current
            val index = current.messages.indexOfLast { it.role == Role.ASSISTANT && it.blocks.isNotEmpty() }
            if (index < 0) return@update current
            val list = current.messages.toMutableList()
            // 展开状态交给卡片自己判断（快照卡按「还有没有没做完的」算作进行中），
            // 这样和网页端 loadTodoSnapshot 的 state 选择完全一致
            list[index] = list[index].copy(todo = items, todoSnapshot = true)
            current.copy(messages = list)
        }
    }

    /**
     * 实时清单：整表替换最后一条助手消息上的卡。
     *
     * 一轮里 `todo_write` 会调很多次，服务端每次发的都是完整列表——所以这里永远是
     * 「替换」，绝不新增块或新消息，否则一轮下来会竖着长出一串卡。
     * 顺手把历史快照卡撤掉：实时数据比它新，两张并存就是重复。
     */
    /**
     * 小鱼协作批次：按 session + batch 去重，同一批只挂一张卡。
     *
     * 开始事件可早于第一条任务入库（卡片自己会稍后重查）；结束事件只把 `finished` 置真，
     * 由卡片再刷新一次。重连重放同批事件不会多出第二张卡。切换会话 / 换账号时消息列表
     * 本身会被清掉，卡片跟着销毁。
     */
    private fun applyShoal(event: ChatEvent.Shoal) {
        if (event.batch.isEmpty()) return
        val sessionId = event.sessionId.ifEmpty { _state.value.currentSessionId.orEmpty() }
        if (sessionId.isEmpty()) return
        updateLastAssistant { msg ->
            val index = msg.blocks.indexOfFirst { it is Block.Shoal && it.batch == event.batch }
            val blocks = msg.blocks.toMutableList()
            if (index >= 0) {
                val old = blocks[index] as Block.Shoal
                blocks[index] = old.copy(
                    sessionId = sessionId,
                    finished = old.finished || event.finished,
                )
            } else {
                blocks.add(Block.Shoal(sessionId = sessionId, batch = event.batch, finished = event.finished))
            }
            msg.copy(blocks = blocks)
        }
    }

    private fun applyTodo(items: List<TodoItem>) {
        val targetId = _state.value.messages.lastOrNull { it.role == Role.ASSISTANT }?.id ?: return
        _state.update { current ->
            current.copy(
                messages = current.messages.map { msg ->
                    when {
                        msg.id == targetId -> msg.copy(
                            todo = items,
                            todoSnapshot = false,
                            // 空列表 = 服务端清空清单，展开状态一并复位
                            todoExpanded = if (items.isEmpty()) null else msg.todoExpanded,
                        )
                        // 历史快照一律让位给实时卡
                        msg.todoSnapshot -> msg.copy(
                            todo = emptyList(),
                            todoSnapshot = false,
                            todoExpanded = null,
                        )
                        else -> msg
                    }
                }
            )
        }
    }

    /**
     * 点清单标题栏：记下用户的选择。
     *
     * 记下来之后，后面来的 `todo` 事件不会再把它改回「运行中就展开」，
     * 否则用户刚收起、下一次工具调用又给弹开，等于点了个寂寞。
     */
    fun toggleTodo(messageId: Long) {
        _state.update { current ->
            val list = current.messages.toMutableList()
            val index = list.indexOfFirst { it.id == messageId }
            if (index < 0) return@update current
            val msg = list[index]
            val now = resolveTodoExpanded(msg.todoExpanded, msg.streaming, msg.outcome)
            list[index] = msg.copy(todoExpanded = !now)
            current.copy(messages = list)
        }
    }

    /**
     * 收到一张产物卡：先挂到当前回合末尾，再撤掉同槽位（`deliverable_key`）的旧成品。
     *
     * 顺序不能反：撤旧卡时如果那条消息只剩这一张图，会被整条丢掉，先撤再挂就可能挂到
     * 上一轮去（模型隔一轮重画时就会这样）。先挂后撤，撤掉的那条一定不含刚挂上的新卡。
     */
    private fun applyArtifact(event: ChatEvent.Artifact) {
        val key = normalizeSlotKey(event.key)
        // 只有「最终交付 + 有槽位」才参与跨图替换；老服务端没 key，多张图照旧并排保留
        val stale = if (event.deliverable) {
            slotToReplace(_state.value.finalArtifacts, key, event.id)
        } else {
            null
        }
        _state.update { current ->
            val list = current.messages.toMutableList()
            val index = list.indexOfLast { it.role == Role.ASSISTANT }
            if (index < 0) return@update current
            val msg = list[index]
            // 断线重连会重放一段事件，同一张图可能来第二遍：已经挂过就不再挂一张
            val duplicated = msg.blocks.any { it is Block.Artifact && it.id == event.id }
            if (!duplicated) {
                list[index] = msg.copy(
                    blocks = settleThinking(msg.blocks) + Block.Artifact(
                        id = event.id,
                        title = event.title,
                        // 最终交付物要留在执行过程组外，别跟着过程草图一起被折起来
                        deliverable = event.deliverable,
                        key = key.orEmpty(),
                    ),
                )
            }
            current.copy(
                messages = if (stale != null) removeArtifactCard(list, stale) else list,
                finalArtifacts = if (event.deliverable && key != null) {
                    current.finalArtifacts + (key to event.id)
                } else {
                    current.finalArtifacts
                },
            )
        }
    }

    private fun updateLastAssistant(transform: (UiMessage) -> UiMessage) {
        _state.update { current ->
            val list = current.messages.toMutableList()
            val index = list.indexOfLast { it.role == Role.ASSISTANT }
            if (index < 0) return@update current
            list[index] = transform(list[index])
            current.copy(messages = list)
        }
    }

    private fun stickerUrl(name: String?, mood: String): String {
        val chosen = stickerFilename(name, mood)
        return if (chosen.isEmpty()) "" else "${api.baseUrl}/api/persona/sticker/$chosen"
    }

    /** 挑一张表情包：优先用后端定好的文件名，否则按心情随机（刷新前后保持一致）。 */
    private fun stickerFilename(name: String?, mood: String): String =
        name?.takeIf { it.isNotBlank() } ?: stickerLib[mood]?.randomOrNull().orEmpty()

    private fun report(error: Throwable) {
        // 已经退回登录页了：旧账号的失败提示不要弹到登录页上
        if (_state.value.account == null) return
        val text = if (error is DeckException) error.message else (error.message ?: "操作失败")
        _state.update { it.copy(toast = text) }
    }

    companion object {
        /** 每页展示消息条数，和服务端文档 / 网页端一致。 */
        private const val HISTORY_PAGE = 30

        /** 接回后台那一轮最多重试几次（退避 1.5s、3s、4.5s）。 */
        private const val MAX_REATTACH = 3
        private const val REATTACH_DELAY_MS = 1500L

        /** 断流后问「还在不在跑」的重试次数：网络刚恢复时第一次经常失败。 */
        private const val TAKEOVER_ATTEMPTS = 3
        private const val TAKEOVER_DELAY_MS = 1500L

        val Factory: ViewModelProvider.Factory = viewModelFactory {
            initializer { ChatViewModel(DeckApp.instance.api) }
        }
    }
}
