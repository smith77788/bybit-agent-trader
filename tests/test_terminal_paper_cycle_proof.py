"""Paper session form accepts input only in the proof that rendered it."""
import asyncio
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory

import pytest
from aiohttp.test_utils import TestServer
from playwright.async_api import async_playwright, expect

from test_agent_webapp import make_init_data
from test_terminal import terminal_app


async def scenario(width, lose_proof):
    old = make_init_data("test-local", 42, age=1)
    new = make_init_data("test-local", 42)
    assert old != new
    with TemporaryDirectory() as root:
        app, _, _ = terminal_app(Path(root))
        async with TestServer(app) as server, async_playwright() as pw:
            url = str(server.make_url("/"))
            browser = await pw.chromium.launch(executable_path=os.environ.get("CHROME_BIN"))
            page = await browser.new_page(viewport={"width": width, "height": 830}, is_mobile=True)
            reads, posts, errors = [], [], []
            posted = asyncio.Event()
            page.on("pageerror", lambda error: errors.append(str(error)))

            async def route(r):
                req = r.request
                if req.url.startswith("https://telegram.org/"):
                    return await r.fulfill(content_type="application/javascript", body=
                        "window.Telegram={WebApp:{ready(){},expand(){},initData:" + json.dumps(old) + "}}")
                if not req.url.startswith(url):
                    return await r.abort()
                if req.url.endswith("/api/autopilot"):
                    proof = (await req.all_headers()).get("x-init-data")
                    if req.method == "POST":
                        posts.append((proof, req.post_data_json))
                        posted.set()
                        return await r.fulfill(json={"enabled": False, "cycle_session":
                            {"spec": {"id": req.post_data_json["create_cycle"]["id"]}}})
                    reads.append(proof)
                    return await r.fulfill(json={"paper_control": True, "enabled": False, "scan_top": 5,
                        "orders_today": 0, "max_orders_per_day": 6, "cycle_control": True,
                        "cycle_session": {"status": "not_configured"}})
                if req.method != "GET":
                    return await r.abort()
                return await r.continue_()

            try:
                await page.route("**/*", route)
                await page.goto(url)
                await page.locator('body > nav [data-go="lab"]').click()
                summary = page.locator("[data-autopilot-cycle-details] > summary")
                await summary.click()
                form = page.locator("[data-autopilot-cycle-form]")
                await form.locator('[name="goal_profit"]').fill("19")
                await form.locator('[name="loss_limit"]').fill("3")
                # Rotate proof and act in one turn, before periodic reads observe it.
                stale_form_removed = await page.evaluate("""proof => {
                    Telegram.WebApp.initData = proof;
                    document.querySelector('[data-autopilot-cycle-form]').requestSubmit();
                    return !document.querySelector('[data-autopilot-cycle-form]');
                }""", "" if lose_proof else new)
                with pytest.raises(TimeoutError):
                    await asyncio.wait_for(posted.wait(), 0.4)
                assert posts == []
                if lose_proof:
                    await expect(form).to_have_count(0)
                    assert stale_form_removed
                    assert reads and all(proof == old for proof in reads)
                else:
                    await expect(summary).to_be_visible()
                    assert new in reads
                    await summary.click()
                    await expect(form.locator('[name="goal_profit"]')).to_have_value("")
                    await form.locator('[name="goal_profit"]').fill("7")
                    await form.locator('[name="loss_limit"]').fill("2")
                    await form.locator("button").click()
                    await asyncio.wait_for(posted.wait(), 2)
                    assert len(posts) == 1 and posts[0][0] == new
                    assert posts[0][1]["create_cycle"]["goal_profit"] == 7
                    assert set(posts[0][1]) == {"create_cycle"}
                assert not errors, errors
            finally:
                await browser.close()


@pytest.mark.parametrize("width", [320, 390])
@pytest.mark.parametrize("lose_proof", [False, True])
def test_retired_paper_cycle_form_does_not_submit(width, lose_proof):
    if not os.environ.get("CHROME_BIN"):
        pytest.skip("provide the configured Chromium executable")
    asyncio.run(scenario(width, lose_proof))
