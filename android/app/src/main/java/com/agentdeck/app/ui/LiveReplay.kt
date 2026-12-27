package com.agentdeck.app.ui

/**
 * 回前台 / 重开会话时，跑完但还在服务端缓冲期里的那一轮要不要从 0 重放。
 *
 * 服务端会把刚跑完的一轮再留 5 分钟（`KEEP_DONE`），客户端错过整轮时靠重放补齐。
 * 但本机已经完整收下并正常收尾的那一轮再重放一遍，用户看到的就是
 * 「切回前台，最后一条消息从 0 开始又快速流了一遍」。
 *
 * 纯判断放这里，方便单测；是否「本机已完整收下」由 ViewModel 用轮次记录 + 本地气泡状态算出来。
 */
object LiveReplay {

    /**
     * @param turnId 服务端这一轮的编号（空 = 未知）。
     * @param chunks 服务端缓冲里还留着的事件数。
     * @param onlyRunning 只接仍在跑的轮次（对账后调用）：一律不重放。
     * @param finishedLocally 本机是否完整收下并正常收尾过这一轮。
     * @param localBound 本地这一轮的气泡是否已绑定服务端编号且不是残缺态。
     */
    fun shouldReplayFinished(
        turnId: String,
        chunks: Int,
        onlyRunning: Boolean,
        finishedLocally: Boolean,
        localBound: Boolean,
    ): Boolean {
        if (onlyRunning) return false
        if (chunks <= 0) return false
        // 轮次编号未知时没法判断本地是否已有结果：保持旧行为，重放补齐
        if (turnId.isBlank()) return true
        if (!finishedLocally) return true
        // 本机收下过，但本地气泡已经丢了/残缺（被别的刷新覆盖、只载入了一半）：还是要补
        return !localBound
    }
}
