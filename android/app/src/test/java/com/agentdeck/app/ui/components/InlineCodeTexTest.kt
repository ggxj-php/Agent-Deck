package com.agentdeck.app.ui.components

import com.agentdeck.app.ui.theme.paletteFor
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Test

/**
 * 反引号里装着 LaTeX 的情况。
 *
 * 线上原句（会话 33c8835f，seq 62）：
 * ```
 * - 筛选：$\sigma_{S\# \text{ IS NULL}}$，严格写 `IS NULL` 更稳；照教材写 `S\#=NULL` 也行
 * ```
 * 网页端 `looksLikeTexInline()` 会把 `` `S\#=NULL` `` 当行内公式排，APP 原来一律按代码
 * 字面显示，屏幕上就露出 `S\#=NULL` 的反斜杠。
 */
class InlineCodeTexTest {

    private val palette = paletteFor("#4d6bfe")

    @Test
    fun backtickLatexBecomesFormula() {
        val split = splitInlineMathPlaceholders("照教材写 `S\\#=NULL` 也行")
        assertEquals(listOf("S\\#=NULL"), split.formulas)
        // 反引号跟着代码段一起被摘掉，正文里不能残留
        assertFalse(split.text, split.text.contains("`"))
        assertTrue(split.text, split.text.contains("照教材写"))
        assertTrue(split.text, split.text.contains("也行"))
    }

    @Test
    fun realSentenceFromHistoryHasTwoFormulas() {
        val source = "- 筛选：\$\\sigma_{S\\# \\text{ IS NULL}}\$，严格写 `IS NULL` 更稳；" +
            "照教材写 `S\\#=NULL` 也行，但别加单引号"
        val split = splitInlineMathPlaceholders(source)
        assertEquals(listOf("\\sigma_{S\\# \\text{ IS NULL}}", "S\\#=NULL"), split.formulas)
        // `IS NULL` 是真代码，得原样留着反引号
        assertTrue(split.text, split.text.contains("`IS NULL`"))
        val chunks = inlineAndSplit(split.text, palette)
        assertEquals(2, chunks.filterIsInstance<InlineChunk.Math>().size)
    }

    @Test
    fun plainCodeStaysCode() {
        for (src in listOf(
            "写 `IS NULL` 更稳",
            "路径 `C:\\Users\\28925` 下",
            "字段 `thumb_up` 别改",
            "命令 `#include` 开头",
        )) {
            val split = splitInlineMathPlaceholders(src)
            assertTrue("不该当公式：$src", split.formulas.isEmpty())
            assertTrue("反引号要留着：$src", split.text.contains("`"))
        }
    }

    @Test
    fun commandWithSubscriptIsFormula() {
        assertEquals(listOf("\\pi_{M\\#}"), splitInlineMathPlaceholders("记作 `\\pi_{M\\#}`").formulas)
        assertEquals(listOf("x_{i}"), splitInlineMathPlaceholders("下标 `x_{i}` 表示").formulas)
        assertEquals(listOf("a^{2}"), splitInlineMathPlaceholders("平方 `a^{2}` 就行").formulas)
    }

    @Test
    fun singleDollarInCodeIsNotMath() {
        // `$HOME` 只有一个美元符，本来就不成公式；`$100` 也是同一个道理
        assertTrue(splitInlineMathPlaceholders("环境变量 `\$HOME`").formulas.isEmpty())
        assertTrue(splitInlineMathPlaceholders("价格 `\$100` 哦").formulas.isEmpty())
    }

    @Test
    fun quietAboutOrdinaryProse() {
        assertFalse(looksLikeTexInline("IS NULL"))
        assertFalse(looksLikeTexInline("SELECT * FROM S"))
        assertTrue(looksLikeTexInline("S\\#=NULL"))
        assertTrue(looksLikeTexInline("\\sigma_{S\\#}"))
    }
}

/** 裸 `#` 是 TeX 宏参数符，不转义会让整条公式渲染失败。 */
class BareHashEscapeTest {

    @Test
    fun escapesBareHash() {
        assertEquals("S\\#=NULL", sanitizeLatex("S#=NULL"))
        assertEquals("\\pi_{M\\#}", sanitizeLatex("\\pi_{M#}"))
    }

    @Test
    fun keepsExistingEscape() {
        assertEquals("S\\#=NULL", sanitizeLatex("S\\#=NULL"))
    }

    @Test
    fun leavesHashFreeFormulaAlone() {
        assertEquals("x^{2}+1", sanitizeLatex("x^{2}+1"))
    }
}
