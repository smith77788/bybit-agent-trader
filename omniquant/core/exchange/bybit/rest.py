"""Asynchronous Bybit V5 REST client (aiohttp).

Every call is rate-limited with a priority, timed (feeding the latency tracker) and mapped to the error
taxonomy. A *write* that times out raises :class:`UnknownOrderStateError` — the caller resolves it by client
order id. Reads are retried with jittered backoff on transient failures.
"""
from __future__ import annotations

import asyncio
import random
import time
from collections.abc import Callable
from typing import Any
from urllib.parse import urlencode

import aiohttp
import orjson

from ...errors import FatalError, RateLimitedError, RetryableError, UnknownOrderStateError, classify
from ...market_data.rate_limiter import INFO_PRIORITY, PriorityRateLimiter
from ...market_data.time_sync import LatencyTracker
from .codec import sign_rest

BASE_URL = {False: "https://api.bybit.com", True: "https://api-testnet.bybit.com"}
READ_RETRIES = 3


class BybitRest:
    def __init__(self, api_key: str, api_secret: str, *, testnet: bool, recv_window_ms: int,
                 limiter: PriorityRateLimiter, latency: LatencyTracker, timeout_s: float = 5.0,
                 clock_ms: Callable[[], int] = lambda: time.time_ns() // 1_000_000,
                 base_url: str | None = None, session: aiohttp.ClientSession | None = None) -> None:
        self.key, self.secret = api_key, api_secret
        self.base = base_url or BASE_URL[testnet]
        self.recv_window = recv_window_ms
        self.limiter, self.latency = limiter, latency
        self.timeout = aiohttp.ClientTimeout(total=timeout_s, sock_connect=min(3.0, timeout_s))
        self.clock_ms = clock_ms
        self._session = session
        self.on_result: Callable[[bool], None] | None = None

    async def _sess(self) -> aiohttp.ClientSession:
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession(timeout=self.timeout, json_serialize=lambda o: orjson.dumps(o).decode())
        return self._session

    async def close(self) -> None:
        if self._session is not None and not self._session.closed:
            await self._session.close()

    def _headers(self, payload: str) -> dict[str, str]:
        ts = self.clock_ms()
        return {"X-BAPI-API-KEY": self.key, "X-BAPI-TIMESTAMP": str(ts), "X-BAPI-RECV-WINDOW": str(self.recv_window),
                "X-BAPI-SIGN": sign_rest(self.secret, ts, self.key, self.recv_window, payload),
                "Content-Type": "application/json"}

    async def _once(self, method: str, path: str, params: dict[str, Any] | None, signed: bool,
                    priority: int, write: bool) -> Any:
        await self.limiter.acquire(priority)
        sess = await self._sess()
        query = urlencode(sorted((k, v) for k, v in (params or {}).items() if v is not None)) if method == "GET" else ""
        body = orjson.dumps({k: v for k, v in (params or {}).items() if v is not None}).decode() if method != "GET" else ""
        headers = self._headers(query if method == "GET" else body) if signed else {}
        url = f"{self.base}{path}" + (f"?{query}" if query else "")
        t0 = time.perf_counter()
        try:
            async with sess.request(method, url, data=body or None, headers=headers) as resp:
                raw = await resp.read()
                self.latency.record((time.perf_counter() - t0) * 1000)
                if resp.status == 403:
                    raise RateLimitedError("HTTP 403 (IP rate limit or region block)", 403,
                                           float(resp.headers.get("Retry-After", "60") or 60))
                if resp.status == 429:
                    raise RateLimitedError("HTTP 429", 429, 1.0)
                if resp.status >= 500:
                    raise RetryableError(f"HTTP {resp.status}", resp.status)
                if resp.status == 401:
                    raise FatalError("HTTP 401 invalid credentials", 401)
                data = orjson.loads(raw)
        except (asyncio.TimeoutError, TimeoutError, aiohttp.ServerDisconnectedError, aiohttp.ClientOSError) as exc:
            self._report(False)
            if write:
                raise UnknownOrderStateError(f"{path}: {type(exc).__name__}") from exc
            raise RetryableError(f"{path}: {type(exc).__name__}") from exc
        except aiohttp.ClientError as exc:
            self._report(False)
            raise RetryableError(f"{path}: {exc}") from exc
        except orjson.JSONDecodeError as exc:
            self._report(False)
            if write:
                raise UnknownOrderStateError(f"{path}: malformed response") from exc
            raise RetryableError(f"{path}: malformed response") from exc
        code = int(data.get("retCode", -1))
        if code != 0:
            err = classify(code, f"{path}: {data.get('retMsg')}")
            self._report(not isinstance(err, (RetryableError, FatalError)))
            if isinstance(err, RateLimitedError):
                reset = resp.headers.get("X-Bapi-Limit-Reset-Timestamp")
                if reset and reset.isdigit():
                    err.retry_after_s = max(0.1, (int(reset) - self.clock_ms()) / 1000)
                self.limiter.penalise(err.retry_after_s)
            if write and isinstance(err, RetryableError) and not isinstance(err, RateLimitedError):
                raise UnknownOrderStateError(str(err), code) from err
            raise err
        self._report(True)
        return data.get("result", {}), data.get("time")

    def _report(self, ok: bool) -> None:
        if self.on_result is not None:
            self.on_result(ok)

    async def request(self, method: str, path: str, params: dict[str, Any] | None = None, *, signed: bool = True,
                      priority: int = INFO_PRIORITY, write: bool = False) -> Any:
        if write:
            result, _ = await self._once(method, path, params, signed, priority, True)
            return result
        delay = 0.1
        for attempt in range(READ_RETRIES + 1):
            try:
                result, _ = await self._once(method, path, params, signed, priority, False)
                return result
            except RateLimitedError as exc:
                if attempt == READ_RETRIES:
                    raise
                await asyncio.sleep(min(exc.retry_after_s, 5.0))
            except RetryableError:
                if attempt == READ_RETRIES:
                    raise
                await asyncio.sleep(random.uniform(0, delay))
                delay *= 2
        raise RetryableError(f"{path}: retries exhausted")

    async def server_time_ms(self) -> int:
        _, ts = await self._once("GET", "/v5/market/time", None, False, 0, False)
        return int(ts)

    async def paged(self, path: str, params: dict[str, Any], *, signed: bool = False,
                    priority: int = INFO_PRIORITY, key: str = "list") -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        cursor = ""
        for _ in range(100):
            res = await self.request("GET", path, {**params, "cursor": cursor or None}, signed=signed,
                                     priority=priority)
            out.extend(res.get(key) or [])
            cursor = res.get("nextPageCursor") or ""
            if not cursor:
                break
        return out
