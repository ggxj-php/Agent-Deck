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
