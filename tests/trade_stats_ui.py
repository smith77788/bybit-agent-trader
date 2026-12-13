"""Вкладка «Статистика» на экране «Активы» (paper, Playwright).

Запуск: python tests/trade_stats_ui.py [папка_для_скриншотов]
Поднимает реальный Mini App с бумажной биржей, кладёт в журнал несколько сделок в форме, в которой их пишут
движок/агент/ручной ордер, открывает «Активы» → «Статистика» и сверяет цифры с /api/stats. Падает при ошибке JS.
"""
import asyncio
import json
import shutil
import sys
import time
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import AsyncMock

from aiohttp.test_utils import TestServer
from playwright.async_api import async_playwright

sys.path[:0] = [str(Path(__file__).parent), str(Path(__file__).parent.parent)]
from test_terminal import header, terminal_app  # noqa: E402
from tradebot import autopilot, mission_api, services_api, trade_log  # noqa: E402

DAY = 86400


def seed(j):
    """Пять сделок за 10 дней: 3 в плюс, 2 в минус; одна старше 7 дней."""
    now = time.time()
    plan = [  # (дней назад, символ, источник, сторона, вход, стоп, цель, выход, qty, pnl, причина выхода)
        (9, "BTCUSDT", "agent", "Buy", 100, 95, 110, 110, 1, 9.79, "take_profit"),
        (4, "ETHUSDT", "manual_demo", "Sell", 50, 52, 46, 52, 2, -4.2, "stop"),
        (3, "SOLUSDT", "agent", "Buy", 20, 19, 23, 23, 5, 14.8, "take_profit"),
        (1, "BTCUSDT", "manual_demo", "Buy", 100, 98, 104, 98, 1, -2.2, "stop"),
        (0.1, "XRPUSDT", "agent", "Sell", 2, 2.1, 1.8, 1.9, 50, 4.9, "manual"),
    ]
    for ago, sym, src, side, entry, stop, tp, exit_, qty, pnl, why in plan:
        t_open, t_close = (now - ago * DAY - 3600) * 1000, (now - ago * DAY) * 1000
        j.db.execute("insert into events(ts,kind,symbol,data) values(?,?,?,?)", (t_open / 1000, "order", sym, json.dumps(
            dict(source=src, side=side, qty=qty, price=entry, stop=stop, tp=tp, reason="тест: пробой уровня"))))
        j.db.execute("insert into events(ts,kind,symbol,data) values(?,?,?,?)", (t_close / 1000, "closed", sym, json.dumps(
            dict(side=side, qty=qty, entry=entry, exit=exit_, closedPnl=pnl, reason=why, updatedTime=int(t_close),
                 createdTime=int(t_open), avgEntryPrice=entry, avgExitPrice=exit_))))
    j.db.commit()


async def check(shots: Path | None):
    with TemporaryDirectory() as root:
        app, engine, agent = terminal_app(Path(root))
        autopilot.register_routes(app, autopilot.Autopilot(engine, agent), AsyncMock())
        mission_api.register_routes(app, agent, AsyncMock())
        services_api.register_routes(app, engine.s, engine, agent, AsyncMock())
        trade_log.register_routes(app, engine)
        seed(engine.j)
        async with TestServer(app) as server, async_playwright() as pw:
            url = str(server.make_url("/"))
            exe = shutil.which("chromium") or "/opt/pw-browsers/chromium"
            browser = await pw.chromium.launch(**({"executable_path": exe} if Path(exe).exists() else {}))
            page = await browser.new_page(viewport={"width": 390, "height": 844}, is_mobile=True,
                                          has_touch=True, device_scale_factor=2)
            page.set_default_timeout(8000)
            errors = []
            page.on("pageerror", lambda e: errors.append(str(e)))
            auth = json.dumps(header()["X-Init-Data"])
            await page.route("https://telegram.org/**", lambda r: r.fulfill(
                content_type="application/javascript",
                body="window.Telegram={WebApp:{ready(){},expand(){},initData:" + auth + "}}"))
            await page.goto(url)
            await page.wait_for_selector("body > nav:not([hidden])")
            await page.click('body > nav [data-go="account"]')
            host = "#account .ut-host"
            await page.wait_for_selector(f'{host} [data-tab="stats"]')
            await page.click(f'{host} [data-tab="stats"]')
            await page.wait_for_selector(f"{host} .ts-head")
            api30 = (await (await server_get(server, "/api/stats?days=30")).json())["stats"]
            txt = await page.inner_text(host)
            assert api30["trades"] == 5 and "Winrate" in txt and "60.0%" in txt, txt[:400]
            assert f"+{api30['net_pnl']:.2f}" in txt, txt[:400]
            assert "журнал сделок" in txt.lower() and "тейк-профит" in txt and "XRPUSDT" in txt
            if shots:
                await page.wait_for_timeout(300)
                await page.screenshot(path=str(shots / "stats-30d.png"), full_page=True)
            # 7 дней: сделка 9-дневной давности уходит.
            await page.click(f'{host} [data-stats-days="7"]')
            await page.wait_for_function(
                f"document.querySelector('{host} .ts-head b:last-child') && "
                f"[...document.querySelectorAll('{host} .ts-head div')].some(d => d.textContent.includes('Сделок') && d.textContent.includes('4'))")
            # Перерисовка экрана «Активы» по таймеру (8 с) не сбрасывает вкладку.
            await page.wait_for_timeout(8500)
            assert await page.locator(f"{host} .ts-head").count() == 1
            txt7 = await page.inner_text(host)
            assert "BTCUSDT" in txt7 and "50.0%" in txt7, txt7[:400]
            if shots:
                await page.screenshot(path=str(shots / "stats-7d.png"), full_page=True)
            assert not errors, errors
            await browser.close()
    print("OK: вкладка «Статистика» на «Активах»")


async def server_get(server, path):
    import aiohttp
    async with aiohttp.ClientSession() as s:
        r = await s.get(server.make_url(path), headers=header())
        await r.read()
        return r


if __name__ == "__main__":
    out = Path(sys.argv[1]) if len(sys.argv) > 1 else None
    if out:
        out.mkdir(parents=True, exist_ok=True)
    asyncio.run(check(out))
