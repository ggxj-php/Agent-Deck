package com.agentdeck.app.data

import org.json.JSONObject

/**
 * `await_user` 事件解析：question / options / allow_custom。
 * 抽成纯函数方便单测（服务端字段名是 allow_custom，默认 true）。
 */
internal fun parseAwaitUser(obj: JSONObject): ChatEvent.AwaitUser {
    val options = buildList {
        val array = obj.optJSONArray("options")
        if (array != null) {
            for (index in 0 until array.length()) {
                val text = array.optString(index).trim()
                if (text.isNotEmpty()) add(text)
            }
        }
    }
    return ChatEvent.AwaitUser(
        question = obj.optString("question").trim(),
        options = options,
        allowCustom = obj.optBoolean("allow_custom", true),
    )
}

/**
 * `artifact` 事件：`{id, title, deliverable, deliverable_key, svg}`。
 *
 * `deliverable_key` 是 v4 新增的交付槽位（一般是题号）。字段缺失/为 null 时 optString 给
 * 空串，客户端按「没有槽位」处理——旧服务端原样兼容。
 */
internal fun parseArtifact(obj: JSONObject): ChatEvent.Artifact = ChatEvent.Artifact(
    id = obj.optString("id"),
    title = obj.optString("title"),
    // 工具传了 deliverable=true 的产物是「最终交付物」：网页端靠它把成品留在
    // 聊天里、过程草图收进执行过程组，App 以前不看这个字段，成品也被折进去了
    deliverable = obj.optBoolean("deliverable"),
    key = obj.optString("deliverable_key"),
)

/**
 * `stopped` 事件：`{"type":"stopped","turn_id":"...","saved":true}`。
 *
 * `saved` 必须严格是 JSON 布尔 `true` 才算确认保存成功：字符串 `"true"`、缺字段、
 * `null` 一律按未确认处理（防止伪造确认触发自动追加）。
 */
internal fun parseStoppedEvent(obj: JSONObject): ChatEvent.Stopped {
    val saved = (obj.opt("saved") as? Boolean) == true
    return ChatEvent.Stopped(
        turnId = obj.optString("turn_id").trim(),
        saved = saved,
    )
}

/**
 * `GET /api/chat/live` 的状态：`{running, turn_id, cancelled, chunks}`。
 * 老服务端只回 `{session_id, running}`，其余字段按空/假处理。
 */
internal fun parseLiveState(obj: JSONObject): LiveState {
    val replyObj = obj.optJSONObject("reply")
    val reply = replyObj?.let {
        ReplyRef(
            id = it.optLong("id", 0L),
            role = it.optString("role"),
            text = it.optString("text"),
        )
    }
    val ids = ArrayList<Long>()
    obj.optJSONArray("assistant_ids")?.let { array ->
        for (i in 0 until array.length()) {
            val v = array.optLong(i, 0L)
            if (v > 0L) ids.add(v)
        }
    }
    val userId = if (obj.isNull("user_id")) null else obj.optLong("user_id", 0L).takeIf { it > 0L }
    val assistantId = if (obj.isNull("assistant_id")) null else obj.optLong("assistant_id", 0L).takeIf { it > 0L }
    return LiveState(
        running = obj.optBoolean("running", false),
        chunks = obj.optInt("chunks", 0),
        turnId = obj.optString("turn_id").trim(),
        cancelled = obj.optBoolean("cancelled", false),
        ok = obj.optBoolean("ok", true),
        message = obj.optString("message"),
        reply = reply,
        userId = userId,
        assistantId = assistantId,
        assistantIds = ids,
        memoryCount = obj.optInt("memory_count", 0),
    )
}

/** `message_ids` 事件解析：编号可能缺失或为 null。 */
internal fun parseMessageIds(obj: JSONObject): ChatEvent.MessageIds {
    val ids = ArrayList<Long>()
    obj.optJSONArray("assistant_ids")?.let { array ->
        for (i in 0 until array.length()) {
            val v = array.optLong(i, 0L)
            if (v > 0L) ids.add(v)
        }
    }
    return ChatEvent.MessageIds(
        turnId = obj.optString("turn_id").trim(),
        userId = if (obj.isNull("user_id")) null else obj.optLong("user_id", 0L).takeIf { it > 0L },
        assistantId = if (obj.isNull("assistant_id")) null else obj.optLong("assistant_id", 0L).takeIf { it > 0L },
        assistantIds = ids,
        memoryCount = obj.optInt("memory_count", 0),
    )
}

/**
 * `artifact_superseded` 事件：同一槽位出现新最终版时，服务端在新 `artifact` 之前发一条，
 * 通知客户端把旧卡撤掉。`replaced_by` 只用于排查，界面上不靠它找新卡。
 */
internal fun parseArtifactSuperseded(obj: JSONObject): ChatEvent.ArtifactSuperseded =
    ChatEvent.ArtifactSuperseded(
        id = obj.optString("id"),
        title = obj.optString("title"),
        key = obj.optString("deliverable_key"),
        replacedBy = obj.optString("replaced_by"),
    )
