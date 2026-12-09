package com.agentdeck.app.ui

import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Test

/** 任务清单卡的头文案与展开规则：运行展开、完成收起、失败/中断展开，用户点过就听用户的。 */
class TodoCardStateTest {

    @Test
    fun `running title shows progress`() {
        assertEquals("任务进度 2/5", todoTitle(done = 2, total = 5, running = true, outcome = TurnOutcome.RUNNING))
    }

    @Test
    fun `finished title shows completion`() {
        assertEquals("任务完成 5/5", todoTitle(done = 5, total = 5, running = false, outcome = TurnOutcome.DONE))
    }


    @Test
    fun `failed title shows unfinished`() {
        assertEquals("任务未完成 2/5", todoTitle(done = 2, total = 5, running = false, outcome = TurnOutcome.FAILED))
        assertEquals("任务未完成 2/5", todoTitle(done = 2, total = 5, running = false, outcome = TurnOutcome.INTERRUPTED))
    }

    @Test
    fun `running expands finished collapses`() {
        assertTrue(todoAutoExpanded(running = true, outcome = TurnOutcome.RUNNING))
        assertFalse(todoAutoExpanded(running = false, outcome = TurnOutcome.DONE))
        assertTrue(todoAutoExpanded(running = false, outcome = TurnOutcome.FAILED))
        assertTrue(todoAutoExpanded(running = false, outcome = TurnOutcome.INTERRUPTED))
    }

    @Test
    fun `user choice wins over auto`() {
        // 运行中被用户手动收起：新事件（还在跑）不能把它弹开
        assertFalse(resolveTodoExpanded(userChoice = false, running = true, outcome = TurnOutcome.RUNNING))
        // 跑完了但用户手动展开：保持展开
        assertTrue(resolveTodoExpanded(userChoice = true, running = false, outcome = TurnOutcome.DONE))
    }

    @Test
    fun `no user choice follows turn state`() {
        assertTrue(resolveTodoExpanded(userChoice = null, running = true, outcome = TurnOutcome.RUNNING))
        assertFalse(resolveTodoExpanded(userChoice = null, running = false, outcome = TurnOutcome.DONE))
        assertTrue(resolveTodoExpanded(userChoice = null, running = false, outcome = TurnOutcome.FAILED))
    }
}
