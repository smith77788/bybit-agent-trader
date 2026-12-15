"""Браузерная проверка живых данных Bybit через /live-stream (paper, Playwright, фейковый Bybit WS).

Запуск: python tests/live_stream_ui.py
Поднимает Mini App с market_api и локальным сервером протокола Bybit V5, открывает страницу в Chromium,
из самой страницы подключается к /live-stream с подписанным initData и проверяет, что тикеры приходят
снапшотом и обновляются по дельте биржи без HTTP-опроса. Падает при любой ошибке JS на странице.
"""
import asyncio
import json
import shutil
import sys
from pathlib import Path
from tempfile import TemporaryDirectory

from aiohttp.test_utils import TestServer
from playwright.async_api import async_playwright

sys.path[:0] = [str(Path(__file__).parent), str(Path(__file__).parent.parent)]
from test_bybit_ws import FakeBybit, serve, ticker_snapshot, until  # noqa: E402
from test_market_api import app_with_streams  # noqa: E402
from test_terminal import header  # noqa: E402


async def check():
    fake = FakeBybit()

    async def on_sub(ws, topics):
        for t in topics:
            if t.startswith("tickers."):
                await ws.send_json(ticker_snapshot(t[8:], 64000))
    fake.on_subscribe = on_sub
    runner, url = await serve(fake)
    with TemporaryDirectory() as root:
        app, engine, market, streams = app_with_streams(Path(root), url)
        async with TestServer(app) as server, async_playwright() as pw:
            exe = shutil.which("chromium") or "/opt/pw-browsers/chromium"
            browser = await pw.chromium.launch(**({"executable_path": exe} if Path(exe).exists() else {}))
            page = await browser.new_page(viewport={"width": 390, "height": 844})
            errors = []
            page.on("pageerror", lambda e: errors.append(str(e)))
            auth = json.dumps(header()["X-Init-Data"])
            await page.route("https://telegram.org/**", lambda r: r.fulfill(
                content_type="application/javascript",
                body="window.Telegram={WebApp:{ready(){},expand(){},initData:" + auth + "}}"))
            await page.goto(str(server.make_url("/")))
            await page.evaluate("""() => new Promise((ok, fail) => {
                window.liveMsgs = [];
                const ws = new WebSocket(location.origin.replace('http', 'ws') + '/live-stream');
                ws.onopen = () => ws.send(JSON.stringify({init: Telegram.WebApp.initData,
                                                          symbols: ['BTCUSDT', 'ETHUSDT'], interval: '15'}));
                ws.onmessage = e => { window.liveMsgs.push(JSON.parse(e.data)); ok(); };
                setTimeout(() => fail('нет данных'), 6000);
            })""")
            await page.wait_for_function("""() => {
                const d = Object.assign({}, ...liveMsgs.filter(m => m.type === 'tickers').map(m => m.data));
                return d.BTCUSDT && d.ETHUSDT && d.BTCUSDT.last === '64000';
            }""", timeout=6000)
            await fake.push({"topic": "tickers.BTCUSDT", "type": "delta", "ts": 1,
                             "data": {"symbol": "BTCUSDT", "lastPrice": "64123.5"}})
            await page.wait_for_function("""() => liveMsgs.some(m => m.type === 'tickers'
                && m.data.BTCUSDT && m.data.BTCUSDT.last === '64123.5')""", timeout=5000)
            info = await page.evaluate("""async () => (await fetch('/api/market/info?symbol=BTCUSDT',
                {headers: {'X-Init-Data': Telegram.WebApp.initData}})).json()""")
            assert info["live"] is True and info["ticker"]["last"] == "64123.5", info
            assert not errors, errors
            await browser.close()
    await runner.cleanup()
    print("OK: /live-stream в браузере — снапшот и дельта тикеров, /api/market/info из WebSocket")


if __name__ == "__main__":
    asyncio.run(check())
