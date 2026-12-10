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
        for (item in items) {
            seed += 1
            // 有数据库 id 就用它：分页时两页各自从 1 编号会撞 key，
            // 而且「翻旧页不重复」也只能靠稳定 id 判断。老服务端不给 id，退回顺序编号。
            val messageId = if (item.id > 0L) item.id else seed
            when (item.role) {
                "user" -> {
                    // 服务端 display() 已经滤掉内部消息，这里再兜一层：
                    // 老数据、或者服务端哪次漏了，界面上就会冒出紫色「内部图片」气泡。
                    if (item.text.startsWith(INTERNAL_IMAGE_PREFIX)) continue
                    // 兼容旧数据：续传那轮把 checkpoint 工具日志拼进了用户正文，只给用户看「继续」。
                    // 规则同网页端 _cleanHistoryUserText（标记之后的全是给模型的进度，不是人写的）。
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
                    if (body.isEmpty() && imageIds.isEmpty() && files.isEmpty()) continue
                    out.add(
                        UiMessage(
                            id = messageId,
                            role = Role.USER,
                            blocks = listOf(Block.Text(body.ifEmpty { "（这条消息只有附件）" })),
                            images = imageIds.map { "/api/uploads/$it" },
                            files = files,
                        )
                    )
                }

                "assistant" -> {
                    val blocks = ArrayList<Block>()
                    // 代码块范围先算出来：代码里的 [sticker:...] / [[artifact:...]] 只是示例文本，
                    // 不能当成真标记拆出去（否则会把代码块劈成两半，正文也会被带进代码块）
                    val codeRanges = codeRanges(item.text)
                    // 历史里的表情包标记经常卡在句子中间，先挪到最近的句末/换行，
                    // 和网页端 snapStickersToBoundaries 一个规则（代码块里的标记不动）
                    val snapped = if (codeRanges.isEmpty()) snapStickersToBoundaries(item.text) else item.text
                    // 最终交付标记先在正文里抠掉，卡片留到最后统一贴到气泡底部（v5）：
                    // 标记写在画图那一刻，位置在正文中间，照原位插卡会把一条回复劈成两半。
                    // 中间产物（两段标记）照旧留在原位，它们本来就属于「执行过程」。
                    val sunk = ArrayList<Block.Artifact>()
                    val kept = StringBuilder(snapped.length)
                    var last = 0
                    for (match in ARTIFACT.findAll(snapped)) {
                        // 代码块里的标记只是示例文本，不抠
                        if (codeRanges.any { match.range.first in it }) continue
                        if (!isDeliverable(match)) continue
                        // appendRange 而不是 append(CharSequence, Int, Int)：后者在 Kotlin 里
                        // 会撞上 append(vararg Any?) 的重载，把下标当值拼进正文（正文末尾多个 0）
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
                    val text = kept.toString()
                    // 抠掉标记后偏移整体变了，代码块范围按新文本重算（没抠过就不用重算）
                    val textCodeRanges = if (sunk.isEmpty()) codeRanges else codeRanges(text)
                    // 表情包 / 产物标记要被抠出去单独画，抠点落在 `**` 中间会把格式劈成两半，
                    // 两段各剩半个标记、都渲染成字面量。先把抠点两侧补平衡，再按标记拆块。
                    val splitRanges = (ARTIFACT.findAll(text) + STICKER.findAll(text))
                        .filter { mark -> textCodeRanges.none { mark.range.first in it } }
                        .map { it.range }
                        .toList()
                    val rawText = repairInlineSpans(text, splitRanges)
                    // 补进去的标记会把后面的偏移整体推后，代码块范围按新文本重算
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
                        )
                        blocks.add(
                            Block.Artifact(
                                id = match.groupValues[1],
                                title = match.groupValues[2],
                                // 和网页端同一个判断：第三段忽略大小写等于 deliverable 才算最终交付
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
                    )
                    // 正文渲染完，最终交付卡按标记出现顺序接到最底下
                    blocks.addAll(sunk)
                    // 空回复（比如只调了工具）就不占位置
                    if (blocks.isEmpty()) continue

                    // 一次回复在库里可能是好几条连续的 assistant（工具调用会拆条），
                    // 网页端是合并成一个气泡的，这里照做，否则一条回复会裂成好几个。
                    // 合并会把前一条末尾的交付卡又夹到中间，合完再沉一次。
                    val previous = out.lastOrNull()
                    if (previous != null && previous.role == Role.ASSISTANT) {
                        out[out.lastIndex] = sinkDeliverableCards(
                            previous.copy(blocks = previous.blocks + blocks),
                        )
                    } else {
                        out.add(
                            sinkDeliverableCards(
                                UiMessage(id = messageId, role = Role.ASSISTANT, blocks = blocks),
                            )
                        )
                    }
                }
            }
        }
        return out
    }

    /**
     * 把「更早的一页」贴到当前列表前面，保持从旧到新。
     *
     * 两件小事：
     * - 按 id 去重。服务端的排他游标本来就不会给重复项，但「翻页期间正好发了新消息、
     *   又切回来重新加载」这种时序下宁可多挡一层，也不要在列表里留两份同样的气泡。
     * - 分页切点落在一轮回复中间时把它合回去。一次回复在库里可能拆成好几条连续的
     *   assistant（工具调用会拆条），[toMessages] 本来就是合并的；如果切点正好在拆分处，
     *   一页内各自都合不起来，屏幕上就会裂成两个气泡。这里按同一规则补一次。
     */
    /**
     * 这一页里真正没见过的消息有几条。
     *
     * 判断「翻页有没有进展」不能看合并后的条数：切点正好落在两页交界的一轮回复中间时，
     * [prependOlder] 会把它们并成一个气泡，条数一条都不涨，但内容确实补上了。
     * 按条数比会误判成「游标失效」，接着走全量兜底、把分页彻底关掉。
     */
    fun freshCount(older: List<UiMessage>, existing: List<UiMessage>): Int {
        if (older.isEmpty()) return 0
        val seen = existing.mapTo(HashSet()) { it.id }
        return older.count { it.id !in seen }
    }

    fun prependOlder(older: List<UiMessage>, existing: List<UiMessage>): List<UiMessage> {
        if (older.isEmpty()) return existing
        val seen = existing.mapTo(HashSet()) { it.id }
        val fresh = older.filterNot { it.id in seen }
        if (fresh.isEmpty()) return existing

        val head = fresh.last()
        val tail = existing.firstOrNull()
        if (tail != null && head.role == Role.ASSISTANT && tail.role == Role.ASSISTANT) {
            // 合并后前一条的交付卡会跑到新补的正文前面，再沉一次（v5）
            val merged = sinkDeliverableCards(tail.copy(blocks = head.blocks + tail.blocks))
            return fresh.dropLast(1) + merged + existing.drop(1)
        }
        return fresh + existing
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
    ) {
        if (segment.isEmpty()) return
        var cursor = 0
        var plain = StringBuilder()
        for (match in STICKER.findAll(segment)) {
            // 代码块里的标记只是文本，跳过
            if (codeRanges.any { (segmentStart + match.range.first) in it }) continue
            plain.append(segment, cursor, match.range.first)
            cursor = match.range.last + 1
            // 贴纸标记前后常带着换行，直接塞进 Text 会渲染成空段落（看起来一大片空白）
            val text = plain.toString().trim('\n', ' ', '\t')
            if (text.isNotEmpty()) blocks.add(Block.Text(text))
            plain = StringBuilder()
            // 历史里偶尔只有心情没有文件名（[sticker:laugh]），按心情从表情库随机挑一张；
            // 挑不到就干脆不显示，绝不能插一个空块占地方。
            val url = stickerUrl(match.groupValues[1], match.groupValues[2])
            if (url.isNotBlank()) blocks.add(Block.Sticker(url))
        }
        plain.append(segment.substring(cursor))
        val tail = plain.toString().trim('\n', ' ', '\t')
        if (tail.isNotEmpty()) blocks.add(Block.Text(tail))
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
