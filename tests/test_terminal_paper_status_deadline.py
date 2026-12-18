"""A status read can expire without trusting the WebView to cancel fetch."""
import asyncio
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory

import pytest
from aiohttp.test_utils import TestServer
from playwright.async_api import async_playwright, expect

from test_terminal import header, terminal_app


async def scenario(width, enabled):
    with TemporaryDirectory() as root:
        app, engine, _ = terminal_app(Path(root))
        async with TestServer(app) as server, async_playwright() as pw:
            base = str(server.make_url("/"))
            proof = header()["X-Init-Data"]
            browser = await pw.chromium.launch(executable_path=os.environ["CHROME_BIN"])
            page = await browser.new_page(viewport={"width": width, "height": 820}, is_mobile=width < 600)
            page.set_default_timeout(4500)
            started = [asyncio.Event(), asyncio.Event()]
            release = [asyncio.Event(), asyncio.Event()]
            posts, status_reads = [], []
            armed = False
            normal = {"enabled": enabled, "paper_control": True, "cycle_control": True,
                      "cycle_session": {"status": "not_configured"}, "scan_top": 8,
                      "orders_today": 0, "max_orders_per_day": 15}

            async def route(r):
                req = r.request
                if req.url.startswith("https://telegram.org/"):
                    return await r.fulfill(content_type="application/javascript", body=
                        "window.Telegram={WebApp:{ready(){},expand(){},initData:" + json.dumps(proof) + "}}")
                if not req.url.startswith(base):
                    return await r.abort()
                if req.method != "GET":
                    posts.append(req.url)
                    return await r.abort()
                if req.url.endswith("/api/autopilot"):
                    assert (await req.all_headers())["x-init-data"] == proof
                    if not armed:
                        return await r.fulfill(json=normal)
                    seq = len(status_reads)
                    status_reads.append(seq)
                    if seq in (0, 1):
                        idx = seq
                        started[idx].set()
                        await release[idx].wait()
                        if idx == 0:
                            return await r.fulfill(status=403, json={"error": "late access denial"})
                        return await r.fulfill(json={**normal, "enabled": not enabled, "scan_top": 51})
                    return await r.fulfill(json=normal)
                return await r.continue_()

            try:
                await page.route("**/*", route)
                await page.add_init_script("""(() => {
                    const fetchReal = window.fetch.bind(window);
                    window.fetch = (url, opts) => {
                      if (url !== '/api/autopilot' || opts?.method !== 'GET') return fetchReal(url, opts);
                      const {signal, ...rest} = opts;
                      return fetchReal(url, rest);
                    };
                    const realTimeout = window.setTimeout;
                    window.setTimeout = (cb, ms, ...args) => {
                      if (ms === 12000) {
                        window.expireAutopilotRead = () => cb(...args);
                        return realTimeout(() => {}, ms);
                      }
                      return realTimeout(cb, ms, ...args);
                    };
                })()""")
                await page.goto(base)
                await page.locator('body > nav [data-go="lab"]').click()
                refresh = page.locator("#autopilotRefresh")
                panel = page.locator("#autopilotData")
                toggle = page.locator("#autopilotToggle")
                label = "Разрешён настройками" if enabled else "Выключен настройками"
                await expect(panel.get_by_text(label, exact=True)).to_be_visible()
                await expect(refresh).to_be_enabled()

                armed = True
                for i in range(2):
                    await refresh.click()
                    await asyncio.wait_for(started[i].wait(), 2)
                    await page.evaluate("expireAutopilotRead()")
                    await expect(panel.get_by_text("Статус недоступен", exact=False)).to_be_visible()
                    await expect(refresh).to_be_enabled()
                    if enabled:
                        await expect(toggle).to_be_enabled()
                        await expect(toggle).to_contain_text("Остановить")
                    else:
                        await expect(toggle).to_be_disabled()
                await refresh.click()
                await page.evaluate("void loadAutopilotStatus(); void loadAutopilotStatus()")
                assert len(status_reads) == 2, "two expired transports already occupy the bound"
                release[0].set()
                await page.wait_for_function("autopilotReadInFlight === 1")
                await expect(page.locator("#gate")).to_be_hidden()
                await refresh.click()
                await expect(panel.get_by_text(label, exact=True)).to_be_visible()
                release[1].set()
                await page.wait_for_function("autopilotReadInFlight === 0")
                await expect(panel.get_by_text(label, exact=True)).to_be_visible()
                await expect(panel.get_by_text("51", exact=True)).to_have_count(0)
                await expect(page.locator("#gate")).to_be_hidden()
                assert len(status_reads) == 3
                assert not posts and not engine.ex.positions()
            finally:
                for event in release:
                    event.set()
                await browser.close()


@pytest.mark.parametrize("width", [320, 390, 430, 1280])
@pytest.mark.parametrize("enabled", [False, True])
def test_paper_status_degrades_without_replaying_or_accepting_late_reads(width, enabled):
    if not os.environ.get("CHROME_BIN"):
        pytest.skip("provide the configured Chromium executable")
    asyncio.run(scenario(width, enabled))
