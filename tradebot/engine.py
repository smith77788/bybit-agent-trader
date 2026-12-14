"""Оркестратор: прогоняет агентов, проверяет риск, ставит ордера, сопровождает позиции."""
from __future__ import annotations

import asyncio
import logging
import time
import uuid
from dataclasses import dataclass

from . import agents
from .config import Settings
from .exchange import BybitExchange, ExchangeError, PaperExchange
from .journal import Journal
from .risk import OrderPlan, RiskManager
from .vault import Vault

log = logging.getLogger(__name__)
INTERVAL_MIN = {"1": 1, "3": 3, "5": 5, "15": 15, "30": 30, "60": 60, "120": 120, "240": 240, "360": 360,
                "720": 720, "D": 1440}


@dataclass
class Analysis:
    symbol: str
    regime: agents.RegimeReport
    snapshot: agents.Snapshot
    signal: agents.Signal | None
    note: str
    committee: agents.CommitteeResult | None = None
    plan: OrderPlan | None = None
    rejects: list[str] | None = None
    price_now: float = 0.0


class Engine:
    def __init__(self, s: Settings, ex=None):
        self.s = s
        self.history_lock = asyncio.Lock()
        self.agent_events = {}
        self._started_ms = int(time.time() * 1000)
        s.data_dir.mkdir(parents=True, exist_ok=True)
        self.j = Journal(s.data_dir / "journal.sqlite")
        self.risk = RiskManager(s, self.j)
        self.vault = Vault(self.j)
        self.closed_events: list[dict] = []
        self.on_exchange = None   # хук: биржа заменена (новые ключи) — market_api переподключает WebSocket
        if not (s.bybit_key and s.bybit_secret) and self.vault.enabled:
            s.bybit_key = self.vault.get("bybit_key") or ""
            s.bybit_secret = self.vault.get("bybit_secret") or ""
        if ex is not None:
            self.ex = ex
        elif s.mode == "paper":
            self.ex = PaperExchange(BybitExchange(testnet=False), s.data_dir / "paper.json",
                                    s.paper_start_equity, s.fee_bps)
        else:
            self.ex = BybitExchange(s.bybit_key, s.bybit_secret, testnet=(s.mode == "testnet"))

    @staticmethod
    def check_key_info(info: dict) -> list[str]:
        """Ошибки ключа (пусто = ключ годится). Право вывода и read-only запрещены."""
        perms = info.get("permissions", {}) or {}
        flat = " ".join(f"{k}:{','.join(v)}" for k, v in perms.items())
        errs = []
        if "withdraw" in flat.lower():
            errs.append("у ключа есть право ВЫВОДА средств: создайте ключ без Withdraw")
        if str(info.get("readOnly")) == "1":
            errs.append("ключ только для чтения: торговать им нельзя")
        return errs

    def set_keys(self, key: str, secret: str) -> list[str]:
        """Проверить и сохранить ключи Bybit (шифрованно), переключить биржу без перезапуска."""
        if self.s.mode == "paper":
            return ["режим paper: ключи не нужны (TRADING_MODE=live для реальной торговли)"]
        if not self.vault.enabled:
            return ["не задан VAULT_KEY: сохранить ключи в базе нельзя, задайте их переменными окружения"]
        ex = BybitExchange(key, secret, testnet=(self.s.mode == "testnet"))
        errs = self.check_key_info(ex.key_permissions())
        if errs:
            return errs
        self.vault.put("bybit_key", key)
        self.vault.put("bybit_secret", secret)
        self.s.bybit_key, self.s.bybit_secret = key, secret
        self.ex = ex
        self.j.log("keys_updated")
        if self.on_exchange:
            self.on_exchange(ex)
        return []

    # ---------- проверки при запуске
    def preflight(self) -> list[str]:
        """Возвращает предупреждения. Бросает SystemExit, если запускать опасно."""
        warn = []
        if not self.s.telegram_token:
            raise SystemExit("Нет TELEGRAM_BOT_TOKEN в .env")
        if not self.s.allowed_user_ids:
            warn.append("TELEGRAM_ALLOWED_USER_IDS пуст: бот ответит только вашим id на /start, команды отключены.")
        if self.s.mode == "paper":
            return warn
        if self.s.is_live and not self.s.live_confirm:
            raise SystemExit("TRADING_MODE=live, но LIVE_TRADING_CONFIRM не равен I_ACCEPT_REAL_MONEY_RISK. "
                             "Реальная торговля не включена.")
        if not (self.s.bybit_key and self.s.bybit_secret):
            warn.append("Нет ключей Bybit: задайте BYBIT_API_KEY/SECRET или введите их в Mini App (Настройки).")
            return warn
        info = self.ex.key_permissions()
        errs = self.check_key_info(info)
        if errs:
            raise SystemExit("Ключ Bybit отклонён: " + "; ".join(errs))
        if not info.get("ips") or info.get("ips") == ["*"]:
            warn.append("API-ключ не привязан к IP. Рекомендуется ограничить ключ IP-адресом сервера.")
        return warn

    # ---------- данные
    def closed_candles(self, symbol: str, limit: int = 400):
        c = self.ex.candles(symbol, self.s.interval, limit + 1)
        step = INTERVAL_MIN.get(self.s.interval, 60) * 60_000
        now = int(time.time() * 1000)
        if c and c[-1].ts + step > now:      # последняя свеча ещё не закрыта
            c = c[:-1]
        age_min = (now - (c[-1].ts + step)) / 60_000 if c else 1e9
        return c, age_min

    # ---------- конвейер агентов по одному символу
    def record_agent(self, name: str, status: str):
        # Последнее наблюдение в этом процессе. Без запросов к провайдеру при чтении.
        self.agent_events[name] = {"time": int(time.time()), "status": status}

    def record_committee(self, result):
        if result.by_llm:
            self.record_agent("committee", result.verdict if result.received_verdict else "без вердикта")

    def analyze(self, symbol: str, with_committee: bool = True) -> Analysis:
        candles, age = self.closed_candles(symbol)
        if len(candles) < 250:
            raise ExchangeError(f"{symbol}: мало истории ({len(candles)} свечей)")
        reg = agents.detect_regime(candles)
        sig, note, snap = agents.strategist(symbol, candles, reg.regime)
        self.record_agent("analysis", symbol)
        a = Analysis(symbol, reg, snap, sig, note)
        if not sig:
            self.j.log("analysis", symbol, regime=reg.regime, note=note)
            return a
        funding = self.ex.funding_rate(symbol)
        a.committee = (agents.committee(sig, snap, reg, funding, self.s.anthropic_enabled, self.s.claude_model,
                                        self.s.claude_effort) if with_committee else
                       agents.CommitteeResult("GO", 1.0, "без комитета"))
        self.record_committee(a.committee)
        a.price_now = self.ex.last_price(symbol)
        equity = self.ex.equity()
        self.risk.update_equity(equity)
        a.plan, a.rejects = self.risk.plan(sig, equity, self.ex.instrument(symbol), self.ex.positions(),
                                           a.committee.size_mult, a.price_now, age)
        self.j.log("analysis", symbol, regime=reg.regime, note=note, side=sig.side, entry=sig.entry, stop=sig.stop,
                   verdict=a.committee.verdict, rejects=a.rejects, plan=a.plan.__dict__ if a.plan else None)
        return a

    def execute(self, symbol: str) -> tuple[OrderPlan | None, list[str]]:
        """Исполнить: заново прогоняет анализ и ВСЕ проверки риска на свежих данных, затем ставит ордер."""
        a = self.analyze(symbol)
        if not a.plan:
            return None, a.rejects or [a.note]
        p = a.plan
        self.ex.ensure_leverage(symbol, max(1, int(self.s.risk.max_leverage + 0.999)))
        link = f"tb-{uuid.uuid4().hex[:16]}"
        res = self.ex.market_order(symbol, p.side, p.qty, p.stop, p.t2, link)
        self.j.log("order", symbol, mode=self.s.mode, link=link, plan=p.__dict__, result=res)
        self.j.set(f"t1:{symbol}", {"t1": p.t1, "entry": p.entry, "side": p.side, "moved": False})
        return p, []

    # ---------- сопровождение (раз в минуту)
    def manage(self) -> list[str]:
        msgs = []
        if isinstance(self.ex, PaperExchange):
            self.ex.check_exits()          # виртуальные стопы/тейки; закрытия попадут в closed_pnl ниже
        seen = dict.fromkeys(self.j.get("seen_closed", []))
        first = not self.j.get("closed_init")
        for e in reversed(self.ex.closed_pnl(20)):
            oid = e.get("orderId") or f"{e.get('symbol')}-{e.get('updatedTime')}"
            if oid in seen:
                continue
            seen[oid] = None
            # До первого минутного опроса уже могла закрыться новая позиция.
            if first and int(e.get("updatedTime") or 0) < self._started_ms:
                continue
            pnl = float(e.get("closedPnl", 0))
            why = {"stop": " по стопу", "take_profit": " по тейку"}.get(e.get("reason", ""), "")
            msgs.append(f"📕 {e['symbol']}: позиция закрыта{why}, PnL {pnl:+.2f} USDT")
            self.closed_events.append(e)
            self.j.log("closed", **e)
            if (m := self.risk.record_closed(pnl)):
                msgs.append("⏸ " + m)
        self.j.set("seen_closed", list(seen)[-300:])
        self.j.set("closed_init", True)
        # перенос стопа в безубыток после первой цели
        for p in self.ex.positions():
            meta = self.j.get(f"t1:{p.symbol}")
            if not meta or meta.get("moved"):
                continue
            px = self.ex.last_price(p.symbol)
            hit = px >= meta["t1"] if p.side == "Buy" else px <= meta["t1"]
            if hit:
                be = self.ex.instrument(p.symbol).round_price(p.entry)
                self.ex.move_stop(p.symbol, be)
                meta["moved"] = True
                self.j.set(f"t1:{p.symbol}", meta)
                msgs.append(f"🎯 {p.symbol}: первая цель достигнута, стоп перенесён в безубыток ({be}).")
        eq = self.ex.equity()
        msgs += self.risk.update_equity(eq)
        hist = self.j.get("equity_hist", []) or []
        if not hist or time.time() - hist[-1][0] >= 3600:
            hist.append([time.time(), eq])
            self.j.set("equity_hist", hist[-1500:])
        if self.risk.halted and self.j.get("brake_actions_done") != self.risk.halted:
            self.ex.cancel_all()   # отменяем заявки, стопы позиций остаются на бирже
            self.j.set("brake_actions_done", self.risk.halted)
        return msgs

    def kill(self) -> list[str]:
        self.risk.halt("аварийная остановка /kill")
        self.ex.cancel_all()
        closed = self.ex.close_all()
        self.j.log("kill", closed=closed)
        return closed
