package com.agentdeck.app.ui.components

/**
 * 颜色命令兼容层（纯 Kotlin，不依赖 Android / 正则）。
 *
 * 背景：JLaTeXMath 0.2.0 只注册了双参数的 `\textcolor{color}{内容}`，没有注册 TeX 的
 * 声明式 `\color{color}`。模型写 `\color{green}{X\sim U(1,10)}` 时，解析阶段就会抛
 * 未知命令，整块公式退回纯文本。这里不直接替换原文，而是为同一段公式生成**有界候选**：
 *
 * 1. [LatexColorMode.CLEAN]：现有清洗结果，原样先试；
 * 2. [LatexColorMode.COMPAT]：把可确认作用域的 `\color{color}` 声明改写成 `\textcolor`；
 * 3. [LatexColorMode.STRIPPED]：只去掉颜色样式、保留数学分组（颜色丢失可接受）。
 *
 * 渲染器按顺序尝试，首个成功即停；原文始终保留在消息里用于复制与重试。
 */
internal enum class LatexColorMode { CLEAN, COMPAT, STRIPPED }

internal data class LatexCandidate(val source: String, val mode: LatexColorMode)

/**
 * 清洗后的公式 → 去重后的候选列表（最多 3 个）。
 * 三个候选文本完全相同时只留第一个，避免对同一段文本重复解析。
 */
internal fun latexCandidatesForSanitized(sanitized: String): List<LatexCandidate> {
    val out = ArrayList<LatexCandidate>(3)
    fun add(mode: LatexColorMode, source: String) {
        val text = source.trim()
        if (text.isNotEmpty() && out.none { it.source == text }) {
            out.add(LatexCandidate(text, mode))
        }
    }
    add(LatexColorMode.CLEAN, sanitized)
    add(LatexColorMode.COMPAT, compatColorStyle(sanitized))
    add(LatexColorMode.STRIPPED, stripColorStyle(sanitized))
    return out
}

/** 原始公式 → 清洗 + 颜色候选。 */
internal fun latexCandidatesFor(rawLatex: String): List<LatexCandidate> =
    latexCandidatesForSanitized(sanitizeLatex(rawLatex))

/**
 * 把 `\color{c}` 声明改写成 `\textcolor{c}{...}`，严格保持原来的作用域。
 *
 * 声明语义是「从当前位置到当前组结束」：
 * - `\color{green}{E}` 的 `{E}` 正好就是当前作用域剩余的全部内容 → `\textcolor{green}{E}`；
 * - `{\color{red}a+b}+c` 的作用域是所在花括号组 → `{\textcolor{red}{a+b}}+c`，不会染到组外的 `c`；
 * - `\color{red}{a}+b` 的作用域包含后面的 `+b`，不能只包 `{a}` → `\textcolor{red}{{a}+b}`；
 * - 同一作用域多次切色按嵌套包裹保持语义：`\textcolor{red}{a\textcolor{blue}{b}}`。
 *
 * 以下情况宁可不改写，交给 [stripColorStyle] 去样式或保留源码：
 * - 带可选颜色模型 `\color[RGB]{...}` / `\textcolor[RGB]{...}`；
 * - 公式里有 `\begin...\end` 环境（声明可能跨环境边界，作用域不可靠）；
 * - 花括号本身不平衡（改写后可能引入额外 `}`）。
 *
 * 已有的 `\textcolor` 不会被重新包裹；`\colorbox`、`\definecolor` 等不是同一类命令，不动。
 */
internal fun compatColorStyle(source: String): String {
    if (!source.contains("\\color")) return source
    if (containsEnvironmentCommand(source)) return source
    val out = StringBuilder(source.length + 16)
    val scopes = ArrayDeque<Int>() // 每个花括号作用域里等待收尾的 \textcolor{...}{ 数量
    scopes.addLast(0)
    var i = 0
    val n = source.length
    while (i < n) {
        val c = source[i]
        when {
            c == '{' -> {
                out.append('{')
                scopes.addLast(0)
                i++
            }
            c == '}' -> {
                if (scopes.size <= 1) return source // 多余的右括号：不改写
                val pending = scopes.removeLast()
                repeat(pending) { out.append('}') }
                out.append('}')
                i++
            }
            c != '\\' -> {
                out.append(c)
                i++
            }
            i + 1 >= n -> {
                out.append(c)
                i++
            }
            source[i + 1] == '\\' -> {
                // `\\` 是换行符，成对消费，后面的字母不是命令
                out.append("\\\\")
                i += 2
            }
            !source[i + 1].isAsciiLetter() -> {
                // `\{` `\}` `\%` 这类控制符号整对消费，避免把转义花括号当分组
                out.append(source, i, i + 2)
                i += 2
            }
            else -> {
                var j = i + 1
                while (j < n && source[j].isAsciiLetter()) j++
                val word = source.substring(i + 1, j)
                if (word != "color") {
                    out.append(source, i, j)
                    i = j
                    continue
                }
                val args = parseColorArgs(source, j)
                if (args == null) {
                    // 参数不完整：原样保留命令名，继续扫描后面的内容
                    out.append(source, i, j)
                    i = j
                    continue
                }
                if (args.hasModel) {
                    // 带可选颜色模型：兼容改写不可靠，原样复制整条声明
                    out.append(source, i, args.colorEnd)
                    i = args.colorEnd
                    continue
                }
                val colorArg = source.substring(args.colorStart, args.colorEnd)
                val p = skipSpaces(source, args.colorEnd)
                if (p < n && source[p] == '{') {
                    val groupEnd = readBalancedBraces(source, p)
                    if (groupEnd != null) {
                        val q = skipSpaces(source, groupEnd)
                        if (q >= n || source[q] == '}') {
                            // 声明后面紧跟的单个组正好是当前作用域剩余的全部内容：
                            // 直接变成 \textcolor{color}{组内容}，少一层花括号
                            out.append("\\textcolor").append(colorArg).append('{')
                            i = p + 1 // 跳过原组的 `{`：它的 `}` 将来闭合 \textcolor
                            scopes.addLast(0)
                            continue
                        }
                    }
                }
                // 通用情形：把从声明开始到当前作用域结束的内容整体包进 \textcolor
                out.append("\\textcolor").append(colorArg).append('{')
                val pending = scopes.removeLast()
                scopes.addLast(pending + 1)
                i = args.colorEnd
            }
        }
    }
    if (scopes.size != 1) return source // 左括号没闭合：不改写
    repeat(scopes.removeLast()) { out.append('}') }
    return out.toString()
}

/**
 * 只去掉颜色样式、保留数学分组：
 * - `\color{c}` / `\color[model]{c}` → 删除（作用域内的内容原样保留）；
 * - `\textcolor{c}{内容}` / `\textcolor[model]{c}{内容}` → `{内容}`（保留内容与分组）。
 *
 * 分数、指数、括号、上下标、关系符全部不改；未知命令不删不猜。
 */
internal fun stripColorStyle(source: String): String {
    if (!source.contains("\\color") && !source.contains("\\textcolor")) return source
    if (!hasBalancedBraces(source)) return source
    val out = StringBuilder(source.length)
    var i = 0
    val n = source.length
    while (i < n) {
        val c = source[i]
        if (c != '\\') {
            out.append(c)
            i++
            continue
        }
        if (i + 1 >= n) {
            out.append(c)
            i++
            continue
        }
        val next = source[i + 1]
        if (next == '\\') {
            out.append("\\\\")
            i += 2
            continue
        }
        if (!next.isAsciiLetter()) {
            out.append(source, i, i + 2)
            i += 2
            continue
        }
        var j = i + 1
        while (j < n && source[j].isAsciiLetter()) j++
        val word = source.substring(i + 1, j)
        when (word) {
            "color" -> {
                val args = parseColorArgs(source, j)
                if (args != null) {
                    i = args.colorEnd
                } else {
                    out.append(source, i, j)
                    i = j
                }
            }
            "textcolor" -> {
                val removed = stripTextColor(source, j)
                if (removed != null) {
                    out.append('{').append(stripColorStyle(removed.content)).append('}')
                    i = removed.end
                } else {
                    out.append(source, i, j)
                    i = j
                }
            }
            else -> {
                out.append(source, i, j)
                i = j
            }
        }
    }
    return out.toString()
}

private data class TextColorContent(val content: String, val end: Int)

private fun stripTextColor(source: String, cmdEnd: Int): TextColorContent? {
    var k = skipSpaces(source, cmdEnd)
    if (k < source.length && source[k] == '[') {
        val modelEnd = readOptionalModel(source, k) ?: return null
        k = skipSpaces(source, modelEnd)
    }
    if (k >= source.length || source[k] != '{') return null
    val colorEnd = readBalancedBraces(source, k) ?: return null
    var p = skipSpaces(source, colorEnd)
    if (p >= source.length || source[p] != '{') return null
    val groupEnd = readBalancedBraces(source, p) ?: return null
    return TextColorContent(source.substring(p + 1, groupEnd - 1), groupEnd)
}

private data class ColorArgs(
    val modelStart: Int,
    val modelEnd: Int,
    val colorStart: Int,
    val colorEnd: Int,
) {
    val hasModel: Boolean get() = modelStart >= 0
}

private fun parseColorArgs(source: String, cmdEnd: Int): ColorArgs? {
    var k = skipSpaces(source, cmdEnd)
    var modelStart = -1
    var modelEnd = -1
    if (k < source.length && source[k] == '[') {
        val end = readOptionalModel(source, k) ?: return null
        modelStart = k
        modelEnd = end
        k = skipSpaces(source, end)
    }
    if (k >= source.length || source[k] != '{') return null
    val colorEnd = readBalancedBraces(source, k) ?: return null
    if (colorEnd <= k + 2) return null // 空颜色参数 `{}` 视为不完整
    return ColorArgs(modelStart, modelEnd, k, colorEnd)
}

private fun hasBalancedBraces(source: String): Boolean {
    var depth = 0
    var i = 0
    val n = source.length
    while (i < n) {
        val c = source[i]
        if (c == '\\') {
            if (i + 1 >= n) return false
            i += 2
            continue
        }
        if (c == '{') {
            depth++
        } else if (c == '}') {
            depth--
            if (depth < 0) return false
        }
        i++
    }
    return depth == 0
}

private fun skipSpaces(source: String, from: Int): Int {
    var i = from
    while (i < source.length && source[i].isWhitespace()) i++
    return i
}

/** 读 `{...}`，返回右括号之后的下标；支持 `\{` `\}` 转义与 `\\` 成对反斜杠。 */
private fun readBalancedBraces(source: String, openIndex: Int): Int? {
    if (openIndex >= source.length || source[openIndex] != '{') return null
    var depth = 0
    var i = openIndex
    val n = source.length
    while (i < n) {
        val c = source[i]
        if (c == '\\') {
            if (i + 1 >= n) return null
            i += 2 // 转义字符或控制序列的第一个字符不参与花括号计数
            continue
        }
        if (c == '{') {
            depth++
        } else if (c == '}') {
            depth--
            if (depth == 0) return i + 1
            if (depth < 0) return null
        }
        i++
    }
    return null
}

/** 读可选参数 `[...]`（颜色模型），返回 `]` 之后的下标；内部不允许再出现 `[`。 */
private fun readOptionalModel(source: String, openIndex: Int): Int? {
    if (openIndex >= source.length || source[openIndex] != '[') return null
    var i = openIndex + 1
    val n = source.length
    while (i < n) {
        val c = source[i]
        if (c == '\\') {
            if (i + 1 >= n) return null
            i += 2
            continue
        }
        if (c == '[') return null
        if (c == ']') return i + 1
        i++
    }
    return null
}

private fun Char.isAsciiLetter(): Boolean = this in 'a'..'z' || this in 'A'..'Z'

/** 是否有 `\begin` / `\end` 控制词（环境边界会让声明作用域不可靠）。 */
private fun containsEnvironmentCommand(source: String): Boolean {
    var i = 0
    val n = source.length
    while (i < n) {
        if (source[i] != '\\' || i + 1 >= n) {
            i++
            continue
        }
        val next = source[i + 1]
        if (next == '\\') {
            i += 2
            continue
        }
        if (!next.isAsciiLetter()) {
            i += 2
            continue
        }
        var j = i + 1
        while (j < n && source[j].isAsciiLetter()) j++
        val word = source.substring(i + 1, j)
        if (word == "begin" || word == "end") return true
        i = j
    }
    return false
}
