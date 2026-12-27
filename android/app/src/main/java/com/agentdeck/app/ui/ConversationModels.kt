package com.agentdeck.app.ui

import com.agentdeck.app.data.AnswerMemoryItem
import com.agentdeck.app.data.SearchHit

/**
 * 输入区引用预览与请求字段。
 *
 * [messageId] > 0 表示已保存消息（走 `reply_to`）；否则是生成中的草稿（走
 * `reply_turn_id` + 可选 `reply_segment`），且 `quote` 必填。
 */
data class QuoteDraft(
    val sessionId: String,
    val role: String,
    val messageId: Long = 0L,
    val turnId: String = "",
    val segment: Int? = null,
    val quote: String = "",
) {
    val speaker: String get() = if (role == "user") "我" else "助手"

    /** 是否与一次已发送的引用指向同一处（用于发送成功后只清仍匹配的那份）。 */
    fun sameFields(other: QuoteDraft?): Boolean {
        if (other == null || other.sessionId != sessionId) return false
        return quote == other.quote &&
            ((messageId > 0L && messageId == other.messageId) ||
                (messageId <= 0L && turnId == other.turnId && segment == other.segment))
    }
}

/** 回答带入的记忆来源面板。 */
data class MemoryTraceUi(
    val messageId: Long,
    val total: Int,
    val loading: Boolean = true,
    val items: List<AnswerMemoryItem> = emptyList(),
    val scope: String = "",
    val error: String? = null,
    val saving: Boolean = false,
    val message: String? = null,
) {
    /** 当时说带入了 N 条，现在只剩 M 条时可查看。 */
    val missing: Int get() = (total - items.size).coerceAtLeast(0)
}

/** 全局搜索面板状态。 */
data class SearchUiState(
    val query: String = "",
    val results: List<SearchHit> = emptyList(),
    val hasMore: Boolean = false,
    val loading: Boolean = false,
    val error: String? = null,
    /** 换词自增；旧请求回来时发现序号变了直接丢弃。 */
    val generation: Int = 0,
    val loaded: Boolean = false,
)
