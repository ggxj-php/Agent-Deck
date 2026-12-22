package com.agentdeck.app.ui.components

import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Test

/**
 * 颜色命令兼容候选：`\color{green}{...}` 是声明式命令，JLaTeXMath 只认双参数
 * `\textcolor`。候选必须保持作用域语义，不能把颜色泄漏到分组外。
 */
class LatexColorCompatTest {

    private val screenshot = """\color{green}{X\sim U(1,10)}"""

    @Test
    fun candidatesForScreenshotLine() {
        val candidates = latexCandidatesForSanitized(screenshot)
        assertEquals(
            listOf(
                screenshot,
                """\textcolor{green}{X\sim U(1,10)}""",
                """{X\sim U(1,10)}""",
            ),
            candidates.map { it.source },
        )
        assertEquals(
            listOf(LatexColorMode.CLEAN, LatexColorMode.COMPAT, LatexColorMode.STRIPPED),
            candidates.map { it.mode },
        )
    }

    @Test
    fun candidatesForNestedFraction() {
        val raw = """\color{green}{\frac{1}{x_{i}}}"""
        val sources = latexCandidatesForSanitized(raw).map { it.source }
        assertEquals(
            listOf(
                raw,
                """\textcolor{green}{\frac{1}{x_{i}}}""",
                """{\frac{1}{x_{i}}}""",
            ),
            sources,
        )
    }

    @Test
    fun declarationScopeRestrictedToItsGroup() {
        // `{\color{red}a+b}+c`：作用域只是花括号组，不能把 +c 也染红
        val raw = """{\color{red}a+b}+c"""
        val sources = latexCandidatesForSanitized(raw).map { it.source }
        assertEquals(
            listOf(
                raw,
                """{\textcolor{red}{a+b}}+c""",
                """{a+b}+c""",
            ),
            sources,
        )
    }

    @Test
    fun declarationScopeCoversRestOfCurrentGroup() {
        // `\color{red}{a}+b` 在 TeX 里颜色覆盖的是 {a}+b，不能擅自假定 b 不着色
        val raw = """\color{red}{a}+b"""
        val sources = latexCandidatesForSanitized(raw).map { it.source }
        assertEquals(
            listOf(
                raw,
                """\textcolor{red}{{a}+b}""",
                """{a}+b""",
            ),
            sources,
        )
    }

    @Test
    fun existingTextColorIsNotRewrapped() {
        val raw = """\textcolor{green}{x+1}"""
        val candidates = latexCandidatesForSanitized(raw)
        // CLEAN 与 COMPAT 完全相同，去重后只剩 CLEAN 和 STRIPPED
        assertEquals(listOf(raw, "{x+1}"), candidates.map { it.source })
        assertEquals(listOf(LatexColorMode.CLEAN, LatexColorMode.STRIPPED), candidates.map { it.mode })
    }

    @Test
    fun multipleColorSwitchesNestCorrectly() {
        val raw = """\color{red}a\color{blue}b"""
        val sources = latexCandidatesForSanitized(raw).map { it.source }
        assertEquals(
            listOf(
                raw,
                """\textcolor{red}{a\textcolor{blue}{b}}""",
                "ab",
            ),
            sources,
        )
    }

    @Test
    fun optionalColorModelFallsBackToStrippingOnly() {
        val raw = """\color[rgb]{0,1,0}{x}"""
        val candidates = latexCandidatesForSanitized(raw)
        // 带可选模型：COMPAT 不改写，去重后不出新候选；STRIPPED 去掉样式保留分组
        assertEquals(listOf(raw, "{x}"), candidates.map { it.source })
        val other = """\textcolor[rgb]{0,1,0}{y}"""
        assertEquals(listOf(other, "{y}"), latexCandidatesForSanitized(other).map { it.source })
    }

    @Test
    fun colorboxAndDefinecolorAreNotTouched() {
        val raw = """\colorbox{green}{x}+\definecolor{foo}{RGB}{1,2,3}"""
        val candidates = latexCandidatesForSanitized(raw)
        assertEquals(listOf(raw), candidates.map { it.source })
    }

    @Test
    fun environmentColorDeclarationIsNotRewritten() {
        // 环境内部声明的作用域跨单元格/环境边界，兼容改写不可靠：只允许去样式
        val raw = """\begin{cases}\color{red}{a} & b\end{cases}"""
        val candidates = latexCandidatesForSanitized(raw)
        assertEquals(listOf(raw, """\begin{cases}{a} & b\end{cases}"""), candidates.map { it.source })
    }

    @Test
    fun lineBreakBeforeLettersIsNotAColorCommand() {
        // `\\color` 是换行符后跟普通字母，不是 \color 命令
        val raw = """a\\color{red}{b}"""
        val candidates = latexCandidatesForSanitized(raw)
        assertEquals(listOf(raw), candidates.map { it.source })
    }

    @Test
    fun whitespaceBetweenCommandAndArgumentsIsAllowed() {
        val raw = """\color {green} {x}"""
        val sources = latexCandidatesForSanitized(raw).map { it.source }
        assertEquals(listOf(raw, """\textcolor{green}{x}""", "{x}"), sources)
    }

    @Test
    fun malformedColorIsLeftAlone() {
        val raw = """\color{green}{x"""
        assertEquals(listOf(raw), latexCandidatesForSanitized(raw).map { it.source })
    }

    @Test
    fun sanitizedInputProducesCandidates() {
        // 整条链路：Tag 清洗后再生成颜色候选
        val raw = """\color{green}{X\sim U(1,10)} \tag{1}"""
        val candidates = latexCandidatesFor(raw)
        // 清洗版去掉了 \tag，再生成颜色候选；原始字符串不进候选缓存
        assertEquals(
            listOf(
                """\color{green}{X\sim U(1,10)}""",
                """\textcolor{green}{X\sim U(1,10)}""",
                """{X\sim U(1,10)}""",
            ),
            candidates.map { it.source },
        )
    }

    @Test
    fun fallbackStripsColorCommands() {
        val out = demathForFallback(screenshot)
        assertFalse("兜底仍露出颜色命令：$out", out.contains("\\color"))
        assertTrue("兜底丢了公式内容：$out", out.contains("X") && out.contains("U(1,10)"))
        val textColor = demathForFallback("""\textcolor{green}{x+1}""")
        assertFalse("兜底仍露出 \\textcolor：$textColor", textColor.contains("textcolor"))
        assertTrue(textColor, textColor.contains("x+1"))
    }
}
