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
import com.agentdeck.app.data.Persona
import com.agentdeck.app.data.SessionSummary
import com.agentdeck.app.data.TodoItem
import com.agentdeck.app.data.UpdateChecker
import com.agentdeck.app.data.UploadedFile
import com.agentdeck.app.service.ChatForeground
import kotlinx.coroutines.CancellationException
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.Job
import kotlinx.coroutines.async
import kotlinx.coroutines.coroutineScope
import kotlinx.coroutines.delay
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.StateFlow
import kotlinx.coroutines.flow.asStateFlow
import kotlinx.coroutines.flow.update
import kotlinx.coroutines.launch
import kotlinx.coroutines.withContext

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

    /** 用户主动按了停止：流被掐断时不该再画一个「断在半路」的报错。 */
    private var stopping = false

    /** 登录态代次：登录 / 登出 / 失效 / 换服务器时 +1，用来让旧账号的在途响应失效。 */
    private var sessionEpoch = 0

    init {
        // 受保护接口返回 401（登录态过期或被重置密码撤销）→ 清理旧账号并回登录页。
        // 登录接口自己的密码错误 401 不会走到这里（DeckApi 已按路径排除）。
        api.onAuthLost = { onSessionExpired() }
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
            )
        }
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
            api.logout()
            api.syncWebViewCookie()
            clearCache()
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

    fun newSession() {
        if (_state.value.busy) return
        viewModelScope.launch {
            val epoch = sessionEpoch
            runCatching { api.createSession() }
                .onSuccess { session ->
                    if (epoch != sessionEpoch) return@onSuccess
                    _state.update {
                        it.copy(
                            sessions = listOf(session) + it.sessions,
                            currentSessionId = session.id,
                            messages = emptyList(),
                            // 新会话里还没有任何成品，槽位表清空
                            finalArtifacts = emptyMap(),
                            context = ContextUsage(),
                            hasMoreHistory = false,
                            loadingOlder = false,
                            olderError = null,
                            oldestHistoryId = 0L,
                        )
                    }
                }
                .onFailure { report(it) }
        }
    }

    /**
     * 打开 / 切到一个会话，只拉最近一页。
     *
     * [silent] 为 true 表示「缓存已经画在屏幕上了，这只是静默换一份新的」：
     * 不清空正文、失败也不弹错误，免得热启动先闪一下空白再跳回来。
     */
    fun openSession(id: String, silent: Boolean = false) {
        if (_state.value.busy) return
        // 槽位是会话内的概念：切到另一个会话就是另一批题，上一个会话的 key 不能带过来，
        // 否则同一题的 Q4 会把新会话里的成品误撤掉
        val switching = _state.value.currentSessionId != id
        val epoch = sessionEpoch
        viewModelScope.launch {
            try {
                if (!silent) _state.update { it.copy(currentSessionId = id) }
                // 首屏只拉最近一页，更早的等用户往上翻。老服务端不认 limit，会回全量、
                // has_more=false，行为跟以前完全一样。
                val page = api.history(id, limit = HISTORY_PAGE)
                if (epoch != sessionEpoch) return@launch
                val loaded = HistoryParser.toMessages(page.history) { mood, name ->
                    stickerUrl(name, mood)
                }
                syncNextId(loaded)
                lastHistory = page.history
                _state.update {
                    it.copy(
                        messages = loaded,
                        context = page.context,
                        currentSessionId = id,
                        // 换会话就重置槽位表；同一个会话的静默刷新保留，key 还指向有效卡片
                        finalArtifacts = if (switching) emptyMap() else it.finalArtifacts,
                        hasMoreHistory = page.hasMore && page.oldestId > 0L,
                        oldestHistoryId = page.oldestId,
                        loadingOlder = false,
                        olderError = null,
                    )
                }
                saveCache()
                // 正文里没有清单（历史只存文字），单独拉一次快照。老服务端没这个路由 →
                // 返回空，什么都不做。
                if (epoch != sessionEpoch) return@launch
                applyHistoryTodo(id, api.sessionTodo(id))
                if (epoch != sessionEpoch) return@launch
                // 这个会话在服务器上可能还挂着一轮（重开 App、切回这个会话都会走到这儿）
                // 刚拉过历史，服务器若已跑完就没必要再拉一遍（reloadIfCutOff = false）
                runCatching { reattachIfRunning(reloadIfCutOff = false) }
            } catch (error: Exception) {
                if (epoch != sessionEpoch) return@launch
                // 静默刷新失败：缓存还在屏幕上，别因为一次刷新把会话清空
                if (silent && _state.value.messages.isNotEmpty()) {
                    _state.update { it.copy(toast = "刷新消息失败，先显示上次的内容") }
                } else {
                    report(error)
                }
            }
        }
    }

    /**
     * 往前翻一页（顶部按钮 / 滚到顶自动触发都走这里）。
     *
     * 三重闸门：正在流式不动列表（会把正在生成的那条合坏）、已经在翻不重复发、
     * `has_more=false` 或者没有游标就彻底停。
     */
    fun loadOlder() {
        val current = _state.value
        val sessionId = current.currentSessionId ?: return
        if (current.busy || current.loadingOlder || !current.hasMoreHistory) return
        val cursor = current.oldestHistoryId
        if (cursor <= 0L) {
            // 没有游标：可能是老服务端（历史不带 id），也可能首屏 oldest_id 就是 0。
            // 以前这里直接把 hasMoreHistory 关掉，用户从此再也翻不动；改成走一次全量兜底，
            // 能拿到多少铺多少（全量之后本来也不需要再分页）。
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
                )
                if (epoch != sessionEpoch) return@launch
                val older = HistoryParser.toMessages(page.history) { mood, name ->
                    stickerUrl(name, mood)
                }
                val base = _state.value
                if (base.currentSessionId != sessionId) return@launch
                val merged = HistoryParser.prependOlder(older, base.messages)
                // 一条新消息都没贴上来 = 游标失效（服务端每次保存会话都是整条删掉重插，
                // 消息 id 全部重排）或者服务端没按 before 截断，再翻还是同一批。
                // 直接整段拉全量兜底，别让用户对着「闪一下就没动静」发呆。
                //
                // 注意不能用 merged.size 比：分页切点正好落在两页交界的一轮回复中间时，
                // prependOlder 会把它们合并成一个气泡（1 条新消息 + 合并 = 条数不变），
                // 那是有进展的，按条数比会误判成「没进展」，接着走全量把分页彻底关掉。
                if (HistoryParser.freshCount(older, base.messages) == 0) {
                    reloadAllHistory(sessionId)
                    return@launch
                }
                _state.update { state ->
                    // 翻页期间切了会话：这一页不属于现在这条列表，丢掉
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

    /**
     * 兜底：一次把这条会话的历史全拉回来。
     *
     * 分页是把老接口扩出来的，而服务端保存会话是「删掉全部消息、再整条重插」，
     * 消息 id 每轮都会整体重排。用户在这个会话里说过一句话，App 手里的 `before`
     * 游标就指向一条已经不存在（或者已经换成别的消息）的记录，翻页请求拿回来的
     * 还是同一批消息，按 id 去重后一条不剩——表现就是顶部转一下、然后什么都不发生。
     *
     * 不带 limit/before 就是老的全量行为，一定拿得到完整历史，代价是慢一点。
     * 只在「用户主动往上翻、且分页确实一条都没进展」时才走，首屏不受影响。
     */
    private suspend fun reloadAllHistory(sessionId: String) {
        val epoch = sessionEpoch
        try {
            val page = api.history(sessionId)
            if (epoch != sessionEpoch) return
            val full = HistoryParser.toMessages(page.history) { mood, name ->
                stickerUrl(name, mood)
            }
            syncNextId(full)
            lastHistory = page.history
            _state.update { state ->
                if (state.currentSessionId != sessionId) return@update state
                // 新列表是旧列表的超集：前面多出来的那段就是这次补回来的旧消息，
                // 让界面按这个偏移把滚动位置锚住，别把人甩到底部
                val anchor = (full.size - state.messages.size).coerceAtLeast(0)
                state.copy(
                    messages = full,
                    context = page.context,
                    hasMoreHistory = false,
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
                    _state.update { current ->
                        val remaining = current.sessions.filterNot { it.id == id }
                        val nextId = if (current.currentSessionId == id) remaining.firstOrNull()?.id else current.currentSessionId
                        current.copy(
                            sessions = remaining,
                            currentSessionId = nextId,
                            messages = if (current.currentSessionId == id) emptyList() else current.messages,
                            // 换到别的会话，游标必须一起归零，否则会把新会话的「上一页」贴在旧位置
                            hasMoreHistory = false,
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

    // ---------------- 发送 ----------------

    fun send(
        text: String,
        images: List<String> = emptyList(),
        files: List<UploadedFile> = emptyList(),
        thinking: Boolean = true,
    ) {
        if (_state.value.busy) return
        val message = text.trim()
        if (message.isEmpty() && images.isEmpty() && files.isEmpty()) return
        val useThinking = thinking && _state.value.thinking
        // 发送时固定捕获目标会话：之后切换/新建会话不能把这条消息改投到别的会话。
        // 只有当前还没有会话（首次发送）时才在协程里自动建一个。
        val targetSessionId = _state.value.currentSessionId
        val epoch = sessionEpoch

        sendJob = viewModelScope.launch {
            val sessionId = targetSessionId ?: ensureSession(epoch) ?: return@launch
            if (epoch != sessionEpoch) return@launch
            // 先挂前台服务再发请求：切到别的应用、锁屏都别让这条流断掉
            ChatForeground.start(DeckApp.instance, sessionId)
            stopping = false
            ChatForeground.userStopped = false
            val userId = nextId++
            val assistantId = nextId++
            _state.update { current ->
                current.copy(
                    messages = current.messages.map { old ->
                        // 新回合开始：历史快照卡退休，免得跟这一轮的新卡上下重复。
                        // 旧回合自己的实时卡保留（它记录的是那一轮干了什么）。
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
                        ),
                        UiMessage(
                            id = assistantId,
                            role = Role.ASSISTANT,
                            streaming = true,
                            startedAt = System.currentTimeMillis(),
                            waiting = true,
                            waitingLabel = "正在思考…",
                            waitingSince = System.currentTimeMillis(),
                        ),
                    ),
                    busy = true,
                    toast = null,
                )
            }
            lastReadAt = System.currentTimeMillis()
            var recovered = false
            try {
                api.streamChat(
                    sessionId = sessionId,
                    message = message,
                    images = images,
                    thinking = useThinking,
                    files = files.map { it.id },
                    onEvent = { event -> if (epoch == sessionEpoch) handle(event) },
                    onTick = { lastReadAt = System.currentTimeMillis() },
                )
            } catch (cancel: CancellationException) {
                throw cancel
            } catch (error: Exception) {
                // 登录态失效：旧账号的流异常不再写入界面
                if (epoch != sessionEpoch) return@launch
                if (wasStopped()) {
                    handle(ChatEvent.Notice("已停止"))
                    // 用户主动掐断，同样算中断：执行过程保持展开
                    updateLastAssistant { it.copy(outcome = TurnOutcome.INTERRUPTED) }
                } else {
                    val takeOver = if (isRecoverableDrop(error)) {
                        takeOverStream(sessionId, epoch)
                    } else {
                        TakeOverResult.UNKNOWN
                    }
                    if (epoch != sessionEpoch) return@launch
                    if (takeOver == TakeOverResult.ATTACHED) {
                        // 只是连接断了：服务器上这一轮还在跑（或者刚跑完、缓冲还在），
                        // 把画面接回去就行。这里绝不能画「超时」，用户会以为任务挂了。
                        recovered = true
                    } else {
                        val reason: String = when {
                            // 服务器明确说没有这一轮：请求根本没送到，别让用户以为模型挂了
                            takeOver == TakeOverResult.NEVER_ARRIVED ->
                                "这条消息没发出去（服务器没收到这一轮），再发一次试试"
                            error is DeckException -> error.message ?: "请求失败"
                            else -> "这条回复断在半路了：${error.message ?: "网络波动"}"
                        }
                        handle(ChatEvent.Error(reason))
                    }
                }
            } finally {
                // 已经交给接管的协程收尾了，这里再 finish 一次会把刚接上的流标成结束
                if (epoch == sessionEpoch && !recovered) finishTurn(sessionId)
            }
        }
    }

    /** 是「用户按了停止」而不是网络出问题吗？界面上这两种情况的提示完全不同。 */
    private fun wasStopped(): Boolean {
        val stopped = stopping || ChatForeground.userStopped
        stopping = false
        ChatForeground.userStopped = false
        return stopped
    }

    fun stop() {
        stopping = true
        // 先把服务器上那一轮叫停（现在它跑在后台线程里，拔连接已经不管用了），
        // 再掐掉本地这条流
        val sessionId = _state.value.currentSessionId
        if (sessionId != null) {
            viewModelScope.launch(kotlinx.coroutines.Dispatchers.IO) {
                api.requestStop(sessionId)
            }
        }
        api.cancelChat()
        ChatForeground.update("正在停止…")
    }

    /**
     * 重发一条用户消息。
     *
     * 图片只有还在内存里那种（data URI）才带得上——历史记录里的图是服务器路径，
     * 后端只认 data URL，硬塞会整条被拒，所以这里直接跳过。
     */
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
        if (text.isEmpty() && images.isEmpty() && message.files.isEmpty()) {
            _state.update { it.copy(toast = "这条消息没有能重发的内容") }
            return
        }
        send(text = text, images = images, files = message.files)
    }

    fun toggleThinking() {
        _state.update { it.copy(thinking = !it.thinking) }
    }

    fun dismissToast() {
        _state.update { it.copy(toast = null) }
    }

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

    private fun finishTurn(sessionId: String) {
        // 这一轮结束了：先把攒着的正文落盘，再放掉排队的表情包
        flushContent()
        flushStickers(force = true)
        // 收尾时把还挂着的思考 / 工具标成结束：断流、报错、后台接回的回合，
        // 否则它们会一直停在「思考中…」「运行中…」，折叠起来看着像还在跑。
        updateLastAssistant { msg ->
            sinkDeliverableCards(
                msg.copy(
                    blocks = settleBlocks(msg.blocks),
                    streaming = false,
                    waiting = false,
                    // 没被 error / cut 改过的就是正常跑完
                    outcome = if (msg.outcome == TurnOutcome.RUNNING) TurnOutcome.DONE else msg.outcome,
                )
            )
        }
        _state.update { it.copy(busy = false) }
        // 收掉前台服务；人在别的应用里的话补一条「回复完成了」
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
        viewModelScope.launch { /* 让最后一条正文的 WebView 有机会完成渲染 */ }
    }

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

    private fun flushContent() {
        if (pendingContent.isEmpty()) return
        val text = pendingContent.toString()
        pendingContent.setLength(0)
        updateLastAssistant { msg ->
            val blocks = settleThinking(msg.blocks).toMutableList()
            val last = blocks.lastOrNull()
            if (last is Block.Text) {
                blocks[blocks.size - 1] = last.copy(markdown = last.markdown + text)
            } else {
                blocks.add(Block.Text(text))
            }
            msg.copy(blocks = blocks)
        }
        // 通知栏上跟着显示正在写的内容，切在别的应用里也能瞄一眼
        ChatForeground.update("正在写：" + tailText(text))
        flushStickers()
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
        _state.update { current ->
            current.copy(
                messages = current.messages.map { message ->
                    if (message.id != messageId) {
                        message
                    } else {
                        message.copy(
                            blocks = message.blocks.mapIndexed { index, block ->
                                if (index == blockIndex && block is Block.Ask && block.chosen == null) {
                                    block.copy(chosen = text)
                                } else {
                                    block
                                }
                            },
                        )
                    }
                },
            )
        }
        send("我选择：$text")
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

    private fun handle(event: ChatEvent) {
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

            is ChatEvent.ToolPending -> setWaiting("正在准备 ${event.name}…")

            is ChatEvent.ToolStart -> {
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
                msg.copy(
                    blocks = settleThinking(msg.blocks) + Block.Ask(
                        question = event.question.ifBlank { "要我怎么做？" },
                        options = event.options,
                        allowCustom = event.allowCustom,
                    ),
                )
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

            is ChatEvent.Cut -> updateLastAssistant { msg ->
                msg.copy(
                    outcome = TurnOutcome.INTERRUPTED,
                    blocks = msg.blocks + Block.Notice(
                        text = "回复被中断：${event.reason.ifEmpty { "网络中断" }}",
                        // 截断/断流都能靠「继续」接着讲，和网页端 noticeBubble(..., true) 一致
                        canContinue = true,
                    )
                )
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

            is ChatEvent.Error -> updateLastAssistant { msg ->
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
        if (_state.value.account == null) return

        val sessionId = _state.value.currentSessionId
        if (_state.value.busy) {
            if (sessionId != null && streamLooksDead(System.currentTimeMillis(), lastReadAt)) {
                api.cancelChat()
            }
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

    /** 切到后台：跑完要不要弹「回复完成了」，就看这个标记。 */
    fun onAppBackground() {
        ChatForeground.inForeground = false
    }

    /**
     * 服务器上这个会话还在跑的话，把画面接回去。
     *
     * 生成早就跟连接解耦了，App 被杀掉重开、或者中途断网，这一轮其实还在写；
     * 从 0 重放一遍事件最省事——本地什么都没有时它就是完整的一轮，
     * 有半截气泡的话先撤掉重放，也不会重复。
     *
     * [reloadIfCutOff]：服务器已经不在跑、但本地还留着半截/报错气泡时，重拉历史补全。
     * 刚拉过历史的 [openSession] 传 false，免得白跑一次。
     */
    private suspend fun reattachIfRunning(reloadIfCutOff: Boolean = true): Boolean {
        val sessionId = _state.value.currentSessionId ?: return false
        val epoch = sessionEpoch
        val live = runCatching { api.liveState(sessionId) }.getOrNull() ?: return false
        if (epoch != sessionEpoch) return false
        val last = _state.value.messages.lastOrNull()
        // 还在跑要接；跑完了但缓冲还在、而本地连这一轮的回复都没有（历史里只剩那句提问，
        // 说明落库发生在我们拉历史之后），也得靠重放补上，否则屏幕上就停在自己的问题上
        if (live.running || (live.chunks > 0 && last?.role == Role.USER)) {
            attachLive(sessionId)
            return true
        }
        if (!reloadIfCutOff) return false
        // 断线期间这一轮已经跑完了：本地还停在「断在半路了」的红字上，重拉历史补上结果
        return if (last != null && last.role == Role.ASSISTANT && isCutOff(last)) {
            reloadHistory(sessionId) == ReloadResult.REPLACED
        } else {
            false
        }
    }

    /**
     * 连接断了之后，试着把画面接回服务器上那一轮。
     *
     * 服务端把生成从 HTTP 连接上摘下来了（`deck/web/live.py` 里跑在后台线程，连接只是
     * 订阅者），所以断线只是少一个订阅者，任务照跑。这里先问 `/api/chat/live`：
     * 还在跑、或者刚跑完缓冲还在，就从 0 重放整轮；缓冲也过期了，就重拉历史用落库的
     * 结果补上。只有「连在不在跑都问不到」才交给原来的报错逻辑。
     */
    private suspend fun takeOverStream(sessionId: String, epoch: Int = sessionEpoch): TakeOverResult {
        // 网络刚切回来、或者连接还在半死状态时，第一次问很可能直接失败——
        // 这时报「超时」最冤：服务器上任务还在跑。所以退两步再问，别急着判死。
        repeat(TAKEOVER_ATTEMPTS) { attempt ->
            if (epoch != sessionEpoch) return TakeOverResult.UNKNOWN
            val live = runCatching { api.liveState(sessionId) }.getOrNull()
            if (epoch != sessionEpoch) return TakeOverResult.UNKNOWN
            if (live != null) {
                return when (planRecovery(true, live.running, live.chunks)) {
                    StreamRecovery.REPLAY -> {
                        attachLive(sessionId)
                        TakeOverResult.ATTACHED
                    }
                    StreamRecovery.RELOAD_HISTORY -> when (reloadHistory(sessionId)) {
                        ReloadResult.REPLACED -> TakeOverResult.ATTACHED
                        // 服务器上没有这一轮：请求根本没送到（比如刚发出去就断网）
                        ReloadResult.NO_MATCH -> TakeOverResult.NEVER_ARRIVED
                        ReloadResult.FAILED -> TakeOverResult.UNKNOWN
                    }
                    StreamRecovery.GIVE_UP -> TakeOverResult.UNKNOWN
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

    /**
     * 把画面接回服务器上正在跑（或刚跑完、还在缓冲期）的那一轮。
     *
     * 一律从 0 重放：缓冲区里存的是整轮事件，本地那张气泡先撤掉再重建，
     * 既不重复也不用维护「收到第几条」的游标——切后台、被冻结、换网之后，
     * 那个游标本来就不可信。
     */
    private fun attachLive(sessionId: String) {
        if (attaching) return
        attaching = true
        resetAttachBubble()
        ChatForeground.start(DeckApp.instance, sessionId)
        stopping = false
        ChatForeground.userStopped = false
        sendJob = viewModelScope.launch {
            val epoch = sessionEpoch
            var attempt = 0
            try {
                while (true) {
                    try {
                        lastReadAt = System.currentTimeMillis()
                        api.streamLive(
                            sessionId = sessionId,
                            since = 0,
                            onEvent = { event -> if (epoch == sessionEpoch) handle(event) },
                            onTick = { lastReadAt = System.currentTimeMillis() },
                        )
                        return@launch
                    } catch (cancel: CancellationException) {
                        throw cancel
                    } catch (error: Exception) {
                        if (epoch != sessionEpoch) return@launch
                        if (wasStopped()) {
                            handle(ChatEvent.Notice("已停止"))
                            // 用户主动掐断，同样算中断：执行过程保持展开
                            updateLastAssistant { it.copy(outcome = TurnOutcome.INTERRUPTED) }
                            return@launch
                        }
                        attempt++
                        if (!isRecoverableDrop(error) || attempt > MAX_REATTACH) {
                            val reason = if (error is DeckException) {
                                error.message ?: "没接上"
                            } else {
                                "接回后台的回复失败：${error.message ?: "网络波动"}"
                            }
                            handle(ChatEvent.Error(reason))
                            return@launch
                        }
                        // 网络抖一下：等等再重放一次，别急着把这一轮画成失败
                        delay(REATTACH_DELAY_MS * attempt)
                        // 等这一会儿里用户可能按了停止：别再重连了
                        if (wasStopped()) {
                            handle(ChatEvent.Notice("已停止"))
                            updateLastAssistant { it.copy(outcome = TurnOutcome.INTERRUPTED) }
                            return@launch
                        }
                        val live = runCatching { api.liveState(sessionId) }.getOrNull()
                        if (epoch != sessionEpoch) return@launch
                        if (live != null && !live.running && live.chunks == 0) {
                            reloadHistory(sessionId)
                            return@launch
                        }
                        resetAttachBubble()
                    }
                }
            } finally {
                attaching = false
                if (epoch == sessionEpoch) finishTurn(sessionId)
            }
        }
    }

    /**
     * 重放前把本地那张半截气泡清干净，重建一张「正在接回…」。
     *
     * 重放会把这一轮从头画一遍，旧气泡留着就会一格一格重复。
     * 只撤「没说完」的那种：App 在回合中途被杀、历史里还没有这一轮时，
     * 最后一条是上一轮的完整回复，撤掉就把上一轮弄丢了。
     */
    private fun resetAttachBubble() {
        val now = System.currentTimeMillis()
        val placeholderId = nextId++
        _state.update { current ->
            val list = current.messages.toMutableList()
            val last = list.lastOrNull()
            if (last != null && last.role == Role.ASSISTANT && isCutOff(last)) {
                list.removeAt(list.size - 1)
            }
            list.add(
                UiMessage(
                    id = placeholderId,
                    role = Role.ASSISTANT,
                    streaming = true,
                    startedAt = now,
                    waiting = true,
                    waitingLabel = "正在接回后台的回复…",
                    waitingSince = now,
                ),
            )
            current.copy(messages = list, busy = true)
        }
    }

    /**
     * 用服务端落库的历史悄悄换掉本地这份。
     *
     * 只在「这一轮已经跑完但本地没收到」时用：本地那张半截气泡里缺了后半段，
     * 历史里是完整结果，重拉最准。
     *
     * 换之前必须先确认历史里真有这一轮：拿本地最后一句提问去对历史里最后一句提问。
     * 对不上说明消息压根没送到服务器（刚发出去就断网），这时替换会把用户刚打的那句话
     * 和气泡一起弄丢——比报错还糟。
     */
    private suspend fun reloadHistory(sessionId: String): ReloadResult {
        val epoch = sessionEpoch
        val page = runCatching { api.history(sessionId, limit = HISTORY_PAGE) }.getOrNull()
            ?: return ReloadResult.FAILED
        if (epoch != sessionEpoch) return ReloadResult.FAILED
        val loaded = HistoryParser.toMessages(page.history) { mood, name -> stickerUrl(name, mood) }
        if (loaded.isEmpty()) return ReloadResult.FAILED
        // 历史最后必须是助手回复，否则这一轮根本没落库
        if (loaded.lastOrNull()?.role != Role.ASSISTANT) return ReloadResult.NO_MATCH
        val localPrompt = _state.value.messages.lastOrNull { it.role == Role.USER }?.promptText()
        val serverPrompt = loaded.lastOrNull { it.role == Role.USER }?.promptText()
        if (localPrompt.isNullOrBlank() || localPrompt != serverPrompt) return ReloadResult.NO_MATCH
        syncNextId(loaded)
        lastHistory = page.history
        _state.update {
            it.copy(
                messages = loaded,
                context = page.context,
                currentSessionId = sessionId,
                hasMoreHistory = page.hasMore && page.oldestId > 0L,
                oldestHistoryId = page.oldestId,
                busy = false,
            )
        }
        saveCache()
        val todo = api.sessionTodo(sessionId)
        if (epoch == sessionEpoch) applyHistoryTodo(sessionId, todo)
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

    /** 点了提示条下面的「继续」：照常发一条「继续」，让模型接着上一轮说下去。 */
    fun continueGeneration() {
        if (_state.value.busy) return
        send("继续")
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
