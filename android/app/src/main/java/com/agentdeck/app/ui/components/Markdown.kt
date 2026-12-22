@file:OptIn(androidx.compose.foundation.layout.ExperimentalLayoutApi::class)

package com.agentdeck.app.ui.components
import androidx.compose.material3.TextButton
import androidx.compose.runtime.LaunchedEffect
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.setValue
import androidx.compose.ui.platform.LocalClipboardManager
import androidx.compose.ui.text.withStyle


import androidx.compose.foundation.background
import androidx.compose.foundation.border
import androidx.compose.foundation.clickable
import androidx.compose.foundation.gestures.detectTapGestures
import androidx.compose.foundation.horizontalScroll
import androidx.compose.foundation.systemGestureExclusion
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.fillMaxHeight
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.BoxWithConstraints
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.Spacer
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.height
import androidx.compose.foundation.layout.heightIn
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.size
import androidx.compose.foundation.layout.width
import androidx.compose.foundation.rememberScrollState
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.foundation.text.selection.SelectionContainer
import androidx.compose.material.icons.Icons
import androidx.compose.material.icons.rounded.OpenInFull
import androidx.compose.material3.Icon
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.Text
import androidx.compose.runtime.Composable
import androidx.compose.runtime.derivedStateOf
import androidx.compose.runtime.remember
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.draw.clip
import androidx.compose.ui.draw.clipToBounds
import androidx.compose.ui.draw.drawWithContent
import androidx.compose.ui.geometry.Offset
import androidx.compose.ui.geometry.Size
import androidx.compose.ui.graphics.Brush
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.input.pointer.pointerInput
import androidx.compose.ui.layout.ContentScale
import androidx.compose.ui.platform.LocalConfiguration
import androidx.compose.ui.platform.LocalDensity
import androidx.compose.ui.text.rememberTextMeasurer
import androidx.compose.ui.text.TextMeasurer
import androidx.compose.ui.unit.Constraints
import androidx.compose.ui.text.AnnotatedString
import androidx.compose.ui.text.LinkAnnotation
import androidx.compose.ui.text.SpanStyle
import androidx.compose.ui.text.TextLinkStyles
import androidx.compose.ui.text.TextStyle
import androidx.compose.ui.text.buildAnnotatedString
import androidx.compose.ui.text.font.FontSynthesis
import androidx.compose.ui.text.font.FontFamily
import androidx.compose.ui.text.font.FontStyle
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.text.style.TextAlign
import androidx.compose.ui.text.style.TextDecoration
import androidx.compose.ui.text.withLink
import androidx.compose.ui.unit.dp
import androidx.compose.ui.unit.sp
import androidx.compose.ui.unit.TextUnit
import com.agentdeck.app.ui.repairInlineSpans
import com.agentdeck.app.ui.theme.DeckPalette

/* ------------------------------------------------------------------
 * 原生 markdown 渲染：不再为每条消息开 WebView。
 * 覆盖模型实际会输出的子集：标题 / 段落 / 列表 / 代码块 / 行内代码 /
 * 引用 / 表格 / 分割线 / 链接 / 图片 / $$ 公式块 / 表情包标记。
 * 数学按网页同一套规则降级成 Unicode，读起来不费劲。
 * ------------------------------------------------------------------ */

sealed interface MdBlock {
    data class Heading(val level: Int, val text: String) : MdBlock
    data class Paragraph(val text: String) : MdBlock
    data class Bullet(val items: List<String>) : MdBlock
    data class Numbered(val items: List<Pair<String, String>>) : MdBlock
    data class Code(val lang: String, val code: String) : MdBlock
    data class Quote(val text: String) : MdBlock
    data class Table(val header: List<String>, val rows: List<List<String>>) : MdBlock
    data object Rule : MdBlock
    data class MathBlock(val latex: String) : MdBlock
    data class Picture(val url: String, val alt: String) : MdBlock

    /** agent 给的临时附件链接（/d/<token>/<name>），需要登录态才能下。 */
    data class Download(val label: String, val path: String) : MdBlock
}

private val STICKER = Regex("""\[sticker:([A-Za-z_]+)(?::([^\]\s]+))?]""")
private val FENCE = Regex("""^\s*(`{3,}|~{3,})\s*([A-Za-z0-9+#._-]*)\s*$""")
private val IMAGE_LINE = Regex("""^!\[([^\]]*)]\(([^)\s]+)\)$""")

/** 行内公式：$...$、$$...$$、\(...\) 都算。 */
private val INLINE_MATH = Regex("""\$\$([\s\S]+?)\$\$|\$([^$\n]+?)\$|\\\(([\s\S]+?)\\\)""")

/** 单反引号行内代码（围栏代码块在更外层就整块切走了，不会落到这里）。 */
private val CODE_SPAN = Regex("""`([^`\n]+)`""")

/** LaTeX 里用来转义特殊字符的反斜杠组合，如 `\#` `\%` `\_`。 */
private val TEX_ESCAPED_CHARS = setOf('#', '%', '&', '_', '$', '{', '}')

/**
 * 反引号里装的其实是 LaTeX —— 模型很爱这么写：`` `S\#=NULL` ``、`` `\pi_{M\#}` ``。
 * 这类内容按行内公式渲染，和网页端 `looksLikeTexInline()` 同一个判断：
 * 真的代码（`IS NULL`、`path/to/file`、`C:\Users\x`）不会被误当成公式。
 */
internal fun looksLikeTexInline(source: String): Boolean {
    if (source.isBlank()) return false
    // \# \% \& \_ \$ \{ \}：只有 LaTeX 才会这么写
    if (source.indices.any { i ->
            source[i] == '\\' && i + 1 < source.length && source[i + 1] in TEX_ESCAPED_CHARS
        }
    ) return true
    // x_{...} / x^{...}
    if (Regex("""[_^][{][^{}]*[}]""").containsMatchIn(source)) return true
    // \pi_{...} 这类「命令 + 上下标/花括号」的组合
    return Regex("""\\[A-Za-z]+""").containsMatchIn(source) &&
        source.any { it == '{' || it == '}' || it == '_' || it == '^' }
}

/** 一段正文里所有要当公式渲染的片段（`$...$` 和「LaTeX 味的行内代码」）。 */
private data class MathSpan(val range: IntRange, val latex: String)

private fun mathSpans(source: String): List<MathSpan> {
    val codeSpans = CODE_SPAN.findAll(source).map { it.range to it.groupValues[1] }.toList()
    val spans = mutableListOf<MathSpan>()
    for (match in INLINE_MATH.findAll(source)) {
        // 普通行内代码里的 $ 只是代码的一部分（`` `$HOME` ``），不能抠成公式
        val insidePlainCode = codeSpans.any { (range, content) ->
            match.range.first > range.first && match.range.last < range.last &&
                !looksLikeTexInline(content)
        }
        if (insidePlainCode) continue
        spans.add(
            MathSpan(match.range, match.groupValues.drop(1).firstOrNull { it.isNotEmpty() } ?: "")
        )
    }
    for ((range, content) in codeSpans) {
        if (!looksLikeTexInline(content)) continue
        if (spans.any { it.range.first <= range.last && range.first <= it.range.last }) continue
        spans.add(MathSpan(range, content))
    }
    // 占位符替换不能重叠：从前往后取，撞上已选片段就跳过
    val picked = mutableListOf<MathSpan>()
    for (span in spans.sortedBy { it.range.first }) {
        val last = picked.lastOrNull()
        if (last == null || span.range.first > last.range.last) picked.add(span)
    }
    return picked
}

/**
 * 公式占位符：私用区字符包住序号，正常正文里绝不会出现。
 *
 * 网页端做的是同一件事（`@@math:0@@`）：**先把公式从正文里摘出去，让 markdown
 * 拿到一段结构完整的纯文本，排完版再把公式放回来**。反过来（先按公式把段落切开、
 * 每段单独解析）会让 `**加粗**`、`` `代码` ``、`[链接](...)` 被公式劈成两半，
 * 两半各自都找不到配对，于是 `**` 就原样印在屏幕上了。
 */
internal const val MATH_MARK = '\uE000'

/** 一段正文按公式切开后的结果：正文里是占位符，公式按序号存在 formulas 里。 */
internal data class MathSplitText(val text: String, val formulas: List<String>)

internal data class InlineSegment(val text: String, val math: Boolean)

internal fun splitInlineMath(source: String): List<InlineSegment> {
    val out = mutableListOf<InlineSegment>()
    var last = 0
    for (span in mathSpans(source)) {
        if (span.range.first > last) {
            out.add(InlineSegment(source.substring(last, span.range.first), false))
        }
        out.add(InlineSegment(span.latex, true))
        last = span.range.last + 1
    }
    if (last < source.length) out.add(InlineSegment(source.substring(last), false))
    return out
}

/**
 * 把公式换成占位符，其余正文原样保留（包括 `**`、反引号、链接这些 markdown 结构）。
 * 和网页端 `mathify` 的 bag 思路一致：正文先交给排版器，公式最后再嵌回去。
 */
internal fun splitInlineMathPlaceholders(source: String): MathSplitText {
    val formulas = mutableListOf<String>()
    val out = StringBuilder(source.length)
    var last = 0
    for (span in mathSpans(source)) {
        out.append(source, last, span.range.first)
        formulas.add(span.latex)
        out.append(MATH_MARK).append(formulas.lastIndex).append(MATH_MARK)
        last = span.range.last + 1
    }
    out.append(source, last, source.length)
    return MathSplitText(out.toString(), formulas)
}

private val DOWNLOAD_LINE = Regex("""\[([^\]]*)]\((/d/[^)\s]+)\)""")

private val HEADING = Regex("""^(#{1,6})\s+(.*)$""")
private val BULLET = Regex("""^\s*[-*+]\s+(.*)$""")
private val ORDERED = Regex("""^\s*(\d+)[.)]\s+(.*)$""")
private val RULE = Regex("""^\s*([-*_])\1{2,}\s*$""")
private val TABLE_DIVIDER = Regex("""^\s*\|?[\s:|-]+\|[\s:|-]*$""")

fun parseMarkdown(source: String): List<MdBlock> {
    val blocks = mutableListOf<MdBlock>()
    // 统一换行：模型偶尔吐 CRLF 或单独的 CR，留着会多出空行和看不见的字符
    val lines = source.replace("\r\n", "\n").replace('\r', '\n').split("\n")
    var index = 0

    fun flushParagraph(buffer: MutableList<String>) {
        if (buffer.isEmpty()) return
        val text = buffer.joinToString("\n").trim()
        buffer.clear()
        if (text.isEmpty()) return
        // 整段就是一个公式（$...$ / $$...$$）：交给原生 LaTeX 渲染
        val singleDollar = Regex("""^\$([^$\n]+)\$$""").find(text)
        val doubleDollar = Regex("""^\$\$([\s\S]+)\$\$$""").find(text)
        when {
            doubleDollar != null -> blocks += MdBlock.MathBlock(doubleDollar.groupValues[1].trim())
            singleDollar != null -> blocks += MdBlock.MathBlock(singleDollar.groupValues[1].trim())
            else -> {
                val download = DOWNLOAD_LINE.find(text)
                val image = IMAGE_LINE.find(text)
                when {
                    // 链接可能带前缀（比如「👉 [手册.docx](/d/xxx)」），前后文字拆成段落，
                    // 中间那段一定要渲染成可下载的卡片，而不是普通文字链接。
                    download != null -> {
                        // 卡片会把段落切开（`📥 **[文件](/d/x)**（4 页）`）：先把切点两侧的行内
                        // 标记补平衡，别把 `**` 劈成两半、也别像以前那样把标记直接删掉丢格式
                        val fixed = repairInlineSpans(
                            text,
                            DOWNLOAD_LINE.findAll(text).map { it.range }.toList(),
                        )
                        val link = DOWNLOAD_LINE.find(fixed) ?: download
                        val before = fixed.substring(0, link.range.first).trim()
                        val after = fixed.substring(link.range.last + 1).trim()
                        if (before.isNotEmpty()) blocks += MdBlock.Paragraph(demath(before))
                        blocks += MdBlock.Download(
                            link.groupValues[1].ifBlank { "下载附件" },
                            link.groupValues[2],
                        )
                        if (after.isNotEmpty()) blocks += MdBlock.Paragraph(demath(after))
                    }

                    image != null -> blocks += MdBlock.Picture(image.groupValues[2], image.groupValues[1])
                    else -> blocks += MdBlock.Paragraph(text)
                }
            }
        }
    }

    val paragraph = mutableListOf<String>()
    while (index < lines.size) {
        val line = lines[index]
        val trimmed = line.trim()

        // 代码块：围栏必须「整行都是同一个符号」且结束围栏不低于开始长度。
        // 之前只判断 startsWith("~~~")，ASCII 画里的 ~~~~~ 会被当成结束围栏，
        // 后面的内容就被错误地拖进/拖出代码块（波浪线跑到表情包上面、结尾整段变黑）。
        val fence = FENCE.find(line)
        if (fence != null) {
            flushParagraph(paragraph)
            val marker = fence.groupValues[1]
            val lang = fence.groupValues[2].trim()
            val fenceChar = marker[0]
            val minLength = marker.length
            val closing = Regex("""^\s*""" + Regex.escape(fenceChar.toString()) + "{$minLength,}\\s*$")
            val code = StringBuilder()
            index++
            while (index < lines.size && !closing.matches(lines[index])) {
                code.append(lines[index]).append('\n')
                index++
            }
            if (index < lines.size) index++ // 跳过结束围栏
            blocks += MdBlock.Code(lang, code.toString().trimEnd('\n'))
            continue
        }

        // $$ 公式块（可能跨行）
        if (trimmed.startsWith("$$")) {
            flushParagraph(paragraph)
            var closed = trimmed.endsWith("$$") && trimmed.length > 3
            val body = StringBuilder(trimmed.removePrefix("$$"))
            if (!closed) {
                index++
                while (index < lines.size) {
                    val current = lines[index]
                    if (current.trim().endsWith("$$")) {
                        body.append('\n').append(current.trim().removeSuffix("$$"))
                        closed = true
                        break
                    }
                    body.append('\n').append(current)
                    index++
                }
            } else {
                body.setLength(body.length - 2)
            }
            index++
            if (closed) {
                blocks += MdBlock.MathBlock(body.toString().trim())
            } else {
                // 还没闭合（流式中途）：先按普通文本显示，等 $$ 收尾再变公式，
                // 否则会拿半截 LaTeX 去渲染，出现一堆原始命令
                blocks += MdBlock.Paragraph("$$" + body.toString().trimEnd())
            }
            continue
        }

        // 空行：段落结束
        if (trimmed.isEmpty()) {
            flushParagraph(paragraph)
            index++
            continue
        }

        // 分割线
        if (RULE.matches(trimmed)) {
            flushParagraph(paragraph)
            blocks += MdBlock.Rule
            index++
            continue
        }

        // 标题
        val heading = HEADING.find(trimmed)
        if (heading != null) {
            flushParagraph(paragraph)
            blocks += MdBlock.Heading(heading.groupValues[1].length, heading.groupValues[2].trim())
            index++
            continue
        }

        // 表格：首行带竖线、下一行是对齐行。首尾的竖线可以省（和 GFM 一致）
        if (trimmed.contains("|") && index + 1 < lines.size && TABLE_DIVIDER.matches(lines[index + 1].trim())) {
            flushParagraph(paragraph)
            val header = splitRow(trimmed)
            val rows = mutableListOf<List<String>>()
            index += 2
            while (index < lines.size && lines[index].trim().contains("|") && !lines[index].isBlank()) {
                rows += splitRow(lines[index].trim())
                index++
            }
            blocks += MdBlock.Table(header, rows)
            continue
        }

        // 引用
        if (trimmed.startsWith(">")) {
            flushParagraph(paragraph)
            val quote = StringBuilder()
            while (index < lines.size && lines[index].trim().startsWith(">")) {
                if (quote.isNotEmpty()) quote.append('\n')
                quote.append(lines[index].trim().removePrefix(">").trim())
                index++
            }
            blocks += MdBlock.Quote(quote.toString())
            continue
        }

        // 无序列表
        if (BULLET.matches(line)) {
            flushParagraph(paragraph)
            val items = mutableListOf<String>()
            while (index < lines.size && BULLET.matches(lines[index])) {
                items += BULLET.find(lines[index])!!.groupValues[1]
                index++
            }
            blocks += MdBlock.Bullet(items)
            continue
        }

        // 有序列表
        if (ORDERED.matches(line)) {
            flushParagraph(paragraph)
            val items = mutableListOf<Pair<String, String>>()
            while (index < lines.size && ORDERED.matches(lines[index])) {
                val match = ORDERED.find(lines[index])!!
                items += match.groupValues[1] to match.groupValues[2]
                index++
            }
            blocks += MdBlock.Numbered(items)
            continue
        }

        paragraph += line
        index++
    }
    flushParagraph(paragraph)
    return blocks
}

/**
 * 按 `|` 切单元格。`\|` 是转义的竖线；行内代码 `` `a|b` `` 和公式 `$|x|$` 里的竖线
 * 也不算分隔符，否则一出现代码或绝对值符号整张表就错位。
 */
private fun splitRow(line: String): List<String> {
    var text = line.trim()
    if (text.startsWith("|")) text = text.substring(1)
    if (text.endsWith("|") && !text.endsWith("\\|")) text = text.dropLast(1)

    val mathRanges = Regex("""\$[^$\n]+\$""").findAll(text).map { it.range }.toList()
    val cells = mutableListOf<String>()
    val current = StringBuilder()
    var inCode = false
    var i = 0
    while (i < text.length) {
        val ch = text[i]
        val inMath = mathRanges.any { i >= it.first && i <= it.last }
        when {
            ch == '\\' && i + 1 < text.length && text[i + 1] == '|' -> {
                current.append('|')
                i += 2
            }

            ch == '`' && !inMath -> {
                inCode = !inCode
                current.append(ch)
                i++
            }

            ch == '|' && !inCode && !inMath -> {
                cells += current.toString()
                current.clear()
                i++
            }

            else -> {
                current.append(ch)
                i++
            }
        }
    }
    cells += current.toString()
    return cells.map { it.trim() }
}

@Composable
fun MarkdownText(
    text: String,
    palette: DeckPalette,
    baseUrl: String,
    onPreview: (String) -> Unit = {},
    selectable: Boolean = true,
) {
    val blocks = remember(text) { parseMarkdown(text) }
    Column {
        if (!selectable) {
            // 流式输出期间不套 SelectionContainer。
            //
            // 正文每 60ms 换一次 text，容器里的选区偏移会跟着失效、留下一个「幽灵选区」，
            // 而点任何按钮的第一下都只用来清那个选区——表现就是「刚输出完，点下载按钮
            // 没反应」，要等这条消息不再是流式、容器整个重建之后才恢复正常。
            // 流式期间本来也没法好好选字（内容一直在变），等说完再开选择更合理。
            for (block in blocks) MdBlockView(block, palette, baseUrl, onPreview)
            return@Column
        }
        // 正文整体可长按选中复制；下载卡片、图片自带点击（按钮 / 看大图），
        // 套在 SelectionContainer 里会跟「取消选区」抢手势——选中过文字后再点按钮，
        // 第一下只清选区，看着就是「点了没反应」。这两类单独放，不参与选择。
        var index = 0
        while (index < blocks.size) {
            val block = blocks[index]
            if (block.isInteractive()) {
                MdBlockView(block, palette, baseUrl, onPreview)
                index++
                continue
            }
            var end = index
            while (end < blocks.size && !blocks[end].isInteractive()) end++
            SelectionContainer {
                Column {
                    for (i in index until end) MdBlockView(blocks[i], palette, baseUrl, onPreview)
                }
            }
            index = end
        }
    }
}

/*
 * 需要自己管手势的块：不放进 SelectionContainer。
 *
 * 表格是后加进来的：它本身是个横向滚动区，套在 SelectionContainer 里时，长按选中和
 * 横向拖动会抢同一个手势——表现就是「字多的表格往左滑没反应」（拖下去变成了选字）。
 * 表格文字本来也不适合当正文选中，独立出来更稳。
 *
 * 显示公式（$$…$$）同理：超宽公式现在是「按原尺寸画 + 左右滑动看」，套在
 * SelectionContainer 里一样滑不动。公式本来也无字可选中。
 */
private fun MdBlock.isInteractive(): Boolean =
    this is MdBlock.Download ||
        this is MdBlock.Picture ||
        this is MdBlock.Table ||
        this is MdBlock.MathBlock

@Composable
private fun MdBlockView(
    block: MdBlock,
    palette: DeckPalette,
    baseUrl: String,
    onPreview: (String) -> Unit,
) {
    when (block) {
        is MdBlock.Heading -> {
            // 标题也要过行内公式：`### 第二步：$E(Z)$` 这种小标题原来直接走 inline()，
            // 公式被当成普通文字，屏幕上就露出两枚 `$`。改走 MathText，和正文同一套
            // 「先摘公式、再排版、最后嵌回」的流程，标题里的 $...$ 才能变成公式图。
            MathText(
                text = block.text,
                palette = palette,
                fontSize = when (block.level) {
                    1 -> 19.sp
                    2 -> 17.sp
                    3 -> 16.sp
                    else -> 15.sp
                },
                lineHeight = 24.sp,
                color = palette.ink,
                bold = true,
                boldWeight = FontWeight.W800,
                modifier = Modifier.padding(top = 10.dp, bottom = 4.dp),
            )
        }

        is MdBlock.Paragraph -> MathText(
            text = block.text,
            palette = palette,
            modifier = Modifier.padding(vertical = 3.dp),
        )

        is MdBlock.Bullet -> Column(modifier = Modifier.padding(vertical = 2.dp)) {
            block.items.forEach { item ->
                Row(modifier = Modifier.padding(vertical = 1.dp)) {
                    Text("•", fontSize = 15.sp, color = palette.accent)
                    Spacer(Modifier.width(6.dp))
                    MathText(
                        text = item,
                        palette = palette,
                        fontSize = 15.sp,
                        lineHeight = 22.sp,
                        color = palette.ink,
                    )
                }
            }
        }

        is MdBlock.Numbered -> Column(modifier = Modifier.padding(vertical = 2.dp)) {
            block.items.forEach { (number, item) ->
                Row(modifier = Modifier.padding(vertical = 1.dp)) {
                    Text("$number.", fontSize = 15.sp, color = palette.accent)
                    Spacer(Modifier.width(6.dp))
                    MathText(
                        text = item,
                        palette = palette,
                        fontSize = 15.sp,
                        lineHeight = 22.sp,
                        color = palette.ink,
                    )
                }
            }
        }

        is MdBlock.Code -> CodeBlock(block.lang, block.code)

        is MdBlock.Quote -> {
            Row(
                modifier = Modifier
                    .fillMaxWidth()
                    .padding(vertical = 4.dp),
            ) {
                Box(
                    modifier = Modifier
                        .width(3.dp)
                        .heightIn(min = 18.dp)
                        .background(palette.line, RoundedCornerShape(2.dp)),
                )
                Spacer(Modifier.width(8.dp))
                MathText(
                    text = block.text,
                    palette = palette,
                    fontSize = 14.sp,
                    lineHeight = 21.sp,
                    color = palette.inkSoft,
                )
            }
        }

        is MdBlock.Table -> TableBlock(block, palette)

        MdBlock.Rule -> Box(
            modifier = Modifier
                .fillMaxWidth()
                .padding(vertical = 8.dp)
                .height(1.dp)
                .background(palette.line),
        )

        is MdBlock.MathBlock -> {
            // 公式卡片只包公式本身；「点击放大查看」提示由 WideFormulaHint 画在卡片下方，
            // 免得卡片为了塞一行小字被撑高、提示又贴在右下圆角上像脚注。
            val wideState = remember(block.latex) { WideFormulaState() }
            val open = { LatexPreview.show(block.latex) }
            Column(modifier = Modifier.fillMaxWidth().padding(vertical = 5.dp)) {
                Box(
                    modifier = Modifier
                        .fillMaxWidth()
                        .clip(RoundedCornerShape(8.dp))
                        .background(palette.softFill)
                        // 所有显示公式都能点开全屏。
                        //
                        // 早先只给「明显超宽」的挂点击，结果是同样是粉色卡片，有的点得动、
                        // 有的点不动，而外观上完全看不出差别——用户的原话是「这点击放大为啥
                        // 有的好使有的不好使」。一致比「防误触」重要：反正 tap 才触发，
                        // 手指带位移就是列表滚动，不会误开。
                        .clickable { open() }
                        .padding(horizontal = 10.dp, vertical = 8.dp),
                    contentAlignment = Alignment.Center,
                ) {
                    // panWhenWide：长公式按 1:1 原尺寸画，超宽的部分裁掉并提示点开放大
                    LatexImage(
                        latex = block.latex,
                        palette = palette,
                        panWhenWide = true,
                        fadeColor = palette.softFill,
                        wideState = wideState,
                        mode = LatexLayoutMode.BLOCK,
                    )
                }
                WideFormulaHint(wideState, palette) { open() }
            }
        }

        is MdBlock.Download -> DownloadCard(
            label = block.label,
            path = block.path,
            baseUrl = baseUrl,
            palette = palette,
        )

        is MdBlock.Picture -> {
            val raw = resolveUrl(baseUrl, block.url)
            val bitmap = if (isDataUri(raw)) decodeDataUri(raw) else null
            // 请求总是建：包在 ?: 里条件调用 composable 编译器不认
            val request = rememberDeckImageRequest(raw)
            DeckAsyncImage(
                model = bitmap ?: request,
                contentDescription = block.alt,
                contentScale = ContentScale.FillWidth,
                shape = RoundedCornerShape(10.dp),
                maxHeight = with(LocalConfiguration.current) { (screenHeightDp * 0.6f).dp },
                longImageHint = "长图 · 点一下看完整",
                modifier = Modifier
                    .fillMaxWidth()
                    .padding(vertical = 4.dp),
                onClick = { onPreview(raw) },
            )
        }
    }
}

@Composable
private fun CodeBlock(lang: String, code: String) {
    val clipboard = LocalClipboardManager.current
    var copied by remember { mutableStateOf(false) }
    LaunchedEffect(copied) {
        if (copied) {
            kotlinx.coroutines.delay(1500)
            copied = false
        }
    }
    val highlighted = remember(code, lang) { highlightCode(code, lang) }

    Column(
        modifier = Modifier
            .fillMaxWidth()
            .padding(vertical = 5.dp)
            .clip(RoundedCornerShape(10.dp))
            .background(Color(0xFF23252F)),
    ) {
        Row(
            verticalAlignment = Alignment.CenterVertically,
            modifier = Modifier
                .fillMaxWidth()
                .padding(start = 10.dp, end = 4.dp, top = 3.dp),
        ) {
            Text(
                text = lang.ifBlank { "text" },
                fontSize = 10.sp,
                color = Color(0xFF9AA0B5),
                modifier = Modifier.weight(1f),
            )
            TextButton(
                onClick = {
                    clipboard.setText(AnnotatedString(code))
                    copied = true
                },
                contentPadding = androidx.compose.foundation.layout.PaddingValues(horizontal = 8.dp, vertical = 0.dp),
            ) {
                Text(
                    text = if (copied) "已复制" else "复制",
                    fontSize = 11.sp,
                    color = if (copied) Color(0xFF7FD18B) else Color(0xFF9AA0B5),
                )
            }
        }
        Text(
            text = highlighted,
            fontFamily = FontFamily.Monospace,
            fontSize = 12.sp,
            lineHeight = 17.sp,
            color = Color(0xFFE6E6EE),
            modifier = Modifier
                .horizontalScroll(rememberScrollState())
                .padding(horizontal = 10.dp, vertical = 8.dp),
        )
    }
}

/* ---------------- 代码高亮（轻量、按语言给关键字） ---------------- */

private val KEYWORDS_KOTLIN = setOf(
    "fun", "val", "var", "if", "else", "when", "for", "while", "return", "class",
    "object", "interface", "import", "package", "null", "true", "false", "try",
    "catch", "finally", "throw", "in", "is", "as", "override", "private", "public",
    "protected", "suspend", "data", "sealed", "companion", "init", "this", "super",
)
private val KEYWORDS_JAVA = setOf(
    "public", "private", "protected", "class", "interface", "void", "int", "long",
    "double", "float", "boolean", "char", "String", "if", "else", "for", "while",
    "return", "new", "static", "final", "try", "catch", "finally", "throw", "import",
    "package", "null", "true", "false", "extends", "implements", "this", "super",
)
private val KEYWORDS_PYTHON = setOf(
    "def", "class", "import", "from", "return", "if", "elif", "else", "for", "while",
    "in", "not", "and", "or", "None", "True", "False", "try", "except", "finally",
    "with", "as", "lambda", "yield", "global", "pass", "raise", "break", "continue",
)
private val KEYWORDS_JS = setOf(
    "function", "const", "let", "var", "if", "else", "for", "while", "return", "class",
    "new", "import", "export", "from", "async", "await", "try", "catch", "throw",
    "null", "undefined", "true", "false", "typeof", "instanceof", "this",
)
private val KEYWORDS_C = setOf(
    "int", "char", "float", "double", "void", "if", "else", "for", "while", "return",
    "struct", "class", "public", "private", "const", "static", "include", "define",
    "namespace", "using", "new", "delete", "true", "false", "nullptr", "unsigned",
)
private val KEYWORDS_SHELL = setOf(
    "if", "then", "else", "fi", "for", "while", "do", "done", "case", "esac",
    "function", "echo", "exit", "export", "local", "return", "sudo", "cd", "rm",
)
private val KEYWORDS_SQL = setOf(
    "select", "from", "where", "insert", "into", "values", "update", "set", "delete",
    "join", "left", "right", "inner", "on", "group", "by", "order", "having", "limit",
    "create", "table", "alter", "drop", "and", "or", "not", "null", "as", "distinct",
)
private val KEYWORDS_COMMON = KEYWORDS_KOTLIN + KEYWORDS_PYTHON + KEYWORDS_JS

private val HASH_COMMENT_LANGS = setOf(
    "py", "python", "sh", "bash", "shell", "zsh", "rb", "ruby", "yaml", "yml", "toml", "makefile",
)

private fun highlightCode(code: String, lang: String): AnnotatedString {
    val key = lang.lowercase()
    val keywords = when (key) {
        "kt", "kts", "kotlin" -> KEYWORDS_KOTLIN
        "java" -> KEYWORDS_JAVA
        "py", "python" -> KEYWORDS_PYTHON
        "js", "javascript", "ts", "typescript", "jsx", "tsx" -> KEYWORDS_JS
        "c", "h", "cpp", "c++", "cc", "hpp" -> KEYWORDS_C
        "sh", "bash", "shell", "zsh", "ps1", "powershell" -> KEYWORDS_SHELL
        "sql" -> KEYWORDS_SQL
        "json", "xml", "html", "css", "text", "" -> emptySet()
        else -> KEYWORDS_COMMON
    }
    val commentPart = if (key in HASH_COMMENT_LANGS) "#[^\\n]*" else "(?://[^\\n]*|#[^\\n]*|/\\*[\\s\\S]*?\\*/)"
    val keywordPart = if (keywords.isEmpty()) "" else "|\\b(?:" + keywords.joinToString("|") + ")\\b"
    val token = Regex(
        "(/\\*[\\s\\S]*?\\*/|$commentPart)" +
            "|(\"(?:\\\\.|[^\"\\\\])*\"|'(?:\\\\.|[^'\\\\])*')" +
            "|(\\b\\d+(?:\\.\\d+)?\\b)" +
            keywordPart,
    )

    return buildAnnotatedString {
        var last = 0
        for (match in token.findAll(code)) {
            if (match.range.first > last) append(code.substring(last, match.range.first))
            val color = when {
                match.groups[1] != null -> Color(0xFF7C8B99)
                match.groups[2] != null -> Color(0xFFA8D08D)
                match.groups[3] != null -> Color(0xFFE8B37A)
                else -> Color(0xFFC792EA)
            }
            withStyle(SpanStyle(color = color)) { append(match.value) }
            last = match.range.last + 1
        }
        if (last < code.length) append(code.substring(last))
    }
}


/**
 * 一段可能含行内公式的文字：拆成文字和公式混排。
 * 网页端是对整段 markdown 统一做 mathify，所以列表、引用、表格里也都有公式；
 * 这里做成可复用组件，避免只有段落支持。
 *
 * 顺序照搬网页端：**先把公式摘成占位符，整段过一次行内排版，最后按占位符切回去**。
 * 早先的写法是「按公式把段落切段、每段单独解析」，于是 `**加粗**` 只要被公式劈开，
 * 两半各自都找不到配对的星号，屏幕上就露出 `**` 了——截图里第一处正是这个原因。
 */
/** 整段加粗：表头、标题用。行内已经解析好的样式原样保留，只补一层字重。 */
private fun AnnotatedString.bolded(weight: FontWeight = FontWeight.W900): AnnotatedString =
    buildAnnotatedString {
        append(this@bolded)
        addStyle(SpanStyle(fontWeight = weight), 0, length)
    }

@Composable
private fun MathText(
    text: String,
    palette: DeckPalette,
    modifier: Modifier = Modifier,
    fontSize: androidx.compose.ui.unit.TextUnit = 15.sp,
    lineHeight: androidx.compose.ui.unit.TextUnit = 22.sp,
    color: androidx.compose.ui.graphics.Color = palette.ink,
    bold: Boolean = false,
    boldWeight: FontWeight = FontWeight.W900,
) {
    // 打开字体合成，保证没有粗体字面的中文字体也能「加粗」
    val style = androidx.compose.ui.text.TextStyle(fontSynthesis = FontSynthesis.All)
    val split = remember(text) { splitInlineMathPlaceholders(text) }

    if (split.formulas.isEmpty()) {
        Text(
            text = remember(text, palette.accent, bold, boldWeight) {
                inline(demath(text), palette).let { if (bold) it.bolded(boldWeight) else it }
            },
            style = style,
            fontSize = fontSize,
            lineHeight = lineHeight,
            color = color,
            modifier = modifier,
        )
        return
    }

    // 整段先解析一遍：此时公式已换成占位符，加粗/斜体/行内代码都能正常配对
    val chunks = remember(split.text, palette.accent, bold, boldWeight) {
        inlineAndSplit(split.text, palette).map {
            if (bold && it is InlineChunk.Text) {
                InlineChunk.Text(it.annotated.bolded(boldWeight))
            } else {
                it
            }
        }
    }

    androidx.compose.foundation.layout.FlowRow(
        modifier = modifier,
        horizontalArrangement = Arrangement.spacedBy(2.dp),
        verticalArrangement = Arrangement.spacedBy(2.dp),
    ) {
        chunks.forEach { chunk ->
            when (chunk) {
                is InlineChunk.Math -> LatexImage(
                    latex = split.formulas.getOrElse(chunk.index) { "" },
                    palette = palette,
                    textSize = fontSize.value.toInt().coerceAtLeast(12),
                    mode = LatexLayoutMode.INLINE,
                )

                is InlineChunk.Text -> if (chunk.annotated.text.isNotBlank()) {
                    Text(
                        text = chunk.annotated,
                        style = style,
                        fontSize = fontSize,
                        lineHeight = lineHeight,
                        color = color,
                    )
                }
            }
        }
    }
}

/** 行内排版后按公式占位符切开的一节：文字段自带算好的样式，公式段只留序号。 */
internal sealed interface InlineChunk {
    data class Text(val annotated: AnnotatedString) : InlineChunk
    data class Math(val index: Int) : InlineChunk
}

/**
 * 先整段 [inline] 解析，再按占位符切成「文字 / 公式」交替的序列。
 *
 * 关键在于切分发生在解析之后：`**…公式…**` 这种跨公式的样式已经落到 AnnotatedString 的
 * span 上，切出来的每一段都自带加粗/斜体，不会再出现半截星号。
 */
internal fun inlineAndSplit(text: String, palette: DeckPalette): List<InlineChunk> {
    val full = inline(text, palette)
    val plain = full.text
    val out = mutableListOf<InlineChunk>()
    var cursor = 0
    while (true) {
        val start = plain.indexOf(MATH_MARK, cursor)
        if (start < 0) break
        val end = plain.indexOf(MATH_MARK, start + 1)
        if (end < 0) break
        val index = plain.substring(start + 1, end).toIntOrNull()
        if (start > cursor) out.add(InlineChunk.Text(full.subSequence(cursor, start)))
        if (index != null) out.add(InlineChunk.Math(index))
        cursor = end + 1
    }
    if (cursor < plain.length) out.add(InlineChunk.Text(full.subSequence(cursor, plain.length)))
    return out
}

/* ---------------- 表格 ---------------- */

internal val TABLE_PAD_H = 8.dp
internal val TABLE_PAD_V = 6.dp
private val TABLE_COLUMN_MIN = 52.dp
private val TABLE_COLUMN_MAX = 216.dp

/**
 * 表格按内容分配列宽，不再「所有列一样宽」。
 *
 * 原来每列都是 weight(1f)：8 列的判定表在手机上每列只剩 90dp，`T（$c_1$T,$c_2$T）`
 * 这种单元格会被压成一条高瘦柱子，行内公式又各自是一张位图，叠在一起完全看不清。
 * 这里的做法和网页端 `table{width:100%}` + `overflow-x:auto` 对齐：
 * 先按内容量出每列的期望宽度（封顶 216dp，超出就折行），装得下就按比例撑满屏宽，
 * 装不下就让整张表横向滚动，绝不压缩列。
 */
@Composable
private fun TableBlock(block: MdBlock.Table, palette: DeckPalette) {
    val columns = maxOf(block.header.size, block.rows.maxOfOrNull { it.size } ?: 0)
    if (columns <= 0) return
    val rows = remember(block) { listOf(block.header) + block.rows }
    val measurer = rememberTextMeasurer(cacheSize = 512)
    val density = LocalDensity.current
    val cellStyle = remember {
        TextStyle(fontSize = 12.5.sp, lineHeight = 18.sp, fontSynthesis = FontSynthesis.All)
    }
    val padPx = with(density) { (TABLE_PAD_H * 2).toPx() }
    val minPx = with(density) { TABLE_COLUMN_MIN.toPx() }
    val maxPx = with(density) { TABLE_COLUMN_MAX.toPx() }

    // 每列量一次最宽单元格：短列不会被旁边的长列拉宽，长文本到上限后自己折行
    val natural = remember(block, cellStyle) {
        measureTableColumns(measurer, rows, columns, cellStyle, padPx, maxPx)
    }

    /*
     * 纵向上「并入上一格」的位置。
     *
     * Markdown 表格没有 rowspan，`| D₁ | c₁ |` 下一行 `| | c₂ |` 在第一列就是个空单元格，
     * 渲染出来会多一个空框，看着像画错了。这里只做视觉合并：某格为空、且正上方
     * 同一列有内容时，把它和上一格之间的横线去掉，剩下的左右竖线天然就是合并格的样子。
     */
    val merged = remember(block) { tableMergeMarks(rows, columns) }

    BoxWithConstraints(
        modifier = Modifier
            .fillMaxWidth()
            .padding(vertical = 5.dp),
    ) {
        val availablePx = with(density) { maxWidth.toPx() }
        // 每列之间的竖线占 1dp，列数 - 1 条，外侧还有 1dp 边框
        val gridPx = with(density) { columns.dp.toPx() }
        val widths = remember(natural, availablePx) {
            val base = natural.map { it.coerceIn(minPx, maxPx) }
            val content = base.sum()
            val room = availablePx - gridPx
            if (content <= 0f || content >= room) base
            else base.map { it + (room - content) * (it / content) }
        }
        val totalPx = widths.sum() + gridPx
        val scrollable = totalPx > availablePx + 0.5f
        val scroll = rememberScrollState()
        val lineColor = palette.line

        Column(modifier = Modifier.fillMaxWidth()) {
            Box(
                modifier = Modifier
                    .fillMaxWidth()
                    .clip(RoundedCornerShape(8.dp))
                    .border(1.dp, lineColor, RoundedCornerShape(8.dp))
                    // 整块表格也能点：和下面那行「全屏看」是同一个入口
                    .pointerInput(block) {
                        detectTapGestures { TablePreview.show(block) }
                    },
            ) {
                Box(
                    modifier = if (scrollable) {
                        Modifier
                            .horizontalScroll(scroll)
                            // 表宽超过屏幕时，用户很容易从屏幕左右边缘起手横滑；MIUI / 全面屏
                            // 手势会把它当成「返回」吃掉，表现就是「往左滑没反应」。把表格这块
                            // 区域登记成系统手势豁免区（Android 10+ API），返回手势就不抢了。
                            .systemGestureExclusion()
                    } else {
                        Modifier
                    },
                ) {
                    TableCanvas(
                        rows = rows,
                        columns = columns,
                        widths = widths,
                        merged = merged,
                        palette = palette,
                        fontSize = 12.5.sp,
                        lineHeight = 18.sp,
                    )
                }

                // 边缘渐隐：内容被挡住时压一条淡影，明示「还能横滑」。
                // 不压这条，宽表格看起来就是被硬裁了一刀，用户根本不会想到去滑。
                if (scrollable) {
                    val atStart by remember { derivedStateOf { scroll.value <= 0 } }
                    val atEnd by remember { derivedStateOf { scroll.value >= scroll.maxValue } }
                    val fade = Color.Black.copy(alpha = 0.10f)
                    if (!atEnd) {
                        Box(
                            modifier = Modifier
                                .align(Alignment.CenterEnd)
                                .fillMaxHeight()
                                .width(14.dp)
                                .background(
                                    Brush.horizontalGradient(listOf(Color.Transparent, fade)),
                                ),
                        )
                    }
                    if (!atStart) {
                        Box(
                            modifier = Modifier
                                .align(Alignment.CenterStart)
                                .fillMaxHeight()
                                .width(14.dp)
                                .background(
                                    Brush.horizontalGradient(listOf(fade, Color.Transparent)),
                                ),
                        )
                    }
                }
            }

            // 全屏入口：每张表都给，判定表那种宽表横滑着读太累，2 列的窄表放大了也更好读。
            // 做成右下角一行 11sp 的浅色小字，不抢正文的注意力。
            Row(
                modifier = Modifier.fillMaxWidth(),
                horizontalArrangement = Arrangement.End,
            ) {
                Row(
                    verticalAlignment = Alignment.CenterVertically,
                    modifier = Modifier
                        .clip(RoundedCornerShape(999.dp))
                        .clickable { TablePreview.show(block) }
                        .padding(horizontal = 7.dp, vertical = 3.dp),
                ) {
                    Icon(
                        imageVector = Icons.Rounded.OpenInFull,
                        contentDescription = null,
                        tint = palette.inkSoft,
                        modifier = Modifier.size(11.dp),
                    )
                    Spacer(Modifier.width(3.dp))
                    Text("全屏看", fontSize = 11.sp, color = palette.inkSoft)
                }
            }
        }
    }
}

/**
 * 表格本体：只管把格子按给定列宽画出来，尺寸和滚动交给调用方。
 *
 * 内联渲染和全屏页共用这一份——两处只是字号、列宽上限和滚动方式不同，
 * 如果各写一遍，合并单元格的横线逻辑迟早会对不上。
 *
 * @param widths 每列宽度（px），顺序和列数一致。
 * @param merged 纵向上「并入上一格」的标记：`merged[r][c] == true` 表示 (r,c) 那格的
 *   上方横线不画，看起来就是一个跨行的大格子。
 */
@Composable
internal fun TableCanvas(
    rows: List<List<String>>,
    columns: Int,
    widths: List<Float>,
    merged: List<BooleanArray>,
    palette: DeckPalette,
    fontSize: TextUnit,
    lineHeight: TextUnit,
    modifier: Modifier = Modifier,
) {
    val density = LocalDensity.current
    val lineColor = palette.line
    val totalPx = widths.sum() + with(density) { columns.dp.toPx() }
    val totalDp = with(density) { totalPx.toDp() }

    Column(
        modifier = modifier
            .width(totalDp)
            // 竖线画在内容之上：表头有底色，画在下层会被盖住
            .drawWithContent {
                drawContent()
                val stroke = 1.dp.toPx()
                var x = 0f
                for (c in 0 until columns - 1) {
                    x += widths[c]
                    drawRect(
                        color = lineColor,
                        topLeft = Offset(x - stroke / 2f, 0f),
                        size = Size(stroke, size.height),
                    )
                }
            },
    ) {
        rows.forEachIndexed { rowIndex, row ->
            val header = rowIndex == 0
            val lastRow = rowIndex == rows.lastIndex
            Row(
                verticalAlignment = Alignment.CenterVertically,
                modifier = Modifier
                    .width(totalDp)
                    .background(if (header) palette.softFill else Color.Transparent)
                    // 行线画在整行上而不是单元格上：含行内公式的格子会被位图撑高，
                    // 各格自己画底线就会参差不齐；合并格那一段跳过不画
                    .drawWithContent {
                        drawContent()
                        if (!lastRow) {
                            // 这条线分隔的是 rowIndex 和 rowIndex+1，合并标记看下一行
                            val below = merged[rowIndex + 1]
                            val stroke = 1.dp.toPx()
                            var x = 0f
                            for (c in 0 until columns) {
                                if (!below[c]) {
                                    drawRect(
                                        color = lineColor,
                                        topLeft = Offset(x, size.height - stroke),
                                        size = Size(widths[c], stroke),
                                    )
                                }
                                x += widths[c]
                            }
                        }
                    },
            ) {
                for (c in 0 until columns) {
                    Box(
                        modifier = Modifier
                            .width(with(density) { widths[c].toDp() })
                            // 兜底：万一内容还是比量出来的宽（比如行内公式比估算大），
                            // 裁在本格里，不要越过竖线糊到隔壁格
                            .clipToBounds()
                            .padding(horizontal = TABLE_PAD_H, vertical = TABLE_PAD_V),
                    ) {
                        // 表格里常有 $0$、$A>2$ 这种行内公式，和段落一样处理
                        MathText(
                            text = row.getOrElse(c) { "" },
                            palette = palette,
                            fontSize = fontSize,
                            lineHeight = lineHeight,
                            color = palette.ink,
                            bold = header,
                        )
                    }
                }
            }
        }
    }
}

/** 纵向上「并入上一格」的位置，内联和全屏共用。 */
internal fun tableMergeMarks(rows: List<List<String>>, columns: Int): List<BooleanArray> =
    rows.indices.map { r ->
        BooleanArray(columns) { c ->
            if (r == 0 || rows[r].getOrElse(c) { "" }.isNotBlank()) {
                false
            } else {
                (r - 1 downTo 0).any { up -> rows[up].getOrElse(c) { "" }.isNotBlank() }
            }
        }
    }

/**
 * 量出每列的期望宽度（已含左右内边距）。内联表格和全屏页共用同一套量法，
 * 免得同一条数据在两处排出不同的列宽。
 */
internal fun measureTableColumns(
    measurer: TextMeasurer,
    rows: List<List<String>>,
    columns: Int,
    style: TextStyle,
    padPx: Float,
    maxPx: Float,
): List<Float> = List(columns) { column ->
    rows.maxOfOrNull { row ->
        val cell = row.getOrElse(column) { "" }
        val measured = measurer.measure(
            text = AnnotatedString(tableMeasureText(cell)),
            style = style,
            constraints = Constraints(maxWidth = (maxPx - padPx).toInt().coerceAtLeast(1)),
        )
        // 行内公式是按代码估算的，真实位图通常比估算宽；给 12% 余量，
        // 免得量窄了以后单元格里的公式顶出边框。
        val guard = if (cell.contains('$')) 1.12f else 1f
        measured.size.width * guard + padPx
    } ?: 0f
}

/**
 * 量列宽用的近似文本：只保留肉眼看到的字。
 * `**`、`~~`、反引号、`$` 和 LaTeX 命令本身不占版面，算进去会把列量得虚宽。
 */
private fun tableMeasureText(cell: String): String {
    val text = cell
        .replace("**", "")
        .replace("~~", "")
        .replace("`", "")
        .replace("$", "")
        .replace(Regex("""\\[A-Za-z]+"""), "x")
        .replace(Regex("""[{}]"""), "")
        .trim()
    return text.ifEmpty { " " }
}

/* ---------------- 行内格式 ---------------- */

/** 测试入口：只关心行内解析出来的纯文本，便于用单测验证内容没被吞。 */
internal fun inlinePlainText(text: String, palette: DeckPalette): String = inline(text, palette).text

private fun inline(
    text: String,
    palette: DeckPalette,
): AnnotatedString = buildAnnotatedString {
    // 中文字体大多没有独立的 Bold 字重，W900 + fontSynthesis 合成出来的加粗才看得出来
    val styles = InlineStyles(palette)
    emitInline(text, styles, 0)
}

/** 行内样式表：每次解析建一次，递归里共用（以前每个调用点各建一套，和现在等价）。 */
private class InlineStyles(val palette: DeckPalette) {
    val bold = SpanStyle(fontWeight = FontWeight.W900, color = Color(0xFF171219))
    val italic = SpanStyle(fontStyle = FontStyle.Italic)
    val strike = SpanStyle(textDecoration = TextDecoration.LineThrough)
    val code = SpanStyle(
        fontFamily = FontFamily.Monospace,
        fontSize = 13.sp,
        color = palette.pinkDeep,
        background = palette.softFill.copy(alpha = 0.9f),
    )
}

/** 嵌套上限：正常回复两层就够，留点余量，免得畸形输入把栈压爆。 */
private const val INLINE_MAX_DEPTH = 6

/**
 * 从 [from] 开始找闭合标记，**跳过行内代码里的同名字符**。
 *
 * `` **注意 `a**b**c` 的写法** `` 这种句子，`**` 在代码段里也出现——直接 `indexOf`
 * 会把加粗提前关在代码中间，后半句就成了裸文本。和 CommonMark 一样：代码段不透明。
 */
private fun indexOfCloseMarker(text: String, marker: String, from: Int): Int {
    var i = from
    while (i <= text.length - marker.length) {
        if (text[i] == '`') {
            val end = text.indexOf('`', i + 1)
            if (end > i) { // 成对的代码段整段跳过；落单的反引号当普通字符继续往下找
                i = end + 1
                continue
            }
        }
        if (text.regionMatches(i, marker, 0, marker.length)) return i
        i++
    }
    return -1
}

/**
 * 行内解析。
 *
 * 为什么要递归：模型很爱写成
 * `**① 最大的问题：`σ_{S#=NULL}` 配普通连接，恒为空**`——加粗里套一段行内代码。
 * 以前只有最外层扫标记，加粗分支把整段内容原样 `append` 进去，反引号就跟着印在
 * 屏幕上了（截图里那对 ` 就是这么来的），里面的 LaTeX 也被当成普通粗体字。
 * 现在加粗 / 删除线 / 斜体的**内容**递归解析，只有行内代码的内容保持字面——
 * 和网页端 markdown-it 的行为一致（`**a `b` c**` → strong 里套 code）。
 *
 * [depth] 只是护栏：每递归一层内容一定变短，真出问题也是有限深度。
 */
private fun AnnotatedString.Builder.emitInline(text: String, st: InlineStyles, depth: Int) {
    if (depth > INLINE_MAX_DEPTH) {
        append(text)
        return
    }
    var i = 0
    while (i < text.length) {
        when {
            text.startsWith("**", i) -> {
                val end = indexOfCloseMarker(text, "**", i + 2)
                if (end > i) {
                    pushStyle(st.bold)
                    emitInline(text.substring(i + 2, end), st, depth + 1)
                    pop()
                    i = end + 2
                } else {
                    append("**"); i += 2
                }
            }

            text.startsWith("~~", i) -> {
                val end = indexOfCloseMarker(text, "~~", i + 2)
                if (end > i) {
                    pushStyle(st.strike)
                    emitInline(text.substring(i + 2, end), st, depth + 1)
                    pop()
                    i = end + 2
                } else {
                    append("~~"); i += 2
                }
            }

            text[i] == '`' -> {
                val end = text.indexOf('`', i + 1)
                if (end > i) {
                    pushStyle(st.code)
                    // 代码里的 `**`、反引号、`$` 都是字面量，不再往下解析
                    append(text.substring(i + 1, end))
                    pop()
                    i = end + 1
                } else {
                    append('`'); i++
                }
            }

            text.startsWith("*", i) || text.startsWith("_", i) -> {
                val marker = text[i].toString()
                val end = indexOfCloseMarker(text, marker, i + 1)
                if (end > i + 1 && !text[i + 1].isWhitespace()) {
                    pushStyle(st.italic)
                    emitInline(text.substring(i + 1, end), st, depth + 1)
                    pop()
                    i = end + 1
                } else {
                    append(marker); i++
                }
            }

            text.startsWith("[", i) -> {
                val close = text.indexOf(']', i + 1)
                val open = if (close > i && close + 1 < text.length && text[close + 1] == '(') {
                    text.indexOf(')', close + 2)
                } else -1
                if (close > i && open > close) {
                    val label = text.substring(i + 1, close)
                    val url = text.substring(close + 2, open).trim()
                    if (url.startsWith("http://") || url.startsWith("https://")) {
                        withLink(
                            LinkAnnotation.Url(
                                url,
                                TextLinkStyles(
                                    SpanStyle(
                                        color = st.palette.accent,
                                        textDecoration = TextDecoration.Underline,
                                    )
                                ),
                            )
                        ) {
                            emitInline(label.ifBlank { url }, st, depth + 1)
                        }
                        i = open + 1
                    } else {
                        append(label)
                        i = open + 1
                    }
                } else {
                    append('['); i++
                }
            }

            else -> {
                append(text[i]); i++
            }
        }
    }
}

/* ---------------- LaTeX → Unicode ---------------- */

private val MATH_WORDS = mapOf(
    "times" to "×", "cdot" to "·", "div" to "÷", "pm" to "±", "mp" to "∓",
    "le" to "≤", "leq" to "≤", "ge" to "≥", "geq" to "≥", "ne" to "≠", "neq" to "≠",
    "approx" to "≈", "equiv" to "≡", "sim" to "∼", "propto" to "∝",
    "infty" to "∞", "sum" to "∑", "prod" to "∏", "int" to "∫", "oint" to "∮",
    "partial" to "∂", "nabla" to "∇", "forall" to "∀", "exists" to "∃",
    "in" to "∈", "notin" to "∉", "subset" to "⊂", "subseteq" to "⊆",
    "supset" to "⊃", "supseteq" to "⊇", "cup" to "∪", "cap" to "∩",
    "emptyset" to "∅", "therefore" to "∴", "because" to "∵",
    "rightarrow" to "→", "to" to "→", "Rightarrow" to "⇒", "implies" to "⇒",
    "leftarrow" to "←", "Leftarrow" to "⇐", "leftrightarrow" to "↔",
    "Leftrightarrow" to "⇔", "iff" to "⇔", "mapsto" to "↦",
    "ldots" to "…", "cdots" to "…", "dots" to "…", "vdots" to "⋮", "ddots" to "⋱",
    "angle" to "∠", "perp" to "⊥", "parallel" to "∥", "triangle" to "△", "circ" to "∘",
    // 连接族：数据库课的公式里全是这几个，以前没映射，兜底出来就是原样的 `\bowtie`
    "bowtie" to "⋈", "Join" to "⋈", "ltimes" to "⋉", "rtimes" to "⋊",
    "leftouterjoin" to "⟕", "rightouterjoin" to "⟖", "fullouterjoin" to "⟗",
    "setminus" to "−", "neg" to "¬", "land" to "∧", "lor" to "∨",
    "degree" to "°", "quad" to "  ", "qquad" to "    ",
    "alpha" to "α", "beta" to "β", "gamma" to "γ", "delta" to "δ", "epsilon" to "ε",
    "varepsilon" to "ε", "zeta" to "ζ", "eta" to "η", "theta" to "θ", "iota" to "ι",
    "kappa" to "κ", "lambda" to "λ", "mu" to "μ", "nu" to "ν", "xi" to "ξ", "pi" to "π",
    "rho" to "ρ", "sigma" to "σ", "tau" to "τ", "upsilon" to "υ", "phi" to "φ",
    "varphi" to "φ", "chi" to "χ", "psi" to "ψ", "omega" to "ω",
    "Gamma" to "Γ", "Delta" to "Δ", "Theta" to "Θ", "Lambda" to "Λ", "Xi" to "Ξ",
    "Pi" to "Π", "Sigma" to "Σ", "Upsilon" to "Υ", "Phi" to "Φ", "Psi" to "Ψ",
    "Omega" to "Ω",
)

private val FRAC = Regex("""\\(?:d|t)?frac\s*\{([^{}]*)\}\s*\{([^{}]*)\}""")
private val SQRT_N = Regex("""\\sqrt\s*\[([^\]]*)]\s*\{([^{}]*)\}""")
private val SQRT = Regex("""\\sqrt\s*\{([^{}]*)\}""")
private val SUP = Regex("""\^\s*\{([^{}]*)\}""")
private val SUB = Regex("""_\s*\{([^{}]*)\}""")
private val TEXT_CMD = Regex("""\\(?:text|mathrm|mathbf|mathit|operatorname)\s*\{([^{}]*)\}""")
private val LEFT_RIGHT = Regex("""\\(?:left|right)\s*""")
/** `\big` `\Big` `\bigg` `\Bigg`（可带 l/m/r 后缀）：只影响括号大小，兜底时不该显示。 */
private val BIG_SIZE = Regex("""\\(?:bigg|Bigg|big|Big)[lrm]?(?![A-Za-z])""")
/** LaTeX 的字符转义：`\#` `\%` `\{` …，兜底时应当还原成符号本身。 */
private val ESCAPED_CHAR = Regex("""\\([#$%&_{}])""")
private val SPACING = Regex("""\\[,;!]""")
private val COMMAND = Regex("""\\([A-Za-z]+)""")

private fun renderMathBody(source: String): String =
    demathExpr(source).replace(Regex("""\s+"""), " ").trim()

internal fun demathExpr(input: String): String {
    // 颜色命令不是数学内容：兜底时先按同一套去样式规则去掉，避免印出 \color{green}
    // （保留分组花括号，语义内容不变）
    var text = stripColorStyle(input)
    // 公式渲染失败走纯文本兜底时，`\\[4pt]` 里的方括号不能跟着印出来
    text = stripLatexLineGaps(text)
    // `\⟕` 这种「反斜杠 + Unicode 符号」是模型的常见误写，兜底时也不能把反斜杠印出来
    text = stripBackslashBeforeUnicode(text)
    // 先把 \text{...} / \mathrm{...} 这层壳剥掉：否则 S_{\text{总}} 这种嵌套花括号
    // 会让后面的下标/分式正则一个都匹配不上（之前数学没渲染出来就是这个原因）。
    repeat(3) {
        text = text.replace(TEXT_CMD, "$1")
    }
    text = text.replace(SUP, "^($1)")
    text = text.replace(SUB, "_($1)")
    text = text.replace(FRAC, "($1)/($2)")
    text = text.replace(SQRT_N, "$1√($2)")
    text = text.replace(SQRT, "√($1)")
    text = text.replace(LEFT_RIGHT, "")
    // \big( \Big[ \bigg\{ 这些纯排版尺寸命令没有语义，留着只会变成一串 `\big(`
    // （截图里就是这么糊成一片的：`...)\big)\Big)`）。括号本身还在，照常保留。
    text = text.replace(BIG_SIZE, "")
    // `\#` `\%` `\{` 这类转义符，兜底时印出来的应该是符号本身；`S\#=NULL` 里那个
    // 反斜杠就是这么留在屏幕上的（截图里整行 `π_(M\#)`）
    text = text.replace(ESCAPED_CHAR, "$1")
    text = text.replace(SPACING, " ")
    text = text.replace(COMMAND) { match ->
        MATH_WORDS[match.groupValues[1]] ?: match.value
    }
    return text
}

/** 把 $...$ / $$...$$ / \(...\) / \[...\] 都翻成可读文本；代码片段原样保留。 */
fun demath(source: String): String {
    val codePattern = Regex("""(```[\s\S]*?```|~~~[\s\S]*?~~~|`[^`\n]*`)""")
    val out = StringBuilder()
    var last = 0
    // 不能用 split(Regex)：Kotlin 会连分隔符（代码片段）一起丢掉，导致行内代码凭空消失
    for (match in codePattern.findAll(source)) {
        out.append(demathText(source.substring(last, match.range.first)))
        out.append(match.value)
        last = match.range.last + 1
    }
    out.append(demathText(source.substring(last)))
    return out.toString()
}

private fun demathText(segment: String): String = segment
    .replace(Regex("""\$\$([\s\S]+?)\$\$""")) { demathExpr(it.groupValues[1]) }
    .replace(Regex("""\$([^$\n]+?)\$""")) { demathExpr(it.groupValues[1]) }
    .replace(Regex("""\\\[([\s\S]+?)\\\]""")) { demathExpr(it.groupValues[1]) }
    .replace(Regex("""\\\(([\s\S]+?)\\\)""")) { demathExpr(it.groupValues[1]) }
