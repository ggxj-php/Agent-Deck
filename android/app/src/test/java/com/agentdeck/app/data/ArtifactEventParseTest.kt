package com.agentdeck.app.data

import org.json.JSONObject
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Test

/**
 * `artifact` / `artifact_superseded` 的字段解析（APP-workdoc-v4 §2）。
 *
 * 用文档里的原始 JSON 钉住字段名：`deliverable_key` 少一个下划线、`replaced_by` 写成
 * `replacedBy`，界面上都不会报错，只会静默退回「两张成品并排」的老行为——最难查的那种。
 */
class ArtifactEventParseTest {

    @Test
    fun artifactCarriesDeliverableKey() {
        val obj = JSONObject(
            """
            {"type":"artifact","id":"75e1ce7e12c442db","title":"Blog 系统用例模型",
             "deliverable":true,"deliverable_key":"Q4","svg":"<svg/>"}
            """.trimIndent()
        )
        val event = parseArtifact(obj)
        assertEquals("75e1ce7e12c442db", event.id)
        assertEquals("Blog 系统用例模型", event.title)
        assertTrue(event.deliverable)
        assertEquals("Q4", event.key)
    }

    /** 旧服务端没有这个字段：空串 = 没有槽位，客户端不做跨图替换。 */
    @Test
    fun artifactWithoutKeyReadsAsEmpty() {
        val obj = JSONObject(
            """{"type":"artifact","id":"aaaaaaaaaaaaaaaa","title":"图","deliverable":true}"""
        )
        val event = parseArtifact(obj)
        assertEquals("", event.key)
        assertTrue(event.deliverable)
    }

    @Test
    fun artifactWithoutDeliverableIsProcessSketch() {
        val obj = JSONObject("""{"type":"artifact","id":"aaaaaaaaaaaaaaaa","title":"草图"}""")
        assertFalse(parseArtifact(obj).deliverable)
    }

    @Test
    fun supersededCarriesOldIdAndSlot() {
        val obj = JSONObject(
            """
            {"type":"artifact_superseded","id":"1a50e38e806f42fa","title":"Blog 系统用例模型",
             "deliverable_key":"Q4","replaced_by":"75e1ce7e12c442db"}
            """.trimIndent()
        )
        val event = parseArtifactSuperseded(obj)
        assertEquals("1a50e38e806f42fa", event.id)
        assertEquals("Blog 系统用例模型", event.title)
        assertEquals("Q4", event.key)
        assertEquals("75e1ce7e12c442db", event.replacedBy)
    }
}
