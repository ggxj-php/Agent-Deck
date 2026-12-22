package com.agentdeck.app.ui.components

import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Test

/**
 * 线上真实翻车的两条公式（数据库课「李强没选的课」）。
 *
 * 失败原因不是公式本身写错，而是模型把 Unicode 连接符号写成了 `\⟕`：
 * 反斜杠后面跟非 ASCII 字符从来不是合法 LaTeX，JLaTeXMath 直接抛
 * `Unknown symbol or command: '⟕'`，整条公式渲染失败，退回到一串 `\Big(` `\bowtie`。
 */
class LatexSymbolTest {

    /** 截图里那句「必须先把 ⋈ 换成左外连接 ⟕」的完整式子。 */
    private val realFormula =
        """\pi_{M\#}\Big(\sigma_{S\#=NULL}\big(M \⟕ \pi_{M\#,S\#}(\sigma_{SNAME='李强'}(S \bowtie SM))\big)\Big)"""

    @Test
    fun stripsBackslashBeforeUnicodeSymbol() {
        assertEquals("⟕", stripBackslashBeforeUnicode("""\⟕"""))
        assertEquals("M ⋈ N", stripBackslashBeforeUnicode("""M \⋈ N"""))
        // 连着写两个也一样处理
        assertEquals("⟕⟖⟗", stripBackslashBeforeUnicode("""\⟕\⟖\⟗"""))
    }

    @Test
    fun keepsRealLatexIntact() {
        // 正常命令、转义符、换行符都不能被误伤
        assertEquals("""\bowtie""", stripBackslashBeforeUnicode("""\bowtie"""))
        assertEquals("""\%""", stripBackslashBeforeUnicode("""\%"""))
        assertEquals("""a\\b""", stripBackslashBeforeUnicode("""a\\b"""))
        assertEquals("""\\[4pt]""", stripBackslashBeforeUnicode("""\\[4pt]"""))
    }

    @Test
    fun pairedBackslashBeforeUnicodeKeepsLineBreak() {
        // 逐字符处理会在第二个反斜杠处把 `\\中文` 误删成 `\中文`；先成对消费 `\\`
        assertEquals("""\\中文""", stripBackslashBeforeUnicode("""\\中文"""))
        assertEquals("""a\\中文b""", stripBackslashBeforeUnicode("""a\\中文b"""))
        // `\\` 之后单独一个 `\⟕` 仍然只丢多余的反斜杠
        assertEquals("""\\⟕""", stripBackslashBeforeUnicode("""\\\⟕"""))
        assertEquals("""\\⟕⟖""", stripBackslashBeforeUnicode("""\\\⟕\⟖"""))
    }

    @Test
    fun realFormulaNoLongerCarriesBackslashSymbol() {
        val cleaned = sanitizeLatex(realFormula)
        // 关键：不再有「反斜杠 + 非 ASCII」，这是 JLaTeXMath 抛异常的唯一原因
        assertFalse("清洗后仍有反斜杠紧跟非 ASCII：$cleaned", Regex("""\\[^\x00-\x7F]""").containsMatchIn(cleaned))
        assertTrue("符号本身被吞了：$cleaned", cleaned.contains("⟕"))
        // 其余成分必须原样保留，否则公式语义就变了
        assertTrue(cleaned.contains("""\#"""))
        assertTrue(cleaned.contains("""\Big("""))
        assertTrue(cleaned.contains("""\bowtie"""))
        assertTrue(cleaned.contains("李强"))
    }

    @Test
    fun fallbackTextIsReadable() {
        val out = demathForFallback(realFormula)
        // 截图里这四种残留是最刺眼的，一个都不许再出现
        assertFalse("残留 \\Big：$out", out.contains("""\Big"""))
        assertFalse("残留 \\big：$out", out.contains("""\big"""))
        assertFalse("残留 \\bowtie：$out", out.contains("""\bowtie"""))
        assertFalse("残留 \\⟕：$out", out.contains("""\⟕"""))
        assertFalse("残留 \\#：$out", out.contains("""\#"""))
        // 连接符号要能认出来
        assertTrue("连接符号丢了：$out", out.contains("⟕"))
        assertTrue("自然连接符号丢了：$out", out.contains("⋈"))
    }
}
