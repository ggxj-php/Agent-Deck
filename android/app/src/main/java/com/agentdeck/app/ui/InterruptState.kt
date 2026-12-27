package com.agentdeck.app.ui

import com.agentdeck.app.data.ChatEvent

/** 本机针对当前回复发起的操作：纯停止 / 带着草稿插嘴。 */
internal enum class InterruptKind { STOP, INTERJECT }

/** 输入区主按钮当前该显示什么、能不能点。 */
internal enum class ComposerAction { SEND, STOP, INTERJECT, STOPPING }

/**
 * 输入区主按钮的状态（由 [composerButton] 统一算出来，界面和单测共用同一份规则）。
 *
 * [label] 同时作为按钮文案和无障碍名称；[readOnly] 为真时输入框暂时只读。
 */
internal data class ComposerButton(
    val action: ComposerAction,
    val label: String,
    val enabled: Boolean,
    val readOnly: Boolean,
)

/**
 * 对齐增量文档 §1「当前情况 / 主按钮 / 输入区与操作」：
 *
 * - 空闲：发送（沿用原可发送条件）；
 * - 等待聊天响应头：文字为空显示「停止」、有字显示「插嘴」，但还不能点；输入区可继续打字；
 * - 生成中：空白只显示「停止」，有字显示「插嘴」，可点；输入区仍可编辑；
 * - 已点停止/插嘴（含补充等待响应头）：显示「停止中」并禁用，输入区只读；
 * - 受理后超过 30 秒仍未收尾：[stopping] 仍为真（继续显示停止进度），但 [locked] 已放开，
 *   允许编辑草稿，晚到的确认也不会再自动追加。
 */
internal fun composerButton(
    busy: Boolean,
    turnReady: Boolean,
    stopping: Boolean,
    locked: Boolean,
    textBlank: Boolean,
    canSend: Boolean,
): ComposerButton = when {
    !busy -> ComposerButton(ComposerAction.SEND, "发送", canSend, readOnly = false)
    // 已点停止/插嘴（含补充等待新轮编号）：显示「停止中」并禁用主按钮
    stopping || locked -> ComposerButton(ComposerAction.STOPPING, "停止中", enabled = false, readOnly = locked)
    // 正在接流/轮次不明时先禁用；输入框仍可继续打字
    !turnReady && textBlank -> ComposerButton(ComposerAction.STOP, "停止", enabled = false, readOnly = false)
    !turnReady -> ComposerButton(ComposerAction.INTERJECT, "插嘴", enabled = false, readOnly = false)
    textBlank -> ComposerButton(ComposerAction.STOP, "停止", enabled = true, readOnly = false)
    else -> ComposerButton(ComposerAction.INTERJECT, "插嘴", enabled = true, readOnly = false)
}

/** 补充请求拿到的新轮次编号必须非空、且不同于刚停下的旧轮。 */
internal fun validFollowupTurnId(newId: String, oldId: String): Boolean =
    newId.isNotBlank() && oldId.isNotBlank() && newId != oldId

/** 收到的 `stopped` 是否属于当前这一轮（编号不符的迟到帧一律忽略）。 */
internal fun stoppedMatchesTurn(event: ChatEvent.Stopped, turnId: String): Boolean =
    turnId.isNotEmpty() && event.turnId == turnId

/**
 * 是否允许把「插嘴」的补充自动追加出去（文档 §2.3 四条全部满足才成立）：
 *
 * 1. 点的是插嘴、草稿与点击时一致、账号/会话/目标轮都没变；
 * 2. 本机停止请求明确返回 `ok:true`；
 * 3. 原流收到同一 `turn_id` 的 `stopped` 且 `saved` 严格为 `true`；
 * 4. 同一流随后收到字面量 `[DONE]`，期间没有断线/报错/超时/取消；
 * 另加一次消费保护：同一次操作最多提交一次。
 */
internal data class FollowupCheck(
    val kind: InterruptKind,
    val accepted: Boolean,
    val consumed: Boolean,
    val targetMatchesTurn: Boolean,
    val stoppedTurnMatches: Boolean,
    val saved: Boolean,
    val doneSeen: Boolean,
    val cleanStream: Boolean,
    val sameAccountSession: Boolean,
    val draftUnchanged: Boolean,
)

internal fun canFollowup(check: FollowupCheck): Boolean =
    check.kind == InterruptKind.INTERJECT &&
        check.accepted &&
        !check.consumed &&
        check.targetMatchesTurn &&
        check.stoppedTurnMatches &&
        check.saved &&
        check.doneSeen &&
        check.cleanStream &&
        check.sameAccountSession &&
        check.draftUnchanged

/** 从 `since` 续读时，已有最后一条事件编号 `lastId` 就传 `lastId + 1`；一条没收到时从 0 开始。 */
internal fun resumeSince(lastEventId: Int): Int = if (lastEventId < 0) 0 else lastEventId + 1

/** 停止/插嘴后等原轮收尾的上限（从停止请求被受理算起）；超时撤销自动接话。 */
internal const val INTERRUPT_ACCEPT_WAIT_MS = 30_000L

/** 停止请求自身的最长等待；超时按「未确认停止」处理。 */
internal const val STOP_REQUEST_TIMEOUT_MS = 10_000L

/** 补充请求等待首响应头的最长等待；超时按「发送结果未知」处理，不自动重发。 */
internal const val FOLLOWUP_HEADER_TIMEOUT_MS = 15_000L
