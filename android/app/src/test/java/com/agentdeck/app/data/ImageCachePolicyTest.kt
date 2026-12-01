package com.agentdeck.app.data

import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Test

/**
 * 图片缓存头的判定。
 *
 * 背景：服务端对图片的缓存说法很保守（产物 SVG 是 no-store，表情只有 5 分钟，
 * 上传图 1 小时），App 端要保证「加载过一次就留在本地」。这个函数决定哪些响应
 * 允许被改写成长期缓存，改错会有两种后果：
 * - 漏掉图片 → 第二次打开还要走网络，断网裂图；
 * - 头像地址固定、内容会换，靠 Persona.avatarUrl(version) 换 key 来失效。
 */
class ImageCachePolicyTest {

    @Test
    fun `sticker png is cached`() {
        assertTrue(shouldCacheImageLocally("/api/persona/sticker/cat_happy.png", "image/png"))
    }

    @Test
    fun `artifact svg is cached even though server says no-store`() {
        // 服务端给的是 Cache-Control: no-store，靠这里改写成可缓存，否则永远不落盘
        assertTrue(shouldCacheImageLocally("/api/artifact/abc123/svg", "image/svg+xml; charset=utf-8"))
    }

    @Test
    fun `artifact png and uploaded image are cached`() {
        assertTrue(shouldCacheImageLocally("/api/artifact/abc123/png", "image/png"))
        assertTrue(shouldCacheImageLocally("/api/uploads/u_7788", "image/jpeg"))
    }

    @Test
    fun `persona avatar and icon are cached`() {
        // 首屏那几个圆图必须在本地：服务端只给 5 分钟，不改写就是每次打开都重新问一遍
        assertTrue(shouldCacheImageLocally("/api/persona/avatar", "image/jpeg"))
        assertTrue(shouldCacheImageLocally("/api/persona/icon", "image/png"))
    }

    @Test
    fun `non image responses are left alone`() {
        assertFalse(shouldCacheImageLocally("/api/sessions", "application/json; charset=utf-8"))
        assertFalse(shouldCacheImageLocally("/api/artifact/abc123", "text/html; charset=utf-8"))
        assertFalse(shouldCacheImageLocally("/static/app/AgentDeck-1.18.17.apk", null))
    }

    @Test
    fun `304 responses without a body are still recognized by path`() {
        // 304 没有 body，拿不到 Content-Type；漏掉它，磁盘条目的保鲜期永远停在 5 分钟，
        // 每次回前台都要重新校验一遍，用户看到的就是「图片全在转圈」
        assertTrue(shouldCacheImageLocally("/api/persona/sticker/cat_happy.png", null))
        assertTrue(shouldCacheImageLocally("/api/artifact/abc123/svg", null))
        assertTrue(shouldCacheImageLocally("/api/uploads/u_7788", null))
    }

    @Test
    fun `avatar 304 is recognized by path`() {
        // 头像重新校验命中 304 时同样没有 Content-Type，漏了它就等于永远 5 分钟保质期
        assertTrue(shouldCacheImageLocally("/api/persona/avatar", null))
        assertTrue(shouldCacheImageLocally("/api/persona/icon", null))
    }

    @Test
    fun `content type match is case insensitive`() {
        assertTrue(shouldCacheImageLocally("/api/persona/sticker/a.webp", "Image/WebP"))
    }
}
