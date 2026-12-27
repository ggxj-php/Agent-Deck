package com.agentdeck.app.ui

import com.agentdeck.app.data.ChatEvent
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Test

/** 输入区主按钮、停止/插嘴补充确认条件（增量文档 §1）。 */
class InterruptStateTest {

    // ---------------- 主按钮 ----------------

    @Test
    fun idleShowsSend() {
        val button = composerButton(
            busy = false, turnReady = false, stopping = false, locked = false,
            textBlank = false, canSend = true,
        )
        assertEquals(ComposerAction.SEND, button.action)
        assertEquals("发送", button.label)
        assertTrue(button.enabled)
        assertFalse(button.readOnly)
    }

    @Test
    fun idleShowsSendDisabledWhenNothingToSend() {
        val button = composerButton(
            busy = false, turnReady = false, stopping = false, locked = false,
            textBlank = true, canSend = false,
        )
        assertEquals(ComposerAction.SEND, button.action)
        assertFalse(button.enabled)
    }

    @Test
    fun generatingBlankShowsStop() {
        val button = composerButton(
            busy = true, turnReady = true, stopping = false, locked = false,
            textBlank = true, canSend = true,
        )
        assertEquals(ComposerAction.STOP, button.action)
        assertEquals("停止", button.label)
        assertTrue(button.enabled)
    }

    @Test
    fun generatingWithTextShowsInterject() {
        val button = composerButton(
            busy = true, turnReady = true, stopping = false, locked = false,
            textBlank = false, canSend = true,
        )
        assertEquals(ComposerAction.INTERJECT, button.action)
        assertEquals("插嘴", button.label)
        assertTrue(button.enabled)
        assertFalse(button.readOnly)
    }

    @Test
    fun waitingForTurnIdKeepsTypingButButtonDisabled() {
        val blank = composerButton(
            busy = true, turnReady = false, stopping = false, locked = false,
            textBlank = true, canSend = true,
        )
        assertEquals(ComposerAction.STOP, blank.action)
        assertFalse(blank.enabled)
        assertFalse(blank.readOnly)

        val typed = composerButton(
            busy = true, turnReady = false, stopping = false, locked = false,
            textBlank = false, canSend = true,
        )
        assertEquals(ComposerAction.INTERJECT, typed.action)
        assertFalse(typed.enabled)
        assertFalse(typed.readOnly)
    }

    @Test
    fun stoppedOrLockedShowsStopping() {
        val stopping = composerButton(
            busy = true, turnReady = true, stopping = true, locked = false,
            textBlank = true, canSend = true,
        )
        assertEquals(ComposerAction.STOPPING, stopping.action)
        assertEquals("停止中", stopping.label)
        assertFalse(stopping.enabled)

        val locked = composerButton(
            busy = true, turnReady = true, stopping = false, locked = true,
            textBlank = false, canSend = true,
        )
        assertEquals(ComposerAction.STOPPING, locked.action)
        assertFalse(locked.enabled)
        assertTrue(locked.readOnly)
    }

    @Test
    fun stoppingWinsOverTypingAndDisables() {
        val button = composerButton(
            busy = true, turnReady = false, stopping = true, locked = true,
            textBlank = false, canSend = true,
        )
        assertEquals(ComposerAction.STOPPING, button.action)
        assertFalse(button.enabled)
        assertTrue(button.readOnly)
    }

    // ---------------- 补充确认 ----------------

    private fun validCheck() = FollowupCheck(
        kind = InterruptKind.INTERJECT,
        accepted = true,
        consumed = false,
        targetMatchesTurn = true,
        stoppedTurnMatches = true,
        saved = true,
        doneSeen = true,
        cleanStream = true,
        sameAccountSession = true,
        draftUnchanged = true,
    )

    @Test
    fun allFourConditionsAllowFollowupOnce() {
        assertTrue(canFollowup(validCheck()))
        assertTrue(canFollowup(validCheck().copy(consumed = false)))
        assertFalse(canFollowup(validCheck().copy(consumed = true)))
    }

    @Test
    fun stopOnlyNeverSendsFollowup() {
        assertFalse(canFollowup(validCheck().copy(kind = InterruptKind.STOP)))
    }

    @Test
    fun anyBrokenConditionCancelsFollowup() {
        assertFalse(canFollowup(validCheck().copy(accepted = false)))
        assertFalse(canFollowup(validCheck().copy(targetMatchesTurn = false)))
        assertFalse(canFollowup(validCheck().copy(stoppedTurnMatches = false)))
        assertFalse(canFollowup(validCheck().copy(saved = false)))
        assertFalse(canFollowup(validCheck().copy(doneSeen = false)))
        assertFalse(canFollowup(validCheck().copy(cleanStream = false)))
        assertFalse(canFollowup(validCheck().copy(sameAccountSession = false)))
        assertFalse(canFollowup(validCheck().copy(draftUnchanged = false)))
    }

    @Test
    fun followupTurnIdMustBeNewAndNonEmpty() {
        assertTrue(validFollowupTurnId("t2", "t1"))
        assertFalse(validFollowupTurnId("t1", "t1"))
        assertFalse(validFollowupTurnId("", "t1"))
        assertFalse(validFollowupTurnId("t2", ""))
    }

    @Test
    fun stoppedEventMustMatchCurrentTurn() {
        assertTrue(stoppedMatchesTurn(ChatEvent.Stopped("t1", true), "t1"))
        assertFalse(stoppedMatchesTurn(ChatEvent.Stopped("t0", true), "t1"))
        assertFalse(stoppedMatchesTurn(ChatEvent.Stopped("t1", true), ""))
    }

    @Test
    fun resumeSinceStartsAtZeroWhenNoEventSeen() {
        assertEquals(0, resumeSince(-1))
        assertEquals(1, resumeSince(0))
        assertEquals(18, resumeSince(17))
    }
}
