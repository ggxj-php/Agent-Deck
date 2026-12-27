package com.agentdeck.app.data

import com.agentdeck.app.BuildConfig
import com.agentdeck.app.ui.FOLLOWUP_HEADER_TIMEOUT_MS
import com.agentdeck.app.ui.STOP_REQUEST_TIMEOUT_MS
import com.agentdeck.app.ui.validFollowupTurnId
import kotlinx.coroutines.CancellationException
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.coroutineScope
import kotlinx.coroutines.delay
import kotlinx.coroutines.launch
import kotlinx.coroutines.withContext
import okhttp3.Cache
import okhttp3.Call
import okhttp3.ConnectionPool
import okhttp3.Interceptor
import okhttp3.MediaType.Companion.toMediaType
import okhttp3.OkHttpClient
import okhttp3.Request
import okhttp3.RequestBody.Companion.toRequestBody
import okhttp3.Response
import okhttp3.HttpUrl.Companion.toHttpUrlOrNull
import org.json.JSONArray
import org.json.JSONException
import org.json.JSONObject
import java.io.File
import java.io.IOException
import java.util.concurrent.TimeUnit

/** 后端明确返回的错误（带 HTTP 状态码），UI 直接把 message 摆出来就行。 */
class DeckException(val code: Int, message: String, val retryAfter: Int? = null) : IOException(message)

/** 服务器上这个会话现在还有没有一轮在跑（切回前台时问一句）。 */
data class LiveState(
    val running: Boolean,
    val chunks: Int = 0,
    val turnId: String = "",
    val cancelled: Boolean = false,
    val ok: Boolean = true,
    val message: String = "",
    val reply: ReplyRef? = null,
    val userId: Long? = null,
    val assistantId: Long? = null,
    val assistantIds: List<Long> = emptyList(),
    val memoryCount: Int = 0,
)

/** `/api/chat/stop` 的处理结果：ok=false 时可能带可展示的 reason（如「回复已切换」）。 */
data class StopResult(val ok: Boolean, val reason: String = "")

/** 续读时响应头 `X-Turn-Id` 和已绑定的轮次对不上：旧轮的事件不能混进新流。 */
class TurnMismatchException(message: String) : IOException(message)

/**
 * 历史消息请求路径。
 *
 * 分页参数只在真的要分页时才拼上去：`limit=0 && before=0` 就是老客户端的老请求，
 * 服务端会回全量，保证老服务端、老行为都不变。
 */
internal fun historyPath(
    id: String,
    limit: Int = 0,
    before: Long = 0L,
    withContext: Boolean = true,
    after: Long = 0L,
    anchor: Long = 0L,
    wholeTurns: Boolean = false,
): String {
    val query = buildList {
        if (limit > 0) add("limit=$limit")
        if (before > 0L) add("before=$before")
        if (after > 0L) add("after=$after")
        if (anchor > 0L) add("anchor=$anchor")
        if (wholeTurns && limit > 0) add("whole_turns=1")
        if (!withContext) add("with_context=0")
    }
    return "/api/sessions/$id/messages" + if (query.isEmpty()) "" else "?" + query.joinToString("&")
}

/**
 * 解析一个心情下的表情文件名清单。
 *
 * 服务端有过渡期：早期返回 `["happy1.webp", ...]`，现在返回
 * `[{"name":"happy1.webp","size":68002}, ...]`（多带体积，方便客户端估算缓存）。
 * 这里只取文件名——把整个对象 `toString()` 拼进 URL，会变成
 * `/api/persona/sticker/%7B%22name%22...%7D`，服务端必然 404，表情就全空。
 */
internal fun stickerNames(array: JSONArray): List<String> =
    (0 until array.length()).mapNotNull { index ->
        val raw = array.optJSONObject(index)?.optString("name") ?: array.optString(index)
        // 兜底：元素是「字符串里套 JSON」的写法也能取到名字
        val name = if (raw.startsWith("{")) {
            runCatching { JSONObject(raw).optString("name") }.getOrDefault("")
        } else {
            raw
        }
        name.trim().takeIf { it.isNotEmpty() && it != "null" }
    }

/**
 * 解析一份任务清单（SSE 的 `todos` 或历史接口的 `todos`，同一份结构）。
 *
 * 空内容的条目直接丢掉：画画时真会返回 `content: ""`，留着就是一行看不见的空行。
 * 状态认不出来按 pending 处理——比整张卡消失要好。
 */
internal fun parseTodoItems(array: JSONArray?): List<TodoItem> {
    if (array == null) return emptyList()
    return (0 until array.length()).mapNotNull { index ->
        val obj = array.optJSONObject(index) ?: return@mapNotNull null
        val content = obj.optString("content").trim()
        if (content.isEmpty()) return@mapNotNull null
        TodoItem(content = content, status = TodoStatus.of(obj.optString("status")))
    }
}

/**
 * 解析 `/api/memory` 的快照。纯函数，单测直接用文档里的 JSON 原文钉字段名。
 *
 * 空文本条目直接丢掉（服务端校验过不该出现，万一有也不该在界面占一行）。
 * [scope] 由调用方从响应头 `X-Memory-Scope` 传入。
 */
internal fun parseMemorySnapshot(text: String, scope: String = ""): MemorySnapshot {
    val obj = JSONObject(text)
    val array = obj.optJSONArray("items")
    val items = if (array == null) emptyList() else {
        (0 until array.length()).mapNotNull { index ->
            val item = array.optJSONObject(index) ?: return@mapNotNull null
            val body = item.optString("text").trim()
            if (body.isEmpty()) null else MemoryItem(id = item.optLong("id"), text = body)
        }
    }
    return MemorySnapshot(
        enabled = obj.optBoolean("enabled", false),
        revision = obj.optLong("revision", 0L),
        items = items,
        scope = scope,
    )
}

/**
 * 解析 `/api/memory/growth` 的成长快照。纯函数，单测直接钉字段名。
 *
 * 空文本条目丢掉；`profile_ids` 只保留正整数（它们指向旧记忆的 id，是独立的命名空间）。
 */
internal fun parseMemoryGrowthSnapshot(text: String, scope: String = ""): MemoryGrowthSnapshot {
    val obj = JSONObject(text)
    val array = obj.optJSONArray("entries")
    val entries = if (array == null) emptyList() else {
        (0 until array.length()).mapNotNull { index ->
            val item = array.optJSONObject(index) ?: return@mapNotNull null
            val body = item.optString("text").trim()
            if (body.isEmpty()) null else MemoryGrowthEntry(
                id = item.optLong("id"),
                kind = item.optString("kind").trim().lowercase(),
                text = body,
                basis = item.optString("basis").trim().lowercase(),
                day = item.optString("day").trim(),
            )
        }
    }
    val ids = obj.optJSONArray("profile_ids")
    val profileIds = if (ids == null) emptyList() else {
        (0 until ids.length()).mapNotNull { index ->
            val id = ids.optLong(index, 0L)
            if (id > 0L) id else null
        }
    }
    return MemoryGrowthSnapshot(
        enabled = obj.optBoolean("enabled", false),
        revision = obj.optLong("revision", 0L),
        available = obj.optBoolean("available", false),
        entries = entries,
        profileIds = profileIds,
        pending = obj.optInt("pending", 0),
        drafts = obj.optInt("drafts", 0),
        failed = obj.optInt("failed", 0),
        review = obj.optString("review", "idle").ifBlank { "idle" },
        scope = scope,
    )
}

/**
 * 解析 `GET /api/shoal` 的 `items[]`（纯函数，单测直接用文档示例 JSON）。
 * 事件保持服务端给出的顺序；空文本事件丢弃，不在这里截断。
 */
internal fun parseShoalItems(text: String): List<ShoalItem> {
    val obj = runCatching { JSONObject(text) }.getOrNull() ?: return emptyList()
    val array = obj.optJSONArray("items") ?: return emptyList()
    return (0 until array.length()).mapNotNull { index ->
        val item = array.optJSONObject(index) ?: return@mapNotNull null
        val id = item.optString("id").trim()
        if (id.isEmpty()) return@mapNotNull null
        val eventsArray = item.optJSONArray("events")
        val events = if (eventsArray == null) emptyList() else {
            (0 until eventsArray.length()).mapNotNull { eventIndex ->
                val event = eventsArray.optJSONObject(eventIndex) ?: return@mapNotNull null
                val role = event.optString("role").trim()
                val name = event.optString("name").trim()
                val body = event.optString("text")
                if (role.isEmpty() && name.isEmpty() && body.isBlank()) null
                else ShoalEvent(role = role, name = name, text = body)
            }
        }
        ShoalItem(
            cursor = item.optLong("cursor", 0L),
            id = id,
            sessionId = item.optString("session_id").trim(),
            batch = item.optString("batch").trim(),
            slot = item.optInt("slot", 0),
            title = item.optString("title").trim(),
            state = item.optString("state").trim().lowercase().ifEmpty { "running" },
            created = item.optLong("created", 0L),
            events = events,
        )
    }
}

/** 解析 SSE 的小鱼协作事件（`{"type":"shoal","session_id":"s1","batch":"b1"[,"finished":true]}`）。 */
internal fun parseShoalChatEvent(obj: JSONObject): ChatEvent.Shoal = ChatEvent.Shoal(
    sessionId = obj.optString("session_id").trim(),
    batch = obj.optString("batch").trim(),
    finished = obj.optBoolean("finished", false),
)

/** 解析账号对象（`login` / `register` / `email/bind` / `me` 里的 `user`）。 */
internal fun parseAccount(user: JSONObject?): Account {
    if (user == null) return Account()
    val array = user.optJSONArray("emails")
    val emails = if (array == null) emptyList() else {
        (0 until array.length()).mapNotNull { index ->
            val item = array.optJSONObject(index) ?: return@mapNotNull null
            val address = item.optString("email").trim()
            if (address.isEmpty()) null else EmailInfo(
                id = item.optLong("id"),
                email = address,
                verifiedAt = item.optDouble("verified_at", 0.0),
                createdAt = item.optDouble("created_at", 0.0),
                source = item.optString("source"),
            )
        }
    }
    return Account(
        id = user.optLong("id"),
        name = user.optString("name"),
        inviteCode = user.optString("invite_code"),
        isAdmin = user.optBoolean("is_admin"),
        banned = user.optBoolean("banned"),
        createdAt = user.optDouble("created_at", 0.0),
        email = user.optString("email").trim(),
        emails = emails,
        hasEmail = user.optBoolean("has_email", false),
    )
}

/** 解析 `password/reset/hint` 的返回。 */
internal fun parseResetHint(text: String): ResetHint {
    val obj = JSONObject(text)
    val array = obj.optJSONArray("masked")
    val masked = if (array == null) emptyList() else {
        (0 until array.length()).mapNotNull { index ->
            array.optString(index).trim().takeIf { it.isNotEmpty() }
        }
    }
    return ResetHint(
        kind = obj.optString("kind"),
        hasAccount = obj.optBoolean("has_account"),
        masked = masked,
    )
}

/** 这个路径的 401 是不是「登录态失效」，而不是登录/注册等公开接口的业务失败。 */
internal fun isProtectedAuthPath(path: String): Boolean {
    val clean = path.substringBefore('?').trimEnd('/')
    return when (clean) {
        "/api/auth/login",
        "/api/auth/register",
        "/api/auth/captcha",
        "/api/auth/logout",
        "/api/auth/password/reset/hint",
        "/api/auth/password/reset/request",
        "/api/auth/email/send-code",
        "/api/auth/email/register",
        "/api/ping",
        "/api/app/latest" -> false
        else -> true
    }
}

private fun parseRetryAfter(headers: okhttp3.Headers, obj: JSONObject?): Int? {
    val fromBody = obj?.optInt("retry_after", 0) ?: 0
    if (fromBody > 0) return fromBody
    val fromHeader = headers["Retry-After"]?.trim()?.toIntOrNull() ?: 0
    return fromHeader.takeIf { it > 0 }
}

/**
 * 与 Agent Deck 后端通信。
 *
 * - 登录态走 HttpOnly cookie，由 [PersistentCookieJar] 加密持久化；
 * - 聊天是 SSE：边读边回调，用 [cancelChat] 可以中止；
 * - 所有请求都只发往 [baseUrl]，跟着 302 跳别的域会直接失败。
 */
class DeckApi(context: android.content.Context) {

    private val appContext = context.applicationContext

    /**
     * 后端地址：用户在登录页填的优先，没填就用构建时注入的默认值。
     * 每次现读 [AppSettings]，所以切换服务器不用重启 App。
     */
    val baseUrl: String get() = AppSettings.baseUrl(appContext)

    /** 还没配服务器（地址为空或还是占位地址）。 */
    val needsServer: Boolean get() = AppSettings.needsServer(appContext)

    val cookieJar = PersistentCookieJar(SecureStore(appContext))

    /** 静态资源磁盘缓存（表情、头像、产物图、安装包）。磁盘不够时 OkHttp 自己淘汰。 */
    private val httpCache = runCatching {
        Cache(File(appContext.cacheDir, "http"), HTTP_CACHE_BYTES)
    }.getOrNull()

    /**
     * 只让静态资源进磁盘缓存。
     *
     * OkHttp 在响应没有 Cache-Control 时会按 Last-Modified 猜一个保鲜期，接口 JSON
     * 一旦被猜中就会读到过期的会话/历史。这里给 JSON 明确打 no-store，
     * 图片（服务端声明了 `public, max-age=300`）照常缓存。
     */
    private val noStoreJson = Interceptor { chain ->
        val response = chain.proceed(chain.request())
        val subtype = response.body?.contentType()?.subtype.orEmpty()
        if (subtype.contains("json", ignoreCase = true)) {
            response.newBuilder().header("Cache-Control", "no-store").build()
        } else {
            response
        }
    }

    /**
     * 图片响应统一改写成「可长期缓存」。
     *
     * Coil 和 OkHttp 都按服务端给的 Cache-Control 办事，而服务端对图片的说法很保守：
     * `/api/artifact/{id}/svg` 直接是 `no-store`，表情/头像是 `max-age=300`，上传图
     * `max-age=3600`。照这个办的结果就是「加载过的图第二次还得问服务器」，断网必裂。
     *
     * 只改图片（Content-Type 是 image）的响应，并且放过 `persona/avatar|icon`：这两个地址
     * 是固定的、内容会换（用户换头像），保持原来的 5 分钟重新校验。其余图片地址（表情
     * 文件名、upload id、artifact id）都由内容决定，缓存 30 天没有陈旧风险。
     */
    private val imageCacheControl = Interceptor { chain ->
        val request = chain.request()
        val response = chain.proceed(request)
        val contentType = response.body?.contentType()?.toString()
        if (shouldCacheImageLocally(request.url.encodedPath, contentType)) {
            response.newBuilder()
                .header("Cache-Control", "public, max-age=$IMAGE_MAX_AGE_SECONDS")
                // no-store 常常和 Pragma 成对出现，留着它有的缓存实现照样会跳过写入
                .removeHeader("Pragma")
                .build()
        } else {
            response
        }
    }

    private val client: OkHttpClient = OkHttpClient.Builder()
        .cookieJar(cookieJar)
        // 服务端的静态资源（表情、头像、产物、安装包）都带 Cache-Control，
        // 给它们一块磁盘缓存：第二次打开直接命中，不用再走移动网络。
        .cache(httpCache)
        // 单域名开太多连接反而互相排队，8 条足够并行拉启动那几个接口
        .connectionPool(ConnectionPool(CHAT_CONNECTIONS, 5, TimeUnit.MINUTES))
        .connectTimeout(20, TimeUnit.SECONDS)
        .writeTimeout(30, TimeUnit.SECONDS)
        .readTimeout(90, TimeUnit.SECONDS)   // 流式回复的静默上限，和网页端一致
        .followRedirects(true)
        .followSslRedirects(true)
        .retryOnConnectionFailure(true)
        // JSON 接口一律不落缓存：会话列表/历史/上下文变了就得立刻看见
        .addNetworkInterceptor(noStoreJson)
        .build()

    /**
     * 图片、产物、安装包单独一份连接池。
     *
     * 聊天是一条几十秒的长连接，图片是几十条短请求；挤在同一个池子里时，
     * 表情一多就会把聊天那条连接挤出去，用户看到的就是「回复卡住」。
     */
    val imageClient: OkHttpClient = client.newBuilder()
        .connectionPool(ConnectionPool(IMAGE_CONNECTIONS, 5, TimeUnit.MINUTES))
        .readTimeout(30, TimeUnit.SECONDS)
        // 图片只走 Coil 自己的磁盘缓存，不再套一层 OkHttp Cache。
        //
        // 两层缓存各有一套保质期：Coil 从自己的快照里读 Cache-Control 判断要不要回源，
        // 而 OkHttp 命中自己的缓存时网络拦截器根本不会被调用——改写缓存头那步就被跳过，
        // Coil 的条目永远停在服务端的 5 分钟，于是一进前台所有图片都去"条件请求"一遍，
        // 全屏都是加载占位。留一层，判断才只有一个出处。
        .cache(null)
        // 图片的缓存头在这里改写，聊天的 JSON 响应不经过这条链
        .addNetworkInterceptor(imageCacheControl)
        .build()

    /**
     * 聊天（含补充）与停止这两个 POST 专用：关闭连接失败自动重试。
     * 自动重发可能造成重复提交，甚至把编号已变的轮次停错（增量文档 §4）。
     */
    private val noRetryClient: OkHttpClient = client.newBuilder()
        .connectionPool(ConnectionPool(CHAT_CONNECTIONS, 5, TimeUnit.MINUTES))
        .retryOnConnectionFailure(false)
        .build()

    /** 给 Coil / 产物下载复用的主客户端（带 cookie；聊天那条长连接也在它上面）。 */
    val httpClient: OkHttpClient get() = client

    private val jsonMedia = "application/json; charset=utf-8".toMediaType()

    @Volatile
    private var chatCall: Call? = null

    // ---------------- 登录态失效（401）全局通知 ----------------

    /** 每次登录/登出/失效都会 +1：只让「当前这一轮登录态」的 401 触发一次回登录页。 */
    private val authEpoch = java.util.concurrent.atomic.AtomicInteger(0)

    /** 受保护接口返回 401 时回调（在 OkHttp 线程上）；由 ViewModel 切主线程清理并跳登录页。 */
    @Volatile
    var onAuthLost: (() -> Unit)? = null

    /** 登录 / 注册成功后调用：让旧登录态发出的迟到 401 失效。 */
    fun beginSession() {
        authEpoch.incrementAndGet()
    }

    /** 退出登录 / 切换账号时调用。 */
    fun endSession() {
        authEpoch.incrementAndGet()
    }

    /** 登录态已失效（401）：只清本地凭据与缓存，不再向服务端发注销请求。 */
    fun clearSession() {
        runCatching { cookieJar.clear() }
        endSession()
        clearHttpCache()
    }

    /**
     * 当前登录态遇到 401：原子地推进 epoch，只有第一个 401 会触发回调，
     * 并发的其它 401 以及旧登录态迟到的 401 都不会再跳转第二次。
     */
    private fun notifyUnauthorized(epoch: Int, path: String) {
        if (!isProtectedAuthPath(path)) return
        if (authEpoch.compareAndSet(epoch, epoch + 1)) {
            onAuthLost?.invoke()
        }
    }

    // ---------------- 账号 ----------------

    /**
     * 登录：`identifier` 是「用户名或邮箱」。
     * 服务端只看是否含 `@`：含 `@` 按已绑定邮箱查，否则按用户名查。
     */
    suspend fun login(identifier: String, password: String): Account {
        val body = JSONObject().put("identifier", identifier).put("password", password).toString()
        val text = call("POST", "/api/auth/login", body)
        val user = JSONObject(text).optJSONObject("user")
        return parseAccount(user)
    }

    /** 当前登录用户 + 会话数 + 数据库状态（用户中心要显示的那几个数）。 */
    suspend fun me(): AccountInfo {
        val obj = JSONObject(call("GET", "/api/auth/me", null))
        return AccountInfo(
            account = parseAccount(obj.optJSONObject("user")),
            sessions = obj.optInt("sessions"),
            dbOk = obj.optBoolean("db", true),
        )
    }

    /** 探活：从后台切回来时用，不碰会话也不刷新 token。 */
    suspend fun ping(): Boolean = runCatching {
        JSONObject(call("GET", "/api/ping", null)).optBoolean("ok")
    }.getOrDefault(false)

    /**
     * 最新安装包（服务端 `static/app 目录里的 APK` 里版本号最大的那个）。
     * 没上传过 APK 时后端返回 404，这里吞掉返回 null。
     */
    suspend fun latestApk(): ApkInfo? = runCatching {
        val obj = JSONObject(call("GET", "/api/app/latest", null))
        ApkInfo(
            filename = obj.optString("filename"),
            version = obj.optString("version"),
            url = obj.optString("url").let { if (it.startsWith("http")) it else baseUrl + it },
            sizeMb = obj.optDouble("size_mb", 0.0),
            minAndroid = obj.optString("min_android"),
            updatedAt = obj.optLong("updated_at"),
        )
    }.getOrNull()

    /** 记住用户填的服务器地址（规范化后再存），返回实际生效的地址。 */
    fun saveServerUrl(raw: String): String = AppSettings.setBaseUrl(appContext, raw)

    /** 注册用图形验证码：后端返回 {id, image(data URL), ttl}。 */
    suspend fun captcha(): Captcha {
        val obj = JSONObject(call("GET", "/api/auth/captcha", null))
        return Captcha(
            id = obj.optString("id"),
            image = obj.optString("image"),
            ttl = obj.optInt("ttl", 300),
        )
    }

    /** 邀请制注册：用户名 + 密码 + 邀请码 + 图形验证码，成功即登录（后端会下发 cookie）。 */
    suspend fun register(
        name: String,
        password: String,
        invite: String,
        captchaId: String,
        captchaAnswer: String,
    ): Account {
        val body = JSONObject()
            .put("name", name)
            .put("password", password)
            .put("invite", invite)
            .put("captcha_id", captchaId)
            .put("captcha", captchaAnswer)
            .toString()
        val text = call("POST", "/api/auth/register", body)
        return parseAccount(JSONObject(text).optJSONObject("user"))
    }

    // ---------------- 邮箱注册 / 绑定 / 找回密码 ----------------

    /** 发送注册验证码（6 位数字，10 分钟有效；同一邮箱 60 秒一次）。 */
    suspend fun sendEmailCode(email: String): CodeSent {
        val body = JSONObject()
            .put("email", email)
            .put("purpose", "register")
            .toString()
        val reply = callRaw("POST", "/api/auth/email/send-code", body)
        val obj = runCatching { JSONObject(reply.body) }.getOrNull()
        return CodeSent(
            retryAfter = parseRetryAfter(reply.headers, obj) ?: 60,
            expiresIn = obj?.optInt("expires_in", 600) ?: 600,
        )
    }

    /** 邮箱验证码注册：不要求邀请码和图形验证码；成功后同样写登录 cookie。 */
    suspend fun registerWithEmail(
        name: String,
        password: String,
        email: String,
        code: String,
    ): Account {
        val body = JSONObject()
            .put("name", name)
            .put("password", password)
            .put("email", email)
            .put("code", code)
            .toString()
        val text = call("POST", "/api/auth/email/register", body)
        return parseAccount(JSONObject(text).optJSONObject("user"))
    }

    /** 发送绑定邮箱验证码（需要登录态）。 */
    suspend fun sendBindEmailCode(email: String): CodeSent {
        val body = JSONObject().put("email", email).toString()
        val reply = callRaw("POST", "/api/auth/email/bind/send-code", body)
        val obj = runCatching { JSONObject(reply.body) }.getOrNull()
        return CodeSent(
            retryAfter = parseRetryAfter(reply.headers, obj) ?: 60,
            expiresIn = obj?.optInt("expires_in", 600) ?: 600,
        )
    }

    /** 确认绑定邮箱，返回最新用户对象。 */
    suspend fun bindEmail(email: String, code: String): Account {
        val body = JSONObject().put("email", email).put("code", code).toString()
        val text = call("POST", "/api/auth/email/bind", body)
        return parseAccount(JSONObject(text).optJSONObject("user"))
    }

    /** 忘记密码第一步（按用户名查打码邮箱）。 */
    suspend fun passwordResetHint(identifier: String): ResetHint {
        val body = JSONObject().put("identifier", identifier).toString()
        return parseResetHint(call("POST", "/api/auth/password/reset/hint", body))
    }

    /**
     * 发送 15 分钟一次性改密码链接。
     * 直接用邮箱找回时 [identifier] 传 null；按用户名补全完整邮箱时传用户名，服务端会校验归属。
     */
    suspend fun requestPasswordReset(email: String, identifier: String? = null): CodeSent {
        val body = JSONObject().put("email", email)
        if (!identifier.isNullOrBlank()) body.put("identifier", identifier)
        val reply = callRaw("POST", "/api/auth/password/reset/request", body.toString())
        val obj = runCatching { JSONObject(reply.body) }.getOrNull()
        return CodeSent(
            retryAfter = parseRetryAfter(reply.headers, obj) ?: 60,
            expiresIn = obj?.optInt("expires_in", 900) ?: 900,
        )
    }

    suspend fun logout() {
        runCatching { call("POST", "/api/auth/logout", "{}") }
        cookieJar.clear()
        endSession()
    }

    /** 改密码：要先验旧密码，成功后会重新回到登录页。 */
    suspend fun changePassword(oldPassword: String, newPassword: String) {
        val body = JSONObject()
            .put("old_password", oldPassword)
            .put("new_password", newPassword)
            .toString()
        call("POST", "/api/auth/password", body)
    }

    // ---------------- 人设 / 会话 ----------------

    /** 上传附件：base64 data URL，服务端限 20MB / 最多 6 个 / 只收常见文档与源码扩展名。 */
    suspend fun uploadFile(name: String, dataUrl: String): UploadedFile {
        val body = JSONObject().put("name", name).put("data_url", dataUrl).toString()
        val text = call("POST", "/api/uploads/file", body)
        val file = JSONObject(text).optJSONObject("file")
            ?: throw DeckException(500, "上传失败：服务端没有返回文件信息")
        return UploadedFile(
            id = file.optString("id"),
            name = file.optString("name", name),
            size = file.optLong("size"),
        )
    }

    suspend fun persona(): Persona {
        val obj = JSONObject(call("GET", "/api/persona", null))
        return Persona(
            id = obj.optString("id"),
            name = obj.optString("name", "Agent"),
            selfName = obj.optString("self_name"),
            userName = obj.optString("user_name"),
            avatar = obj.optString("avatar"),
            welcome = obj.optString("welcome"),
            placeholder = obj.optString("placeholder"),
            statusOnline = obj.optString("status_online"),
            statusThinking = obj.optString("status_thinking"),
            theme = obj.optString("theme", "#5b6b8c"),
        )
    }

    /**
     * 头像换没换：只看响应头里的 ETag，不下载图。
     *
     * 服务端不支持 HEAD（405），所以用 `Range: bytes=0-0` 取 1 个字节，代价可以忽略。
     * 头像地址固定、内容会换，缓存又要留 30 天，只能靠这个标记决定要不要换缓存 key；
     * 否则只能「每次打开用户中心都重下一遍 137KB」，弱网下就是一片空白。
     *
     * @return ETag（没有就退回 Last-Modified）；请求失败返回 null
     */
    suspend fun avatarTag(url: String): String? = withContext(Dispatchers.IO) {
        runCatching {
            val request = Request.Builder()
                .url(url)
                .header("Range", "bytes=0-0")
                .build()
            imageClient.newCall(request).execute().use { response ->
                if (response.isSuccessful) {
                    response.header("ETag") ?: response.header("Last-Modified")
                } else {
                    null
                }
            }
        }.getOrNull()
    }

    suspend fun sessions(): List<SessionSummary> {
        val obj = JSONObject(call("GET", "/api/sessions", null))
        val array = obj.optJSONArray("sessions") ?: JSONArray()
        return (0 until array.length()).mapNotNull { index ->
            val item = array.optJSONObject(index) ?: return@mapNotNull null
            SessionSummary(
                id = item.optString("id"),
                title = item.optString("title", "新会话"),
                messages = item.optInt("messages"),
                updatedAt = item.optDouble("updated_at"),
            )
        }
    }

    suspend fun createSession(title: String = ""): SessionSummary {
        val body = JSONObject().put("title", title).toString()
        val obj = JSONObject(call("POST", "/api/sessions", body))
        val item = obj.optJSONObject("session") ?: throw DeckException(500, "服务端没返回新会话")
        return SessionSummary(
            id = item.optString("id"),
            title = item.optString("title", "新会话"),
            messages = item.optInt("messages"),
            updatedAt = item.optDouble("updated_at"),
        )
    }

    suspend fun deleteSession(id: String) {
        call("DELETE", "/api/sessions/$id", null)
    }

    // 注意：后端没有 PATCH /api/sessions/{id}（只有 GET/POST/DELETE），
    // 所以这里不提供「重命名会话」——以前那个方法发出去只会拿到 405。

    /**
     * 拉会话历史。
     *
     * 不传 [limit] 就是老行为（一次全量，`hasMore=false`），老服务端照样能用；
     * 传了就是分页：首屏 `limit=30`，往前翻 `limit=30&before=<oldestId>`。
     * 翻旧页时 [withContext] 传 false —— 上下文用量首屏已经拿过了，没必要再算一遍。
     */
    suspend fun history(
        id: String,
        limit: Int = 0,
        before: Long = 0L,
        withContext: Boolean = true,
        after: Long = 0L,
        anchor: Long = 0L,
        wholeTurns: Boolean = false,
    ): HistoryPage {
        val obj = JSONObject(
            call(
                "GET",
                historyPath(id, limit, before, withContext, after, anchor, wholeTurns),
                null,
            )
        )
        val session = obj.optJSONObject("session")
        val array = obj.optJSONArray("history") ?: JSONArray()
        val items = (0 until array.length()).mapNotNull { index ->
            val item = array.optJSONObject(index) ?: return@mapNotNull null
            val text = item.optString("text")
            if (text.isEmpty()) null else parseHistoryItem(item, text)
        }
        return HistoryPage(
            sessionId = session?.optString("id").orEmpty().ifEmpty { id },
            title = session?.optString("title").orEmpty(),
            history = items,
            context = parseContext(obj.optJSONObject("context")),
            hasMore = obj.optBoolean("has_more", false),
            oldestId = obj.optLong("oldest_id", 0L),
            newestId = obj.optLong("newest_id", 0L),
            hasNewer = obj.optBoolean("has_newer", false),
        )
    }

    /** 搜索本人全部会话的标题与可见正文（词只放请求体，避免写进访问日志 URL）。 */
    suspend fun search(query: String, limit: Int = 20, offset: Int = 0): SearchResult {
        val body = JSONObject()
            .put("q", query)
            .put("limit", limit)
            .put("offset", offset)
            .toString()
        val obj = JSONObject(call("POST", "/api/search", body))
        val array = obj.optJSONArray("items") ?: JSONArray()
        val items = (0 until array.length()).map { index ->
            val item = array.optJSONObject(index) ?: JSONObject()
            val mid = if (item.isNull("message_id")) null else item.optLong("message_id", 0L).takeIf { it > 0L }
            SearchHit(
                sessionId = item.optString("session_id"),
                title = item.optString("title"),
                messageId = mid,
                role = item.optString("role"),
                snippet = item.optString("snippet"),
            )
        }
        return SearchResult(items = items, hasMore = obj.optBoolean("has_more", false))
    }

    /** 从这里创建分支：只复制到 messageId 为止的可见文字，原会话不变。 */
    suspend fun branch(sessionId: String, messageId: Long): SessionSummary {
        val body = JSONObject().put("message_id", messageId).toString()
        val obj = JSONObject(call("POST", "/api/sessions/$sessionId/branch", body))
        return SessionSummary(
            id = obj.optString("id"),
            title = obj.optString("title", "分支"),
        )
    }

    // ---------------- 稍后发送队列 ----------------

    suspend fun queue(sessionId: String): QueueSnapshot =
        parseQueueSnapshot(call("GET", "/api/sessions/$sessionId/queue", null))

    suspend fun enqueueQueue(sessionId: String, body: String): QueueSnapshot =
        parseQueueSnapshot(call("POST", "/api/sessions/$sessionId/queue", body))

    suspend fun editQueueItem(sessionId: String, itemId: Long, message: String, version: Long): QueueSnapshot {
        val body = JSONObject().put("message", message).put("version", version).toString()
        return parseQueueSnapshot(call("PATCH", "/api/sessions/$sessionId/queue/$itemId", body))
    }

    suspend fun deleteQueueItem(sessionId: String, itemId: Long, version: Long): QueueSnapshot =
        parseQueueSnapshot(call("DELETE", "/api/sessions/$sessionId/queue/$itemId?version=$version", null))

    suspend fun resumeQueue(sessionId: String, itemId: Long, version: Long): QueueSnapshot {
        val body = JSONObject().put("id", itemId).put("version", version).toString()
        return parseQueueSnapshot(call("POST", "/api/sessions/$sessionId/queue/resume", body))
    }

    private fun parseQueueSnapshot(text: String): QueueSnapshot {
        val obj = JSONObject(text)
        val array = obj.optJSONArray("items") ?: JSONArray()
        val items = (0 until array.length()).map { index ->
            val item = array.optJSONObject(index) ?: JSONObject()
            QueueItem(
                id = item.optLong("id", 0L),
                version = item.optLong("version", 0L),
                requestId = item.optString("request_id"),
                message = item.optString("message"),
                thinking = if (item.isNull("thinking")) null else item.optBoolean("thinking"),
                replyTo = if (item.isNull("reply_to")) null else item.optLong("reply_to", 0L),
                replyTurnId = if (item.isNull("reply_turn_id")) null else item.optString("reply_turn_id"),
                replySegment = if (item.isNull("reply_segment")) null else item.optInt("reply_segment"),
                quote = if (item.isNull("quote")) null else item.optString("quote"),
            )
        }
        return QueueSnapshot(
            running = obj.optBoolean("running", false),
            turnId = obj.optString("turn_id"),
            paused = obj.optBoolean("paused", false),
            reason = obj.optString("reason"),
            items = items,
        )
    }

    // ---------------- 回答带入的记忆来源 ----------------

    suspend fun answerMemories(sessionId: String, messageId: Long): AnswerMemoryTrace {
        val reply = callRaw("GET", "/api/sessions/$sessionId/messages/$messageId/memories", null)
        val obj = JSONObject(reply.body)
        val array = obj.optJSONArray("items") ?: JSONArray()
        val items = (0 until array.length()).map { index ->
            val item = array.optJSONObject(index) ?: JSONObject()
            AnswerMemoryItem(
                source = item.optString("source"),
                id = item.optLong("id", 0L),
                kind = item.optString("kind"),
                basis = item.optString("basis"),
                day = item.optString("day"),
                text = item.optString("text"),
            )
        }
        return AnswerMemoryTrace(items, reply.headers["X-Memory-Scope"].orEmpty())
    }

    /** 纠正一条来源记忆：只按 source 选接口，带登录 Cookie、X-Memory-Action 与原 scope。 */
    suspend fun editAnswerMemory(source: String, id: Long, text: String, scope: String) {
        val path = if (source == "growth") "/api/memory/growth/$id" else "/api/memory/$id"
        if (source != "memory" && source != "growth") throw DeckException(400, "未知的记忆来源")
        callRaw(
            "PATCH",
            path,
            JSONObject().put("text", text).toString(),
            mapOf("X-Memory-Action" to "1", "X-Memory-Scope" to scope),
        )
    }

    suspend fun contextUsage(sessionId: String): ContextUsage {
        val obj = JSONObject(call("GET", "/api/context?session_id=$sessionId", null))
        return parseContext(obj)
    }

    /**
     * 会话的任务清单快照（`GET /api/sessions/{id}/todo`）。
     *
     * 历史消息里只有正文，Todo 是单独存的，所以打开会话要额外拉一次，
     * 否则切回来就只剩一张「执行过程」，用户不知道这轮本该有几步。
     * 老服务端没有这个路由（404），按「没有清单」处理，不报错。
     */
    suspend fun sessionTodo(sessionId: String): List<TodoItem> = runCatching {
        val obj = JSONObject(call("GET", "/api/sessions/$sessionId/todo", null))
        parseTodoItems(obj.optJSONArray("todos"))
    }.getOrDefault(emptyList())

    /** 表情包清单：{心情: [文件名, ...]}。 */
    suspend fun stickers(): Map<String, List<String>> {
        val obj = JSONObject(call("GET", "/api/stickers", null))
        val out = LinkedHashMap<String, List<String>>()
        for (mood in obj.keys()) {
            val array = obj.optJSONArray(mood) ?: continue
            val names = stickerNames(array)
            if (names.isNotEmpty()) out[mood] = names
        }
        return out
    }

    // ---------------- 聊天（SSE） ----------------

    /**
     * 发一条消息，把事件一条条回调出来。函数返回即代表这条流结束（正常或异常）。
     * [onEvent] 在 IO 线程上被调用，切回主线程是 ViewModel 的事。
     *
     * [afterTurnId] 非空 = 「插嘴」补充：服务端只接受刚刚停止并保存成功的上一轮，
     * 响应头必须带非空且不同的新 `X-Turn-Id`；首响应头最多等 15 秒（文档 §2.3 / §4）。
     * [onTurnId] 在读到响应头后、消费第一帧前回调（可能为空串 = 老服务端没给编号）。
     * [onEventId] 每条事件处理完后回调它的 SSE 序号（`id:`），续读时按它算 `since`。
     * [onDone] 读到字面量 `[DONE]` 时回调；连接提前结束不会触发。
     *
     * 这两个 POST 用 [noRetryClient]（关闭底层自动重试），避免重复提交。
     */
    suspend fun streamChat(
        sessionId: String,
        message: String,
        images: List<String> = emptyList(),
        thinking: Boolean = true,
        files: List<String> = emptyList(),
        afterTurnId: String? = null,
        replyTo: Long? = null,
        replyTurnId: String? = null,
        replySegment: Int? = null,
        quote: String? = null,
        onTurnId: (String) -> Unit = {},
        onEvent: (ChatEvent) -> Unit,
        onEventId: (Int) -> Unit = {},
        onDone: () -> Unit = {},
        /**
         * 每读到一行就回调一次（心跳注释行也算），参数是已收到的事件条数。
         *
         * 切回前台时靠它判断这条连接是不是已经半死：进程在后台被系统冻结时，
         * socket 那头早断了这边也收不到异常，只有「多久没来过字节」是可信信号。
         */
        onTick: (received: Int) -> Unit = {},
    ) = withContext(Dispatchers.IO) {
        val payload = JSONObject()
            .put("session_id", sessionId)
            .put("message", message)
            .put("thinking", thinking)
        if (afterTurnId != null) payload.put("after_turn_id", afterTurnId)
        if (replyTo != null && replyTo > 0L) payload.put("reply_to", replyTo)
        if (!replyTurnId.isNullOrBlank()) {
            payload.put("reply_turn_id", replyTurnId)
            // 0 是有效段号，必须原样保留为数字
            if (replySegment != null && replySegment >= 0) payload.put("reply_segment", replySegment)
        }
        if (!quote.isNullOrBlank()) payload.put("quote", quote)
        if (images.isNotEmpty()) {
            val array = JSONArray()
            images.forEach { array.put(it) }
            payload.put("images", array)
        }
        if (files.isNotEmpty()) {
            val array = JSONArray()
            files.forEach { id -> array.put(JSONObject().put("id", id)) }
            payload.put("files", array)
        }

        val request = Request.Builder()
            .url("$baseUrl/api/chat")
            .header("Accept", "text/event-stream")
            // 声明支持交互：服务端才会给模型 ask_user（老客户端不带就退回纯文本提问）
            .header("X-Client-Capabilities", "interactive")
            .header("User-Agent", USER_AGENT)
            .post(payload.toString().toRequestBody(jsonMedia))
            .build()

        val call = noRetryClient.newCall(request)
        chatCall = call
        val epoch = authEpoch.get()
        val gotHeaders = java.util.concurrent.atomic.AtomicBoolean(false)
        try {
            coroutineScope {
                // 只有补充才带「等首响应头 15 秒」的上限；普通发送沿用读超时。
                val watchdog = if (afterTurnId != null) launch(Dispatchers.Default) {
                    delay(FOLLOWUP_HEADER_TIMEOUT_MS)
                    if (!gotHeaders.get()) call.cancel()
                } else null
                try {
                    call.execute().use { response ->
                        gotHeaders.set(true)
                        watchdog?.cancel()
                        if (response.code == 401) notifyUnauthorized(epoch, "/api/chat")
                        if (!response.isSuccessful) throw errorFrom(response)
                        val turnHeader = response.header("X-Turn-Id").orEmpty().trim()
                        if (afterTurnId != null && !validFollowupTurnId(turnHeader, afterTurnId)) {
                            // 补充没拿到有效新编号：结果未知，不能当成功，也不能自动重发。
                            throw DeckException(502, "无法确认新的回复编号，补充已保留，请核对会话")
                        }
                        onTurnId(turnHeader)
                        val source = response.body?.source()
                            ?: throw DeckException(500, "服务端没有返回内容")
                        var received = 0
                        var pendingId = -1
                        while (true) {
                            val line = source.readUtf8Line() ?: break
                            if (line.startsWith("id:")) {
                                pendingId = line.substring(3).trim().toIntOrNull() ?: pendingId
                                continue
                            }
                            val isData = line.startsWith("data:")
                            val data = if (isData) line.substring(5).trim() else ""
                            if (isData && data == "[DONE]") {
                                onDone()
                                break
                            }
                            if (isData) received++
                            // 先报活再分发：心跳行（": keep-alive"）也算连接还活着
                            onTick(received)
                            if (isData) {
                                val eventId = pendingId
                                pendingId = -1
                                val parsed = parseEvent(data)
                                if (parsed != null) onEvent(parsed)
                                // 未知编号事件跳过内容但照常推进游标
                                if (eventId >= 0) onEventId(eventId)
                            }
                        }
                    }
                } finally {
                    watchdog?.cancel()
                }
            }
        } finally {
            chatCall = null
        }
    }

    fun cancelChat() {
        chatCall?.cancel()
    }

    // ---------------- 后台续跑 ----------------

    /**
     * 这一轮还在不在服务器上跑。
     *
     * 生成已经跟 HTTP 连接解耦了（服务端后台线程跑，连接只是订阅者），所以 App 被杀掉
     * 再打开时，这一轮很可能还在写——切回前台问一句，还在就把画面接回去。
     * `running` 与 `cancelled` 都看当前账号自己那一轮；缓存禁用（no-store）。
     */
    suspend fun liveState(sessionId: String): LiveState {
        val obj = JSONObject(call("GET", "/api/chat/live?session_id=$sessionId", null))
        return parseLiveState(obj)
    }

    /**
     * 叫停服务器上这一轮（`POST /api/chat/stop`），带上本机绑定的 `turn_id`。
     *
     * 返回 true 仅当 HTTP 成功且响应 JSON 明确 `ok:true`（本机这次请求被受理）。
     * `ok:false`（正常收尾、另一台设备先停、编号已变）一律当未受理。
     * 10 秒超时、断网、401 等也返回 false；401 照常走统一登录失效流程。
     * 不碰本地 SSE 连接：原流还要继续收 `stopped` 和 `[DONE]`。
     */
    suspend fun requestStop(sessionId: String, turnId: String? = null): StopResult =
        withContext(Dispatchers.IO) {
            val epoch = authEpoch.get()
            val payload = JSONObject().put("session_id", sessionId)
            if (!turnId.isNullOrBlank()) payload.put("turn_id", turnId)
            val request = Request.Builder()
                .url("$baseUrl/api/chat/stop")
                .header("Accept", "application/json")
                .header("User-Agent", USER_AGENT)
                .post(payload.toString().toRequestBody(jsonMedia))
                .build()
            val call = noRetryClient.newCall(request)
            call.timeout().timeout(STOP_REQUEST_TIMEOUT_MS, TimeUnit.MILLISECONDS)
            try {
                call.execute().use { response ->
                    if (response.code == 401) notifyUnauthorized(epoch, "/api/chat/stop")
                    if (response.code == 404) return@withContext StopResult(false, "没有在跑的回复")
                    if (!response.isSuccessful) return@withContext StopResult(false, "")
                    val obj = runCatching { JSONObject(response.body?.string().orEmpty()) }.getOrNull()
                    val ok = obj?.optBoolean("ok", false) == true
                    StopResult(ok, if (ok) "" else obj?.optString("reason").orEmpty())
                }
            } catch (cancel: CancellationException) {
                throw cancel
            } catch (error: Exception) {
                StopResult(false, "")
            }
        }

    /**
     * 接着收一轮已经跑了一半的回复（断线重连）。
     *
     * [since] 是已经处理到的事件编号 + 1（`id: 17` 已处理就传 18）；传 0 就是整轮重放。
     * [expectedTurnId] 非空时先核对响应头 `X-Turn-Id`，不一致立即抛出
     * [TurnMismatchException]，期间的任何事件都不会被应用（文档 §3）。
     */
    suspend fun streamLive(
        sessionId: String,
        since: Int,
        expectedTurnId: String = "",
        onTurnId: (String) -> Unit = {},
        onEvent: (ChatEvent) -> Unit,
        onEventId: (Int) -> Unit = {},
        onDone: () -> Unit = {},
        onTick: (received: Int) -> Unit = {},
    ) = withContext(Dispatchers.IO) {
        val turnQuery = if (expectedTurnId.isNotBlank()) "&turn_id=${queryEncode(expectedTurnId)}" else ""
        val request = Request.Builder()
            .url("$baseUrl/api/chat/live/stream?session_id=$sessionId&since=${since.coerceAtLeast(0)}$turnQuery")
            .header("Accept", "text/event-stream")
            .header("User-Agent", USER_AGENT)
            .get()
            .build()

        val call = client.newCall(request)
        chatCall = call
        val epoch = authEpoch.get()
        try {
            call.execute().use { response ->
                if (response.code == 401) notifyUnauthorized(epoch, "/api/chat/live/stream")
                if (!response.isSuccessful) throw errorFrom(response)
                val header = response.header("X-Turn-Id").orEmpty().trim()
                if (expectedTurnId.isNotBlank() && header != expectedTurnId) {
                    throw TurnMismatchException("回复轮次已切换")
                }
                // 老服务端没有 X-Turn-Id：按无轮次模式继续重放
                onTurnId(header)
                val source = response.body?.source()
                    ?: throw DeckException(500, "服务端没有返回内容")
                var received = 0
                var pendingId = -1
                while (true) {
                    val line = source.readUtf8Line() ?: break
                    if (line.startsWith("id:")) {
                        pendingId = line.substring(3).trim().toIntOrNull() ?: pendingId
                        continue
                    }
                    val isData = line.startsWith("data:")
                    val data = if (isData) line.substring(5).trim() else ""
                    if (isData && data == "[DONE]") {
                        onDone()
                        break
                    }
                    if (isData) received++
                    onTick(received)
                    if (isData) {
                        val eventId = pendingId
                        pendingId = -1
                        val parsed = parseEvent(data)
                        if (parsed != null) onEvent(parsed)
                        if (eventId >= 0) onEventId(eventId)
                    }
                }
            }
        } finally {
            chatCall = null
        }
    }

    /** 把 SSO cookie 同步给 WebView，让正文里的 /api/uploads/xxx 图片也能加载。 */
    fun syncWebViewCookie() {
        val httpUrl = baseUrl.toHttpUrlOrNull() ?: return
        val cookie = cookieJar.cookieHeader(httpUrl) ?: return
        runCatching {
            android.webkit.CookieManager.getInstance().setCookie(baseUrl, cookie)
            android.webkit.CookieManager.getInstance().flush()
        }
    }

    // ---------------- 技能 ----------------

    /**
     * 服务器上已安装的技能（只读）。
     *
     * 接口是公开的（网页端侧边栏也直接拉），字段 `description_zh` 是后台维护的中文说明，
     * 没维护过的老技能只有英文 `description`，前端自己兜底。
     */
    suspend fun skills(): List<SkillInfo> {
        val obj = JSONObject(call("GET", "/api/skills", null))
        val array = obj.optJSONArray("skills") ?: JSONArray()
        return (0 until array.length()).mapNotNull { index ->
            val item = array.optJSONObject(index) ?: return@mapNotNull null
            val name = item.optString("name")
            if (name.isBlank()) null else SkillInfo(
                name = name,
                descriptionZh = item.optString("description_zh"),
                description = item.optString("description"),
            )
        }
    }

    // ---------------- 视频任务 ----------------

    /**
     * 我的视频任务（只列自己的）。
     *
     * 生成走对话里的 `generate_video` 工具，App 这边不提交、也不轮询远端渲染服务：
     * 打开页面时拉一次，有任务在跑时页面自己每 10 秒再拉一次，服务端那边带冷却。
     */
    suspend fun videos(): VideoFeed {
        val obj = JSONObject(call("GET", "/api/videos", null))
        val array = obj.optJSONArray("items") ?: JSONArray()
        val items = (0 until array.length()).mapNotNull { index ->
            array.optJSONObject(index)?.let { parseVideo(it) }
        }
        val summary = obj.optJSONObject("summary")
        return VideoFeed(
            items = items,
            active = summary?.optInt("active") ?: items.count { it.active },
            done = summary?.optInt("done") ?: items.count { it.state == "done" },
            total = summary?.optInt("total") ?: items.size,
            configured = obj.optBoolean("configured", true),
        )
    }

    /** 取消排队中的任务（已经在渲染的会被服务端拒掉，原因直接给用户看）。 */
    suspend fun cancelVideo(id: String) {
        call("POST", "/api/videos/$id/cancel", "{}")
    }

    /** 从列表里删掉一条记录（只删记录，远端产物不动）。 */
    suspend fun deleteVideo(id: String) {
        call("DELETE", "/api/videos/$id", null)
    }

    /** 成片地址：服务端代理，走登录 cookie，令牌不出服务端。 */
    fun videoFileUrl(id: String): String = baseUrl.trimEnd('/') + "/api/videos/" + id + "/file"

    private fun parseVideo(item: JSONObject): VideoJob {
        val position = if (item.isNull("position")) null else item.optInt("position")
        return VideoJob(
            id = item.optString("id"),
            topic = item.optString("topic"),
            title = item.optString("title"),
            state = item.optString("state").ifBlank { "queued" },
            stageText = item.optString("stage_text"),
            percent = item.optInt("percent"),
            position = position,
            error = item.optString("error"),
            duration = item.optInt("duration"),
            durationSeconds = item.optDouble("duration_seconds", 0.0),
            tts = item.optBoolean("tts", true),
            createdAt = item.optDouble("created_at", 0.0),
            eta = item.optString("eta"),
        )
    }

    // ---------------- 用户反馈 ----------------

    /** 提一条反馈。图片是 data URL 列表，服务端会自己落盘并按 id 归档。 */
    suspend fun submitIssue(title: String, body: String, images: List<String>): IssueItem {
        val pictures = JSONArray()
        images.forEach { pictures.put(it) }
        val payload = JSONObject()
            .put("title", title)
            .put("body", body)
            .put("images", pictures)
            .toString()
        val obj = JSONObject(call("POST", "/api/issues", payload))
        return parseIssue(obj.optJSONObject("issue"))
    }

    /** 我提过的反馈，新的在前（服务端已经排好序）。 */
    suspend fun myIssues(): List<IssueItem> {
        val obj = JSONObject(call("GET", "/api/issues/mine", null))
        val array = obj.optJSONArray("issues") ?: JSONArray()
        return (0 until array.length()).mapNotNull { index ->
            array.optJSONObject(index)?.let { parseIssue(it) }
        }
    }

    /** 反馈里的图片要走 cookie 才能看，交给 Coil 用同一个 client 加载。 */
    fun issueImageUrl(issueId: Long, name: String): String =
        baseUrl.trimEnd('/') + "/api/issues/image/" + issueId + "/" + name

    private fun parseIssue(obj: JSONObject?): IssueItem {
        if (obj == null) return IssueItem()
        val array = obj.optJSONArray("images") ?: JSONArray()
        return IssueItem(
            id = obj.optLong("id"),
            title = obj.optString("title"),
            body = obj.optString("body"),
            status = obj.optString("status").ifBlank { "pending" },
            adminNote = obj.optString("admin_note"),
            createdAt = obj.optDouble("created_at", 0.0),
            images = (0 until array.length()).mapNotNull { index ->
                array.optString(index).takeIf { it.isNotBlank() }
            },
        )
    }

    // ---- 小鱼协作（双鱼与星海 20261226 文档 02） ----

    /**
     * 读小鱼任务。
     *
     * - 传 [batch] 读该批；不传读当前主会话历史（新到旧，每次最多 20 条）。
     * - 历史翻页传 [before] = 上一页最后一项的 cursor（不能用时间或 slot 代替）。
     * - 只带当前登录 Cookie，不传用户 ID。
     */
    suspend fun shoal(sessionId: String, batch: String? = null, before: Long? = null): List<ShoalItem> {
        val path = buildString {
            append("/api/shoal?session_id=").append(queryEncode(sessionId))
            if (!batch.isNullOrBlank()) append("&batch=").append(queryEncode(batch))
            if (before != null && before > 0L) append("&before=").append(before)
        }
        return parseShoalItems(call("GET", path, null))
    }

    /**
     * 单独停止一条小鱼：`{"ok":true}` 只代表收到停止请求，已发出的请求/工具可能还要等返回；
     * `false` 可能已经结束，刷新即可。失败抛 [DeckException]（400/401/404…）。
     */
    suspend fun stopShoal(sessionId: String, id: String): Boolean {
        val body = JSONObject().put("session_id", sessionId).put("id", id).toString()
        val reply = callRaw("POST", "/api/shoal/stop", body, mapOf("X-Fish-Action" to "1"))
        return runCatching { JSONObject(reply.body).optBoolean("ok") }.getOrDefault(false)
    }

    private fun queryEncode(value: String): String =
        runCatching { java.net.URLEncoder.encode(value, "UTF-8") }.getOrDefault(value)

    // ---------------- 内部 ----------------

    /**
     * 退出登录 / 换服务器时清掉磁盘缓存。
     *
     * 缓存里的图片大多是公开的，但 `/api/uploads/...` 是带登录态才看得到的，
     * 换个人登录就不该还能从缓存里翻出来。
     */
    fun clearHttpCache() {
        runCatching { httpCache?.evictAll() }
    }

    private suspend fun call(method: String, path: String, body: String?): String =
        callRaw(method, path, body).body

    /** 一次接口调用的结果：响应体 + 响应头（记忆接口要从 `X-Memory-Scope` 里拿作用域）。 */
    private data class ApiReply(val body: String, val headers: okhttp3.Headers)

    private suspend fun callRaw(
        method: String,
        path: String,
        body: String?,
        headers: Map<String, String> = emptyMap(),
    ): ApiReply = withContext(Dispatchers.IO) {
        val builder = Request.Builder()
            .url(baseUrl + path)
            .header("Accept", "application/json")
            .header("User-Agent", USER_AGENT)
        headers.forEach { (name, value) -> builder.header(name, value) }
        when (method) {
            "GET" -> builder.get()
            "DELETE" -> builder.delete()
            "PATCH" -> builder.patch((body ?: "{}").toRequestBody(jsonMedia))
            "PUT" -> builder.put((body ?: "{}").toRequestBody(jsonMedia))
            else -> builder.post((body ?: "{}").toRequestBody(jsonMedia))
        }
        val epoch = authEpoch.get()
        client.newCall(builder.build()).execute().use { response ->
            if (response.code == 401) notifyUnauthorized(epoch, path)
            if (!response.isSuccessful) throw errorFrom(response)
            ApiReply(response.body?.string().orEmpty(), response.headers)
        }
    }

    // ---------------- 个人记忆（20261219 文档 §5） ----------------

    /** 读当前账号的记忆快照；响应头里带 `X-Memory-Scope`，写操作要用。 */
    suspend fun memory(): MemorySnapshot {
        val reply = callRaw("GET", "/api/memory", null)
        return parseMemorySnapshot(reply.body, reply.headers["X-Memory-Scope"].orEmpty())
    }

    /** 开/关记忆（关闭保留已有条目，只是不再召回/保存）。 */
    suspend fun setMemoryEnabled(enabled: Boolean, scope: String): MemorySnapshot =
        memoryWrite("PUT", "/api/memory", JSONObject().put("enabled", enabled).toString(), scope)

    /** 编辑一条记忆（单条最多 160 字，服务端还会校验）。 */
    suspend fun editMemory(id: Long, text: String, scope: String): MemorySnapshot =
        memoryWrite("PATCH", "/api/memory/$id", JSONObject().put("text", text).toString(), scope)

    /** 删除一条记忆。 */
    suspend fun deleteMemory(id: Long, scope: String): MemorySnapshot =
        memoryWrite("DELETE", "/api/memory/$id", null, scope)

    /** 清空全部记忆（保留开关状态）。 */
    suspend fun clearMemory(scope: String): MemorySnapshot =
        memoryWrite("DELETE", "/api/memory", null, scope)

    // ---- 成长记忆（长期画像 / 日记 / 回顾，「20261226 邮箱与记忆中心」） ----

    /**
     * 成长快照。旧服务端没有这个路由会返回 404，由调用方降级成「只有旧列表」。
     * 注意：scope 单独从响应头取，调用方还要校验它和 `/api/memory` 的一致。
     */
    suspend fun memoryGrowth(): MemoryGrowthSnapshot {
        val reply = callRaw("GET", "/api/memory/growth", null)
        return parseMemoryGrowthSnapshot(reply.body, reply.headers["X-Memory-Scope"].orEmpty())
    }

    /** 手动提交历史回顾：days=7 / 30 / 0（全部）。仅入队，不是同步生成；调用方需二次确认。 */
    suspend fun reviewMemory(days: Int, scope: String): MemoryGrowthSnapshot =
        growthWrite(
            "POST",
            "/api/memory/growth/review",
            JSONObject().put("days", days).toString(),
            scope,
        )

    /** 编辑一条成长记忆（日记最多 600 字，其它 160 字；服务端会标 edited）。 */
    suspend fun editGrowthEntry(id: Long, text: String, scope: String): MemoryGrowthSnapshot =
        growthWrite(
            "PATCH",
            "/api/memory/growth/$id",
            JSONObject().put("text", text).toString(),
            scope,
        )

    /** 删除一条成长记忆。 */
    suspend fun deleteGrowthEntry(id: Long, scope: String): MemoryGrowthSnapshot =
        growthWrite("DELETE", "/api/memory/growth/$id", null, scope)

    /**
     * 确认推断条目（`POST /api/memory/growth/confirm`）。
     *
     * 只允许确认 `basis=inferred` 的非日记条目（服务端整批校验：任一条已变化 / 已删除 /
     * 分类不符 / 已关闭都会整批失败，不会部分写入）。调用方只传当前分类已显示的 id。
     */
    suspend fun confirmGrowthEntries(ids: List<Long>, scope: String): MemoryGrowthSnapshot =
        growthWrite(
            "POST",
            "/api/memory/growth/confirm",
            JSONObject().put("ids", JSONArray(ids)).toString(),
            scope,
        )

    private suspend fun growthWrite(
        method: String,
        path: String,
        body: String?,
        scope: String,
    ): MemoryGrowthSnapshot {
        val reply = callRaw(
            method,
            path,
            body,
            mapOf(
                "X-Memory-Action" to "1",
                "X-Memory-Scope" to scope,
            ),
        )
        val nextScope = reply.headers["X-Memory-Scope"].orEmpty().ifEmpty { scope }
        return parseMemoryGrowthSnapshot(reply.body, nextScope)
    }

    /**
     * 记忆写请求：必须带 `X-Memory-Action: 1` + 最近一次 GET 带回的 `X-Memory-Scope`，
     * 服务端据此挡掉旧面板 / 旧账号的写入（不匹配是 412）。
     */
    private suspend fun memoryWrite(
        method: String,
        path: String,
        body: String?,
        scope: String,
    ): MemorySnapshot {
        val reply = callRaw(
            method,
            path,
            body,
            mapOf(
                "X-Memory-Action" to "1",
                "X-Memory-Scope" to scope,
            ),
        )
        // 写操作的成功返回也是最新快照：界面必须以它为准，不本地猜
        val nextScope = reply.headers["X-Memory-Scope"].orEmpty().ifEmpty { scope }
        return parseMemorySnapshot(reply.body, nextScope)
    }

    private fun errorFrom(response: Response): DeckException {
        val raw = runCatching { response.body?.string() }.getOrNull().orEmpty()
        var detail = ""
        var banned = false
        val obj = runCatching { JSONObject(raw) }.getOrNull()
        if (obj != null) {
            detail = obj.optString("detail")
            banned = obj.optBoolean("banned")
        }
        val message = when {
            detail.isNotEmpty() -> detail
            response.code == 401 -> "登录已失效，请重新登录"
            response.code == 403 && banned -> "账号被封禁，请联系管理员"
            response.code == 429 -> "操作太频繁，稍后再试"
            response.code == 503 -> "服务暂时不可用，请稍后再试"
            else -> "服务返回 ${response.code}"
        }
        return DeckException(response.code, message, parseRetryAfter(response.headers, obj))
    }

    private fun parseContext(obj: JSONObject?): ContextUsage {
        if (obj == null) return ContextUsage()
        // /api/sessions/{id}/messages 里的 context 不带 known 字段，有 limit 就算已知
        val known = if (obj.has("known")) obj.optBoolean("known") else obj.optInt("limit") > 0
        return ContextUsage(
            known = known,
            tokens = obj.optInt("tokens"),
            limit = obj.optInt("limit"),
            percent = obj.optDouble("percent", 0.0),
            messages = obj.optInt("messages"),
        )
    }

    /** 解析一条 SSE 的 data 段；坏 JSON 直接丢掉（和网页端行为一致）。 */
    private fun parseHistoryItem(item: JSONObject, text: String): HistoryItem {
        val turnId = item.optString("turn_id").trim()
        val segment = if (item.has("segment") && !item.isNull("segment")) item.optInt("segment") else null
        val reply = item.optJSONObject("reply")?.let {
            ReplyRef(it.optLong("id", 0L), it.optString("role"), it.optString("text"))
        }
        val await = item.optJSONObject("await_user")?.let { obj ->
            val options = ArrayList<String>()
            obj.optJSONArray("options")?.let { arr ->
                for (i in 0 until arr.length()) {
                    val o = arr.optString(i).trim()
                    if (o.isNotEmpty()) options.add(o)
                }
            }
            AwaitUserInfo(
                question = obj.optString("question").trim(),
                options = options,
                allowCustom = obj.optBoolean("allow_custom", true),
            )
        }
        return HistoryItem(
            role = item.optString("role"),
            text = text,
            id = item.optLong("id", 0L),
            turnId = turnId,
            segment = segment,
            reply = reply,
            memoryCount = item.optInt("memory_count", 0),
            awaitUser = await,
        )
    }

    private fun parseEvent(data: String): ChatEvent? {
        val obj = try {
            JSONObject(data)
        } catch (error: JSONException) {
            return null
        }
        return when (obj.optString("type")) {
            "thinking" -> ChatEvent.Thinking(obj.optString("text"))
            "content" -> ChatEvent.Content(obj.optString("text"))
            "tool_pending" -> ChatEvent.ToolPending(obj.optString("name"))
            "tool_start" -> ChatEvent.ToolStart(
                name = obj.optString("name"),
                arguments = obj.optString("arguments"),
            )
            "tool_end" -> ChatEvent.ToolEnd(
                name = obj.optString("name"),
                result = obj.optString("result"),
            )
            "sticker" -> ChatEvent.Sticker(
                mood = obj.optString("mood"),
                name = obj.optString("name"),
            )
            "artifact" -> parseArtifact(obj)
            // 旧成品让位通知：服务端保证它先于新 artifact 事件到达。
            // 只撤旧卡，不在这里画新卡（新卡由紧跟的 artifact 事件负责）。
            "artifact_superseded" -> parseArtifactSuperseded(obj)

            "await_user" -> parseAwaitUser(obj)
            // 显式任务清单：每次都是完整列表，客户端原地替换同一张卡
            "todo" -> ChatEvent.Todo(parseTodoItems(obj.optJSONArray("todos")))
            // 最终回答锚点：服务端在最终正文之后发，收尾时按它切组
            "answer" -> ChatEvent.Answer
            "shoal" -> parseShoalChatEvent(obj)
            "stopped" -> parseStoppedEvent(obj)
            "message_ids" -> parseMessageIds(obj)
            "answer_break" -> ChatEvent.AnswerBreak
            "cut" -> ChatEvent.Cut(obj.optString("reason"))
            "compressed" -> ChatEvent.Compressed(
                dropped = obj.optInt("dropped"),
                beforeTokens = obj.optInt("before_tokens"),
                afterTokens = obj.optInt("after_tokens"),
            )
            // 限速排队 / 工具熔断 / 工具组被关掉…… 网页端 noticeBubble() 处理的就是它
            "notice" -> ChatEvent.Notice(obj.optString("text"))
            "done" -> ChatEvent.Done(parseContext(obj.optJSONObject("context")))
            "error" -> ChatEvent.Error(obj.optString("message"))
            else -> ChatEvent.Unknown(obj.optString("type"))
        }
    }

    private companion object {
        const val USER_AGENT = "AgentDeck-Android/1.0"

        /** 静态资源磁盘缓存上限：整套表情（约 3.3MB）+ 若干产物图绰绰有余。 */
        const val HTTP_CACHE_BYTES = 50L * 1024 * 1024

        /** 聊天/接口连接的池子上限；图片另开一个池，互不抢占。 */
        const val CHAT_CONNECTIONS = 8
        const val IMAGE_CONNECTIONS = 4

        /** 图片在本地留 30 天：表情、上传图、产物图都是内容定址，不需要频繁回源。 */
        const val IMAGE_MAX_AGE_SECONDS = 30L * 24 * 60 * 60
    }
}

/**
 * 这个响应要不要被改写成「可长期缓存」。
 *
 * 图片才留：头像、图标、表情、上传图、产物图（含 `/api/artifact/{id}/svg`，服务端给它打的是
 * no-store，不改写的话 Coil 一张都不会落盘）。服务端对这些图给的保质期都很短
 * （头像/表情 5 分钟、上传图 1 小时），不改写就是「每次打开都重新校验一遍」。
 *
 * 抽成独立函数是为了能单测：拦截器本体要真网络，这个判断不用。
 */
internal fun shouldCacheImageLocally(path: String, contentType: String?): Boolean {
    if (contentType != null && contentType.startsWith("image/", ignoreCase = true)) return true
    // 304 没有 body，也就没有 Content-Type：这种响应必须靠路径认出来一起改写。
    // 漏掉它的话，磁盘条目的保鲜期永远停在服务端给的那几分钟，之后每次进前台都要
    // 重新校验一遍——用户看到的就是"图片全在转圈"。
    //
    // 头像/图标也在这里：服务端给的是 max-age=300，地址又是固定的
    // （/api/persona/avatar?pid=x），不改写的话每次打开都要先问一遍服务器，
    // 首屏那几个圆图就一直是空的。换头像靠 Persona.avatarUrl(version) 拼参数换
    // 缓存 key，内容变了自然就重新取。
    if (path.startsWith("/api/persona/avatar")) return true
    if (path.startsWith("/api/persona/icon")) return true
    if (path.startsWith("/api/persona/sticker/")) return true
    if (path.startsWith("/api/uploads/")) return true
    // 产物只有 /svg、/png 两个是图，/api/artifact/{id} 本身是给 iframe 的 HTML（no-store）
    return ARTIFACT_IMAGE_PATH.matches(path)
}

/** 产物图的路径：`/api/artifact/{id}/svg` 与 `/api/artifact/{id}/png`。 */
private val ARTIFACT_IMAGE_PATH = Regex("^/api/artifact/[^/]+/(svg|png)$")
