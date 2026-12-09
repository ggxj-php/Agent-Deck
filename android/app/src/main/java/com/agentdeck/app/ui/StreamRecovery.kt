package com.agentdeck.app.ui

import com.agentdeck.app.data.DeckException

/**
 * 断流之后怎么把这一轮接回来。
 *
 * 大前提：服务端的生成早就跟 HTTP 连接解耦了（`deck/web/live.py` 里跑在后台线程，
 * 连接只是订阅者）。所以「读超时 / socket 断了」不等于任务失败，先问一句
 * `GET /api/chat/live` 再决定下一步，绝不能直接把回合画成失败。
 */
internal enum class StreamRecovery {
    /** 服务器还在跑，或者虽然跑完了但缓冲还在：从 0 重放，重建这张气泡。 */
    REPLAY,

    /** 服务器已经跑完、缓冲也过期了：重拉历史，用落库的最终结果替掉本地半截。 */
    RELOAD_HISTORY,

    /** 连「还在不在跑」都问不到（网断了 / 服务重启）：交给原来的报错逻辑。 */
    GIVE_UP,
}

/**
 * @param liveKnown `GET /api/chat/live` 有没有问出结果
 * @param running 服务器上这一轮还在不在跑
 * @param chunks 这一轮缓冲区里有多少条事件（跑完 5 分钟内还能重放）
 */
internal fun planRecovery(liveKnown: Boolean, running: Boolean, chunks: Int): StreamRecovery = when {
    !liveKnown -> StreamRecovery.GIVE_UP
    running || chunks > 0 -> StreamRecovery.REPLAY
    else -> StreamRecovery.RELOAD_HISTORY
}

/** 断流接管的结果。 */
internal enum class TakeOverResult {
    /** 已经把画面接回服务器上那一轮（重放中或已补齐）。 */
    ATTACHED,

    /** 服务器上没有这一轮：请求根本没送到（典型是消息刚发出去就断网）。 */
    NEVER_ARRIVED,

    /** 问不到服务器，真实原因不明。 */
    UNKNOWN,
}

/** 重拉历史的结果。 */
internal enum class ReloadResult {
    /** 历史里有这一轮，已经换到界面上。 */
    REPLACED,

    /** 历史里没有这一轮（本地那句提问对不上）：不能替换，否则把用户的消息弄丢。 */
    NO_MATCH,

    /** 请求失败。 */
    FAILED,
}

/**
 * 这个异常值不值得走「接管」流程。
 *
 * 传输层异常（读超时、连接被重置、流被掐）都算——服务器那边多半还在跑；
 * 服务端明确拒绝（404 / 401 之类）不算，那是真的有错。409 例外：它的意思是
 * 「上一条还在回」，此时正好该接上去。
 */
internal fun isRecoverableDrop(error: Throwable): Boolean =
    error !is DeckException || error.code == 409

/** 本地这条流多久没收到任何字节就当它已经死了。服务端空闲时 10 秒一次心跳。 */
internal const val STREAM_STALE_MS = 30_000L

internal fun streamLooksDead(now: Long, lastReadAt: Long): Boolean =
    lastReadAt > 0L && now - lastReadAt > STREAM_STALE_MS
