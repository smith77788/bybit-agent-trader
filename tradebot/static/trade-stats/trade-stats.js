"use strict";
/*
 * Вкладка «Статистика» на экране «Активы» (зона «журнал сделок», тред trade-stats).
 * Только факты из журнала: GET /api/stats?days=N (tradebot/trade_log.py). Ничего не досчитывает сам.
 * Контракт: window.TradeStats = { html(api, rerender, hidden), click(button, api, rerender) → bool }.
 *  - html() отдаёт разметку текущего состояния и сам подгружает данные (не чаще раза в 15 с);
 *  - click() обрабатывает кнопки периода (data-stats-days), возвращает true, если кнопка его.
 * Стили — классы экрана UITrade (.card, .grid3, .kv, .item, .up/.down, .quiet) и trade-stats.css.
 */
(() => {
  const esc = (x) =>
    String(x ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" })[c]);
  const bad = (x) => x == null || x === "" || !Number.isFinite(+x);
  const fmt = (x, d = 2) =>
    bad(x) ? "—" : Number(x).toLocaleString("en-US", { minimumFractionDigits: d, maximumFractionDigits: d });
  const signed = (x, d = 2) => (bad(x) ? "—" : (+x > 0 ? "+" : "") + fmt(x, d));
  const tone = (x) => (bad(x) || +x === 0 ? "" : +x > 0 ? "up" : "down");
  const px = (x) => (bad(x) || +x === 0 ? "—" : String(+Number(x).toPrecision(6)));
  const when = (ts) =>
    new Date(ts * 1000).toLocaleString("ru-RU", { day: "2-digit", month: "short", hour: "2-digit", minute: "2-digit" });
  const SOURCE = { signal: "сигнал бота", autopilot: "автотрейд", agent: "агент", manual_demo: "вручную", unknown: "вход не найден" };
  const EXIT = { stop: "стоп-лосс", take_profit: "тейк-профит", manual: "вручную", "": "биржа" };
  const PERIODS = [
    [7, "7 дней"],
    [30, "30 дней"],
    [0, "Всё время"],
  ];

  let days = 30,
    data = null,
    loadedFor = null,
    loadedAt = 0,
    loading = false,
    err = "";

  async function load(api, rerender) {
    if (loading) return;
    loading = true;
    const want = days;
    try {
      const r = await api(days ? `stats?days=${days}&limit=30` : "stats?limit=30");
      if (want === days) {
        data = r;
        loadedFor = want;
        err = "";
      }
    } catch (e) {
      err = "Статистика не обновлена: " + (e && e.message ? e.message : e);
    }
    loadedAt = Date.now();
    loading = false;
    if (want === days) rerender();
  }

  function trade(t, hide) {
    const side = t.side === "Buy" ? "Лонг" : t.side === "Sell" ? "Шорт" : "?";
    const money = hide ? "••••" : signed(t.pnl);
    return `<div class="item ts-trade">
      <div class="row"><b class="grow">${esc(t.symbol)} <span class="badge ${t.side === "Buy" ? "up" : "down"}">${side}</span></b>
        <b class="${tone(t.pnl)}">${money}${bad(t.r) ? "" : ` <span class="ts-r">${signed(t.r)}R</span>`}</b></div>
      <div class="quiet">${when(t.closed)} · ${hide ? "••••" : fmt(t.qty, t.qty < 1 ? 4 : 3)} · ${px(t.entry)} → ${px(t.exit)}</div>
      <div class="quiet">Стоп ${px(t.stop)} · цель ${px(t.target)} · выход: ${esc(EXIT[t.exit_reason] ?? t.exit_reason)} · ${esc(SOURCE[t.source] || t.source)}</div>
      ${t.reason ? `<div class="quiet ts-reason">${esc(t.reason)}</div>` : ""}
    </div>`;
  }

  function body(hide) {
    const s = data.stats;
    const m = (x) => (hide ? "••••" : signed(x));
    if (!s.trades) return `<div class="empty">За этот период закрытых сделок в журнале нет</div>`;
    const rNote = s.r_trades !== s.trades ? ` <span class="quiet">(${s.r_trades} из ${s.trades})</span>` : "";
    const maxAbs = Math.max(1e-9, ...s.by_day.slice(0, 14).map((g) => Math.abs(+g.pnl)));
    return `
      <div class="card grid3 ts-head">
        <div><small>Итог P&L</small><b class="${tone(s.net_pnl)}">${m(s.net_pnl)}</b></div>
        <div><small>Winrate</small><b>${fmt(s.winrate_pct, 1)}%</b></div>
        <div class="r"><small>Сделок</small><b>${s.trades}</b></div>
        <div><small>Средний R</small><b class="${tone(s.avg_r)}">${bad(s.avg_r) ? "—" : signed(s.avg_r)}</b>${rNote}</div>
        <div><small>Макс. просадка</small><b>${hide ? "••••" : fmt(s.max_dd_usdt)}</b>${bad(s.max_dd_pct) ? "" : ` <span class="quiet">${fmt(s.max_dd_pct)}%</span>`}</div>
        <div class="r"><small>Profit factor</small><b>${fmt(s.profit_factor)}</b></div>
      </div>
      <div class="card ts-kv">
        <div class="kv"><span>В плюс / в минус / в ноль</span><b>${s.wins} / ${s.losses} / ${s.flat}</b></div>
        <div class="kv"><span>Средний выигрыш / убыток</span><b><span class="up">${m(s.avg_win)}</span> / <span class="down">${m(s.avg_loss)}</span></b></div>
        <div class="kv"><span>Средняя сделка</span><b class="${tone(s.expectancy)}">${m(s.expectancy)}</b></div>
        <div class="kv"><span>Серии: побед / убытков подряд</span><b>${s.max_win_streak} / ${s.max_loss_streak}</b></div>
        ${s.by_source.map((g) => `<div class="kv"><span>${esc(SOURCE[g.source] || g.source)}</span><b>${g.trades} сд. · <span class="${tone(g.pnl)}">${m(g.pnl)}</span></b></div>`).join("")}
      </div>
      <div class="ts-title">P&L по дням (UTC)</div>
      <div class="card ts-days">${s.by_day
        .slice(0, 14)
        .map(
          (g) => `<div class="ts-day"><span>${esc(g.period.slice(5))}</span>
            <i class="ts-bar ${tone(g.pnl)}" style="width:${((Math.abs(+g.pnl) / maxAbs) * 100).toFixed(1)}%"></i>
            <b class="${tone(g.pnl)}">${m(g.pnl)}</b><small class="quiet">${g.trades} сд.</small></div>`,
        )
        .join("")}</div>
      <div class="ts-title">По неделям</div>
      <div class="card">${s.by_week
        .slice(0, 8)
        .map((g) => `<div class="kv"><span>${esc(g.period)}</span><b>${g.trades} сд. · ${g.wins}/${g.losses} · <span class="${tone(g.pnl)}">${m(g.pnl)}</span></b></div>`)
        .join("")}</div>
      <div class="ts-title">Журнал сделок</div>
      ${data.recent.map((t) => trade(t, hide)).join("")}`;
  }

  function html(api, rerender, hide = false) {
    const stale = loadedFor !== days || Date.now() - loadedAt > 15000;
    if (stale && !loading) setTimeout(() => load(api, rerender), 0);
    const tabs = PERIODS.map(
      ([d, label]) => `<button class="ts-period" data-stats-days="${d}" aria-pressed="${d === days}">${label}</button>`,
    ).join("");
    const content =
      data && loadedFor === days
        ? body(hide)
        : err
          ? ""
          : `<div class="empty">Загрузка статистики…</div>`;
    return `<div class="ts">
      <div class="ts-periods" role="group" aria-label="Период">${tabs}</div>
      ${err ? `<div class="note warn">${esc(err)}</div>` : ""}
      ${content}
      <div class="quiet ts-foot">Только закрытые сделки из журнала бота. P&L — как записал брокер (демо: с комиссиями).
        R = P&L ÷ (объём × |вход − стоп|). Просадка — по реализованному P&L. Прошлые результаты не гарантируют будущих.</div>
    </div>`;
  }

  function click(b, api, rerender) {
    if (!b || b.dataset.statsDays === undefined) return false;
    days = +b.dataset.statsDays || 0;
    rerender();
    load(api, rerender);
    return true;
  }

  window.TradeStats = { version: 1, html, click, _test: { signed, px } };
})();
