"""Omni-Quant engine orchestrator.

Start-up order (each step must succeed before the next):

1. storage, persisted SYSTEM_LOCKED flag, instruments, fee tiers, clock sync;
2. public + private + trade streams;
3. crash recovery: every open cycle is driven to a safe state before anything new is opened;
4. risk loops (equity watchdog, reconciliation, kill-file, latency/clock breakers);
5. data/learning loops (tickers, regime, market history, collector, funding settlements, outcomes, trainer);
6. the strategy loop: meta-allocator budgets → scan → manage → execute.

Modes: ``observe`` scans with live data and records what it *would* do, never sends an order;
``trade`` trades on the configured network (testnet or mainnet; mainnet needs the confirmation phrase).
"""
from __future__ import annotations

import asyncio
import contextlib
import math
import time
from collections.abc import Awaitable, Callable, Coroutine
from decimal import Decimal
from enum import StrEnum
from typing import Any

from .config import Settings, StrategyName
from .core.exchange.bybit.gateway import BybitGateway
from .core.exchange.bybit.rest import BybitRest
from .core.exchange.gateway import ExecutionEvents
from .core.exchange.instruments import InstrumentRegistry
from .core.market_data.multiplexer import PUBLIC_URLS, WsConnection
from .core.market_data.rate_limiter import RateLimits
from .core.market_data.sequence_guard import SequenceGuard
from .core.market_data.time_sync import LatencyTracker, TimeSync
from .core.market_data.vpin import VPIN
from .core.math.fees import FeeBook, FeeRate
from .core.types import ZERO, Category, Purpose
from .execution.executor import ExecParams, Executor
from .execution.recovery import Recovery
from .execution.router import OrderRouter
from .execution.hedging import BASE
from .execution.state_machine import Cycle, CycleState
from .execution.store import Store
from .ml.collector import MicroCollector
from .ml.history import HistoryStore
from .ml.meta_allocator import Allocation, MetaAllocator, Regime, RegimeDetector, cycle_outcome_bps, regime_inputs
from .ml.registry import ModelRegistry
from .ml.signals import FillSignals, FundingHistory, FundingSignals
from .ml.trainer import Trainer, TrainOutcome
from .ops.alerts import AlertDispatcher
from .ops.logging import get
from .risk.circuit_breaker import ApiErrorMonitor, CircuitBreaker, VolatilityMonitor, check_drift, check_negative_funding
from .risk.fat_finger import FatFingerGuard
from .risk.killswitch import KillReport, KillSwitch, load_lock, unlock_system
from .risk.reconciliation import Reconciler
from .risk.state import TradingState
from .risk.watchdog import HardRiskWatchdog, LadderParams
from .strategies.base import AlphaOpportunity, BaseAlphaStrategy, MarketContext, unrealized_pnl
from .strategies.funding import DeltaNeutralFundingStrategy
from .strategies.market_maker import ToxicAwareMarketMakerStrategy
from .strategies.pairs import KalmanPairsArbitrageStrategy
from .strategies.triangular import TriangularArbitrageStrategy

log = get(__name__)

# Bybit VIP-0 defaults until the account's real tier is read from /v5/account/fee-rate
DEFAULT_FEES = {Category.SPOT: FeeRate(Decimal("0.001"), Decimal("0.001")),
                Category.LINEAR: FeeRate(Decimal("0.0002"), Decimal("0.00055"))}
LATENCY_CRITICAL = frozenset({StrategyName.MM, StrategyName.TRIANGULAR})
OUTCOME_WATERMARK = "outcomes_closed_ms"
FUNDING_WATERMARK = "funding_settlements_ms"
OBSERVE_EQUITY = Decimal(1000)
HOUR_MS = 3_600_000


class Mode(StrEnum):
    OBSERVE = "observe"
    TRADE = "trade"


def now_ms() -> int:
    return time.time_ns() // 1_000_000


def cycle_notional(c: Cycle) -> Decimal:
    legs = sorted(c.legs, key=lambda lg: lg.index)
    if not legs:
        return ZERO
    lg = legs[0]
    return (lg.filled_qty - lg.exit_filled_qty) * lg.avg_price if lg.filled_qty > 0 else lg.target_qty * lg.avg_price


class Engine:
    def __init__(self, settings: Settings, mode: Mode, alerts: AlertDispatcher | None = None,
                 scan_interval_s: float = 2.0) -> None:
        if mode is Mode.TRADE:
            if not settings.api_key.get_secret_value() or not settings.api_secret.get_secret_value():
                raise ValueError("trade mode needs BYBIT_API_KEY / BYBIT_API_SECRET")
            if not settings.testnet and not settings.live_enabled:
                raise ValueError("mainnet trading needs OQ_LIVE_CONFIRM=I_ACCEPT_REAL_MONEY_RISK")
        self.s, self.mode, self.scan_interval = settings, mode, scan_interval_s
        self.alerts = alerts or AlertDispatcher(telegram_token=settings.telegram_token.get_secret_value(),
                                                telegram_chat_id=settings.telegram_chat_id,
                                                webhook_url=settings.webhook_url)
        self.has_keys = bool(settings.api_key.get_secret_value() and settings.api_secret.get_secret_value())
        self.started_ms = 0
        self.ready = asyncio.Event()
        self.stopping = False
        self._tasks: list[asyncio.Task[Any]] = []
        self._streams: list[WsConnection] = []
        self._public: dict[Category, WsConnection] = {}
        self._book_topics: set[tuple[Category, str]] = set()
        self._sub_lock = asyncio.Lock()
        self.last_opportunities: list[dict[str, Any]] = []
        self.allocation: Allocation | None = None
        self.last_error = ""
        self.train_results: list[TrainOutcome] = []
        self._latency_blocked = False
        self._last_observe_log = 0.0
        self._open_cycles: list[Cycle] = []
        self.history_ready = asyncio.Event()
        self._defensive_paused: set[str] = set()

    # ================================================================== wiring
    async def _build(self) -> None:
        s = self.s
        self.latency = LatencyTracker()
        self.limits = RateLimits()
        self.registry = InstrumentRegistry()
        self.events = ExecutionEvents()
        self.timesync: TimeSync | None = None
        self.rest = BybitRest(s.api_key.get_secret_value(), s.api_secret.get_secret_value(), testnet=s.testnet,
                              recv_window_ms=s.recv_window_ms, limiter=self.limits.rest, latency=self.latency,
                              clock_ms=self._server_ms)
        self.gw = BybitGateway(self.rest, self.events, self.registry, testnet=s.testnet)
        s.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.store = await Store(s.db_path).open()
        self.cb = CircuitBreaker()
        self.api_errors = ApiErrorMonitor(self.cb)
        self.rest.on_result = self.api_errors.record
        self.state = TradingState()
        await load_lock(self.store, self.state)
        self.guard = FatFingerGuard(s.max_orders_per_minute, s.max_actions_per_minute, s.max_single_order_equity_frac)
        self.router = OrderRouter(self.gw, self.store, self.events, self.limits, self.guard, self.cb, self.state,
                                  self.latency, self.api_errors)
        self.books = SequenceGuard(self._fetch_snapshot, self._resubscribe_book, depth=50)
        self.books.on_lock_change(self._on_book_lock)
        self.executor = Executor(self.router, self.store, self.books, self.registry, self._exec_params, self.alert)
        self.kill = KillSwitch(self.gw, self.router, self.executor, self.store, self.registry, self.state, self.alert)
        self.watchdog = HardRiskWatchdog(
            self.gw, self.store, self.executor, self.kill, self.cb, self.state, self.guard,
            ladder=LadderParams.from_pct(s.dd_pause_pct, s.dd_defensive_pct, s.dd_hard_stop_pct, s.risk_cooldown_s,
                                         s.max_unhedged_delta_frac, s.unhedged_grace_s),
            margin_warn=s.margin_warn_mmr, margin_crit=s.margin_crit_mmr,
            reserve=s.min_free_margin_reserve, interval_ms=s.watchdog_interval_ms,
            net_delta_usdt=self.net_delta_usdt, hedged_mtm_usdt=self.hedged_mtm_usdt, on_defensive=self._defensive)
        self.recon = Reconciler(self.gw, self.store, self.executor, self.registry, s.dust_usdt, s.recon_interval_s)
        self.vol = VolatilityMonitor(self.cb, s.cb_vol_sigma)
        self.fees = FeeBook(DEFAULT_FEES)
        self.ctx = MarketContext(s, self.registry, self.books, self.fees, self.latency, self.cb, self.state,
                                 self.executor, self.store, want_books=self.want_book)
        # learning
        self.funding_history = FundingHistory()
        self.funding_signals = FundingSignals(self.funding_history, s.funding_min_cycles_k)
        self.fill_signals = FillSignals()
        self.history = HistoryStore(s.data_dir, self.funding_history)
        self.history.load()
        self.models = ModelRegistry(self.store, s.model_dir, self.history, self.funding_signals, self.fill_signals,
                                    s.funding_min_cycles_k, self.alert)
        self.trainer = Trainer(s, self.store, self.models)
        self.collector = MicroCollector(s.data_dir)
        self.allocator = MetaAllocator(s.strategies, probation=frozenset(s.probation_strategies),
                                       probation_weight=s.probation_weight, promote_confidence=s.promote_confidence,
                                       promote_min_cycles=s.promote_min_cycles,
                                       demote_confidence=s.demote_confidence)
        self.regime = RegimeDetector()
        self.vpins: dict[str, VPIN] = {}
        self.strategies: dict[StrategyName, BaseAlphaStrategy] = {}
        for name in s.strategies:
            if name is StrategyName.FUNDING:
                self.strategies[name] = DeltaNeutralFundingStrategy(self.ctx, self.funding_signals)
            elif name is StrategyName.PAIRS:
                self.strategies[name] = KalmanPairsArbitrageStrategy(self.ctx, self.vpins)
            elif name is StrategyName.MM:
                self.strategies[name] = ToxicAwareMarketMakerStrategy(self.ctx, self.vpins, self.fill_signals)
            elif name is StrategyName.TRIANGULAR:
                self.strategies[name] = TriangularArbitrageStrategy(self.ctx)

    def _server_ms(self) -> int:
        return self.timesync.server_now_ms() if self.timesync is not None else now_ms()

    def _exec_params(self) -> ExecParams:
        s = self.s
        return ExecParams(chase_step_ms=s.chase_step_ms, chase_max_ms=s.chase_max_ms,
                          hedge_timeout_ms=self.latency.adaptive_timeout_ms(s.hedge_timeout_ms, s.latency_safety_ms))

    async def alert(self, level: str, title: str, payload: dict[str, Any]) -> None:
        await self.alerts(level, title, payload)

    # ================================================================== market data
    async def _fetch_snapshot(self, category: str, symbol: str, depth: int):  # type: ignore[no-untyped-def]
        return await self.gw.orderbook(Category(category), symbol, depth)

    async def _resubscribe_book(self, category: str, symbol: str) -> None:
        ws = self._public.get(Category(category))
        if ws is not None:
            await ws.resubscribe(f"orderbook.50.{symbol}")

    def _on_book_lock(self, key: tuple[str, str], locked: bool, reason: str) -> None:
        if locked and reason.startswith("sequence gap"):
            log.warning("book_locked", category=key[0], symbol=key[1], reason=reason)

    def want_book(self, category: Category, symbol: str) -> None:
        if (category, symbol) in self._book_topics or category not in self._public:
            return
        self._book_topics.add((category, symbol))
        if category is Category.LINEAR and symbol not in self.vpins:
            self.vpins[symbol] = VPIN(self.s.vpin_bucket_usdt, self.s.vpin_window)
        self._spawn(self._public[category].subscribe([f"orderbook.50.{symbol}", f"publicTrade.{symbol}"]),
                    "subscribe")

    def _on_public(self, category: Category, msg: dict[str, Any]) -> None:
        topic: str = msg.get("topic") or ""
        if topic.startswith("orderbook."):
            self.books.on_message(category.value, msg)
            symbol = topic.rsplit(".", 1)[-1]
            if not self.books.is_tradeable(category.value, symbol):
                return
            book = self.books.book(category.value, symbol)
            ts = int(msg.get("ts") or now_ms())
            self.vol.observe(f"{category.value}:{symbol}", book.mid())
            for strat in self.strategies.values():
                strat.on_book(category, symbol, book, ts)
            mm = self.strategies.get(StrategyName.MM)
            if category is Category.LINEAR and isinstance(mm, ToxicAwareMarketMakerStrategy):
                inst = self.registry.maybe(Category.LINEAR, symbol)
                if inst is not None and symbol in mm.micro:
                    self.collector.on_snapshot(symbol, ts, book.best_bid(), book.best_ask(), mm.features(inst, book))
        elif topic.startswith("publicTrade."):
            symbol = topic.split(".", 1)[1]
            for t in msg.get("data") or []:
                px, qty = float(t["p"]), float(t["v"])
                buy = t.get("S") == "Buy"
                ts = int(t.get("T") or now_ms())
                if category is Category.LINEAR:
                    v = self.vpins.get(symbol)
                    if v is not None:
                        v.add_trade(px * qty, buy)
                    self.collector.on_trade(symbol, ts, px, qty, buy)
                for strat in self.strategies.values():
                    strat.on_trade(category, symbol, px, qty, buy, ts)

    async def refresh_instruments(self) -> None:
        for cat in (Category.SPOT, Category.LINEAR):
            self.registry.update(await self.gw.instruments(cat))

    async def refresh_fees(self) -> None:
        if not self.has_keys:
            return
        for cat in (Category.SPOT, Category.LINEAR):
            for sym, rate in (await self.gw.fee_rates(cat)).items():
                self.fees.update(cat, sym, rate)

    async def refresh_tickers(self) -> None:
        now = self._server_ms()
        for cat in (Category.SPOT, Category.LINEAR):
            for t in await self.gw.tickers(cat):
                self.ctx.tickers[(cat, t.symbol)] = t
                if cat is Category.LINEAR and t.next_funding_ms:
                    check_negative_funding(self.cb, t.symbol, float(t.funding_rate), t.next_funding_ms, now,
                                           self.s.cb_neg_funding_guard_s)

    async def refresh_account(self) -> None:
        if self.has_keys:
            w = self.watchdog.last or await self.gw.wallet()
            equity, available = w.equity, w.available
        else:
            equity = self.s.capital_limit_usdt if self.s.capital_limit_usdt > 0 else OBSERVE_EQUITY
            available = equity
        self.ctx.equity, self.ctx.available = equity, available
        self.guard.set_equity(equity)
        self._open_cycles = await self.store.open_cycles()

    # ------------------------------------------------------------------ risk measures for the watchdog
    def _price(self, coin: str, symbol: str) -> Decimal | None:
        for key in ((Category.SPOT, f"{coin}USDT"), (Category.LINEAR, symbol)):
            t = self.ctx.tickers.get(key)
            if t is not None and t.bid > 0 and t.ask > 0:
                inst = self.registry.maybe(*key)
                mult = inst.multiplier if inst is not None and key[0] is Category.LINEAR else Decimal(1)
                return t.mid / mult
        return None

    def net_delta_usdt(self) -> Decimal:
        """Net base exposure (USDT) of the cycles that are meant to be base-neutral (carry, triangular)."""
        base_of = self.registry.base_of()
        per_coin: dict[str, tuple[Decimal, str]] = {}
        for c in self._open_cycles:
            if c.meta.get("hedge_mode", BASE) != BASE or c.strategy == StrategyName.MM.value:
                continue
            for coin, d in c.base_delta(base_of).items():
                prev = per_coin.get(coin, (ZERO, c.legs[0].symbol))
                per_coin[coin] = (prev[0] + d, prev[1])
        total = ZERO
        for coin, (d, sym) in per_coin.items():
            px = self._price(coin, sym)
            if px is not None:
                total += d * px
        return total

    def hedged_mtm_usdt(self) -> Decimal:
        """Unrealised mark-to-market of fully hedged base-neutral cycles: basis noise, excluded from risk equity."""
        total = ZERO
        for c in self._open_cycles:
            if c.state is not CycleState.HEDGED or c.meta.get("hedge_mode", BASE) != BASE:
                continue
            if c.strategy not in (StrategyName.FUNDING.value,):
                continue
            u = unrealized_pnl(self.ctx, c)
            if u is not None:
                total += u
        return total

    async def _defensive(self, active: bool, why: str) -> None:
        """DEFENSIVE level: directional strategies stop and close; hedged carry keeps earning."""
        directional = [n for n in self.strategies if n is not StrategyName.FUNDING]
        if active:
            for n in directional:
                if n.value not in self.state.paused_strategies:
                    self.state.paused_strategies.add(n.value)
                    self._defensive_paused.add(n.value)
            mm = self.strategies.get(StrategyName.MM)
            if isinstance(mm, ToxicAwareMarketMakerStrategy):
                await mm.stop_all()
            for c in await self.store.open_cycles():
                if c.strategy in {n.value for n in directional}:
                    try:
                        await self.executor.force_close(c, f"defensive: {why}")
                    except Exception as e:
                        log.error("defensive_close_failed", cycle_id=c.cycle_id, error=repr(e))
        else:
            self.state.paused_strategies -= self._defensive_paused
            self._defensive_paused.clear()

    # ================================================================== lifecycle
    async def start(self) -> None:
        self.started_ms = now_ms()
        await self._build()
        await self.refresh_instruments()
        await self.refresh_fees()
        self.timesync = TimeSync(self.gw.server_time_ms, self.s.time_sync_s, self.latency)
        self.timesync.on_drift(lambda d: check_drift(self.cb, d, self.s.cb_max_drift_ms))
        await self.timesync.sample()
        check_drift(self.cb, self.timesync.drift_ms, self.s.cb_max_drift_ms)
        await self.refresh_tickers()

        for cat in (Category.SPOT, Category.LINEAR):
            ws = WsConnection(PUBLIC_URLS[(self.s.testnet, cat.value)], f"bybit-{cat.value}",
                              lambda m, c=cat: self._on_public(c, m),
                              on_disconnect=lambda c=cat: self.books.on_disconnect(c.value), ping_s=20, stale_s=30)
            self._public[cat] = ws
            self._streams.append(ws)
        if self.has_keys:
            self._streams.extend(self.gw.build_streams())
        for ws in self._streams:
            self._spawn(ws.run(), ws.name)

        loaded = await self.models.load_active()
        if self.has_keys:
            await self.watchdog.load()
            await self.watchdog.check_once()
        await self.refresh_account()

        if self.mode is Mode.TRADE:
            await self._wait_private()
            open_cycles = await self.store.open_cycles()
            for c in open_cycles:
                for leg in c.legs:
                    self.want_book(leg.category, leg.symbol)
            await self._wait_books([(lg.category, lg.symbol) for c in open_cycles for lg in c.legs], 15.0)
            recovered = await Recovery(self.executor, self.store).run()
            if recovered:
                await self.alert("warning", "Recovered open cycles after restart",
                                 {"cycles": [f"{cid}:{st}" for cid, st in recovered]})

        loops: list[tuple[str, Callable[[], Coroutine[Any, Any, None]]]] = [
            ("timesync", self.timesync.run),
            ("tickers", lambda: self._every(5.0, self.refresh_tickers)),
            ("instruments", lambda: self._every(3600.0, self.refresh_instruments)),
            ("fees", lambda: self._every(6 * 3600.0, self.refresh_fees)),
            ("account", lambda: self._every(2.0, self.refresh_account)),
            ("latency", lambda: self._every(5.0, self._check_latency)),
            ("regime", lambda: self._every(300.0, self.refresh_regime, initial=True)),
            ("history", lambda: self._every(3600.0, self.refresh_history, initial=True)),
            ("outcomes", lambda: self._every(60.0, self.record_outcomes, initial=True)),
            ("collector", self.collector.run),
            ("trainer", self._trainer_loop),
            ("strategies", self._strategy_loop),
        ]
        if self.has_keys:
            loops += [("watchdog", self.watchdog.run), ("funding", lambda: self._every(300.0, self.record_funding,
                                                                                       initial=True))]
        if self.mode is Mode.TRADE:
            loops += [("reconciliation", self.recon.run), ("killfile", lambda: self._every(1.0, self._kill_file))]
        for name, fn in loops:
            self._spawn(fn(), name)
        self.ready.set()
        await self.alert("info", f"Engine started ({self.mode.value}, {'testnet' if self.s.testnet else 'mainnet'})",
                         {"strategies": [x.value for x in self.strategies], "models": loaded or ["heuristic"],
                          "locked": self.state.locked, "equity": str(self.ctx.equity)})

    async def _wait_private(self, timeout: float = 15.0) -> None:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if self.gw.private_authed:
                return
            await asyncio.sleep(0.1)
        raise RuntimeError("private stream did not authenticate; refusing to trade without fills/positions feed")

    async def _wait_books(self, keys: list[tuple[Category, str]], timeout: float) -> None:
        deadline = time.monotonic() + timeout
        while keys and time.monotonic() < deadline:
            if all(self.books.is_tradeable(c.value, s) for c, s in keys):
                return
            await asyncio.sleep(0.1)

    def _spawn(self, coro: Awaitable[Any], name: str) -> None:
        t = asyncio.ensure_future(self._supervise(coro, name))
        self._tasks.append(t)

    async def _supervise(self, coro: Awaitable[Any], name: str) -> None:
        try:
            await coro
        except asyncio.CancelledError:
            raise
        except Exception as e:
            self.last_error = f"{name}: {e!r}"
            log.error("task_crashed", task=name, error=repr(e))
            await self.alert("critical", f"Engine task '{name}' crashed", {"error": repr(e)})
            if name in ("watchdog", "reconciliation", "strategies"):
                # a dead safety loop is not survivable: stop opening risk until an operator intervenes
                from .risk.killswitch import lock_system
                await lock_system(self.store, self.state, f"task {name} crashed: {e!r}")

    async def _every(self, interval_s: float, fn: Callable[[], Awaitable[Any]], initial: bool = True) -> None:
        if not initial:
            await asyncio.sleep(interval_s)
        while True:
            try:
                await fn()
            except asyncio.CancelledError:
                raise
            except Exception as e:
                log.warning("periodic_failed", fn=getattr(fn, "__name__", str(fn)), error=repr(e))
            await asyncio.sleep(interval_s)

    async def stop(self) -> None:
        if self.stopping:
            return
        self.stopping = True
        mm = self.strategies.get(StrategyName.MM) if hasattr(self, "strategies") else None
        if isinstance(mm, ToxicAwareMarketMakerStrategy):
            with contextlib.suppress(Exception):
                await asyncio.wait_for(mm.stop_all(), 10)
        if self.mode is Mode.TRADE and hasattr(self, "gw"):
            # no resting order outlives the process; hedged positions stay (delta-neutral) and resume on restart
            for cat in (Category.LINEAR, Category.SPOT):
                with contextlib.suppress(Exception):
                    await self.gw.cancel_all(cat)
        for t in self._tasks:
            t.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)
        for ws in self._streams:
            with contextlib.suppress(Exception):
                ws.stop()
        if hasattr(self, "collector"):
            with contextlib.suppress(Exception):
                await self.collector.flush()
        if hasattr(self, "books"):
            await self.books.close()
        if hasattr(self, "rest"):
            await self.rest.close()
        if hasattr(self, "store"):
            await self.store.close()
        await self.alerts.close()

    # ================================================================== risk helpers
    async def _check_latency(self) -> None:
        p95 = self.latency.p95
        blocked = math.isfinite(p95) and p95 > self.s.cb_max_ping_ms
        if blocked != self._latency_blocked:
            self._latency_blocked = blocked
            await self.alert("warning" if blocked else "info",
                             "Latency-critical strategies paused" if blocked else "Latency back to normal",
                             {"p95_ms": round(p95, 1), "limit_ms": self.s.cb_max_ping_ms})

    async def _kill_file(self) -> None:
        f = self.s.kill_file
        if f.exists():
            reason = f.read_text(encoding="utf-8").strip() or "kill file"
            f.unlink(missing_ok=True)
            await self.kill_now(reason)

    async def kill_now(self, reason: str) -> KillReport:
        mm = self.strategies.get(StrategyName.MM)
        if isinstance(mm, ToxicAwareMarketMakerStrategy):
            await mm.stop_all()
        return await self.kill.trigger(reason)

    async def unlock(self, operator: str) -> None:
        await unlock_system(self.store, self.state, operator)
        self.state.killing = False
        if self.has_keys:
            # the stop is over: measure future drawdown from where the account stands now
            await self.watchdog.rebase(f"unlock by {operator}")
        await self.alert("warning", "SYSTEM_LOCKED cleared", {"by": operator})

    async def rebase(self, operator: str) -> None:
        """Operator: reset the high-water mark (e.g. after a withdrawal from the sub-account)."""
        if self.has_keys:
            await self.watchdog.rebase(f"rebase by {operator}")

    # ================================================================== learning loops
    async def refresh_regime(self) -> None:
        k1 = await self.gw.klines(Category.LINEAR, "BTCUSDT", "60", 720)
        k5 = await self.gw.klines(Category.LINEAR, "BTCUSDT", "5", 13)
        oi = {sym: await self.gw.open_interest(sym, "5min", 13) for sym in ("BTCUSDT", "ETHUSDT")}
        funding = []
        for (cat, sym), t in self.ctx.tickers.items():
            inst = self.registry.maybe(Category.LINEAR, sym) if cat is Category.LINEAR else None
            if inst is not None and inst.funding_interval_min > 0 and t.turnover_24h >= Decimal(
                    str(self.s.min_24h_turnover_usdt)):
                funding.append((float(t.funding_rate), inst.funding_interval_min / 60))
        before = self.regime.current
        after = self.regime.update(regime_inputs(k1, k5, oi, funding))
        self.allocation = self.allocator.allocate(after)
        if after is not before:
            await self.alert("critical" if after is Regime.LIQUIDATION_CASCADE else "info",
                             f"Regime: {before.value} → {after.value}",
                             {"weights": {k.value: round(v, 3) for k, v in self.allocation.weights.items()},
                              "scale": self.allocation.scale})

    def _history_universe(self, limit: int = 40) -> dict[str, float]:
        pairs = self.registry.carry_pairs()
        ranked = sorted(pairs, key=lambda cp: float(getattr(self.ctx.ticker(Category.LINEAR, cp.perp.symbol),
                                                            "turnover_24h", 0) or 0), reverse=True)
        out = {cp.perp.symbol: cp.perp.funding_interval_min / 60 for cp in ranked[:limit]}
        for c_sym in ("BTCUSDT", "ETHUSDT"):
            inst = self.registry.maybe(Category.LINEAR, c_sym)
            if inst is not None:
                out.setdefault(c_sym, inst.funding_interval_min / 60 or 8.0)
        return out

    async def refresh_history(self) -> None:
        try:
            await self.history.refresh(self.gw, self._history_universe())
        finally:
            self.history_ready.set()          # the trainer waits for the first backfill, successful or not
        await self.models.check_live()

    async def _trainer_loop(self) -> None:
        """Training only starts once market history has been backfilled (a cold start has nothing to learn)."""
        await self.history_ready.wait()
        await self.trainer.run(self._on_trained)

    async def record_outcomes(self) -> None:
        mark = int(await self.store.get_state(OUTCOME_WATERMARK, 0) or 0)
        newest = mark
        for c in sorted(await self.store.recent_closed(500), key=lambda x: x.closed_ms):
            if c.closed_ms <= mark:
                continue
            bps = cycle_outcome_bps(c, await self.store.funding_total(c.cycle_id))
            if bps is not None:
                regime = await self.store.get_state(f"regime:{c.cycle_id}", self.regime.current.value)
                await self.store.strategy_outcome(c.strategy, str(regime), bps)
            newest = max(newest, c.closed_ms)
        if newest > mark:
            await self.store.set_state(OUTCOME_WATERMARK, newest)
        now = now_ms()
        self.allocator.fit(await self.store.strategy_outcomes(now - 120 * 86_400_000), now)
        self.allocation = self.allocator.allocate(self.regime.current)

    async def record_funding(self) -> None:
        now = self._server_ms()
        since = int(await self.store.get_state(FUNDING_WATERMARK, 0) or 0) or now - 86_400_000
        rows = await self.gw.funding_settlements(since + 1, now)
        if not rows:
            return
        open_cycles = await self.store.open_cycles()
        recent = await self.store.recent_closed(200)
        newest = since
        for r in rows:
            sym, ts = r.get("symbol", ""), int(r.get("transactionTime") or 0)
            amount = Decimal(str(r.get("funding") or "0"))
            rate = Decimal(str(r.get("feeRate") or "0"))
            holders: list[tuple[Cycle, Decimal]] = []
            for c in [*open_cycles, *[x for x in recent if x.closed_ms >= ts]]:
                if c.opened_ms > ts:
                    continue
                for lg in c.legs:
                    if lg.category is Category.LINEAR and lg.symbol == sym:
                        held = lg.filled_qty - lg.exit_filled_qty if c.closed_ms == 0 else lg.filled_qty
                        if held > 0:
                            holders.append((c, held))
            total = sum((q for _, q in holders), ZERO)
            for c, q in holders:
                await self.store.funding_payment(c.cycle_id, sym, rate, q, amount * q / total, ts)
            newest = max(newest, ts)
        await self.store.set_state(FUNDING_WATERMARK, newest)

    async def _on_trained(self, results: list[TrainOutcome]) -> None:
        self.train_results = results
        if all(r.status == "skipped" for r in results):
            log.info("retrain_skipped", reasons={r.model: r.reason for r in results})
            return                            # not enough data yet: nothing to report
        changed = [r for r in results if r.status in ("promoted", "rolled_back")]
        await self.alert("warning" if any(r.status == "rolled_back" for r in changed) else "info",
                         "Daily retrain finished",
                         {r.model: f"{r.status}: {r.reason}" for r in results})

    # ================================================================== strategy loop
    def _exposure(self, cycles: list[Cycle]) -> dict[str, Decimal]:
        base_of = self.registry.base_of()
        out: dict[str, Decimal] = {}
        for c in cycles:
            per_coin: dict[str, Decimal] = {}
            for lg in c.legs:
                coin = base_of.get(lg.symbol, lg.symbol)
                n = (lg.filled_qty - lg.exit_filled_qty) * lg.avg_price
                per_coin[coin] = max(per_coin.get(coin, ZERO), n)
            for coin, n in per_coin.items():
                out[coin] = out.get(coin, ZERO) + n
        return out

    async def _strategy_loop(self) -> None:
        while True:
            started = time.monotonic()
            try:
                await self.step()
            except asyncio.CancelledError:
                raise
            except Exception as e:
                self.last_error = f"strategy step: {e!r}"
                log.error("strategy_step_failed", error=repr(e))
            await asyncio.sleep(max(0.2, self.scan_interval - (time.monotonic() - started)))

    async def step(self) -> list[AlphaOpportunity]:
        if not self.ctx.tickers or len(self.registry) == 0 or self.state.killing:
            return []
        alloc = self.allocation or self.allocator.allocate(self.regime.current)
        budgets = alloc.budgets(self.ctx.deployable)
        cycles = await self.store.open_cycles()
        by_strat: dict[str, list[Cycle]] = {}
        for c in cycles:
            by_strat.setdefault(c.strategy, []).append(c)
        exposure = self._exposure(cycles)
        candidates: list[AlphaOpportunity] = []
        left: dict[StrategyName, Decimal] = {}
        for name, strat in self.strategies.items():
            used = sum((cycle_notional(c) for c in by_strat.get(name.value, [])), ZERO)
            left[name] = max(budgets.get(name, ZERO) - used, ZERO)
            paused = name.value in self.state.paused_strategies or (name in LATENCY_CRITICAL and self._latency_blocked)
            try:
                opps = [] if paused else await strat.scan(left[name], exposure)
                if self.mode is Mode.TRADE:
                    await strat.manage(by_strat.get(name.value, []), opps)
            except Exception as e:
                log.error("strategy_failed", strategy=name.value, error=repr(e))
                continue
            candidates.extend(opps)
        self.last_opportunities = [
            {"strategy": o.strategy.value, "key": o.key, "net_ev_bps": round(o.ev.net_ev_bps, 2),
             "notional": str(o.notional_usdt), "score": round(o.score, 2)}
            for o in sorted(candidates, key=lambda o: o.score, reverse=True)[:10]]
        if self.mode is Mode.OBSERVE:
            if candidates and time.monotonic() - self._last_observe_log > 60:
                self._last_observe_log = time.monotonic()
                log.info("observe_opportunities", top=self.last_opportunities[:5])
            return candidates
        if not self.state.allows(Purpose.ENTRY) or not self.cb.allows_new_risk():
            return candidates
        busy = {coin for coin, n in exposure.items() if n > 0}
        opened = 0
        for opp in sorted(candidates, key=lambda o: o.score, reverse=True):
            if opened >= 2 or opp.coins & busy or opp.notional_usdt > left.get(opp.strategy, ZERO):
                continue
            if any(not self.cb.allows_new_risk(i.symbol) for i in opp.instruments):
                continue
            strat = self.strategies[opp.strategy]
            try:
                cycle = await strat.execute(opp)
            except Exception as e:
                log.error("execute_failed", strategy=opp.strategy.value, key=opp.key, error=repr(e))
                await self.alert("warning", f"Execution failed: {opp.strategy.value} {opp.key}", {"error": repr(e)})
                continue
            if cycle is not None:
                await self.store.set_state(f"regime:{cycle.cycle_id}", self.regime.current.value)
                left[opp.strategy] -= opp.notional_usdt
                busy |= opp.coins
                opened += 1
        return candidates

    # ================================================================== status
    async def status(self) -> dict[str, Any]:
        cycles = await self.store.open_cycles()
        alloc = self.allocation
        return {
            "mode": self.mode.value, "network": "testnet" if self.s.testnet else "mainnet",
            "uptime_s": (now_ms() - self.started_ms) // 1000 if self.started_ms else 0,
            "locked": self.state.locked, "lock_reason": self.state.lock_reason, "killing": self.state.killing,
            "equity": str(self.ctx.equity), "deployable": str(self.ctx.deployable),
            "risk_level": self.watchdog.level.name if self.has_keys else None,
            "high_water_mark": str(self.watchdog.hwm) if self.has_keys else None,
            "drawdown_pct": round(float(self.watchdog.drawdown) * 100, 3) if self.has_keys else None,
            "probation": sorted(s.value for s in self.allocator.capped(self.regime.current)),
            "regime": self.regime.current.value,
            "weights": {k.value: round(v, 3) for k, v in alloc.weights.items()} if alloc else {},
            "open_cycles": [{"id": c.cycle_id, "strategy": c.strategy, "state": c.state.value,
                             "notional": str(cycle_notional(c))} for c in cycles],
            "breakers": [f"{t.name}@{t.scope}: {t.detail}" for t in self.cb.active],
            "latency_p95_ms": None if math.isnan(self.latency.p95) else round(self.latency.p95, 1),
            "clock_drift_ms": round(self.timesync.drift_ms, 1) if self.timesync else None,
            "models": {n: v for n, (_, v) in self.models.models.items()},
            "opportunities": self.last_opportunities[:5],
            "last_error": self.last_error,
        }


async def run_engine(settings: Settings, mode: Mode, stop: asyncio.Event | None = None,
                     alerts: AlertDispatcher | None = None) -> None:
    eng = Engine(settings, mode, alerts)
    stop = stop or asyncio.Event()
    try:
        await eng.start()
        await stop.wait()
    finally:
        await eng.stop()
