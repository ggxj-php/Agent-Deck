package com.agentdeck.app.ui

import com.agentdeck.app.data.DeckException
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Test
import java.io.IOException
import java.net.SocketTimeoutException

/**
 * 断流接管的决策，纯逻辑，不碰网络。
 *
 * 这几条直接对应线上那类 bug：任务在服务器上还在跑，App 这边读超时了，
 * 绝不能因此把回合画成失败。
 */
class StreamRecoveryTest {

    @Test
    fun `还在跑就从 0 重放`() {
        assertEquals(StreamRecovery.REPLAY, planRecovery(liveKnown = true, running = true, chunks = 3))
    }

    @Test
    fun `刚跑完缓冲还在也要重放补全`() {
        // 跑完 5 分钟内 hub 还留着整轮缓冲，重放一遍最准
        assertEquals(StreamRecovery.REPLAY, planRecovery(liveKnown = true, running = false, chunks = 128))
    }

    @Test
    fun `跑完且缓冲过期就重拉历史`() {
        assertEquals(
            StreamRecovery.RELOAD_HISTORY,
            planRecovery(liveKnown = true, running = false, chunks = 0),
        )
    }

    @Test
    fun `问不到 live 就交回报错`() {
        assertEquals(StreamRecovery.GIVE_UP, planRecovery(liveKnown = false, running = false, chunks = 0))
    }

    @Test
    fun `传输层异常都该接管`() {
        assertTrue(isRecoverableDrop(SocketTimeoutException("timeout")))
        assertTrue(isRecoverableDrop(IOException("unexpected end of stream")))
        assertTrue(isRecoverableDrop(IOException("Canceled")))
    }

    @Test
    fun `服务端明确拒绝不接管`() {
        assertFalse(isRecoverableDrop(DeckException(404, "会话不存在")))
        assertFalse(isRecoverableDrop(DeckException(401, "请先登录")))
    }

    @Test
    fun `409 上一条还在回其实该接上去`() {
        assertTrue(isRecoverableDrop(DeckException(409, "上一条还在回，等它说完再发")))
    }

    @Test
    fun `心跳断了超过半分钟才算死`() {
        val now = 1_000_000L
        assertFalse(streamLooksDead(now, lastReadAt = 0L))              // 还没开始
        assertFalse(streamLooksDead(now, lastReadAt = now - 10_000L))   // 心跳正常
        assertFalse(streamLooksDead(now, lastReadAt = now - STREAM_STALE_MS))
        assertTrue(streamLooksDead(now, lastReadAt = now - STREAM_STALE_MS - 1))
    }
}
