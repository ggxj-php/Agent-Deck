package com.agentdeck.app.ui

import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Test

/** 回前台时「跑完但还在缓冲期」的轮次要不要从 0 重放。 */
class LiveReplayTest {

    @Test
    fun `本机已完整收下的轮次不再重放`() {
        assertFalse(
            LiveReplay.shouldReplayFinished(
                turnId = "t101",
                chunks = 42,
                onlyRunning = false,
                finishedLocally = true,
                localBound = true,
            )
        )
    }

    @Test
    fun `本机错过整轮时照旧重放`() {
        assertTrue(
            LiveReplay.shouldReplayFinished(
                turnId = "t101",
                chunks = 42,
                onlyRunning = false,
                finishedLocally = false,
                localBound = false,
            )
        )
    }

    @Test
    fun `本机收下过但本地气泡已残缺或丢失时仍要补`() {
        assertTrue(
            LiveReplay.shouldReplayFinished(
                turnId = "t101",
                chunks = 42,
                onlyRunning = false,
                finishedLocally = true,
                localBound = false,
            )
        )
    }

    @Test
    fun `只接运行中的轮次时不重放缓冲`() {
        assertFalse(
            LiveReplay.shouldReplayFinished(
                turnId = "t101",
                chunks = 42,
                onlyRunning = true,
                finishedLocally = false,
                localBound = false,
            )
        )
    }

    @Test
    fun `缓冲里没有事件时不重放`() {
        assertFalse(
            LiveReplay.shouldReplayFinished(
                turnId = "t101",
                chunks = 0,
                onlyRunning = false,
                finishedLocally = false,
                localBound = false,
            )
        )
    }

    @Test
    fun `轮次编号未知时保持旧行为重放`() {
        assertTrue(
            LiveReplay.shouldReplayFinished(
                turnId = "",
                chunks = 7,
                onlyRunning = false,
                finishedLocally = true,
                localBound = true,
            )
        )
    }
}
