package com.agentdeck.app.ui

/**
 * 一轮结束后用历史核对时，保住本轮本地助手气泡里的「执行过程」（思考 / 工具链）。
 *
 * 历史接口（`store.display`）只回正文、段编号与记忆数，不带实时流里的工具卡和思考块。
 * 结束时若直接拿历史覆盖列表，刚跑完的工具链就被刷没了（网页端不会立刻覆盖，所以网页正常）。
 * 这里把本地气泡原样留下，只用历史补服务端段编号、记忆数和提示条。
 */
internal object TurnKeep {

    /** 历史重拉后把本轮本地提示补回最后一条助手消息（避免刚显示的「已停止」被刷掉）。 */
    fun withTailNotices(messages: List<UiMessage>, notices: List<String>): List<UiMessage> {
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
     * 一轮结束后用历史核对时，保留本轮本地气泡：半句、未回执的工具卡、「已停止」提示，
     * 以及正常跑完时的执行过程（思考 / 工具链）。历史接口只回正文与段落编号，
     * 直接覆盖会把刚跑完的工具链刷没；这里只用历史补编号、记忆数与服务端编号。
     *
     * 只有在历史末尾确实是「本轮」或「本轮提问」时才保留——别的设备已经接着发新消息
     * （历史末尾是更新的提问或另一轮回复）就以历史为准，免得旧气泡错序或重复。
     */
    fun preserveLocalBubble(
        local: List<UiMessage>,
        loaded: List<UiMessage>,
        notices: List<String>,
        turnId: String,
        keep: UiMessage? = null,
    ): List<UiMessage> {
        if (turnId.isBlank()) return withTailNotices(loaded, notices)
        val liveIndex = local.indexOfLast { it.role == Role.ASSISTANT && it.turnId == turnId }
        // 结束时拍的快照优先：并发的另一次历史刷新可能已经把本地带工具链的气泡盖掉了
        val live = keep?.takeIf { it.role == Role.ASSISTANT && it.turnId == turnId }
            ?: local.getOrNull(liveIndex)
            ?: return withTailNotices(loaded, notices)
        val last = loaded.lastOrNull()
        val histSame = last != null && last.role == Role.ASSISTANT && last.turnId == turnId
        if (last != null && last.role == Role.ASSISTANT && !histSame) {
            // 历史末尾是另一轮（更新的一轮已经落库）：不保留旧气泡，免得错序或重复
            return withTailNotices(loaded, notices)
        }
        if (last != null && last.role == Role.USER) {
            // 历史还停在一条提问上：只有它就是我们这轮的提问时才把本地气泡接在后面
            //（首字前被停、saved=false 等情况）；是更新的一条提问就说明别处已往下聊了。
            val promptSource = if (liveIndex >= 0) local.take(liveIndex) else local
            val localPrompt = promptSource.lastOrNull { it.role == Role.USER }?.promptText()
            if (localPrompt.isNullOrBlank() || localPrompt != last.promptText()) {
                return withTailNotices(loaded, notices)
            }
        }
        val prefix = if (histSame) loaded.dropLast(1) else loaded
        val histBubble = if (histSame) last else null
        val mergedBubble = mergeLocalBubble(live, histBubble, notices)
            .let { it.copy(id = (prefix.maxOfOrNull { m -> m.id } ?: 0L) + 1L) }
        return prefix + mergedBubble
    }

    /** 把历史里本轮的段编号/记忆数补到本地气泡上，并补回本地提示；本地的过程块原样保留。 */
    fun mergeLocalBubble(live: UiMessage, hist: UiMessage?, notices: List<String>): UiMessage {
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
        val memoryCount = hist?.memoryCount?.takeIf { it > 0 } ?: live.memoryCount
        val memoryMessageId = when {
            memoryCount <= 0 -> 0L
            hist != null && hist.memoryMessageId > 0L -> hist.memoryMessageId
            live.memoryMessageId > 0L -> live.memoryMessageId
            serverId > 0L -> serverId
            else -> 0L
        }
        return live.copy(
            blocks = blocks + extra.map { Block.Notice(it) },
            serverId = serverId,
            turnId = live.turnId.ifBlank { hist?.turnId.orEmpty() },
            memoryCount = memoryCount,
            memoryMessageId = memoryMessageId,
        )
    }

    private fun hasVisibleText(markdown: String): Boolean =
        markdown.replace(Regex("""\[sticker:[^\]]*]"""), "").isNotBlank()

    private fun UiMessage.promptText(): String = blocks
        .filterIsInstance<Block.Text>()
        .joinToString("\n") { it.markdown }
        .trim()
}
