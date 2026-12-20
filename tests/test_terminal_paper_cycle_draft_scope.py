"""A Paper cycle draft cannot carry over to a different observed session."""
import asyncio
import json
import os
import sys
from dataclasses import asdict
from pathlib import Path
from tempfile import TemporaryDirectory

import pytest
from aiohttp.test_utils import TestServer
from playwright.async_api import async_playwright, expect

from test_terminal import header, terminal_app
from tradebot.paper_cycles import Session, terms


async def check(width):
    with TemporaryDirectory() as root:
        app, engine, _ = terminal_app(Path(root))
        async with TestServer(app) as server, async_playwright() as pw:
            base = str(server.make_url("/"))
            proof = header()["X-Init-Data"]
            browser = await pw.chromium.launch(executable_path=os.environ.get("CHROME_BIN"))
            page = await browser.new_page(viewport={"width": width, "height": 820}, is_mobile=width < 600)
            page.set_default_timeout(5000)
            posted, errors = [], []
            # The signed API returns the full spec and ledger for configured sessions.
            def ended(status, session_id):
                spec = Session(session_id, 1_000_000_000 if status == "expired" else 4_000_000_000, 10, 2, 5)
                rows = [{"cycle": 1, "state": "closed", "symbol": "BTCUSDT",
                         "entry": 100, "exit": 110, "pnl": 10}] if status == "goal_reached" else []
                ledger = {"spec": asdict(spec), "cycles": rows}
                observed = terms(ledger, spec, now=2_000_000_000)
                assert observed == status
                return {"status": observed, **ledger}

            state = ended("expired", "synthetic-A")
            orders = 0
            page.on("pageerror", lambda err: errors.append(str(err)))

            async def route(r):
                req = r.request
                if req.url.startswith("https://telegram.org/"):
                    return await r.fulfill(content_type="application/javascript", body=
                        "window.Telegram={WebApp:{ready(){},expand(){},initData:" + json.dumps(proof) + "}}")
                if not req.url.startswith(base):
                    return await r.abort()
                if req.url.endswith("/api/autopilot"):
                    assert (await req.all_headers())["x-init-data"] == proof
                    if req.method == "POST":
                        posted.append(req.post_data_json)
                        return await r.fulfill(status=409, json={"error": "synthetic: no mutation"})
                    return await r.fulfill(json={
                        "enabled": False, "paper_control": True, "cycle_control": True,
                        "cycle_setup": "available", "cycle_session": state,
                        "scan_top": 8, "orders_today": orders, "max_orders_per_day": 15,
                    })
                assert req.method == "GET"
                return await r.continue_()

            await page.route("**/*", route)
            await page.goto(base)
            await page.locator('body > nav [data-go="lab"]').click()
            form = page.locator("[data-autopilot-cycle-form]")
            details = page.locator("[data-autopilot-cycle-details]")
            btn = form.get_by_role("button", name="Сохранить демо-сессию")
            goal = form.locator('[name="goal_profit"]')
            limit = form.locator('[name="loss_limit"]')
            summary = page.get_by_text("Новая демо-сессия", exact=True)
            await summary.click()

            async def draft():
                await goal.fill("10")
                await limit.fill("2")
                await limit.focus()
                await page.evaluate("window.oldDraft=document.querySelector('[data-autopilot-cycle-form]')")

            await draft()
            orders += 1
            await page.evaluate("loadAutopilotStatus()")
            await expect(goal).to_have_value("10")
            assert await page.evaluate("oldDraft.isConnected && document.activeElement.name === 'loss_limit'")

            for incoming in (
                ended("expired", "synthetic-B"),
                ended("goal_reached", "synthetic-B"),
                {"status": "not_configured"},
            ):
                state = incoming
                await page.evaluate("loadAutopilotStatus()")
                assert not await page.evaluate("oldDraft.isConnected"), "previous cycle draft remains actionable"
                await expect(details).not_to_have_attribute("open", "")
                await page.evaluate("oldDraft.dispatchEvent(new Event('submit', {cancelable:true}))")
                assert posted == []
                await summary.click()
                await expect(goal).to_have_value("")
                await expect(limit).to_have_value("")
                await draft()

            orders += 1
            await page.evaluate("loadAutopilotStatus()")
            await expect(goal).to_have_value("10")
            assert await page.evaluate("oldDraft.isConnected && document.activeElement.name === 'loss_limit'")

            await btn.click()
            await expect(page.locator("#toast")).to_contain_text("synthetic")
            assert len(posted) == 1 and set(posted[0]) == {"create_cycle"}
            assert posted[0]["create_cycle"]["goal_profit"] == 10 and not errors
            assert not engine.ex.positions()
            await browser.close()
    print(f"{width}px: same-session drafts retained; superseded session never sends an old draft")


@pytest.mark.parametrize("width", [320, 390])
def test_cycle_draft_respects_observed_session(width):
    if not os.environ.get("CHROME_BIN"):
        pytest.skip("provide the configured Chromium executable")
    asyncio.run(check(width))


async def main():
    for width in ((int(sys.argv[1]),) if len(sys.argv) > 1 else (320, 390, 430, 1280)):
        await check(width)


if __name__ == "__main__":
    asyncio.run(main())
