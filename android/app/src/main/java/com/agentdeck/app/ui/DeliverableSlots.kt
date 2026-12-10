package com.agentdeck.app.ui

/**
 * 交付槽位（APP-workdoc-v4）。
 *
 * 同一道题可能被画两次：第一版已经以 `deliverable=true` 推给客户端，模型发现画错了又画一版，
 * 两版都带「最终交付」身份，界面上就并排出现两张成品。
 *
 * 不能用标题去重——标题是展示文本，不同题目可能同名。真正的身份是「槽位」：
 * `session + deliverable_key -> 一个当前最终 artifact`。同一个 key 的新版顶掉旧版，
 * 旧版直接从界面上撤掉；没有 key 的产物完全走旧逻辑，不做跨图替换。
 *
 * 这里只放纯函数：状态怎么变、卡片怎么摘，都不碰 Compose 也不碰网络，方便单测。
 */

/** 归一化槽位 id：空串 / 纯空白等于「没有槽位」，按旧行为处理。 */
internal fun normalizeSlotKey(raw: String?): String? =
    raw?.trim()?.takeIf { it.isNotEmpty() }

/**
 * 收到一张最终交付卡时，要先从界面上撤掉的旧卡 id。
 *
 * 返回 null 表示不需要撤：没有 key（旧后端）、这个槽位还空着，或者重复推送同一张图。
 * 只认 key，不认标题——不同题目同名是常态，按标题删必然误伤。
 */
internal fun slotToReplace(finals: Map<String, String>, key: String?, id: String): String? {
    val slot = normalizeSlotKey(key) ?: return null
    val old = finals[slot] ?: return null
    return if (old == id) null else old
}

/**
 * 收到 `artifact_superseded` 之后的槽位表。
 *
 * - 事件带 key 且槽位正好指向这张旧图 → 清掉这个槽位（新图会紧跟着的 `artifact` 事件填上）
 * - 事件带 key 但槽位已经指向新图 → 不动（superseded 迟到 / 重复到达时的正常情况）
 * - 事件没带 key（老服务端）→ 把指向这张 id 的槽位都清掉，同样幂等
 */
internal fun dropSupersededSlot(finals: Map<String, String>, key: String?, id: String): Map<String, String> {
    if (id.isEmpty()) return finals
    val slot = normalizeSlotKey(key)
    if (slot != null) {
        return if (finals[slot] == id) finals - slot else finals
    }
    if (finals.none { it.value == id }) return finals
    return finals.filterValues { it != id }
}

/**
 * 把某张产物卡从所有消息里摘掉。
 *
 * 旧版可能落在前面某一轮（模型隔一轮才重画），所以扫全表而不是只看最后一条。
 * 两处细节：
 * - [UiMessage.answerIndex] 是块下标，前面摘掉一块就得整体前移，否则「执行过程」的切点会错位；
 * - 摘完只剩空气泡的消息整条丢掉。正在流式的那条留着——它还要接后续事件。
 */
internal fun removeArtifactCard(messages: List<UiMessage>, id: String): List<UiMessage> {
    if (id.isEmpty()) return messages
    var changed = false
    val out = ArrayList<UiMessage>(messages.size)
    for (msg in messages) {
        val hits = msg.blocks.indices.filter { index ->
            val block = msg.blocks[index]
            block is Block.Artifact && block.id == id
        }
        if (hits.isEmpty()) {
            out.add(msg)
            continue
        }
        changed = true
        val blocks = msg.blocks.filterIndexed { index, _ -> index !in hits }
        val shifted = if (msg.answerIndex < 0) {
            -1
        } else {
            (msg.answerIndex - hits.count { it < msg.answerIndex }).coerceAtLeast(0)
        }
        val empty = blocks.isEmpty() && msg.images.isEmpty() && msg.files.isEmpty() &&
            msg.todo.isEmpty() && !msg.streaming
        if (empty) continue
        out.add(msg.copy(blocks = blocks, answerIndex = shifted))
    }
    return if (changed) out else messages
}

/**
 * 最终交付卡沉到气泡最底部（APP-workdoc-v5）。
 *
 * 模型画完成品图往往还要接着写正文（说明、表格、下一题），`artifact` 事件是画完那一刻发的，
 * 卡片就卡在正文中间，一条回复被劈成两半。历史正文里的 `[[artifact:...|deliverable]]` 标记
 * 也是写在画图那一刻的位置，刷新后同样卡中间。
 *
 * 所以最终交付卡统一挪到这条气泡的最后（在最终正文之下）：
 * - 只动 `deliverable=true` 的卡；中间产物照旧留在「执行过程」组里；
 * - 多张卡保持原有先后顺序（不能按标题排）；
 * - 已经在末尾就原样返回：这个函数每次 `answer` / 收尾都会跑，别让列表无谓地重建；
 * - [UiMessage.answerIndex] 是块下标，卡片挪位后要重新定位，否则「执行过程」切点错位。
 */
internal fun sinkDeliverableCards(msg: UiMessage): UiMessage {
    val blocks = msg.blocks
    val moved = blocks.indices.filter { index ->
        val block = blocks[index]
        block is Block.Artifact && block.deliverable
    }
    if (moved.isEmpty()) return msg
    // 已经在末尾（连续占满尾部）：不动
    if (moved.first() == blocks.size - moved.size) return msg

    val restIndexes = blocks.indices.filterNot { it in moved }
    val reordered = restIndexes.map { blocks[it] } + moved.map { blocks[it] }
    val answerIndex = when {
        msg.answerIndex < 0 -> -1
        // 锚点只可能指向正文块，被挪走的卡不可能是锚点
        msg.answerIndex in moved -> -1
        else -> restIndexes.indexOf(msg.answerIndex)
    }
    return msg.copy(blocks = reordered, answerIndex = answerIndex)
}
