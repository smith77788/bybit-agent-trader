"""Карточки и отчёты только по реальным данным: свечи биржи, фактические входы/выходы и PnL.

- trade_card: карточка закрытой сделки (линия цены, вход, выход, стоп, итог).
- equity_card: кривая капитала за последние дни для утреннего отчёта.
- table: моноширинная таблица для Telegram (<pre>), читается на телефоне.
"""
from __future__ import annotations

import io
import time
from datetime import datetime, timezone

import matplotlib

matplotlib.use("Agg")
import matplotlib.dates as mdates  # noqa: E402
import matplotlib.pyplot as plt  # noqa: E402

BG, PANEL, FG, HINT = "#0b1220", "#111a2e", "#e6e9ef", "#8a94a8"
GREEN, RED, BLUE = "#17c964", "#f31260", "#3b82f6"


def table(rows: list[list[str]], header: list[str] | None = None) -> str:
    """Выравненная таблица для <pre>. Ширина рассчитана на экран телефона."""
    data = ([header] if header else []) + rows
    widths = [max(len(str(r[i])) for r in data) for i in range(len(data[0]))]
    out = []
    for k, r in enumerate(data):
        out.append("  ".join(str(c).rjust(w) if i else str(c).ljust(w) for i, (c, w) in enumerate(zip(r, widths))))
        if header and k == 0:
            out.append("─" * len(out[0]))
    return "\n".join(out)


def _fig(w=8, h=4.4):
    fig, ax = plt.subplots(figsize=(w, h), dpi=150)
    fig.patch.set_facecolor(BG)
    ax.set_facecolor(PANEL)
    for s in ax.spines.values():
        s.set_color("#22304d")
    ax.tick_params(colors=HINT, labelsize=8)
    ax.grid(color="#1c2742", linewidth=0.6)
    return fig, ax


def _png(fig) -> bytes:
    buf = io.BytesIO()
    fig.tight_layout()
    fig.savefig(buf, format="png", facecolor=BG)
    plt.close(fig)
    return buf.getvalue()


def trade_card(symbol: str, side: str, candles, entry: float, exit_: float, entry_ms: int, exit_ms: int,
               pnl: float, qty: float, stop: float | None = None, mode: str = "") -> bytes:
    fig, ax = _fig()
    t = [datetime.fromtimestamp(c.ts / 1000, tz=timezone.utc) for c in candles]
    ax.plot(t, [c.close for c in candles], color=FG, linewidth=1.2)
    color = GREEN if pnl >= 0 else RED
    te = datetime.fromtimestamp(entry_ms / 1000, tz=timezone.utc) if entry_ms else t[0]
    tx = datetime.fromtimestamp(exit_ms / 1000, tz=timezone.utc) if exit_ms else t[-1]
    ax.axvspan(te, tx, color=color, alpha=0.08)
    ax.axhline(entry, color=BLUE, linestyle="--", linewidth=0.8)
    if stop:
        ax.axhline(stop, color=RED, linestyle=":", linewidth=0.8)
    ax.scatter([te], [entry], color=BLUE, s=60, zorder=5, label=f"вход {entry:g}")
    ax.scatter([tx], [exit_], color=color, s=60, zorder=5, marker="X", label=f"выход {exit_:g}")
    ax.xaxis.set_major_formatter(mdates.DateFormatter("%d.%m %H:%M"))
    ax.legend(facecolor=PANEL, edgecolor="#22304d", labelcolor=FG, fontsize=8, loc="best")
    chg = (exit_ / entry - 1) * 100 * (1 if side == "Buy" else -1) if entry else 0
    dur = max(0, (exit_ms - entry_ms) / 3_600_000) if entry_ms and exit_ms else 0
    fig.suptitle(f"{symbol}  {'LONG' if side == 'Buy' else 'SHORT'}  ·  {pnl:+.2f} USDT ({chg:+.2f}%)",
                 color=color, fontsize=13, fontweight="bold", x=0.02, ha="left")
    ax.set_title(f"объём {qty:g} · длительность {dur:.1f} ч {('· ' + mode) if mode else ''}", color=HINT,
                 fontsize=9, loc="left")
    return _png(fig)


def equity_card(points: list[tuple[float, float]], title: str) -> bytes:
    """points: (unix ts, equity)."""
    fig, ax = _fig(8, 3.6)
    if len(points) >= 2:
        t = [datetime.fromtimestamp(p[0], tz=timezone.utc) for p in points]
        v = [p[1] for p in points]
        color = GREEN if v[-1] >= v[0] else RED
        ax.plot(t, v, color=color, linewidth=1.6)
        ax.fill_between(t, v, min(v), color=color, alpha=0.12)
        ax.xaxis.set_major_formatter(mdates.DateFormatter("%d.%m"))
        chg = v[-1] - v[0]
        title += f"   {chg:+.2f} USDT ({chg / v[0] * 100 if v[0] else 0:+.2f}%)"
    else:
        ax.text(0.5, 0.5, "мало данных", color=HINT, ha="center", transform=ax.transAxes)
    fig.suptitle(title, color=FG, fontsize=12, x=0.02, ha="left")
    return _png(fig)


def now_str() -> str:
    return time.strftime("%d.%m %H:%M UTC", time.gmtime())
