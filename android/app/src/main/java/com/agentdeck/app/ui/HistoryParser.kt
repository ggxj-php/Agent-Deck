package com.agentdeck.app.ui

import com.agentdeck.app.data.HistoryItem
import com.agentdeck.app.data.UploadedFile

/**
 * 把后端存的历史正文还原成内容块。
 *
 * 后端给的是「模型视角的纯文本」：助手正文里混着 `[[artifact:id|标题]]` 和
 * `[sticker:mood:name]`，用户消息里带着 `[图片 #id uploads/xxx.jpg：摘要]` 标记。
 * 这些标记不能直接丢给 markdown，得先拆出来，否则界面上会露出生硬的占位串。
 */
object HistoryParser {

    /**
     * 产物标记：`[[artifact:16位hex|标题]]`，最终交付物多一段 `|deliverable`。
     *
     * 第三段是标记的一部分，不是 JSON 字段（见 APP-workdoc-v3 §4.1）。以前这里只认两段，
     * `deliverable` 会被当成标题的一部分吞掉：历史刷新后成品图既丢了「最终交付」身份，
     * 又因为 `deliverable=false` 被折进「执行过程」，用户看到的就是「答完了但图没了」。
     * 标题用非贪婪，给第三段留出位置。
     */
    private val ARTIFACT = Regex("""\[\[artifact:([0-9a-fA-F]{8,32})\|([^\]\n]*?)(?:\|([^\]\n]*))?\]\]""")
    private val STICKER = Regex("""\[sticker:([A-Za-z_]+)(?::([^\]\s]+))?]""")
    private val IMAGE_MARK = Regex("""\[图片 #([0-9a-fA-F]{6,32})[^\]]*]""")

    // [附件 #id uploads/xxx.pdf（报告.pdf，812KB）：用户上传的文件…]
    private val FILE_MARK = Regex("""\[附件 #([0-9a-fA-F]+) uploads/[^\s（]+（([^，]+)，(\d+)KB）：[^\]]*]""")

    /** 系统自动附加的图片消息前缀：这种消息只给模型看，用户不该看到（v3 §5）。 */
    private const val INTERNAL_IMAGE_PREFIX = "[系统自动附加图片]"

    /** 续传 checkpoint 的分隔标记：标记之后是给模型的进度，历史里只留前面的「继续」。 */
    private const val CHECKPOINT_MARK = "【上一轮中断检查点】"

    fun toMessages(items: List<HistoryItem>, stickerUrl: (String, String) -> String): List<UiMessage> {
        val out = ArrayList<UiMessage>()
        var seed = 0L
        val seen = HashSet<Long>()
        // 当前打开着的助手轮次气泡下标；遇到用户消息或换轮次立即断开
        var openTurnIndex = -1
        for (item in items) {
            if (item.id > 0L && !seen.add(item.id)) continue
            seed += 1
            val messageId = if (item.id > 0L) item.id else seed
            when (item.role) {
                "user" -> {
                    openTurnIndex = -1
                    val ui = parseUser(item, messageId, seed) ?: continue
                    out.add(ui)
                }

                "assistant" -> {
                    val blocks = parseAssistant(item, messageId, stickerUrl)
                    if (blocks.isEmpty()) continue
                    val sameTurn = item.turnId.isNotBlank() &&
                        openTurnIndex >= 0 &&
                        openTurnIndex < out.size &&
                        out[openTurnIndex].role == Role.ASSISTANT &&
                        out[openTurnIndex].turnId == item.turnId
                    if (sameTurn) {
                        val previous = out[openTurnIndex]
                        out[openTurnIndex] = mergeAssistant(previous, blocks, item)
                    } else {
                        val ui = UiMessage(
                            id = messageId,
                            role = Role.ASSISTANT,
                            blocks = sinkDeliverableCards(
                                UiMessage(id = messageId, role = Role.ASSISTANT, blocks = blocks)
                            ).blocks,
                            turnId = item.turnId,
                            serverId = item.id,
                            memoryCount = item.memoryCount.coerceAtLeast(0),
                            memoryMessageId = if (item.memoryCount > 0 && item.id > 0L) item.id else 0L,
                        )
                        out.add(ui)
                        openTurnIndex = if (item.turnId.isNotBlank()) out.lastIndex else -1
                    }
                }
            }
        }
        return out
    }

    /** 解析一条历史用户消息；空/纯内部消息返回 null。 */
    private fun parseUser(item: HistoryItem, messageId: Long, seed: Long): UiMessage? {
        if (item.text.startsWith(INTERNAL_IMAGE_PREFIX)) return null
        val visible = item.text.substringBefore(CHECKPOINT_MARK).trim()
        val imageIds = IMAGE_MARK.findAll(visible).map { it.groupValues[1] }.toList()
        val files = FILE_MARK.findAll(visible).map { match ->
            UploadedFile(
                id = match.groupValues[1],
                name = match.groupValues[2],
                size = match.groupValues[3].toLongOrNull()?.times(1024) ?: 0L,
            )
        }.toList()
        var body = IMAGE_MARK.replace(visible, "")
        body = FILE_MARK.replace(body, "")
        body = body.replace(Regex("""\n{3,}"""), "\n\n").trim()
        if (body.isEmpty() && imageIds.isEmpty() && files.isEmpty()) return null
        return UiMessage(
            id = messageId,
            role = Role.USER,
            blocks = listOf(Block.Text(body.ifEmpty { "（这条消息只有附件）" })),
            images = imageIds.map { "/api/uploads/$it" },
            files = files,
            serverId = item.id,
            reply = item.reply,
        )
    }

    /** 把一条助手历史项解析成内容块，并给正文/问题段标上消息编号与段号。 */
    private fun parseAssistant(
        item: HistoryItem,
        messageId: Long,
        stickerUrl: (String, String) -> String,
    ): List<Block> {
        val segment = item.segment ?: -1
        val await = item.awaitUser
        if (await != null && await.question.isNotBlank()) {
            return listOf(
                Block.Ask(
                    question = await.question,
                    options = await.options,
                    allowCustom = await.allowCustom,
                    interactive = false,
                    messageId = messageId,
                    segment = segment,
                )
            )
        }
        val blocks = ArrayList<Block>()
        val text = item.text
        val codeRanges = codeRanges(text)
        val snapped = if (codeRanges.isEmpty()) snapStickersToBoundaries(text) else text
        val sunk = ArrayList<Block.Artifact>()
        val kept = StringBuilder(snapped.length)
        var last = 0
        for (match in ARTIFACT.findAll(snapped)) {
            if (codeRanges.any { match.range.first in it }) continue
            if (!isDeliverable(match)) continue
            kept.appendRange(snapped, last, match.range.first)
            sunk.add(
                Block.Artifact(
                    id = match.groupValues[1],
                    title = match.groupValues[2],
                    deliverable = true,
                )
            )
            last = match.range.last + 1
        }
        kept.appendRange(snapped, last, snapped.length)
        val stripped = kept.toString()
        val textCodeRanges = if (sunk.isEmpty()) codeRanges else codeRanges(stripped)
        val splitRanges = (ARTIFACT.findAll(stripped) + STICKER.findAll(stripped))
            .filter { mark -> textCodeRanges.none { mark.range.first in it } }
            .map { it.range }
            .toList()
        val rawText = repairInlineSpans(stripped, splitRanges)
        val safeCodeRanges = if (splitRanges.isEmpty()) textCodeRanges else codeRanges(rawText)
        var cursor = 0
        for (match in ARTIFACT.findAll(rawText)) {
            if (safeCodeRanges.any { match.range.first in it }) continue
            appendAssistantSegment(
                blocks,
                rawText.substring(cursor, match.range.first),
                stickerUrl,
                safeCodeRanges,
                cursor,
                messageId,
                segment,
            )
            blocks.add(
                Block.Artifact(
                    id = match.groupValues[1],
                    title = match.groupValues[2],
                    deliverable = isDeliverable(match),
                )
            )
            cursor = match.range.last + 1
        }
        appendAssistantSegment(
            blocks,
            rawText.substring(cursor),
            stickerUrl,
            safeCodeRanges,
            cursor,
            messageId,
            segment,
        )
        blocks.addAll(sunk)
        return blocks
    }

    private fun mergeAssistant(previous: UiMessage, blocks: List<Block>, item: HistoryItem): UiMessage {
        val merged = sinkDeliverableCards(previous.copy(blocks = previous.blocks + blocks))
        val memoryCount = if (item.memoryCount > 0) item.memoryCount else merged.memoryCount
        val memoryMessageId = if (item.memoryCount > 0 && item.id > 0L) item.id else merged.memoryMessageId
        return merged.copy(
            memoryCount = memoryCount,
            memoryMessageId = memoryMessageId,
            serverId = if (item.id > 0L) item.id else merged.serverId,
        )
    }

    /** 一条消息占用的服务端编号集合（用于翻页去重与进展判断）。 */
    private fun serverIdsOf(message: UiMessage): Set<Long> {
        val ids = HashSet<Long>()
        if (message.role == Role.USER) {
            if (message.serverId > 0L) ids.add(message.serverId)
            return ids
        }
        for (block in message.blocks) {
            when (block) {
                is Block.Text -> if (block.messageId > 0L) ids.add(block.messageId)
                is Block.Ask -> if (block.messageId > 0L) ids.add(block.messageId)
                else -> Unit
            }
        }
        if (ids.isEmpty() && message.serverId > 0L) ids.add(message.serverId)
        return ids
    }

    private fun existingIds(existing: List<UiMessage>): Set<Long> {
        val ids = HashSet<Long>()
        for (message in existing) ids.addAll(serverIdsOf(message))
        return ids
    }

    private fun isDuplicate(message: UiMessage, seen: Set<Long>): Boolean {
        val ids = serverIdsOf(message)
        if (ids.isNotEmpty()) return ids.all { it in seen }
        // 没有服务端编号（老服务端/本地临时）只能按本地 id 判重
        return false
    }

    /**
     * 这一页里真正没见过的消息有几条（含同一轮新增的段）。
     */
    fun freshCount(older: List<UiMessage>, existing: List<UiMessage>): Int {
        if (older.isEmpty()) return 0
        val seen = existingIds(existing)
        val localSeen = existing.mapTo(HashSet()) { it.id }
        return older.count { message ->
            val ids = serverIdsOf(message)
            if (ids.isNotEmpty()) ids.any { it !in seen } else message.id !in localSeen
        }
    }

    fun prependOlder(older: List<UiMessage>, existing: List<UiMessage>): List<UiMessage> {
        if (older.isEmpty()) return existing
        val seen = existingIds(existing)
        val localSeen = existing.mapTo(HashSet()) { it.id }
        val fresh = older.filterNot { message ->
            val ids = serverIdsOf(message)
            if (ids.isNotEmpty()) ids.all { it in seen } else message.id in localSeen
        }
        if (fresh.isEmpty()) return existing
        val head = fresh.last()
        val tail = existing.firstOrNull()
        if (tail != null && head.role == Role.ASSISTANT && tail.role == Role.ASSISTANT &&
            head.turnId.isNotBlank() && head.turnId == tail.turnId
        ) {
            val merged = sinkDeliverableCards(tail.copy(blocks = head.blocks + tail.blocks))
            return fresh.dropLast(1) + merged + existing.drop(1)
        }
        return fresh + existing
    }

    /** 往下贴更新的一页（定位/双向翻页用）：按服务端编号去重，同轮接缝合并。 */
    fun appendNewer(newer: List<UiMessage>, existing: List<UiMessage>): List<UiMessage> {
        if (newer.isEmpty()) return existing
        val seen = existingIds(existing)
        val localSeen = existing.mapTo(HashSet()) { it.id }
        val fresh = newer.filterNot { message ->
            val ids = serverIdsOf(message)
            if (ids.isNotEmpty()) ids.all { it in seen } else message.id in localSeen
        }
        if (fresh.isEmpty()) return existing
        val tail = existing.lastOrNull()
        val head = fresh.first()
        if (tail != null && tail.role == Role.ASSISTANT && head.role == Role.ASSISTANT &&
            tail.turnId.isNotBlank() && tail.turnId == head.turnId
        ) {
            val merged = sinkDeliverableCards(tail.copy(blocks = tail.blocks + head.blocks))
            return existing.dropLast(1) + merged + fresh.drop(1)
        }
        return existing + fresh
    }

    /** 标记第三段忽略大小写等于 `deliverable` 才算最终交付（和网页端 ARTIFACT_MARK 一致）。 */
    private fun isDeliverable(match: MatchResult): Boolean =
        match.groupValues[3].trim().equals("deliverable", ignoreCase = true)

    private fun appendAssistantSegment(
        blocks: MutableList<Block>,
        segment: String,
        stickerUrl: (String, String) -> String,
        codeRanges: List<IntRange>,
        segmentStart: Int,
        messageId: Long,
        segmentIndex: Int,
    ) {
        if (segment.isEmpty()) return
        var cursor = 0
        var plain = StringBuilder()
        for (match in STICKER.findAll(segment)) {
            if (codeRanges.any { (segmentStart + match.range.first) in it }) continue
            plain.append(segment, cursor, match.range.first)
            cursor = match.range.last + 1
            val text = plain.toString().trim('\n', ' ', '\t')
            if (text.isNotEmpty()) {
                blocks.add(Block.Text(text, messageId = messageId, segment = segmentIndex))
            }
            plain = StringBuilder()
            val url = stickerUrl(match.groupValues[1], match.groupValues[2])
            if (url.isNotBlank()) blocks.add(Block.Sticker(url))
        }
        plain.append(segment.substring(cursor))
        val tail = plain.toString().trim('\n', ' ', '\t')
        if (tail.isNotEmpty()) {
            blocks.add(Block.Text(tail, messageId = messageId, segment = segmentIndex))
        }
    }


/**
 * 把表情包标记挪到最近的句末标点/换行之后：块级表情包插在句子中间会把一句话劈开。
 * 规则和网页端 snapStickersToBoundaries 一致，找不到边界的挪到这段最后。
 */
internal fun snapStickersToBoundaries(text: String): String {
    val marks = STICKER.findAll(text).toList()
    if (marks.isEmpty()) return text
    val out = StringBuilder()
    val trailing = StringBuilder()
    var cursor = 0
    for (mark in marks) {
        if (mark.range.first < cursor) continue
        out.append(text, cursor, mark.range.first)
        // 已经站在句末（标记前面紧跟句号/换行）就原地不动，
        // 否则会被一路推到下一个句子之后，越挪越远
        val before = text.getOrNull(mark.range.first - 1)
        if (before != null && (before == '\n' || "。！？!?".contains(before))) {
            out.append(mark.value)
            cursor = mark.range.last + 1
            continue
        }
        var cut = -1
        var i = mark.range.last + 1
        while (i < text.length) {
            val ch = text[i]
            // 只认真正的句末：省略号/分号在中文里常是句中断续（「消耗…咕噜」），
            // 挪到那儿等于没挪，括号还是被劈成两半
            if (ch == '\n' || "。！？!?".contains(ch)) {
                cut = i + 1
                break
            }
            i++
        }
        if (cut == -1) {
            trailing.append(mark.value)
            cursor = mark.range.last + 1
        } else {
            out.append(text, mark.range.last + 1, cut).append(mark.value)
            cursor = cut
        }
    }
    out.append(text.substring(cursor)).append(trailing)
    return out.toString()
}

    /** 找出 markdown 代码块（``` / ~~~）在整段文本里的字符范围。 */
    private fun codeRanges(text: String): List<IntRange> {
        val ranges = mutableListOf<IntRange>()
        var open: Int? = null
        var offset = 0
        for (line in text.split("\n")) {
            val trimmed = line.trim()
            val isFence = trimmed.startsWith("```") || trimmed.startsWith("~~~")
            if (isFence) {
                if (open == null) open = offset else {
                    ranges.add(open!!..(offset + line.length))
                    open = null
                }
            }
            offset += line.length + 1
        }
        if (open != null) ranges.add(open!!..text.length)
        return ranges
    }
}
