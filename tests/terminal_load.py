"""Локальная проверка чтения. Адрес и источник котировок заданы тестовой фикстурой."""
import asyncio
import time
from pathlib import Path
from tempfile import TemporaryDirectory

from aiohttp import ClientSession
from aiohttp.test_utils import TestServer

from test_terminal import header, terminal_app


async def check():
    paths = ("markets", "chart?symbol=BTCUSDT", "book?symbol=ETHUSDT", "state", "favorites")
    timings = []
    with TemporaryDirectory() as tmp:
        app, engine, _ = terminal_app(Path(tmp))
        async with TestServer(app) as server:
            async def reader(n):
                async with ClientSession(headers=header(42 + n % 2)) as client:
                    for i in range(20):
                        path = paths[(n + i) % len(paths)]
                        start = time.perf_counter()
                        async with client.get(server.make_url("/api/" + path)) as response:
                            assert response.status == 200
                            data = await response.json()
                            assert isinstance(data, dict) and data and "error" not in data
                        timings.append(1000 * (time.perf_counter() - start))

            await asyncio.gather(*(reader(n) for n in range(10)))
        assert len(timings) == 200 and not engine.ex.positions()
        timings.sort()
        print(f"200 OK · local · 10 readers · p50 {timings[99]:.1f} ms · p95 {timings[189]:.1f} ms")


if __name__ == "__main__":
    asyncio.run(check())
