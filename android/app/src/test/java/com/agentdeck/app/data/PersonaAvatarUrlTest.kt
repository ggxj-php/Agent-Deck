package com.agentdeck.app.data

import org.junit.Assert.assertEquals
import org.junit.Assert.assertNotEquals
import org.junit.Test

/**
 * 头像地址的拼装。
 *
 * 头像的服务端地址是固定的 `/api/persona/avatar?pid=x`，内容却会换（用户换头像）。
 * 缓存要长期有效、又要能失效，只能靠版本号进查询串换 Coil 的缓存 key。
 */
class PersonaAvatarUrlTest {

    private val persona = Persona(id = "default", avatar = "/api/persona/avatar?pid=default")

    @Test
    fun `no version keeps the plain url`() {
        // 平时不动版本号，才能吃到本地缓存
        assertEquals(
            "https://deck.test/api/persona/avatar?pid=default",
            persona.avatarUrl("https://deck.test"),
        )
    }

    @Test
    fun `version is appended to an existing query`() {
        assertEquals(
            "https://deck.test/api/persona/avatar?pid=default&v=3",
            persona.avatarUrl("https://deck.test", 3),
        )
    }

    @Test
    fun `version starts a query when there is none`() {
        val plain = Persona(avatar = "/api/persona/avatar")
        assertEquals("https://deck.test/api/persona/avatar?v=1", plain.avatarUrl("https://deck.test", 1))
    }

    @Test
    fun `bumping the version changes the url so coil refetches`() {
        val first = persona.avatarUrl("https://deck.test", 1)
        val second = persona.avatarUrl("https://deck.test", 2)
        assertNotEquals(first, second)
    }

    @Test
    fun `absolute avatar urls are left on their host`() {
        val remote = Persona(avatar = "https://cdn.test/a.png")
        assertEquals("https://cdn.test/a.png", remote.avatarUrl("https://deck.test", 0))
        // 绝对地址同样要能靠版本号失效，否则换了图永远显示旧的
        assertEquals("https://cdn.test/a.png?v=7", remote.avatarUrl("https://deck.test", 7))
    }

    @Test
    fun `empty avatar is not turned into the base url`() {
        assertEquals("", Persona(avatar = "").avatarUrl("https://deck.test", 2))
    }
}
