package com.agentdeck.app.data

import android.content.Context
import org.json.JSONArray
import org.json.JSONObject
import java.io.File

/**
 * 上次打开 App 时的界面快照（热启动秒出用）。
 *
 * 只存「用来画界面」的四样东西：人设、会话列表、表情清单、最近一个会话的首屏消息。
 * 三条硬规矩：
 *
 * 1. **只用于展示**。模型上下文永远由服务端自己读全量，客户端不拿缓存去凑；
 * 2. **不存凭证**。这里没有 cookie、没有密码、没有 token —— 登录态只活在
 *    [PersistentCookieJar] 里，缓存被别的应用读走也只是一段聊天记录；
 * 3. **对不上就丢**。换了服务器（[Snapshot.baseUrl] 不一致）或换了账号（服务端回 401），
 *    整份缓存直接删掉，绝不把上一个人的界面摆给下一个人看。
 *
 * 文件落在 `cacheDir` 里：系统清缓存、用户清数据时跟着一起没，属于「丢了也无所谓」的数据。
 */
object BootCache {

    /** 一份可以直接摆上界面的快照（正文仍是服务端原文，渲染时再走 HistoryParser）。 */
    data class Snapshot(
        val baseUrl: String = "",
        val accountId: Long = 0L,
        val accountName: String = "",
        val persona: Persona = Persona(),
        val sessions: List<SessionSummary> = emptyList(),
        val stickers: Map<String, List<String>> = emptyMap(),
        /** 上次停留的会话；空串表示没有可恢复的会话。 */
        val sessionId: String = "",
        val history: List<HistoryItem> = emptyList(),
        val context: ContextUsage = ContextUsage(),
        val hasMore: Boolean = false,
        val oldestId: Long = 0L,
    ) {
        /** 有会话内容才算「能铺出聊天页」，只存了人设的空壳不值得摆。 */
        val usable: Boolean get() = sessionId.isNotEmpty() || sessions.isNotEmpty()
    }

    private const val VERSION = 1
    private const val FILE_NAME = "boot-cache.json"

    // ---------------- 编解码（纯函数，单元测试直接调） ----------------

    fun encode(snapshot: Snapshot): String = JSONObject().apply {
        put("v", VERSION)
        put("base_url", snapshot.baseUrl)
        put("account", JSONObject().apply {
            put("id", snapshot.accountId)
            put("name", snapshot.accountName)
        })
        put("persona", JSONObject().apply {
            val p = snapshot.persona
            put("id", p.id)
            put("name", p.name)
            put("self_name", p.selfName)
            put("user_name", p.userName)
            put("avatar", p.avatar)
            put("welcome", p.welcome)
            put("placeholder", p.placeholder)
            put("status_online", p.statusOnline)
            put("status_thinking", p.statusThinking)
            put("theme", p.theme)
        })
        put("sessions", JSONArray().apply {
            snapshot.sessions.forEach { session ->
                put(JSONObject().apply {
                    put("id", session.id)
                    put("title", session.title)
                    put("messages", session.messages)
                    put("updated_at", session.updatedAt)
                })
            }
        })
        put("stickers", JSONObject().apply {
            snapshot.stickers.forEach { (mood, names) ->
                put(mood, JSONArray(names))
            }
        })
        put("session", JSONObject().apply {
            put("id", snapshot.sessionId)
            put("has_more", snapshot.hasMore)
            put("oldest_id", snapshot.oldestId)
            put("context", JSONObject().apply {
                val c = snapshot.context
                put("known", c.known)
                put("tokens", c.tokens)
                put("limit", c.limit)
                put("percent", c.percent)
                put("messages", c.messages)
            })
            put("history", JSONArray().apply {
                snapshot.history.forEach { item ->
                    put(JSONObject().apply {
                        put("role", item.role)
                        put("text", item.text)
                        put("id", item.id)
                    })
                }
            })
        })
    }.toString()

    /**
     * 解回来。[baseUrl] 是当前生效的后端地址——缓存属于别的服务器时直接返回 null，
     * 免得换个部署还把上一个站的会话摆在首页。
     */
    fun decode(text: String, baseUrl: String): Snapshot? = runCatching {
        val root = JSONObject(text)
        if (root.optInt("v") != VERSION) return null
        if (root.optString("base_url") != baseUrl) return null

        val account = root.optJSONObject("account")
        val persona = root.optJSONObject("persona")
        val session = root.optJSONObject("session")
        val sessions = root.optJSONArray("sessions").mapObjects { item ->
            val id = item.optString("id")
            if (id.isBlank()) null else SessionSummary(
                id = id,
                title = item.optString("title", "新会话"),
                messages = item.optInt("messages"),
                updatedAt = item.optDouble("updated_at", 0.0),
            )
        }
        val history = session?.optJSONArray("history").mapObjects { item ->
            val body = item.optString("text")
            if (body.isEmpty()) null else HistoryItem(
                role = item.optString("role"),
                text = body,
                id = item.optLong("id"),
            )
        }
        val stickers = LinkedHashMap<String, List<String>>()
        root.optJSONObject("stickers")?.let { obj ->
            for (mood in obj.keys()) {
                val array = obj.optJSONArray(mood) ?: continue
                // 走和服务端清单同一套解析：老版本把 `{"name":..,"size":..}` 整个存了进来，
                // 这些脏值会一直躺在缓存里，升级后拼出来的表情 URL 照样 404。
                val names = stickerNames(array)
                if (names.isNotEmpty()) stickers[mood] = names
            }
        }

        Snapshot(
            baseUrl = baseUrl,
            accountId = account?.optLong("id") ?: 0L,
            accountName = account?.optString("name").orEmpty(),
            persona = persona?.let {
                Persona(
                    id = it.optString("id"),
                    name = it.optString("name", "Agent"),
                    selfName = it.optString("self_name"),
                    userName = it.optString("user_name"),
                    avatar = it.optString("avatar"),
                    welcome = it.optString("welcome"),
                    placeholder = it.optString("placeholder"),
                    statusOnline = it.optString("status_online"),
                    statusThinking = it.optString("status_thinking"),
                    theme = it.optString("theme", "#5b6b8c"),
                )
            } ?: Persona(),
            sessions = sessions,
            stickers = stickers,
            sessionId = session?.optString("id").orEmpty(),
            history = history,
            context = session?.optJSONObject("context")?.let {
                ContextUsage(
                    known = it.optBoolean("known", true),
                    tokens = it.optInt("tokens"),
                    limit = it.optInt("limit"),
                    percent = it.optDouble("percent", 0.0),
                    messages = it.optInt("messages"),
                )
            } ?: ContextUsage(),
            hasMore = session?.optBoolean("has_more") ?: false,
            oldestId = session?.optLong("oldest_id") ?: 0L,
        ).takeIf { it.usable }
    }.getOrNull()

    // ---------------- 落盘 ----------------

    private fun file(context: Context) = File(context.applicationContext.cacheDir, FILE_NAME)

    /** 读上一次的快照；没有 / 坏了 / 不是这个服务器的一律当没有。 */
    fun load(context: Context, baseUrl: String): Snapshot? = runCatching {
        val file = file(context)
        if (!file.isFile || file.length() <= 0L) return null
        decode(file.readText(), baseUrl)
    }.getOrNull()

    /**
     * 覆盖写入。先写临时文件再 rename：写一半被系统杀掉时，读到的是上一份完整的，
     * 而不是半截 JSON。
     */
    fun save(context: Context, snapshot: Snapshot) {
        if (!snapshot.usable) return
        runCatching {
            val target = file(context)
            val temp = File(target.parentFile, "$FILE_NAME.tmp")
            temp.writeText(encode(snapshot))
            if (!temp.renameTo(target)) {
                target.writeText(temp.readText())
                temp.delete()
            }
        }
    }

    fun clear(context: Context) {
        runCatching {
            val target = file(context)
            target.delete()
            File(target.parentFile, "$FILE_NAME.tmp").delete()
        }
    }

    private fun <T> JSONArray?.mapObjects(transform: (JSONObject) -> T?): List<T> {
        if (this == null) return emptyList()
        val out = ArrayList<T>(length())
        for (index in 0 until length()) {
            val item = optJSONObject(index) ?: continue
            transform(item)?.let { out.add(it) }
        }
        return out
    }
}
