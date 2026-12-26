package com.agentdeck.app.data

import com.agentdeck.app.ui.DIARY_MAX_CHARS
import com.agentdeck.app.ui.MEMORY_MAX_CHARS
import com.agentdeck.app.ui.confirmableDisplayedIds
import com.agentdeck.app.ui.growthBasisLabel
import com.agentdeck.app.ui.growthKindLabel
import com.agentdeck.app.ui.growthMaxChars
import com.agentdeck.app.ui.isConfirmableGrowth
import com.agentdeck.app.ui.memoryEditError
import com.agentdeck.app.ui.reviewStateLabel
import org.json.JSONObject
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test

/** 20261226「邮箱与记忆中心」文档里的成长快照、账号邮箱字段与找回密码解析。 */
class EmailMemoryCenterParseTest {

    @Test
    fun parsesDocSampleGrowthSnapshot() {
        val snap = parseMemoryGrowthSnapshot(
            """
            {
              "enabled":true, "revision":5, "available":true,
              "entries":[
                {"id":1,"kind":"profile","text":"可能偏好简短的回复","basis":"inferred","day":"2026-12-26"},
                {"id":2,"kind":"diary","text":"今天聊了蓝莓种植计划。","basis":"summary","day":"2026-12-25"}
              ],
              "profile_ids":[1, 2, 0], "pending":3, "drafts":1, "failed":0, "review":"idle"
            }
            """.trimIndent(),
            scope = "scope-x",
        )
        assertTrue(snap.enabled)
        assertTrue(snap.available)
        assertEquals(5L, snap.revision)
        assertEquals(1L, snap.entries[0].id)
        assertEquals("profile", snap.entries[0].kind)
        assertEquals("inferred", snap.entries[0].basis)
        assertEquals("2026-12-26", snap.entries[0].day)
        assertEquals("今天聊了蓝莓种植计划。", snap.entries[1].text)
        // 非正数 id 丢弃
        assertEquals(listOf(1L, 2L), snap.profileIds)
        assertEquals(3, snap.pending)
        assertEquals(1, snap.drafts)
        assertEquals(0, snap.failed)
        assertEquals("idle", snap.review)
        assertEquals("scope-x", snap.scope)
    }

    @Test
    fun growthSnapshotDropsBlankEntriesAndDefaultsReview() {
        val snap = parseMemoryGrowthSnapshot(
            """{"enabled":false,"entries":[{"id":9,"kind":"diary","text":"   ","basis":"summary","day":"2026-12-25"},{"id":10,"kind":"fact","text":"在学操作系统","basis":"explicit","day":"2026-12-24"}]}""",
        )
        assertEquals(1, snap.entries.size)
        assertEquals(10L, snap.entries[0].id)
        assertEquals("idle", snap.review)
        assertFalse(snap.available)
        assertTrue(snap.profileIds.isEmpty())
    }

    @Test
    fun parsesAccountEmails() {
        val user = JSONObject(
            """
            {"id":7,"name":"大肥鱼","invite_code":"ABC","is_admin":true,
             "email":"user@example.com",
             "emails":[
               {"id":3,"email":"user@example.com","verified_at":1790000000,"created_at":1790000000,"source":"register"},
               {"id":4,"email":"second@example.com","verified_at":1790000001,"created_at":1790000001,"source":"bind"}
             ],
             "has_email":true}
            """.trimIndent(),
        )
        val account = parseAccount(user)
        assertEquals(7L, account.id)
        assertEquals("user@example.com", account.email)
        assertEquals(2, account.emails.size)
        assertEquals("register", account.emails[0].source)
        assertEquals("bind", account.emails[1].source)
        assertEquals(4L, account.emails[1].id)
        assertTrue(account.hasEmail)
        assertTrue(account.hasAnyEmail)
    }

    @Test
    fun accountWithoutEmailsFallsBackToHasAnyEmailFalse() {
        val account = parseAccount(JSONObject("""{"id":1,"name":"old","has_email":false}"""))
        assertFalse(account.hasAnyEmail)
        assertTrue(account.emails.isEmpty())
    }

    @Test
    fun parsesPasswordResetHint() {
        val hint = parseResetHint(
            """{"ok":true,"kind":"account","has_account":true,"masked":["28***03@qq.com","ab***xy@example.com"]}""",
        )
        assertEquals("account", hint.kind)
        assertTrue(hint.hasAccount)
        assertEquals(listOf("28***03@qq.com", "ab***xy@example.com"), hint.masked)

        val none = parseResetHint("""{"ok":true,"kind":"account","has_account":false,"masked":[]}""")
        assertFalse(none.hasAccount)
        assertTrue(none.masked.isEmpty())
    }

    @Test
    fun protectedAuthPathClassification() {
        // 登录密码错误 401 留在登录页，不能当成登录态失效
        assertFalse(isProtectedAuthPath("/api/auth/login"))
        assertFalse(isProtectedAuthPath("/api/auth/password/reset/request"))
        assertFalse(isProtectedAuthPath("/api/auth/password/reset/hint"))
        assertFalse(isProtectedAuthPath("/api/auth/email/send-code"))
        assertFalse(isProtectedAuthPath("/api/auth/email/register"))
        assertFalse(isProtectedAuthPath("/api/auth/captcha"))
        // 需要登录态的接口 401 要回登录页
        assertTrue(isProtectedAuthPath("/api/auth/me"))
        assertTrue(isProtectedAuthPath("/api/auth/email/bind/send-code"))
        assertTrue(isProtectedAuthPath("/api/auth/email/bind"))
        assertTrue(isProtectedAuthPath("/api/auth/password"))
        assertTrue(isProtectedAuthPath("/api/memory"))
        assertTrue(isProtectedAuthPath("/api/memory/growth"))
        assertTrue(isProtectedAuthPath("/api/sessions?limit=1"))
    }

    @Test
    fun growthEditLimitsAndLabels() {
        assertEquals(MEMORY_MAX_CHARS, growthMaxChars("fact"))
        assertEquals(DIARY_MAX_CHARS, growthMaxChars("diary"))
        assertNull(memoryEditError("字".repeat(DIARY_MAX_CHARS), growthMaxChars("diary")))
        assertEquals(
            "单条最多 $DIARY_MAX_CHARS 字",
            memoryEditError("字".repeat(DIARY_MAX_CHARS + 1), growthMaxChars("diary")),
        )
        // 推断必须显式标注
        assertEquals("鱼鱼推断，待确认", growthBasisLabel("inferred"))
        assertEquals("本人原话", growthBasisLabel("explicit"))
        assertEquals("已确认", growthBasisLabel("confirmed"))
        assertEquals("自动日记", growthBasisLabel("summary"))
        assertEquals("用户手改", growthBasisLabel("edited"))
        assertEquals("鱼鱼日记", growthKindLabel("diary"))
        assertEquals("待跟进事项", growthKindLabel("task"))
        assertEquals("回顾中…", reviewStateLabel("running"))
        assertEquals("未回顾或已取消", reviewStateLabel("idle"))
    }

    @Test
    fun confirmableIdsOnlyIncludeDisplayedInferredNonDiaryEntries() {
        val entries = listOf(
            MemoryGrowthEntry(id = 1, kind = "profile", text = "画像推断", basis = "inferred", day = "2026-12-26"),
            MemoryGrowthEntry(id = 2, kind = "diary", text = "日记", basis = "inferred", day = "2026-12-25"),
            MemoryGrowthEntry(id = 3, kind = "fact", text = "本人原话", basis = "explicit", day = "2026-12-26"),
            MemoryGrowthEntry(id = 4, kind = "fact", text = "已确认过", basis = "confirmed", day = "2026-12-26"),
            MemoryGrowthEntry(id = 5, kind = "fact", text = "手改过", basis = "edited", day = "2026-12-26"),
            MemoryGrowthEntry(id = 6, kind = "fact", text = "推断一", basis = "inferred", day = "2026-12-23"),
            MemoryGrowthEntry(id = 6, kind = "fact", text = "重复 id", basis = "inferred", day = "2026-12-23"),
            MemoryGrowthEntry(id = 0, kind = "task", text = "无 id", basis = "inferred", day = "2026-12-24"),
            MemoryGrowthEntry(id = 7, kind = "task", text = "推断二", basis = "inferred", day = "2026-12-24"),
        )
        // 日记不参与确认，即使 basis 异常为 inferred
        assertFalse(isConfirmableGrowth(entries[1]))
        assertTrue(isConfirmableGrowth(entries[0]))
        // 只发非日记的 inferred：去重、忽略非法 id、保持展示顺序
        assertEquals(listOf(1L, 6L, 7L), confirmableDisplayedIds(entries))
        // 服务端限制一批最多 200 个 id
        val many = (1..205).map {
            MemoryGrowthEntry(id = it.toLong(), kind = "fact", text = "x", basis = "inferred", day = "2026-12-26")
        }
        assertEquals(200, confirmableDisplayedIds(many).size)
    }
}
