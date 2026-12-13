"""Журнал сделок и честная статистика — только по фактам из журнала (SQLite `events`).

Сделка = событие входа (`order`) + событие закрытия (`closed`) по тому же символу.
Ничего не досчитываем и не приукрашиваем:
  * P&L — ровно `closedPnl` закрытия (в paper это уже за вычетом комиссий входа и выхода);
  * R = P&L / начальный риск, начальный риск = объём × |цена входа − первоначальный стоп|
    (без комиссий). Если стоп входа в журнале не найден — R для сделки не считается
    и в средний R не входит (это видно в отчёте: «R посчитан для N из M»);
  * просадка — по кривой реализованного P&L (закрытые сделки по порядку), без нереализованного.

Модуль подключается из bot.py двумя вызовами: `register_routes(web_app, ENG)` даёт `GET /api/stats`,
`register_bot(app, ENG, guard)` даёт команды `/stats` и `/trades`. webapp.py не трогается.
"""
from __future__ import annotations

import datetime as dt
import html
import json
import math
from dataclasses import asdict, dataclass

ENTRY_KINDS = ("order", "autopilot_order", "analysis")
SOURCE_RU = {"signal": "сигнал бота", "autopilot": "автотрейд", "agent": "агент", "manual_demo": "вручную",
             "unknown": "не найден"}
EXIT_RU = {"stop": "стоп-лосс", "take_profit": "тейк-профит", "manual": "закрыта вручную", "": "биржа"}
# Запас по времени между фактическим входом на бирже и записью события `order`.
ENTRY_SLACK_SEC = 120


@dataclass
class Trade:
    id: int                  # id события закрытия в журнале
    symbol: str
    side: str                # Buy = лонг, Sell = шорт (сторона позиции)
    qty: float
    entry: float
    exit: float
    pnl: float               # closedPnl как есть
    opened: float | None     # unix-секунды
    closed: float
    exit_reason: str         # stop / take_profit / manual / "" (неизвестно, live-биржа)
    source: str              # signal / autopilot / agent / manual_demo / unknown
    reason: str              # причина входа из журнала (если записана)
    stop: float | None       # первоначальный стоп при входе
    target: float | None     # цель (тейк) при входе
    risk_usdt: float | None  # объём × |вход − стоп|
    r: float | None          # pnl / risk_usdt
    mission: int | None = None

    @property
    def result(self) -> str:
        return "win" if self.pnl > 0 else "loss" if self.pnl < 0 else "flat"


def _f(x) -> float | None:
    try:
        v = float(x)
    except (TypeError, ValueError):
        return None
    return v if math.isfinite(v) else None


def _entry_from_order(ts: float, sym: str, d: dict) -> dict:
    """Нормализовать разные формы события `order` (сигнал бота, агент, ручной демо-ордер)."""
    plan = d.get("plan") or {}
    result = d.get("result") or {}
    source = d.get("source") or ("signal" if plan else "unknown")
    side = d.get("side") or plan.get("side")
    price = _f(result.get("avgPrice")) or _f(d.get("price")) or _f(plan.get("entry"))
    return {"ts": ts, "symbol": sym, "source": source, "side": side,
            "qty": _f(d.get("qty")) or _f(plan.get("qty")), "price": price,
            "stop": _f(d.get("stop")) or _f(plan.get("stop")),
            "target": _f(d.get("tp")) or _f(plan.get("t2")),
            "reason": str(d.get("reason") or ""), "mission": d.get("mission")}


def build_trades(rows) -> list[Trade]:
    """rows: (id, ts, kind, symbol, data) по возрастанию id. Возвращает закрытые сделки по порядку."""
    pending: dict[str, list[dict]] = {}
    last_analysis: dict[str, tuple[float, str]] = {}
    trades: list[Trade] = []
    for eid, ts, kind, sym, data in rows:
        if kind == "analysis":           # разбираем лениво: анализов много, нужны только перед входом
            last_analysis[sym] = (ts, data)
            continue
        try:
            d = json.loads(data) if data else {}
        except ValueError:
            continue
        if kind == "order":
            e = _entry_from_order(ts, sym, d)
            if e["source"] == "signal" and sym in last_analysis and ts - last_analysis[sym][0] < 300:
                try:
                    a = json.loads(last_analysis[sym][1] or "{}")
                except ValueError:
                    a = {}
                e["reason"] = e["reason"] or " · ".join(x for x in (a.get("regime"), a.get("note")) if x)
            pending.setdefault(sym, []).append(e)
        elif kind == "autopilot_order":
            # Автотрейд исполняет через сигнал бота и пишет своё событие сразу после `order`.
            for e in reversed(pending.get(sym, [])):
                if e["source"] == "signal" and ts - e["ts"] < 60:
                    e["source"] = "autopilot"
                    break
        elif kind == "closed":
            pnl = _f(d.get("closedPnl"))
            if pnl is None:
                continue
            closed = (_f(d.get("updatedTime")) or ts * 1000) / 1000
            created = _f(d.get("createdTime"))
            created = created / 1000 if created else None
            # Вход — последний ордер по символу не позже начала позиции (или закрытия).
            limit = (created if created else closed) + ENTRY_SLACK_SEC
            cands = [e for e in pending.get(sym, []) if e["ts"] <= limit]
            entry = cands[-1] if cands else None
            if entry:
                # Всё, что было до совпавшего входа, уже не откроется: убираем, чтобы не спарить позже.
                pending[sym] = [e for e in pending[sym] if e["ts"] > entry["ts"]]
            px_in = _f(d.get("avgEntryPrice")) or _f(d.get("entry")) or (entry or {}).get("price")
            px_out = _f(d.get("avgExitPrice")) or _f(d.get("exit"))
            qty = _f(d.get("qty")) or _f(d.get("closedSize")) or (entry or {}).get("qty") or 0.0
            if entry and entry.get("side"):
                side = entry["side"]
            elif "entry" in d:                       # paper: сторона позиции
                side = d.get("side") or ""
            else:                                    # Bybit closed-pnl: сторона закрывающего ордера
                side = {"Buy": "Sell", "Sell": "Buy"}.get(d.get("side"), "")
            stop = (entry or {}).get("stop")
            risk = qty * abs(px_in - stop) if (stop and px_in and qty) else None
            r = pnl / risk if risk and risk > 0 else None
            trades.append(Trade(
                id=eid, symbol=sym, side=side, qty=qty, entry=px_in or 0.0, exit=px_out or 0.0, pnl=pnl,
                opened=created or (entry or {}).get("ts"), closed=closed, exit_reason=str(d.get("reason") or ""),
                source=(entry or {}).get("source", "unknown"), reason=(entry or {}).get("reason", ""),
                stop=stop, target=(entry or {}).get("target"),
                risk_usdt=round(risk, 8) if risk else None, r=round(r, 4) if r is not None else None,
                mission=(entry or {}).get("mission")))
    return trades


def load_trades(journal, since: float = 0) -> list[Trade]:
    with journal.lock:
        rows = journal.db.execute(
            "select id,ts,kind,symbol,data from events where kind in (?,?,?,?) order by id",
            (*ENTRY_KINDS, "closed")).fetchall()
    trades = build_trades(rows)
    return [t for t in trades if t.closed >= since] if since else trades


def _day(ts: float) -> str:
    return dt.datetime.fromtimestamp(ts, dt.timezone.utc).strftime("%Y-%m-%d")


def _week(ts: float) -> str:
    y, w, _ = dt.datetime.fromtimestamp(ts, dt.timezone.utc).isocalendar()
    return f"{y}-W{w:02d}"


def _r2(x):
    return None if x is None else round(x, 4)


def compute_stats(trades: list[Trade], base_equity: float | None = None) -> dict:
    """Сводка по списку закрытых сделок (в порядке закрытия).

    base_equity — капитал до первой сделки периода; нужен только для просадки в %.
    """
    n = len(trades)
    wins = [t for t in trades if t.pnl > 0]
    losses = [t for t in trades if t.pnl < 0]
    gross_p = sum(t.pnl for t in wins)
    gross_l = sum(t.pnl for t in losses)
    net = sum(t.pnl for t in trades)
    rs = [t.r for t in trades if t.r is not None]

    cum = peak = 0.0
    dd = dd_pct = 0.0
    for t in trades:
        cum += t.pnl
        peak = max(peak, cum)
        dd = max(dd, peak - cum)
        if base_equity and base_equity + peak > 0:
            dd_pct = max(dd_pct, (peak - cum) / (base_equity + peak) * 100)

    streak_w = streak_l = best_w = best_l = 0
    for t in trades:
        streak_w = streak_w + 1 if t.pnl > 0 else 0
        streak_l = streak_l + 1 if t.pnl < 0 else 0
        best_w, best_l = max(best_w, streak_w), max(best_l, streak_l)

    def group(key):
        out: dict[str, dict] = {}
        for t in trades:
            g = out.setdefault(key(t), {"trades": 0, "wins": 0, "losses": 0, "pnl": 0.0})
            g["trades"] += 1
            g["wins"] += t.pnl > 0
            g["losses"] += t.pnl < 0
            g["pnl"] += t.pnl
        return [{"period" if key in (_dk, _wk) else "source": k, **v, "pnl": round(v["pnl"], 4)}
                for k, v in sorted(out.items(), reverse=key in (_dk, _wk))]

    _dk = lambda t: _day(t.closed)    # noqa: E731
    _wk = lambda t: _week(t.closed)   # noqa: E731
    best = max(trades, key=lambda t: t.pnl) if trades else None
    worst = min(trades, key=lambda t: t.pnl) if trades else None
    return {
        "trades": n, "wins": len(wins), "losses": len(losses), "flat": n - len(wins) - len(losses),
        "winrate_pct": _r2(len(wins) / n * 100) if n else None,
        "net_pnl": round(net, 4), "gross_profit": round(gross_p, 4), "gross_loss": round(gross_l, 4),
        "profit_factor": _r2(gross_p / -gross_l) if gross_l < 0 else None,
        "avg_win": _r2(gross_p / len(wins)) if wins else None,
        "avg_loss": _r2(gross_l / len(losses)) if losses else None,
        "expectancy": _r2(net / n) if n else None,
        "avg_r": _r2(sum(rs) / len(rs)) if rs else None, "r_trades": len(rs),
        "max_dd_usdt": round(dd, 4), "max_dd_pct": _r2(dd_pct) if base_equity else None,
        "max_win_streak": best_w, "max_loss_streak": best_l,
        "best": asdict(best) if best else None, "worst": asdict(worst) if worst else None,
        "first_ts": trades[0].closed if trades else None, "last_ts": trades[-1].closed if trades else None,
        "by_day": group(_dk), "by_week": group(_wk), "by_source": group(lambda t: t.source),
    }


def report(engine, days: int | None = None, limit: int = 50) -> dict:
    """Полный отчёт для API/бота. days=None — вся история журнала."""
    import time
    all_trades = load_trades(engine.j)
    since = time.time() - days * 86400 if days else 0
    trades = [t for t in all_trades if t.closed >= since]
    base = None
    try:
        realized_equity = engine.ex.equity() - sum(p.unrealized for p in engine.ex.positions())
        # Капитал до первой сделки периода = текущий реализованный капитал − P&L сделок с начала периода.
        base = realized_equity - sum(t.pnl for t in trades)
    except Exception:
        base = None
    stats = compute_stats(trades, base if base and base > 0 else None)
    return {"days": days, "mode": engine.s.mode, "stats": stats,
            "recent": [asdict(t) for t in reversed(trades[-limit:])],
            "note": "Только закрытые сделки из журнала. P&L — как записала биржа (paper: с комиссиями). "
                    "R = P&L / (объём × |вход − стоп|). Просадка — по реализованному P&L."}


# ------------------------------------------------------------------ текст для Telegram
E = html.escape


def _money(x) -> str:
    return "—" if x is None else f"{x:+.2f}"


def _num(x, nd=2) -> str:
    return "—" if x is None else f"{x:.{nd}f}"


def _px(x) -> str:
    return "—" if not x else f"{x:.6g}"


def stats_text(rep: dict) -> str:
    s = rep["stats"]
    period = f"за {rep['days']} дн." if rep["days"] else "за всё время"
    mode = {"paper": "демо", "testnet": "testnet", "live": "реальный счёт"}.get(rep["mode"], rep["mode"])
    if not s["trades"]:
        return f"<b>Статистика {period}</b> ({mode})\nЗакрытых сделок в журнале нет."
    lines = [
        f"<b>Статистика {period}</b> ({mode})",
        f"Сделок: {s['trades']} · в плюс {s['wins']} · в минус {s['losses']}" + (f" · в ноль {s['flat']}" if s["flat"] else ""),
        f"Winrate: {_num(s['winrate_pct'], 1)}%",
        f"Итог P&L: <b>{_money(s['net_pnl'])} USDT</b> (прибыль {_money(s['gross_profit'])}, убытки {_money(s['gross_loss'])})",
        f"Profit factor: {_num(s['profit_factor'])} · средняя сделка {_money(s['expectancy'])}",
        f"Средний выигрыш {_money(s['avg_win'])} · средний убыток {_money(s['avg_loss'])}",
        f"Средний R: {_num(s['avg_r'])}" + (f" (посчитан для {s['r_trades']} из {s['trades']})" if s["r_trades"] != s["trades"] else ""),
        f"Макс. просадка: {s['max_dd_usdt']:.2f} USDT" + (f" ({s['max_dd_pct']:.2f}%)" if s["max_dd_pct"] is not None else ""),
        f"Серии: побед подряд {s['max_win_streak']}, убытков подряд {s['max_loss_streak']}",
    ]
    if s["by_source"]:
        lines.append("\n<b>По источнику</b>")
        lines += [f"{E(SOURCE_RU.get(g['source'], g['source']))}: {g['trades']} сд., {_money(g['pnl'])}" for g in s["by_source"]]
    lines.append("\n<b>По дням (UTC)</b>")
    lines += [f"{g['period']}: {_money(g['pnl'])} · {g['trades']} сд. ({g['wins']}/{g['losses']})" for g in s["by_day"][:7]]
    lines.append("\n<b>По неделям</b>")
    lines += [f"{g['period']}: {_money(g['pnl'])} · {g['trades']} сд." for g in s["by_week"][:4]]
    lines.append("\n<i>Только закрытые сделки из журнала. Прошлые результаты не гарантируют будущих.</i>")
    return "\n".join(lines)


def trade_line(t: dict) -> str:
    when = dt.datetime.fromtimestamp(t["closed"], dt.timezone.utc).strftime("%m-%d %H:%M")
    side = "LONG" if t["side"] == "Buy" else "SHORT" if t["side"] == "Sell" else "?"
    icon = "🟢" if t["pnl"] > 0 else "🔴" if t["pnl"] < 0 else "⚪"
    r = f" · {t['r']:+.2f}R" if t["r"] is not None else ""
    head = f"{icon} <b>{E(t['symbol'])}</b> {side} {t['qty']:g} · <b>{_money(t['pnl'])}</b>{r}"
    body = (f"{when} UTC · {_px(t['entry'])} → {_px(t['exit'])} · стоп {_px(t['stop'])} · цель {_px(t['target'])}\n"
            f"Выход: {E(EXIT_RU.get(t['exit_reason'], t['exit_reason']))} · источник: "
            f"{E(SOURCE_RU.get(t['source'], t['source']))}")
    if t["reason"]:
        body += f"\nПричина входа: {E(t['reason'][:160])}"
    return f"{head}\n{body}"


def trades_text(rep: dict, n: int = 10) -> str:
    rows = rep["recent"][:n]
    if not rows:
        return "Закрытых сделок в журнале нет."
    return f"<b>Последние {len(rows)} сделок</b>\n\n" + "\n\n".join(trade_line(t) for t in rows)


# ------------------------------------------------------------------ подключение
def _days_arg(raw) -> int | None:
    try:
        d = int(str(raw).strip())
    except (TypeError, ValueError):
        return None
    return d if 0 < d <= 3650 else None


def register_routes(app, engine) -> None:
    """GET /api/stats?days=7&limit=50 — статистика и последние сделки. Проверку подписи делает
    общее middleware webapp.build_app (все пути /api/*)."""
    import asyncio

    from aiohttp import web

    async def handler(request):
        days = _days_arg(request.query.get("days"))
        try:
            limit = max(1, min(200, int(request.query.get("limit", 50))))
        except ValueError:
            limit = 50
        return web.json_response(await asyncio.to_thread(report, engine, days, limit))

    app.router.add_get("/api/stats", handler)


def register_bot(app, get_engine, guard) -> None:
    """/stats [дней] — сводка; /trades [N] — последние сделки с деталями."""
    import asyncio

    from telegram.constants import ParseMode
    from telegram.ext import CommandHandler

    @guard
    async def cmd_stats(u, ctx):
        days = _days_arg(ctx.args[0]) if ctx.args else None
        rep = await asyncio.to_thread(report, get_engine(), days, 1)
        await u.message.reply_text(stats_text(rep)[:4000], parse_mode=ParseMode.HTML)

    @guard
    async def cmd_trades(u, ctx):
        n = _days_arg(ctx.args[0]) if ctx.args else None
        n = min(n or 10, 20)
        rep = await asyncio.to_thread(report, get_engine(), None, n)
        await u.message.reply_text(trades_text(rep, n)[:4000], parse_mode=ParseMode.HTML)

    app.add_handler(CommandHandler("stats", cmd_stats))
    app.add_handler(CommandHandler("trades", cmd_trades))
