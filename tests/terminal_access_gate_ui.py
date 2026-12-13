"""The shell stays closed after current authorization is refused, including late account reads."""
import asyncio
import json
import shutil
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import AsyncMock

from aiohttp.test_utils import TestServer
from playwright.async_api import async_playwright, expect

from test_terminal import terminal_app, header
from tradebot import autopilot, mission_api, services_api


async def check():
    with TemporaryDirectory() as root:
        app, engine, agent = terminal_app(Path(root))
        autopilot.register_routes(app, autopilot.Autopilot(engine, agent), AsyncMock())
        mission_api.register_routes(app, agent, AsyncMock())
        services_api.register_routes(app, engine.s, engine, agent, AsyncMock())
        token = header()["X-Init-Data"]
        async with TestServer(app) as server, async_playwright() as pw:
            url = str(server.make_url("/"))
            browser = await pw.chromium.launch(executable_path=shutil.which("chromium"))
            for width in (320, 390, 430, 1280):
                p = await browser.new_page(viewport={"width": width, "height": 844},
                                           is_mobile=width < 600)
                p.set_default_timeout(6500)
                closed = False
                revoke = False
                held, release, delivered = (asyncio.Event() for _ in range(3))
                post = []
                late_requests = []
                errors = []
                p.on("pageerror", lambda err: errors.append(str(err)))

                async def route(r):
                    if r.request.url.startswith(url):
                        if r.request.method != "GET":
                            post.append(r.request.url)
                            return await r.fulfill(status=400, json={"error": "read-only fixture"})
                        path = r.request.url.removeprefix(url)
                        if closed and path.startswith("api/"):
                            late_requests.append(path)
                        if revoke and path == "api/autopilot":
                            await asyncio.wait_for(held.wait(), timeout=5)
                            return await r.fulfill(status=403, json={"error": "fixture denied"})
                        if revoke and path == "api/state" and not held.is_set():
                            assert (await r.request.all_headers())["x-init-data"] == token
                            existing_snapshot = await r.fetch()
                            held.set()
                            await release.wait()
                            await r.fulfill(response=existing_snapshot)
                            delivered.set()
                            return
                        return await r.continue_()
                    if r.request.url.startswith("https://telegram.org/"):
                        return await r.fulfill(content_type="application/javascript", body=
                            "window.Telegram={WebApp:{ready(){},expand(){},initData:" + json.dumps(token) +
                            ",BackButton:{onClick(fn){window.nativeBack=fn},"
                            "show(){window.nativeBackVisible=true},hide(){window.nativeBackVisible=false}}}}")
                    await r.abort()

                try:
                    await p.route("**/*", route)
                    await p.goto(url)
                    await expect(p.locator("#home")).to_be_visible()
                    await p.locator('body > nav [data-go="lab"]').click()
                    await expect(p.locator("#autopilotToggle")).to_be_visible()
                    assert await p.evaluate("window.nativeBackVisible === true")
                    revoke = True
                    # Resume is the real shell entry point that makes both reads together.
                    await p.evaluate("document.dispatchEvent(new Event('visibilitychange'))")
                    await asyncio.wait_for(held.wait(), timeout=5)
                    await expect(p.locator("#gate")).to_be_visible()
                    closed = True
                    release.set()
                    await asyncio.wait_for(delivered.wait(), timeout=5)
                    await p.wait_for_timeout(100)
                    await p.evaluate("window.nativeBack()")
                    await p.wait_for_timeout(100)
                    await expect(p.locator("main")).to_be_hidden()
                    await expect(p.locator("body > nav")).to_be_hidden()
                    await expect(p.locator("#retry")).to_be_visible()
                    assert (await p.locator("#mode").inner_text()) == "Закрытый доступ"
                    assert await p.evaluate("window.nativeBackVisible === false")
                    assert not late_requests and not post and not errors, (late_requests, post, errors)
                finally:
                    release.set()
                    await p.close()
            assert not engine.ex.positions()
            await browser.close()
    print("OK — denied shell ignores an old account response and native Back at 320/390/430/1280")


if __name__ == "__main__":
    asyncio.run(check())
