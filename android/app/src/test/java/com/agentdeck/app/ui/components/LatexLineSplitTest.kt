package com.agentdeck.app.ui.components

import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test

/**
 * 整块渲染失败后的独立行拆分：只拆确认互不依赖的顶层 `\\`，
 * 环境内、分组内、跨行 \left...\right、对齐 & 都不能硬拆。
 */
class LatexLineSplitTest {

    @Test
    fun splitsIndependentTopLevelLines() {
        assertEquals(
            listOf("x=1", """\unknowncmd{y}""", "z=3"),
            splitIndependentLatexLines("""x=1\\\unknowncmd{y}\\z=3"""),
        )
    }

    @Test
    fun handlesStarAndLengthGapDelimiters() {
        assertEquals(
            listOf("a=1", "b=2"),
            splitIndependentLatexLines("""a=1\\*[1.5ex]b=2"""),
        )
        assertEquals(
            listOf("a=1", "b=2"),
            splitIndependentLatexLines("""a=1\\[4pt]b=2"""),
        )
    }

    @Test
    fun doesNotSplitInsideEnvironment() {
        val env = """\begin{cases}x & x>0\\ 0 & x\le0\end{cases}"""
        assertNull(splitIndependentLatexLines(env))
        val aligned = """\begin{aligned}a &= b\\ c &= d\end{aligned}"""
        assertNull(splitIndependentLatexLines(aligned))
        val matrix = """\begin{matrix}1 & 2\\ 3 & 4\end{matrix}"""
        assertNull(splitIndependentLatexLines(matrix))
    }

    @Test
    fun doesNotSplitInsideGroupOrText() {
        assertNull(splitIndependentLatexLines("""{a\\b}"""))
        assertNull(splitIndependentLatexLines("""\text{a\\b}"""))
        assertNull(splitIndependentLatexLines("""\frac{a\\b}{c}"""))
    }

    @Test
    fun doesNotSplitAcrossLeftRight() {
        // \left 与 \right 分处两行，拆开后各自不完整
        assertNull(splitIndependentLatexLines("""\left( x \\ y \right)"""))
    }

    @Test
    fun allowsBalancedLeftRightWithinEachLine() {
        assertEquals(
            listOf("""\left( x \right)""", """\left[ y \right]"""),
            splitIndependentLatexLines("""\left( x \right)\\\left[ y \right]"""),
        )
    }

    @Test
    fun doesNotSplitAlignmentTabs() {
        assertNull(splitIndependentLatexLines("""a & b\\c & d"""))
    }

    @Test
    fun plainNewlineIsNotATeXBreak() {
        val multiline = "a=1\nb=2"
        assertNull(splitIndependentLatexLines(multiline))
    }

    @Test
    fun respectsMaxLines() {
        val six = (1..6).joinToString("""\\""") { "x_{$it}=$it" }
        assertEquals(6, splitIndependentLatexLines(six, maxLines = 6)?.size)
        assertNull(splitIndependentLatexLines(six, maxLines = 5))
        val seven = (1..7).joinToString("""\\""") { "x_{$it}=$it" }
        assertNull(splitIndependentLatexLines(seven))
    }

    @Test
    fun rejectsUnbalancedBracesAndTrailingBreak() {
        assertNull(splitIndependentLatexLines("""{x=1\\y=2"""))
        assertNull(splitIndependentLatexLines("""x=1\\"""))
        assertNull(splitIndependentLatexLines("""\\x=1"""))
    }

    @Test
    fun escapedBracesDoNotAffectDepth() {
        // `\{` `\}` 是转义符号，不参与花括号深度：顶层拆行应当成立
        assertEquals(
            listOf("""\{a""", """b\}"""),
            splitIndependentLatexLines("""\{a\\b\}"""),
        )
    }

    @Test
    fun lengthGapRecognisesOnlyExplicitUnits() {
        assertTrue(isLatexLengthGap("4pt"))
        assertTrue(isLatexLengthGap("-2pt"))
        assertTrue(isLatexLengthGap("1.5ex"))
        assertTrue(isLatexLengthGap(" 10 mu "))
        assertFalse(isLatexLengthGap("x1"))
        assertFalse(isLatexLengthGap("1x"))
        assertFalse(isLatexLengthGap("2"))
        assertFalse(isLatexLengthGap(""))
        assertFalse(isLatexLengthGap(".."))
    }

    @Test
    fun attemptLimiterIsBounded() {
        val limiter = LatexAttemptLimiter(3)
        assertTrue(limiter.tryAcquire())
        assertTrue(limiter.tryAcquire())
        assertTrue(limiter.tryAcquire())
        assertFalse(limiter.tryAcquire())
        assertTrue(limiter.exhausted())
        assertEquals(3, limiter.used)
    }
}
