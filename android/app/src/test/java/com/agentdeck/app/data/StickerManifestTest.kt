package com.agentdeck.app.data

import org.json.JSONArray
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Test

/**
 * 表情清单解析。
 *
 * 服务端 `/api/stickers` 从 `["happy1.webp", ...]` 换成了
 * `[{"name":"happy1.webp","size":68002}, ...]`，旧解析会把整个对象当文件名拼进 URL，
 * 结果 `/api/persona/sticker/%7B%22name%22...%7D` 全 404。这里锁住三种写法都能取到名字。
 */
class StickerManifestTest {

    @Test
    fun parsesObjectEntries() {
        val array = JSONArray(
            """[{"name":"happy1.webp","size":68002},{"name":"happy10.webp","size":34030}]"""
        )
        assertEquals(listOf("happy1.webp", "happy10.webp"), stickerNames(array))
    }

    @Test
    fun parsesLegacyStringEntries() {
        val array = JSONArray("""["think1.webp","think2.webp"]""")
        assertEquals(listOf("think1.webp", "think2.webp"), stickerNames(array))
    }

    @Test
    fun parsesStringifiedObject() {
        val array = JSONArray("""["{\"name\":\"proud7.webp\",\"size\":88880}"]""")
        assertEquals(listOf("proud7.webp"), stickerNames(array))
    }

    @Test
    fun dropsBlankAndBrokenEntries() {
        val array = JSONArray("""["", "  ", {"size":123}, null]""")
        assertEquals(emptyList<String>(), stickerNames(array))
    }

    @Test
    fun neverLeaksJsonAsFilename() {
        val names = stickerNames(JSONArray("""[{"name":"x.webp","size":1}]"""))
        assertEquals(listOf("x.webp"), names)
        assertFalse(names.any { it.startsWith("{") || it.contains("\"name\"") })
    }
}
