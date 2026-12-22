package com.agentdeck.app.ui.components

/**
 * 多行公式的独立行拆分（纯 Kotlin，不依赖 Android）。
 *
 * 只在**整块公式所有候选都渲染失败**后才考虑拆分：坏一行不能拖垮整块。
 * 拆分条件刻意保守，只有能确认互不依赖的顶层显式换行 `\\` 才拆：
 * - 花括号深度为 0（分组、`\text{...}` 内部不拆）；
 * - 环境栈为空（cases / aligned / matrix / array 内部不拆，`&` 对齐由环境承载）；
 * - 没有未转义的顶层 `&`；
 * - 每行花括号、环境、`\left` / `\right` 各自配平（跨行 `\left...\right` 不拆）；
 * - 拆出的行数为 2..[maxLines]，且每一行都非空。
 *
 * 普通换行 LF/CR 不是 TeX 的换行符，不参与拆分。
 */
internal const val LATEX_SPLIT_MAX_LINES = 6

/** 单次渲染（整块 + 拆行）允许的候选解析尝试总次数上限，超限直接整块回退文本。 */
internal const val LATEX_MAX_TOTAL_ATTEMPTS = 14

internal class LatexAttemptLimiter(private val maxAttempts: Int) {
    var used: Int = 0
        private set

    fun tryAcquire(): Boolean {
        if (used >= maxAttempts) return false
        used++
        return true
    }

    fun exhausted(): Boolean = used >= maxAttempts
}

/**
 * 把已清洗的公式按顶层显式换行 `\\` 拆成独立行；不满足条件返回 null（不拆）。
 */
internal fun splitIndependentLatexLines(
    source: String,
    maxLines: Int = LATEX_SPLIT_MAX_LINES,
): List<String>? {
    if (maxLines < 2) return null
    val n = source.length
    if (n == 0) return null

    val breaks = ArrayList<IntRange>()
    var braceDepth = 0
    val envStack = ArrayDeque<String>()
    var i = 0
    while (i < n) {
        val c = source[i]
        if (c == '\\') {
            if (i + 1 >= n) return null
            val next = source[i + 1]
            if (next == '\\') {
                var end = i + 2
                if (end < n && source[end] == '*') end++
                if (end < n && source[end] == '[') {
                    val close = source.indexOf(']', end)
                    if (close > end && isLatexLengthGap(source.substring(end + 1, close))) {
                        end = close + 1
                    }
                }
                if (braceDepth == 0 && envStack.isEmpty()) {
                    // 只有真正独立在顶层的显式换行才记录为切点
                    breaks.add(i until end)
                }
                i = end
                continue
            }
            if (!next.isAsciiLetterForSplit()) {
                // 控制符号（`\{` `\}` `\&` 等）整对跳过
                i += 2
                continue
            }
            var j = i + 1
            while (j < n && source[j].isAsciiLetterForSplit()) j++
            when (source.substring(i + 1, j)) {
                "begin" -> envStack.addLast("env")
                "end" -> {
                    if (envStack.isEmpty()) return null
                    envStack.removeLast()
                }
            }
            i = j
            continue
        }
        when (c) {
            '{' -> braceDepth++
            '}' -> {
                braceDepth--
                if (braceDepth < 0) return null
            }
            '&' -> if (braceDepth == 0 && envStack.isEmpty()) return null
        }
        i++
    }
    if (braceDepth != 0 || envStack.isNotEmpty()) return null
    if (breaks.isEmpty()) return null

    val lines = ArrayList<String>(breaks.size + 1)
    var start = 0
    for (range in breaks) {
        val line = source.substring(start, range.first).trim()
        if (line.isEmpty()) return null
        lines.add(line)
        start = range.last + 1
    }
    val last = source.substring(start).trim()
    if (last.isEmpty()) return null
    lines.add(last)
    if (lines.size < 2 || lines.size > maxLines) return null
    if (!lines.all { isIndependentLatexLine(it) }) return null
    return lines
}

/**
 * 单独一行能否作为独立公式渲染：花括号配平、环境配平、`\left` / `\right` 成对、
 * 无顶层 `&`、无未闭合定界结构。
 */
private fun isIndependentLatexLine(line: String): Boolean {
    val n = line.length
    var braceDepth = 0
    var leftCount = 0
    var rightCount = 0
    val envStack = ArrayDeque<String>()
    var i = 0
    while (i < n) {
        val c = line[i]
        if (c == '\\') {
            if (i + 1 >= n) return false
            val next = line[i + 1]
            if (next == '\\') {
                // 行内还有顶层换行不应该发生；分组/环境里的 `\\` 直接跳过
                i += 2
                continue
            }
            if (!next.isAsciiLetterForSplit()) {
                i += 2
                continue
            }
            var j = i + 1
            while (j < n && line[j].isAsciiLetterForSplit()) j++
            when (line.substring(i + 1, j)) {
                "left" -> leftCount++
                "right" -> rightCount++
                "begin" -> envStack.addLast("env")
                "end" -> {
                    if (envStack.isEmpty()) return false
                    envStack.removeLast()
                }
            }
            i = j
            continue
        }
        when (c) {
            '{' -> braceDepth++
            '}' -> {
                braceDepth--
                if (braceDepth < 0) return false
            }
            '&' -> if (braceDepth == 0 && envStack.isEmpty()) return false
        }
        i++
    }
    if (braceDepth != 0 || envStack.isNotEmpty()) return false
    return leftCount == rightCount
}

private fun Char.isAsciiLetterForSplit(): Boolean = this in 'a'..'z' || this in 'A'..'Z'

/**
 * 是否是明确的 TeX 长度字面量（用于 `\\[4pt]` 这类可选间距参数）。
 *
 * 必须是「可选正负号 + 数字（可带小数点）+ 可选空白 + 明确单位」。
 * `[x1]`、`[1x]`、`[2]` 都不是长度，不能当间距吞掉。
 */
internal fun isLatexLengthGap(body: String): Boolean {
    val t = body.trim()
    if (t.isEmpty()) return false
    var i = 0
    if (t[i] == '+' || t[i] == '-') i++
    var digits = 0
    var dots = 0
    while (i < t.length && (t[i].isDigit() || t[i] == '.')) {
        if (t[i].isDigit()) digits++ else dots++
        i++
    }
    if (digits == 0 || dots > 1) return false
    while (i < t.length && t[i].isWhitespace()) i++
    if (i >= t.length) return false
    return t.substring(i) in LATEX_LENGTH_UNITS
}

private val LATEX_LENGTH_UNITS = setOf(
    "pt", "pc", "in", "bp", "cm", "mm", "dd", "cc", "sp", "em", "ex", "mu",
)
