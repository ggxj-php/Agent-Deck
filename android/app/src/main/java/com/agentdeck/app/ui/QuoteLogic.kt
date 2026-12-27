package com.agentdeck.app.ui

/** 一次引用构建的结果：成功给出 [draft]，失败给出可展示的 [error]。 */
internal data class QuoteBuild(val draft: QuoteDraft?, val error: String? = null)

/** 引用请求字段（`reply_to` 与 `reply_turn_id` 互斥，`quote` 为去掉首尾空白的原文子串）。 */
internal data class QuoteFields(
    val replyTo: Long? = null,
    val replyTurnId: String? = null,
    val replySegment: Int? = null,
    val quote: String? = null,
)

private val ARTIFACT_MARK = Regex("""\n*\[\[artifact:[0-9a-fA-F]{8,32}\|[^\]\n]*\]\]\n*""")
private val QUOTE_STICKER_MARK = Regex("""\[sticker:[^\]]*\]""", RegexOption.IGNORE_CASE)
private val UPLOAD_LINE = Regex("""^\[(?:附件|图片) #[0-9a-f]+[ \t]+uploads/[^\r\n]*\]\r?$""", setOf(RegexOption.IGNORE_CASE, RegexOption.MULTILINE))
private val UPLOAD_MARK = Regex("""\[(?:附件|图片) #[0-9a-f]+(?:\s+uploads/[^\]]*)?\]""", RegexOption.IGNORE_CASE)

internal fun codePointLength(text: String): Int = text.codePointCount(0, text.length)

internal fun takeCodePoints(text: String, limit: Int): String {
    if (limit <= 0) return ""
    val count = codePointLength(text)
    if (count <= limit) return text
    val end = text.offsetByCodePoints(0, limit)
    return text.substring(0, end)
}

/**
 * 与服务端 `conversation._plain` / 网页端 `plain()` 对齐的纯文本：
 * 去掉产物标记、附件/图片上传标记和表情包占位，首尾空白不留。
 */
internal fun quotePlainText(raw: String): String {
    var text = ARTIFACT_MARK.replace(raw, "\n")
    text = UPLOAD_LINE.replace(text, "")
    text = UPLOAD_MARK.replace(text, "")
    text = QUOTE_STICKER_MARK.replace(text, "")
    return text.trim()
}

/**
 * 为一条消息/段落构造引用预览。
 *
 * - [messageId] > 0：已保存消息；
 * - [turnId] 非空且没有编号：正在生成的草稿，冻结轮次与段号；
 * - [selected] 为空时取开头 500 个码点，否则校验是原文连续子串且不超过 2000 个码点。
 */
internal fun buildQuote(
    sessionId: String,
    role: String,
    messageId: Long,
    turnId: String,
    segment: Int?,
    source: String,
    selected: String?,
): QuoteBuild {
    val plain = quotePlainText(source)
    if (plain.isBlank()) return QuoteBuild(null, "这条消息没有可引用的文字")
    val quote: String
    if (selected != null) {
        val part = selected.trim()
        if (part.isEmpty()) return QuoteBuild(null, "请在消息原文中选中要引用的文字。")
        if (codePointLength(part) > 2000) return QuoteBuild(null, "选段最多 2000 字，请缩短后再试。")
        if (!plain.contains(part)) return QuoteBuild(null, "引用和原文不一致，请重新选择。")
        quote = part
    } else {
        quote = takeCodePoints(plain, 500)
    }
    val draft = when {
        messageId > 0L -> QuoteDraft(
            sessionId = sessionId,
            role = role,
            messageId = messageId,
            turnId = turnId,
            segment = segment,
            quote = quote,
        )
        turnId.isNotBlank() -> QuoteDraft(
            sessionId = sessionId,
            role = role,
            messageId = 0L,
            turnId = turnId,
            segment = segment,
            quote = quote,
        )
        else -> return QuoteBuild(null, "这条消息还没有可引用的编号")
    }
    return QuoteBuild(draft)
}

/** 生成 `POST /api/chat` / 队列请求里的引用字段；会话不一致或内容为空返回 null。 */
internal fun quoteFields(quote: QuoteDraft?, sessionId: String?): QuoteFields? {
    if (quote == null || sessionId == null || quote.sessionId != sessionId) return null
    val text = quote.quote.trim()
    if (text.isEmpty()) return null
    return if (quote.messageId > 0L) {
        QuoteFields(replyTo = quote.messageId, quote = text)
    } else if (quote.turnId.isNotBlank()) {
        QuoteFields(
            replyTurnId = quote.turnId,
            replySegment = quote.segment?.takeIf { it >= 0 },
            quote = text,
        )
    } else {
        null
    }
}

/**
 * 给尚未保存的流式引用补上消息编号（仅更新预览跳转目标；保留原本的轮次/段号，
 * 以便核对「等待期间引用是否被改过」）。已选 reply_to 时不再改动。
 */
internal fun bindQuoteToSaved(quote: QuoteDraft?, turnId: String, segment: Int, messageId: Long): QuoteDraft? {
    if (quote == null || messageId <= 0L || turnId.isBlank() || segment < 0) return quote
    if (quote.messageId > 0L) return quote
    if (quote.turnId != turnId || quote.segment != segment) return quote
    return quote.copy(messageId = messageId)
}

/** 当前引用是否仍与点击插嘴时冻结的那份指向同一段原文。 */
internal fun sameQuoteIntent(frozen: QuoteDraft?, current: QuoteDraft?): Boolean {
    if (frozen == null) return current == null
    if (current == null) return false
    if (frozen.sessionId != current.sessionId || frozen.quote != current.quote) return false
    if (frozen.messageId > 0L) return frozen.messageId == current.messageId
    return frozen.turnId == current.turnId && frozen.segment == current.segment
}

/** 队列项是否带引用（仅展示用）。 */
internal fun queueQuoteLabel(quote: String?): String = quote?.trim().orEmpty().take(60)

/** 新建入队请求号：UUID v4，服务端限制 `^[\w.:-]+$`。 */
internal fun newRequestId(): String = java.util.UUID.randomUUID().toString()
