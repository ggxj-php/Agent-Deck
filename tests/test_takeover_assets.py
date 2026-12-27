import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from deck import browser
from deck.web import app as web


async def blocked(kind, owner=(1, "a")):
    route = SimpleNamespace(
        request=SimpleNamespace(resource_type=kind), abort=AsyncMock(), continue_=AsyncMock()
    )
    await browser.BrowserManager._route(None, route, owner)
    assert route.abort.await_count + route.continue_.await_count == 1
    return bool(route.abort.await_count)


def test_normal_assets_and_nested_takeovers(monkeypatch):
    async def check():
        monkeypatch.setattr(browser, "BROWSER_BLOCK_ASSETS", True)
        for kind in ("image", "font", "script", "document", "stylesheet", "fetch"):
            assert not await blocked(kind)
        assert await blocked("media")
        with browser.takeover_media(1):
            with browser.takeover_media(1):
                assert not await blocked("media")
                assert await blocked("media", (2, "a"))
            assert not await blocked("media", 1)
        assert await blocked("media")
        monkeypatch.setattr(browser, "BROWSER_BLOCK_ASSETS", False)
        assert not await blocked("media")

    asyncio.run(check())


@pytest.mark.parametrize("first", ["browser", "client", "cancel", "offline", "anonymous"])
def test_tunnel_releases_media_when_either_end_exits(monkeypatch, first):
    async def check():
        waiting = asyncio.Event()
        connected = asyncio.Event()

        class Upstream:
            async def __aiter__(self):
                if first != "browser":
                    await waiting.wait()
                return
                yield b""

            close = AsyncMock()

        async def receive():
            connected.set()
            if first != "client":
                await waiting.wait()
            return {"type": "websocket.disconnect"}

        async def connect(*args, **kwargs):
            if first == "offline":
                raise OSError
            return Upstream()

        monkeypatch.setattr(
            web.auth, "resolve_token", lambda token: None if first == "anonymous" else {"id": 1}
        )
        monkeypatch.setattr(web.websockets, "connect", connect)
        monkeypatch.setattr(browser, "BROWSER_BLOCK_ASSETS", True)
        ws = SimpleNamespace(
            scope={}, cookies={}, accept=AsyncMock(), close=AsyncMock(), receive=receive
        )
        task = asyncio.create_task(web.takeover_ws(ws))
        if first == "cancel":
            await asyncio.wait_for(connected.wait(), 1)
            assert not await blocked("media")
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        else:
            await asyncio.wait_for(task, 1)
        assert await blocked("media")
        ws.close.assert_awaited_once()
        if first not in ("offline", "anonymous"):
            Upstream.close.assert_awaited_once()

    asyncio.run(check())
