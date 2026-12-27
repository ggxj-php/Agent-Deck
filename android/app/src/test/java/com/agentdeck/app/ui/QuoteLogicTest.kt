package com.agentdeck.app.ui

import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNotNull
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test

/** 引用构建、纯文本清洗与字段映射（增量文档 §1）。 */
class QuoteLogicTest {

    // ---------------- 纯文本 ----------------

    @Test
    fun plainTextStripsArtifactUploadAndStickerMarks() {
        val raw = "先去外滩。\n[[artifact:0123456789abcdef|路线图|deliverable]]\n" +
            "[图片 #abc123def uploads/a.jpg]\n[sticker:happy:smile.webp]" +
            "再去上海。"
        val plain = quotePlainText(raw)
        assertFalse(plain.contains("artifact"))
        assertFalse(plain.contains("sticker"))
        assertFalse(plain.contains("uploads/"))
        assertTrue(plain.contains("先去外滩。"))
        assertTrue(plain.contains("再去上海。"))
        assertEquals(plain, plain.trim())
    }

    @Test
    fun uploadMarkInsideSentenceIsRemoved() {
        assertEquals("看这张图再说", quotePlainText("看这张图[图片 #abcdef uploads/x.png]再说"))
    }

    @Test
    fun blankOnlyMarksHasNoPlainText() {
        assertEquals("", quotePlainText("[[artifact:0123456789abcdef|图]]\n[sticker:happy:smile.webp]"))
    }

    @Test
    fun codePointLengthCountsSurrogatePairsAsOne() {
        assertEquals(1, codePointLength("😀"))
        assertEquals(3, codePointLength("😀ab"))
        assertEquals("😀a", takeCodePoints("😀ab", 2))
    }

    // ---------------- 引用草稿 ----------------

    @Test
    fun wholeQuoteTakesFirst500CodePoints() {
        val source = "字".repeat(620)
        val built = buildQuote(
            sessionId = "s1",
            role = "assistant",
            messageId = 42L,
            turnId = "",
            segment = 0,
            source = source,
            selected = null,
        )
        val draft = built.draft
        assertNotNull(draft)
        assertEquals(500, codePointLength(draft!!.quote))
        assertEquals(42L, draft.messageId)
        assertNull(built.error)
    }

    @Test
    fun selectedQuoteTrimsAndMustBeSubstring() {
        val ok = buildQuote(
            sessionId = "s1",
            role = "assistant",
            messageId = 42L,
            turnId = "",
            segment = null,
            source = "先去北京，再去上海。",
            selected = "  再去上海 ",
        )
        assertEquals("再去上海", ok.draft?.quote)

        val bad = buildQuote(
            sessionId = "s1",
            role = "assistant",
            messageId = 42L,
            turnId = "",
            segment = null,
            source = "先去北京，再去上海。",
            selected = "去广州",
        )
        assertNull(bad.draft)
        assertNotNull(bad.error)
    }

    @Test
    fun selectedQuoteOver2000CodePointsIsRejected() {
        val built = buildQuote(
            sessionId = "s1",
            role = "assistant",
            messageId = 42L,
            turnId = "",
            segment = null,
            source = "字".repeat(2500),
            selected = "字".repeat(2001),
        )
        assertNull(built.draft)
        assertNotNull(built.error)
    }

    @Test
    fun draftWithoutMessageIdButWithTurnIsAllowed() {
        val built = buildQuote(
            sessionId = "s1",
            role = "assistant",
            messageId = 0L,
            turnId = "t1",
            segment = 0,
            source = "正在生成的一段",
            selected = null,
        )
        val draft = built.draft
        assertNotNull(draft)
        assertEquals(0L, draft!!.messageId)
        assertEquals("t1", draft.turnId)
        assertEquals(0, draft.segment)
    }

    @Test
    fun noMessageIdAndNoTurnIsRejected() {
        val built = buildQuote(
            sessionId = "s1",
            role = "assistant",
            messageId = 0L,
            turnId = "",
            segment = null,
            source = "文字",
            selected = null,
        )
        assertNull(built.draft)
        assertNotNull(built.error)
    }

    @Test
    fun savedQuoteUsesReplyToOnly() {
        val draft = QuoteDraft(
            sessionId = "s1",
            role = "assistant",
            messageId = 42L,
            turnId = "t1",
            segment = 2,
            quote = "再去上海",
        )
        val fields = quoteFields(draft, "s1")
        assertEquals(42L, fields?.replyTo)
        assertEquals("再去上海", fields?.quote)
        assertNull(fields?.replyTurnId)
        assertNull(fields?.replySegment)
    }

    @Test
    fun draftQuoteKeepsSegmentZeroAndTurnId() {
        val draft = QuoteDraft(
            sessionId = "s1",
            role = "assistant",
            messageId = 0L,
            turnId = "t1",
            segment = 0,
            quote = "第一段",
        )
        val fields = quoteFields(draft, "s1")
        assertEquals("t1", fields?.replyTurnId)
        assertEquals(0, fields?.replySegment)
        assertNull(fields?.replyTo)
        assertEquals("第一段", fields?.quote)
    }

    @Test
    fun quoteFieldsDropsDraftWhoseTurnIdOnlyWithoutQuote() {
        val draft = QuoteDraft(sessionId = "s1", role = "assistant", turnId = "t1", segment = 0, quote = "  ")
        assertNull(quoteFields(draft, "s1"))
    }

    @Test
    fun quoteFieldsIgnoresOtherSession() {
        val draft = QuoteDraft(sessionId = "s1", role = "assistant", messageId = 42L, quote = "文字")
        assertNull(quoteFields(draft, "s2"))
    }

    // ---------------- 编号补绑与一致性 ----------------

    @Test
    fun bindQuoteToSavedOnlyUpdatesJumpTarget() {
        val draft = QuoteDraft(sessionId = "s1", role = "assistant", messageId = 0L, turnId = "t1", segment = 0, quote = "第一段")
        val bound = bindQuoteToSaved(draft, "t1", 0, 49L)
        assertNotNull(bound)
        assertEquals(49L, bound!!.messageId)
        assertEquals("t1", bound.turnId)
        assertEquals(0, bound.segment)
        assertEquals("第一段", bound.quote)
    }

    @Test
    fun bindQuoteToSavedDoesNotOverwriteSelectedReplyTo() {
        val draft = QuoteDraft(sessionId = "s1", role = "assistant", messageId = 31L, turnId = "t1", segment = 0, quote = "第一段")
        val bound = bindQuoteToSaved(draft, "t1", 0, 32L)
        assertEquals(31L, bound?.messageId)
    }

    @Test
    fun bindQuoteToSavedIgnoresDifferentTurnOrSegment() {
        val otherTurn = QuoteDraft(sessionId = "s1", role = "assistant", turnId = "t2", segment = 0, quote = "x")
        assertEquals(0L, bindQuoteToSaved(otherTurn, "t1", 0, 49L)?.messageId)
        val otherSeg = QuoteDraft(sessionId = "s1", role = "assistant", turnId = "t1", segment = 1, quote = "x")
        assertEquals(0L, bindQuoteToSaved(otherSeg, "t1", 0, 49L)?.messageId)
    }

    @Test
    fun sameQuoteIntentAcceptsBoundTargetForSameTurnSegment() {
        val frozen = QuoteDraft(sessionId = "s1", role = "assistant", messageId = 0L, turnId = "t1", segment = 0, quote = "第一段")
        val now = frozen.copy(messageId = 49L)
        assertTrue(sameQuoteIntent(frozen, now))
        assertFalse(sameQuoteIntent(frozen, now.copy(quote = "第二段")))
        assertFalse(sameQuoteIntent(frozen, now.copy(segment = 1)))
        assertFalse(sameQuoteIntent(frozen, null))
    }

    @Test
    fun sameQuoteIntentForSavedMessageComparesId() {
        val frozen = QuoteDraft(sessionId = "s1", role = "assistant", messageId = 42L, quote = "文字")
        assertTrue(sameQuoteIntent(frozen, frozen.copy(segment = 3)))
        assertFalse(sameQuoteIntent(frozen, frozen.copy(messageId = 43L)))
    }

    @Test
    fun queueQuoteLabelTrimsAndTruncates() {
        assertEquals("", queueQuoteLabel(null))
        assertEquals("再去上海", queueQuoteLabel("  再去上海  "))
        assertEquals(60, queueQuoteLabel("字".repeat(100)).length)
    }
}
