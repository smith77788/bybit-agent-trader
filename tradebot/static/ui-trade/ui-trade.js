"use strict";
/*
 * Экраны «График», «Торговать», «Активы» Mini App.
 * Контракт с оболочкой: window.UITrade = { chart, trade, assets }; у каждого mount(el, ctx) и unmount().
 * ctx = { api(path, opts) -> Promise<json>, symbol, setSymbol(sym), go(screen) }.
 *   api: путь без "/api/" или с ним; opts = { body } для POST. Если ctx.api нет, берём Telegram initData сами.
 * Данные только из эндпоинтов docs/API_CONTRACT.md. Никаких вызовов ИИ в рантайме.
 */
(function () {
  const tg = window.Telegram && window.Telegram.WebApp;

  // ---------- форматирование ----------
  const esc = (x) =>
    String(x ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" })[c]);
  const bad = (x) => x == null || x === "" || !Number.isFinite(+x);
  const fmt = (x, d = 2) =>
    bad(x) ? "—" : Number(x).toLocaleString("en-US", { minimumFractionDigits: d, maximumFractionDigits: d });
  const digits = (x) => Math.min(8, Math.max(2, 4 - Math.floor(Math.log10(Math.abs(+x) || 1))));
  const price = (x) => fmt(x, digits(x));
  const signed = (x, d = 2) => (bad(x) ? "—" : (+x > 0 ? "+" : "") + fmt(x, d));
  const pct = (x) => (bad(x) ? "—" : signed(x) + "%");
  const tone = (x) => (bad(x) || +x === 0 ? "" : +x > 0 ? "up" : "down");
  const compact = (x) => {
    if (bad(x)) return "—";
    const n = +x;
    if (n >= 1e9) return fmt(n / 1e9, 2) + " млрд";
    if (n >= 1e6) return fmt(n / 1e6, 2) + " млн";
    if (n >= 1e3) return fmt(n / 1e3, 1) + " тыс";
    return fmt(n, 2);
  };
  const base = (sym) => String(sym || "").replace(/USDT$/, "");
  const when = (ts) =>
    new Date(ts * 1000).toLocaleString("ru-RU", { day: "2-digit", month: "short", hour: "2-digit", minute: "2-digit" });
  const svg = (paths) => `<svg viewBox="0 0 24 24" aria-hidden="true">${paths}</svg>`;
  const ICON = {
    chart: svg('<path d="M7 3v4m0 9v5M17 3v7m0 8v3"/><rect x="4" y="7" width="6" height="9" rx="1"/><rect x="14" y="10" width="6" height="8" rx="1"/>'),
    trade: svg('<path d="M4 8h13l-4-4M20 16H7l4 4"/>'),
    target: svg('<circle cx="12" cy="12" r="8"/><circle cx="12" cy="12" r="3"/>'),
    stop: svg('<rect x="5" y="5" width="14" height="14" rx="3"/>'),
    eye: svg('<path d="M2 12s4-7 10-7 10 7 10 7-4 7-10 7S2 12 2 12z"/><circle cx="12" cy="12" r="3"/>'),
    eyeOff: svg('<path d="M3 3l18 18M10.6 5.1A10 10 0 0 1 12 5c6 0 10 7 10 7a17 17 0 0 1-3.2 3.9M6.6 6.6C3.8 8.4 2 12 2 12s4 7 10 7c1.6 0 3-.4 4.3-1"/>'),
    back: svg('<path d="M15 5l-7 7 7 7"/>'),
    robot: svg('<rect x="5" y="8" width="14" height="11" rx="3"/><path d="M12 4v4M9 13h.01M15 13h.01"/>'),
  };

  // ---------- иконки монет ----------
  // Если «Главная» подключила общий UICoin — берём его. Иначе кружок с буквами (иконка есть всегда).
  function hue(s) {
    let h = 0;
    for (const c of s) h = (h * 31 + c.charCodeAt(0)) % 360;
    return h;
  }
  function coin(sym, cls = "") {
    const b = base(sym) || "?";
    if (window.UICoin && typeof window.UICoin.icon === "function") {
      try {
        const html = window.UICoin.icon(b + "USDT");
        if (typeof html === "string") return `<span class="coin ${cls}">${html}</span>`;
        if (html instanceof Element) return `<span class="coin ${cls}">${html.outerHTML}</span>`;
      } catch (_) {}
    }
    const label = esc(b.length <= 4 ? b : b.slice(0, 3));
    return `<span class="coin ${cls}" style="background:hsl(${hue(b)} 55% 62%)">${label}</span>`;
  }

  // ---------- API ----------
  function defaultApi(path, opts = {}) {
    const init = tg && tg.initData;
    if (!init) return Promise.reject(Error("Откройте приложение командой /app в Telegram."));
    return fetch("/api/" + path, {
      method: opts.body === undefined ? "GET" : "POST",
      headers: { "X-Init-Data": init, "Content-Type": "application/json" },
      body: opts.body === undefined ? undefined : JSON.stringify(opts.body),
      cache: "no-store",
    })
      .catch(() => {
        throw Error("Нет связи с сервером");
      })
      .then(async (r) => {
        const data = await r.json().catch(() => null);
        if (!r.ok || !data) throw Error((data && data.error) || "Сервер ответил " + r.status);
        return data;
      });
  }
  function apiOf(ctx) {
    const fn = ctx && typeof ctx.api === "function" ? ctx.api : defaultApi;
    return (path, body) => fn(String(path).replace(/^\/?(api\/)?/, ""), body === undefined ? {} : { body });
  }

  // Общее между экранами: выбранная пара и направление, кэш котировок.
  const shared = { symbol: "BTCUSDT", side: "Buy", tickers: [], tickersAt: 0, tradeTab: "positions" };
  function symbolOf(ctx) {
    const s = ctx && (typeof ctx.symbol === "function" ? ctx.symbol() : ctx.symbol);
    return /^[A-Z0-9]{1,24}USDT$/.test(String(s || "")) ? String(s) : shared.symbol;
  }
  function setSymbol(ctx, sym) {
    shared.symbol = sym;
    if (ctx && typeof ctx.setSymbol === "function") ctx.setSymbol(sym);
  }
  function go(ctx, screen) {
    if (ctx && typeof ctx.go === "function") ctx.go(screen);
  }
  async function tickers(api, maxAge = 4000) {
    if (Date.now() - shared.tickersAt < maxAge && shared.tickers.length) return shared.tickers;
    const data = await api("markets");
    shared.tickers = data.tickers || [];
    shared.tickersAt = Date.now();
    return shared.tickers;
  }
  const tickerOf = (sym) => shared.tickers.find((t) => t.symbol === sym);

  // Скрытие сумм — общее для экранов, хранится локально.
  const HIDE_KEY = "uit:hide";
  const hidden = () => {
    try {
      return localStorage.getItem(HIDE_KEY) === "1";
    } catch (_) {
      return false;
    }
  };
  const money = (x, d = 2) => (hidden() ? "••••" : fmt(x, d));
  const moneySigned = (x, d = 2) => (hidden() ? "••••" : signed(x, d));

  // ---------- лист (диалог) ----------
  function sheet(html, onReady) {
    const wrap = document.createElement("div");
    wrap.className = "uit-sheet";
    wrap.innerHTML = `<div class="body" role="dialog" aria-modal="true">${html}</div>`;
    const close = () => wrap.remove();
    wrap.addEventListener("click", (e) => {
      if (e.target === wrap || e.target.closest("[data-close]")) close();
    });
    document.body.appendChild(wrap);
    if (onReady) onReady(wrap.querySelector(".body"), close);
    return close;
  }
  function toast(text, isError) {
    const el = document.createElement("div");
    el.textContent = text;
    el.setAttribute("role", "status");
    el.style.cssText =
      "position:fixed;left:50%;transform:translateX(-50%);bottom:140px;z-index:1100;max-width:90vw;padding:10px 14px;border-radius:12px;font:13px Inter,system-ui,sans-serif;box-shadow:0 6px 24px #0008;" +
      (isError ? "background:#3a1a20;color:#ffb3be" : "background:#1b2428;color:#e9eef0");
    document.body.appendChild(el);
    setTimeout(() => el.remove(), 3200);
  }
  function confirmSheet(title, text, okLabel, danger, onCancelReady) {
    return new Promise((resolve) => {
      const dismiss = sheet(
        `<h3>${esc(title)}</h3><div style="color:#8b9aa0">${text}</div>
         <div class="btns"><button class="secondary grow" data-close style="background:#1b2428;color:#e9eef0;border:0;border-radius:10px;padding:11px;font:inherit">Отмена</button>
         <button data-ok style="flex:1;border:0;border-radius:10px;padding:11px;font:inherit;font-weight:700;${danger ? "background:#f0566a;color:#fff" : "background:#5fd4c2;color:#062420"}">${esc(okLabel)}</button></div>`,
        (body, close) => {
          body.querySelector("[data-ok]").onclick = () => {
            close();
            resolve(true);
          };
          body.parentElement.addEventListener("click", (e) => {
            if (e.target === body.parentElement || e.target.closest("[data-close]")) resolve(false);
          });
        },
      );
      onCancelReady?.(() => { dismiss(); resolve(false); });
    });
  }
  const closeRows = (rows) => `<dl style="margin:12px 0">${rows.map(([label, value]) =>
    `<div style="display:flex;justify-content:space-between;gap:12px;margin:8px 0"><dt>${esc(label)}</dt><dd style="margin:0;text-align:right;color:#e9eef0">${esc(value)}</dd></div>`).join("")}</dl>`;
  const closeQty = (q) => bad(q) ? "—" : Number(q).toLocaleString("en-US", {maximumFractionDigits: 10});
  const closeMoney = (v) => bad(v) ? "—" : moneySigned(v, Math.abs(v) > 0 && Math.abs(v) < 0.01 ? 6 : 2) + " USDT";
  function closeSummary(title, content) {
    return sheet(`<h3>${esc(title)}</h3><div style="color:#a9b6bc">${content}</div>
      <div class="btns"><button data-close style="flex:1;border:0;border-radius:10px;padding:11px;font:inherit;font-weight:700;background:#5fd4c2;color:#062420">Готово</button></div>`);
  }
  async function pickPair(api, current) {
    let list = [];
    try {
      list = await tickers(api, 10000);
    } catch (e) {
      toast(e.message, true);
      return null;
    }
    return new Promise((resolve) => {
      sheet(
        `<h3>Выбор пары</h3><input class="search" type="search" placeholder="Поиск монеты" autocomplete="off"><div class="list"></div>`,
        (body, close) => {
          const box = body.querySelector(".list");
          const input = body.querySelector("input");
          const render = () => {
            const q = input.value.trim().toUpperCase();
            const rows = list.filter((t) => !q || t.symbol.includes(q)).slice(0, 60);
            box.innerHTML = rows.length
              ? rows
                  .map(
                    (t) => `<button class="pick" data-sym="${esc(t.symbol)}">${coin(t.symbol, "sm")}
                <span style="flex:1"><b>${esc(base(t.symbol))}</b><span style="color:#5e6d73">/USDT</span>${t.symbol === current ? " ·" : ""}</span>
                <span style="text-align:right">${price(t.price)}<br><small class="${tone(t.change)}" style="color:${+t.change >= 0 ? "#22c38e" : "#f0566a"}">${pct(t.change * 100)}</small></span></button>`,
                  )
                  .join("")
              : `<div style="color:#5e6d73;padding:20px;text-align:center">Ничего не найдено</div>`;
          };
          input.oninput = render;
          box.onclick = (e) => {
            const b = e.target.closest("[data-sym]");
            if (!b) return;
            close();
            resolve(b.dataset.sym);
          };
          body.parentElement.addEventListener("click", (e) => {
            if (e.target === body.parentElement) resolve(null);
          });
          render();
        },
      );
    });
  }

  // ---------- библиотека графиков (локальный vendor) ----------
  let chartLib;
  function loadCharts() {
    if (window.LightweightCharts) return Promise.resolve(window.LightweightCharts);
    if (chartLib) return chartLib;
    chartLib = new Promise((resolve, reject) => {
      const s = document.createElement("script");
      s.src = "/static/vendor/charts-4.2.3.js";
      s.onload = () => resolve(window.LightweightCharts);
      s.onerror = () => {
        chartLib = null;
        reject(Error("Не загрузилась библиотека графика"));
      };
      document.head.appendChild(s);
    });
    return chartLib;
  }

  // Индикаторы считаем на клиенте по свечам из /api/chart.
  function sma(values, n) {
    const out = [];
    let sum = 0;
    for (let i = 0; i < values.length; i++) {
      sum += values[i];
      if (i >= n) sum -= values[i - n];
      out.push(i >= n - 1 ? sum / n : null);
    }
    return out;
  }
  function ema(values, n) {
    const out = [];
    let v = null;
    const k = 2 / (n + 1);
    for (let i = 0; i < values.length; i++) {
      if (i < n - 1) out.push(null);
      else if (i === n - 1) {
        v = values.slice(0, n).reduce((a, b) => a + b, 0) / n;
        out.push(v);
      } else {
        v = v + (values[i] - v) * k;
        out.push(v);
      }
    }
    return out;
  }
  function boll(values, n = 20, m = 2) {
    const mid = sma(values, n);
    return mid.map((c, i) => {
      if (c == null) return null;
      let s = 0;
      for (let j = i - n + 1; j <= i; j++) s += (values[j] - c) ** 2;
      const sd = Math.sqrt(s / n);
      return [c + m * sd, c, c - m * sd];
    });
  }
  const IND_KEY = "uit:ind";
  const DEFAULT_IND = { ma: true, ema: false, boll: false, vol: true, marks: true };
  function indicators() {
    try {
      return Object.assign({}, DEFAULT_IND, JSON.parse(localStorage.getItem(IND_KEY) || "{}"));
    } catch (_) {
      return Object.assign({}, DEFAULT_IND);
    }
  }
  const COLORS = { ma7: "#e9ba78", ma25: "#c58cff", ma99: "#5fb3ff", ema20: "#e9ba78", ema50: "#c58cff", boll: "#7f8f96" };

  // ============================================================
  // ЭКРАН «ГРАФИК»
  // ============================================================
  function ChartScreen() {
    let el, ctx, api, chart, series = {}, timers = [], alive = false, data = null, iv = "15", req = 0, lines = [];
    let ind = indicators();

    function layout() {
      const sym = shared.symbol;
      el.innerHTML = `
      <div class="pairbar">
        <button class="pairbtn" data-act="pair">${coin(sym)}<span>${esc(base(sym))}<span class="muted" style="font-weight:500">/USDT</span></span><i class="caret"></i></button>
        <span class="tag">Бессрочный</span><div class="grow"></div>
        <button class="iconbtn" data-act="desk" aria-label="Анализ агентов">${ICON.robot}</button>
        <button class="iconbtn" data-act="trade" aria-label="К сделке">${ICON.trade}</button>
      </div>
      <div class="quote" data-part="quote"><div><div class="last">—</div></div></div>
      <div class="row" style="justify-content:space-between;gap:10px">
        <div class="seg" data-part="iv">
          ${[["1", "1м"], ["5", "5м"], ["15", "15м"], ["60", "1ч"], ["240", "4ч"], ["D", "1д"]]
            .map(([v, t]) => `<button data-iv="${v}" aria-pressed="${v === iv}">${t}</button>`)
            .join("")}
        </div>
      </div>
      <div class="chips" data-part="ind" style="margin-top:8px">
        ${[["ma", "MA 7/25/99"], ["ema", "EMA 20/50"], ["boll", "BOLL"], ["vol", "Объём"], ["marks", "Сделки агента"]]
          .map(([k, t]) => `<button class="chip" data-ind="${k}" aria-pressed="${!!ind[k]}">${t}</button>`)
          .join("")}
      </div>
      <div class="chartbox"><div class="plot"></div><div class="legend" data-part="legend"></div><div class="center" data-part="status">Загрузка свечей…</div></div>
      <div class="legendrow"><span><i class="dot" style="background:var(--u-up)"></i>вход агента</span><span><i class="dot" style="background:var(--u-gold)"></i>выход</span><span><i class="dot" style="background:var(--u-accent)"></i>позиция / сигнал</span></div>
      <div class="card signal" data-part="signal"><div class="quiet">Разбор агента появится после загрузки свечей.</div></div>
      <div class="actionbar" data-part="actions">
        <button class="long" data-act="long">Лонг<small data-part="ask">—</small></button>
        <button class="short" data-act="short">Шорт<small data-part="bid">—</small></button>
      </div>`;
    }
    const $ = (p) => el.querySelector(`[data-part="${p}"]`);

    async function buildChart() {
      const L = await loadCharts();
      if (!alive) return;
      const root = el.querySelector(".plot");
      chart = L.createChart(root, {
        autoSize: true,
        layout: { background: { color: "#0c1114" }, textColor: "#7d8d93", fontFamily: "Inter, sans-serif", fontSize: 10 },
        grid: { vertLines: { color: "#141c20" }, horzLines: { color: "#182226" } },
        timeScale: { timeVisible: true, secondsVisible: false, borderVisible: false, rightOffset: 5 },
        rightPriceScale: { borderVisible: false, scaleMargins: { top: 0.1, bottom: 0.22 } },
        crosshair: { mode: 0 },
        handleScroll: { vertTouchDrag: false },
        localization: { locale: "ru-RU" },
      });
      series.candles = chart.addCandlestickSeries({
        upColor: "#22c38e", downColor: "#f0566a", wickUpColor: "#22c38e", wickDownColor: "#f0566a", borderVisible: false,
      });
      series.vol = chart.addHistogramSeries({ priceScaleId: "vol", priceLineVisible: false, lastValueVisible: false });
      series.vol.priceScale().applyOptions({ scaleMargins: { top: 0.82, bottom: 0 } });
      const line = (color, width = 1) =>
        chart.addLineSeries({ color, lineWidth: width, priceLineVisible: false, lastValueVisible: false, crosshairMarkerVisible: false });
      series.ma7 = line(COLORS.ma7);
      series.ma25 = line(COLORS.ma25);
      series.ma99 = line(COLORS.ma99);
      series.ema20 = line(COLORS.ema20);
      series.ema50 = line(COLORS.ema50);
      series.bu = line(COLORS.boll);
      series.bm = line(COLORS.boll);
      series.bl = line(COLORS.boll);
      chart.subscribeCrosshairMove((e) => {
        const c = e && e.seriesData && e.seriesData.get(series.candles);
        if (c) {
          $("legend").innerHTML = `<span class="muted">О</span>${price(c.open)} <span class="muted">В</span>${price(c.high)} <span class="muted">Н</span>${price(c.low)} <span class="muted">З</span><span class="${c.close >= c.open ? "up" : "down"}">${price(c.close)}</span>`;
        } else legendLatest();
      });
    }

    let latestLegend = "";
    function legendLatest() {
      const l = $("legend");
      if (l) l.innerHTML = latestLegend;
    }

    function draw(d, fit) {
      const bars = d.candles || [];
      if (!bars.length) throw Error("Нет свечей по этой паре");
      const prec = digits(bars[bars.length - 1].close);
      const pf = { type: "price", precision: prec, minMove: 10 ** -prec };
      series.candles.applyOptions({ priceFormat: pf });
      series.candles.setData(bars);
      series.vol.setData(
        ind.vol ? bars.map((b) => ({ time: b.time, value: b.volume, color: b.close >= b.open ? "#1d5e4a" : "#6b2a36" })) : [],
      );
      const closes = bars.map((b) => b.close);
      const put = (s, vals, on) => {
        s.applyOptions({ priceFormat: pf, visible: !!on });
        s.setData(on ? vals.map((v, i) => (v == null ? null : { time: bars[i].time, value: v })).filter(Boolean) : []);
        return vals[vals.length - 1];
      };
      const parts = [];
      const m7 = put(series.ma7, sma(closes, 7), ind.ma),
        m25 = put(series.ma25, sma(closes, 25), ind.ma),
        m99 = put(series.ma99, sma(closes, 99), ind.ma);
      if (ind.ma)
        parts.push(
          `<span style="color:${COLORS.ma7}">MA7 ${price(m7)}</span>`,
          `<span style="color:${COLORS.ma25}">MA25 ${price(m25)}</span>`,
          `<span style="color:${COLORS.ma99}">MA99 ${price(m99)}</span>`,
        );
      const e20 = put(series.ema20, ema(closes, 20), ind.ema),
        e50 = put(series.ema50, ema(closes, 50), ind.ema);
      if (ind.ema) parts.push(`<span style="color:${COLORS.ema20}">EMA20 ${price(e20)}</span>`, `<span style="color:${COLORS.ema50}">EMA50 ${price(e50)}</span>`);
      const bb = boll(closes);
      put(series.bu, bb.map((x) => x && x[0]), ind.boll);
      put(series.bm, bb.map((x) => x && x[1]), ind.boll);
      const bl = put(series.bl, bb.map((x) => x && x[2]), ind.boll);
      if (ind.boll && bl) {
        const last = bb[bb.length - 1];
        parts.push(`<span style="color:${COLORS.boll}">BOLL ${price(last[1])} · ${price(last[0])} · ${price(last[2])}</span>`);
      }
      latestLegend = parts.join("");
      legendLatest();

      // Маркеры входов/выходов агента
      const first = bars[0].time;
      const snap = (t) => {
        let lo = 0, hi = bars.length - 1;
        while (lo < hi) {
          const mid = (lo + hi + 1) >> 1;
          if (bars[mid].time <= t) lo = mid;
          else hi = mid - 1;
        }
        return bars[lo].time;
      };
      const markers = ind.marks
        ? (d.markers || [])
            .filter((m) => m.time >= first)
            .map((m) =>
              m.kind === "entry"
                ? { time: snap(m.time), position: m.side === "Buy" ? "belowBar" : "aboveBar", color: m.side === "Buy" ? "#22c38e" : "#f0566a", shape: m.side === "Buy" ? "arrowUp" : "arrowDown", text: m.side === "Buy" ? "Лонг" : "Шорт" }
                : { time: snap(m.time), position: "aboveBar", color: "#e9ba78", shape: "circle", text: (m.pnl >= 0 ? "+" : "") + fmt(m.pnl, 2) },
            )
            .sort((a, b) => a.time - b.time)
        : [];
      series.candles.setMarkers(markers);

      // Линии позиции и сигнала агента
      lines.forEach((l) => series.candles.removePriceLine(l));
      lines = [];
      const add = (p, color, title, style = 0) => {
        if (p > 0) lines.push(series.candles.createPriceLine({ price: +p, color, lineWidth: 1, lineStyle: style, axisLabelVisible: true, title }));
      };
      if (d.position) {
        add(d.position.entry, "#5fd4c2", "Вход");
        add(d.position.stop, "#f0566a", "SL");
        add(d.position.tp, "#22c38e", "TP");
      } else if (ind.marks && d.analysis && d.analysis.side) {
        add(d.analysis.entry, "#5fd4c2", "Сигнал", 2);
        add(d.analysis.stop, "#f0566a", "SL", 2);
        add(d.analysis.target, "#22c38e", "TP", 2);
      }
      if (fit) chart.timeScale().setVisibleLogicalRange({ from: Math.max(0, bars.length - 90), to: bars.length + 4 });
    }

    function renderSignal(d) {
      const a = d && d.analysis;
      const box = $("signal");
      if (!box) return;
      if (!a) {
        box.innerHTML = `<h3>Разбор агента</h3><div class="quiet" style="margin-top:6px">Недостаточно закрытых свечей для разбора на этом таймфрейме.</div>`;
        return;
      }
      const side = a.side === "Buy" ? `<span class="badge up up">Лонг</span>` : a.side === "Sell" ? `<span class="badge down down">Шорт</span>` : `<span class="badge" style="background:var(--u-card2);color:var(--u-muted)">Нет входа</span>`;
      box.innerHTML = `
        <div class="row"><span style="color:var(--u-accent)">${ICON.robot.replace("<svg", '<svg width="18" height="18" style="stroke:currentColor;fill:none;stroke-width:1.8"')}</span><h3 class="grow">Разбор агента</h3>${side}</div>
        <div class="muted" style="margin-top:6px;font-size:13px">${esc(a.regime || "")}${a.note ? " · " + esc(a.note) : ""}</div>
        ${a.why ? `<div class="quiet" style="margin-top:4px">${esc(a.why)}</div>` : ""}
        <div class="facts">
          ${a.side ? `<div><small>Вход</small><b>${price(a.entry)}</b></div><div><small>Стоп</small><b class="down">${price(a.stop)}</b></div><div><small>Цель</small><b class="up">${price(a.target)}</b></div><div><small>R:R</small><b>${fmt(a.rr, 2)}</b></div>` : ""}
          <div><small>RSI</small><b>${fmt(a.rsi, 1)}</b></div><div><small>ATR</small><b>${price(a.atr)}</b></div>
          ${d.position ? `<div><small>Позиция</small><b class="${d.position.side === "Buy" ? "up" : "down"}">${d.position.side === "Buy" ? "Лонг" : "Шорт"}</b></div>` : ""}
        </div>
        ${a.side ? `<button class="primary block" data-act="follow" style="margin-top:12px">Открыть сделку по сигналу</button>` : ""}`;
    }

    function renderQuote() {
      const t = tickerOf(shared.symbol);
      const q = $("quote");
      if (!q) return;
      if (!t) {
        const last = data && data.candles && data.candles.length ? data.candles[data.candles.length - 1].close : null;
        q.innerHTML = `<div><div class="last">${price(last)}</div><div class="sub">Котировка 24ч недоступна</div></div>`;
        return;
      }
      const ch = +t.change * 100;
      const c = t.context || {};
      q.innerHTML = `
        <div><div class="last ${tone(ch)}">${price(t.price)}</div>
          <div class="sub"><span class="${tone(ch)}">${pct(ch)}</span> · Маркировка ${price(c.mark)}</div></div>
        <dl><dt>Макс 24ч</dt><dd>${price(t.high)}</dd><dt>Мин 24ч</dt><dd>${price(t.low)}</dd><dt>Оборот 24ч</dt><dd>${compact(t.turnover)}</dd>
        ${c.funding != null ? `<dt>Фандинг</dt><dd>${fmt(c.funding * 100, 4)}%</dd>` : ""}</dl>`;
      const ask = $("ask"), bid = $("bid");
      if (ask) ask.textContent = price(t.price);
      if (bid) bid.textContent = price(t.price);
    }

    async function loadQuote() {
      try {
        await tickers(api);
      } catch (_) {}
      if (alive) renderQuote();
    }

    async function loadChart(fit) {
      const id = ++req;
      const sym = shared.symbol;
      const status = $("status");
      try {
        const d = await api(`chart?symbol=${encodeURIComponent(sym)}&interval=${iv}`);
        if (!alive || id !== req) return;
        if (!chart) await buildChart();
        if (!alive || id !== req) return;
        data = d;
        draw(d, fit);
        renderSignal(d);
        if (status) status.hidden = true;
        if (!tickerOf(sym)) renderQuote();
      } catch (e) {
        if (!alive || id !== req) return;
        if (status) {
          status.hidden = false;
          status.textContent = e.message;
        }
      }
    }

    function onClick(e) {
      const b = e.target.closest("button");
      if (!b || !el.contains(b)) return;
      if (b.dataset.iv) {
        iv = b.dataset.iv;
        el.querySelectorAll("[data-iv]").forEach((x) => x.setAttribute("aria-pressed", String(x === b)));
        loadChart(true);
      } else if (b.dataset.ind) {
        ind[b.dataset.ind] = !ind[b.dataset.ind];
        b.setAttribute("aria-pressed", String(ind[b.dataset.ind]));
        try {
          localStorage.setItem(IND_KEY, JSON.stringify(ind));
        } catch (_) {}
        if (data && chart) draw(data, false);
      } else if (b.dataset.act === "pair") {
        pickPair(api, shared.symbol).then((sym) => {
          if (!sym || !alive) return;
          setSymbol(ctx, sym);
          remount();
        });
      } else if (b.dataset.act === "desk") go(ctx, "desk");
      else if (b.dataset.act === "trade") go(ctx, "trade");
      else if (b.dataset.act === "long" || b.dataset.act === "short") {
        shared.side = b.dataset.act === "long" ? "Buy" : "Sell";
        shared.preset = null;
        go(ctx, "trade");
      } else if (b.dataset.act === "follow" && data && data.analysis && data.analysis.side) {
        const a = data.analysis;
        shared.side = a.side;
        shared.preset = { symbol: shared.symbol, side: a.side, stop: a.stop, target: a.target };
        go(ctx, "trade");
      }
    }

    function remount() {
      if (chart) chart.remove();
      chart = null;
      series = {};
      lines = [];
      data = null;
      layout();
      loadQuote();
      loadChart(true);
    }

    return {
      mount(node, c) {
        el = node;
        ctx = c || {};
        api = apiOf(ctx);
        shared.symbol = symbolOf(ctx);
        alive = true;
        el.classList.add("uit", "uit-chart");
        el.addEventListener("click", onClick);
        remount();
        timers.push(setInterval(() => !document.hidden && loadChart(false), 10000));
        timers.push(setInterval(() => !document.hidden && loadQuote(), 5000));
      },
      unmount() {
        alive = false;
        timers.forEach(clearInterval);
        timers = [];
        if (chart) chart.remove();
        chart = null;
        series = {};
        if (el) {
          el.removeEventListener("click", onClick);
          el.innerHTML = "";
          el.classList.remove("uit", "uit-chart");
        }
      },
    };
  }

  // ============================================================
  // ЭКРАН «ТОРГОВАТЬ»
  // ============================================================
  function TradeScreen() {
    let el, ctx, api, alive = false, timers = [], state = null, book = null, analysis = null, presets = null, auto = null;
    let closeInFlight = false, closeVisit = 0, dismissCloseSummary = null, dismissClosePrompt = null;
    let pctAmount = 25, busy = false;
    const $ = (p) => el.querySelector(`[data-part="${p}"]`);
    const isDemo = () => state && state.mode === "paper";

    function layout() {
      const sym = shared.symbol;
      el.innerHTML = `
      <div class="pairbar">
        <button class="pairbtn" data-act="pair">${coin(sym)}<span>${esc(base(sym))}<span class="muted" style="font-weight:500">/USDT</span></span><i class="caret"></i></button>
        <span class="small" data-part="chg"></span><div class="grow"></div>
        <span class="tag" data-part="mode">…</span>
        <button class="iconbtn" data-act="chart" aria-label="График">${ICON.chart}</button>
      </div>
      <div data-part="warn"></div>
      <div class="tradegrid">
        <div>
          <div class="sides"><button data-side="Buy" aria-pressed="${shared.side === "Buy"}">Лонг</button><button data-side="Sell" aria-pressed="${shared.side === "Sell"}">Шорт</button></div>
          <div class="field ro"><span>Тип</span><b style="color:var(--u-text);font-weight:600">Рыночный</b></div>
          <div class="kv"><span>Доступно</span><b data-part="avail">—</b></div>
          <div class="field"><label for="uit-amt">Сумма</label><input id="uit-amt" data-in="amount" inputmode="decimal" autocomplete="off" placeholder="0"><span>USDT</span></div>
          <div class="slider"><input type="range" min="0" max="100" step="1" value="${pctAmount}" data-in="pct" aria-label="Доля доступного баланса">
            <div class="ticks">${[0, 25, 50, 75, 100].map((p) => `<button data-pct="${p}">${p}%</button>`).join("")}</div></div>
          <div class="field"><label for="uit-sl">Стоп-лосс</label><input id="uit-sl" data-in="stop" inputmode="decimal" autocomplete="off" placeholder="цена"></div>
          <div class="field"><label for="uit-tp">Тейк-профит</label><input id="uit-tp" data-in="target" inputmode="decimal" autocomplete="off" placeholder="цена"></div>
          <div class="row" style="justify-content:space-between;margin-top:8px"><button class="linkbtn" data-act="auto">Подставить SL/TP агента</button><span class="quiet" data-part="src"></span></div>
          <div class="kv"><span>Объём</span><b data-part="qty">—</b></div>
          <div class="kv"><span>Риск до стопа</span><b data-part="risk">—</b></div>
          <div class="kv"><span>Прибыль / риск</span><b data-part="rr">—</b></div>
          <button class="block" data-act="submit" style="margin-top:12px;padding:11px;border-radius:12px;font-weight:700;color:#fff"></button>
        </div>
        <div class="book" data-part="book"><div class="quiet">Стакан загружается…</div></div>
      </div>
      <div class="tabs" role="tablist">
        <button data-tab="positions" role="tab">Позиции</button>
        <button data-tab="orders" role="tab">Ордера</button>
        <button data-tab="mission" role="tab">Миссия</button>
      </div>
      <div data-part="tab"></div>`;
      paintSide();
      paintTabs();
    }

    function paintSide() {
      el.querySelectorAll("[data-side]").forEach((b) => b.setAttribute("aria-pressed", String(b.dataset.side === shared.side)));
      const s = el.querySelector('[data-act="submit"]');
      if (s) {
        s.textContent = shared.side === "Buy" ? "Купить / Лонг" : "Продать / Шорт";
        s.style.background = shared.side === "Buy" ? "var(--u-up)" : "var(--u-down)";
      }
    }
    function paintTabs() {
      el.querySelectorAll("[data-tab]").forEach((b) => b.setAttribute("aria-selected", String(b.dataset.tab === shared.tradeTab)));
      renderTab();
    }

    const val = (k) => {
      const i = el.querySelector(`[data-in="${k}"]`);
      return i ? parseFloat(String(i.value).replace(",", ".")) : NaN;
    };
    const setVal = (k, v) => {
      const i = el.querySelector(`[data-in="${k}"]`);
      if (i) i.value = v;
    };
    const last = () => {
      const t = tickerOf(shared.symbol);
      return t ? +t.price : book && book.asks && book.asks.length ? +book.asks[0][0] : NaN;
    };

    function recalc() {
      const px = last(), amt = val("amount"), stop = val("stop"), tgt = val("target");
      const dir = shared.side === "Buy" ? 1 : -1;
      const qty = px > 0 && amt > 0 ? amt / px : NaN;
      $("qty").textContent = bad(qty) ? "—" : `${fmt(qty, qty < 1 ? 5 : 3)} ${base(shared.symbol)}`;
      let risk = NaN, rr = NaN, okStop = true;
      if (qty > 0 && stop > 0) {
        okStop = dir * (px - stop) > 0;
        risk = qty * Math.abs(px - stop);
      }
      if (stop > 0 && tgt > 0 && px > 0 && Math.abs(px - stop) > 0) rr = Math.abs(tgt - px) / Math.abs(px - stop);
      const r = $("risk");
      r.textContent = bad(risk) ? "—" : okStop ? `${fmt(risk, 2)} USDT` : "стоп не с той стороны";
      r.className = okStop ? "" : "down";
      $("rr").textContent = bad(rr) ? "—" : fmt(rr, 2);
    }

    function setPct(p) {
      pctAmount = p;
      const avail = state ? +state.available_usdt : NaN;
      if (avail > 0) setVal("amount", ((avail * p) / 100).toFixed(2));
      const r = el.querySelector('[data-in="pct"]');
      if (r) r.value = p;
      recalc();
    }

    function autoLevels(silent) {
      const px = last();
      const a = analysis;
      const dir = shared.side === "Buy" ? 1 : -1;
      if (a && a.side === shared.side && a.stop > 0 && a.target > 0) {
        setVal("stop", price(a.stop).replace(/,/g, ""));
        setVal("target", price(a.target).replace(/,/g, ""));
        $("src").textContent = "по сигналу агента";
      } else if (a && a.atr > 0 && px > 0) {
        setVal("stop", price(px - dir * 1.5 * a.atr).replace(/,/g, ""));
        setVal("target", price(px + dir * 3 * a.atr).replace(/,/g, ""));
        $("src").textContent = "по ATR: 1,5 / 3";
      } else if (!silent) toast("Нет данных агента для этой пары", true);
      recalc();
    }

    function renderHeader() {
      const t = tickerOf(shared.symbol);
      const chg = $("chg");
      if (chg) chg.innerHTML = t ? `<span class="${tone(t.change)}">${pct(t.change * 100)}</span>` : "";
      const m = $("mode");
      if (m && state) {
        m.textContent = state.personal_demo ? "Личный демо" : state.mode === "paper" ? "Демо" : state.mode === "live" ? "Реальный" : "Testnet";
        m.className = "tag " + (state.mode === "live" ? "live" : "demo");
      }
      const av = $("avail");
      if (av) av.textContent = state && !bad(state.available_usdt) ? `${money(state.available_usdt)} USDT` : "—";
      const w = $("warn");
      if (w && state) {
        const notes = [];
        if (state.account_error) notes.push(`<div class="note err">${esc(state.account_error)}</div>`);
        if (state.mode !== "paper") notes.push(`<div class="note warn">Ручные заявки здесь доступны только в демо-режиме. В реальном режиме торгуют агенты в рамках лимитов риска.</div>`);
        if (state.halted) notes.push(`<div class="note err">Торговля остановлена: ${esc(state.halted)}</div>`);
        else if (state.paused) notes.push(`<div class="note warn">Пауза: ${esc(state.paused)}</div>`);
        if (state.mission_full && state.mission_full.status === "active") notes.push(`<div class="note warn">Идёт миссия — ручные сделки недоступны, пока она активна.</div>`);
        w.innerHTML = notes.length ? `<div style="display:grid;gap:6px;margin-bottom:10px">${notes.join("")}</div>` : "";
      }
      const s = el.querySelector('[data-act="submit"]');
      if (s) s.disabled = busy || !isDemo() || !!(state.account_error || state.halted || state.paused || state.mission_full?.status === "active");
    }

    function renderBook() {
      const box = $("book");
      if (!box) return;
      if (!book) return;
      if (book.error) {
        box.innerHTML = `<div class="quiet">${esc(book.error)}</div>`;
        return;
      }
      const n = 7;
      const asks = (book.asks || []).slice(0, n).reverse(), bids = (book.bids || []).slice(0, n);
      const max = Math.max(1e-12, ...asks.map((x) => +x[1]), ...bids.map((x) => +x[1]));
      const sum = (arr) => arr.reduce((a, x) => a + +x[1], 0);
      const bs = sum(book.bids || []), ss = sum(book.asks || []);
      const bp = bs + ss > 0 ? Math.round((bs / (bs + ss)) * 100) : 50;
      const row = (x, cls) =>
        `<div class="lvl ${cls}"><i style="width:${Math.min(100, (+x[1] / max) * 100).toFixed(1)}%"></i><span class="${cls === "ask" ? "down" : "up"}">${price(x[0])}</span><span>${fmt(x[1], +x[1] < 10 ? 3 : 1)}</span></div>`;
      const t = tickerOf(shared.symbol);
      const mid = t ? t.price : bids.length && asks.length ? (+bids[0][0] + +asks[asks.length - 1][0]) / 2 : null;
      box.innerHTML = `
        <div class="head"><span>Цена</span><span>Кол-во</span></div>
        ${asks.map((x) => row(x, "ask")).join("")}
        <div class="mid ${t ? tone(t.change) : ""}">${price(mid)}<small>${t && t.context && t.context.mark ? "Маркировка " + price(t.context.mark) : "&nbsp;"}</small></div>
        ${bids.map((x) => row(x, "bid")).join("")}
        <div class="ratio"><div class="b" style="width:${bp}%">B ${bp}%</div><div class="s" style="width:${100 - bp}%">${100 - bp}% S</div></div>`;
    }

    function renderTab() {
      const box = $("tab");
      if (!box) return;
      const missionTab = el.querySelector('[data-tab="mission"]');
      if (missionTab) missionTab.hidden = !!state?.personal_demo;
      if (shared.tradeTab === "mission" && state?.personal_demo) {
        shared.tradeTab="positions";
        paintTabs();
      }
      const tab = shared.tradeTab;
      const pos = (state && state.positions) || [];
      const ords = (state && state.open_orders) || [];
      el.querySelector('[data-tab="positions"]').textContent = `Позиции (${pos.length})`;
      el.querySelector('[data-tab="orders"]').textContent = `Ордера (${ords.length})`;
      if (!state) {
        box.innerHTML = `<div class="empty">Загрузка счёта…</div>`;
        return;
      }
      if (tab === "positions") {
        box.innerHTML = pos.length
          ? pos
              .map((p) => {
                const t = tickerOf(p.symbol);
                const mark = t ? +t.price : NaN;
                const val = p.qty * (mark || p.entry);
                const roi = p.entry > 0 && !bad(p.unrealized) ? (p.unrealized / (p.qty * p.entry)) * 100 : NaN;
                return `<div class="item">
                  <div class="title">${coin(p.symbol, "sm")}${esc(p.symbol)}<span class="badge ${p.side === "Buy" ? "up" : "down"} ${p.side === "Buy" ? "up" : "down"}">${p.side === "Buy" ? "Лонг" : "Шорт"}</span>${p.in_mission ? '<span class="badge" style="background:var(--u-card2);color:var(--u-accent)">миссия</span>' : ""}<div class="grow"></div>
                    <button class="danger" data-close-pos="${esc(p.symbol)}">Закрыть</button></div>
                  <div class="grid3">
                    <div><small>Нереализ. P&L</small><b class="${tone(p.unrealized)}">${moneySigned(p.unrealized)}</b> <span class="quiet ${tone(roi)}">${bad(roi) ? "" : pct(roi)}</span></div>
                    <div><small>Объём</small>${fmt(p.qty, p.qty < 1 ? 4 : 3)}</div>
                    <div class="r"><small>Стоимость</small>${money(val)}</div>
                    <div><small>Вход</small>${price(p.entry)}</div>
                    <div><small>Цена</small>${price(mark)}</div>
                    <div class="r"><small>SL / TP</small><span class="down">${p.stop ? price(p.stop) : "—"}</span> / <span class="up">${p.take_profit ? price(p.take_profit) : "—"}</span></div>
                  </div></div>`;
              })
              .join("")
          : `<div class="empty">Открытых позиций нет</div>`;
      } else if (tab === "orders") {
        box.innerHTML = ords.length
          ? ords
              .map(
                (o) => `<div class="item"><div class="title">${coin(o.symbol, "sm")}${esc(o.symbol)}<span class="badge ${o.side === "Buy" ? "up" : "down"} ${o.side === "Buy" ? "up" : "down"}">${o.side === "Buy" ? "Покупка" : "Продажа"}</span><span class="quiet">${esc(o.orderType || "")}</span></div>
                <div class="grid3"><div><small>Цена</small>${price(o.price)}</div><div><small>Кол-во</small>${esc(o.qty)}</div><div class="r"><small>ID</small><span class="quiet">${esc(String(o.orderId || "").slice(-6))}</span></div></div></div>`,
              )
              .join("")
          : `<div class="empty">Активных ордеров нет</div>`;
      } else renderMission(box);
    }

    function renderMission(box) {
      const m = state.mission_full;
      const autoRow = auto
        ? `<div class="card row" style="margin-bottom:10px"><div class="grow"><b>Автотрейдинг</b><div class="quiet">Агенты сами ищут пары и торгуют в рамках лимитов${auto.enabled ? ` · позиций ${(auto.positions || []).length}/${auto.max_positions}, ордеров сегодня ${auto.orders_today}/${auto.max_orders_per_day}` : ""}</div></div>
           <button class="switch" role="switch" aria-checked="${!!auto.enabled}" data-act="autopilot" aria-label="Автотрейдинг"></button></div>`
        : "";
      if (m && m.status === "active") {
        const eq = +m.equity, b = +m.budget, t = +m.target;
        const prog = t > b ? Math.max(0, Math.min(100, ((eq - b) / (t - b)) * 100)) : 0;
        const left = m.deadline ? Math.max(0, (m.deadline - Date.now() / 1000) / 86400) : null;
        box.innerHTML = `${autoRow}<div class="card">
          <div class="row"><h3 class="grow">Миссия #${esc(m.id)}</h3><span class="badge" style="background:var(--u-up-bg);color:var(--u-up)">активна</span></div>
          <div class="muted" style="margin-top:4px;font-size:13px">${esc(m.goal || "")}</div>
          <div class="progress"><i style="width:${prog.toFixed(1)}%"></i></div>
          <div class="grid3"><div><small>Капитал миссии</small><b>${money(eq)}</b></div><div><small>Цель</small><b>${money(t, 0)}</b></div><div class="r"><small>Реализовано</small><b class="${tone(m.realized)}">${moneySigned(m.realized)}</b></div>
          <div><small>Бюджет риска</small>${money(b, 0)}</div><div><small>Осталось</small>${left == null ? "—" : fmt(left, 1) + " дн"}</div><div class="r"><small>Прогресс</small>${fmt(prog, 0)}%</div></div>
          ${m.log && m.log.length ? `<div class="log">${m.log.slice(-8).reverse().map((x) => `<div>${x.ts ? `<span class="quiet">${when(x.ts)}</span> ` : ""}${esc(x.text || x)}</div>`).join("")}</div>` : ""}
          <button class="danger block" data-act="stop-mission" style="margin-top:12px">Остановить миссию</button></div>`;
        return;
      }
      const ps = (presets && presets.presets) || [];
      const done = m && m.status !== "active" ? `<div class="note" style="margin-bottom:10px">Последняя миссия #${esc(m.id)}: ${esc(m.status)} · результат ${moneySigned(m.realized)} USDT</div>` : "";
      box.innerHTML = `${autoRow}${done}<div class="card">
        <h3>Миссия «возьми X → сделай Y»</h3>
        <div class="quiet" style="margin-top:4px">Бюджет ограничивает расчётный риск, но фактический убыток может быть больше. Достижение цели не гарантировано.${state.mode === "paper" ? " Сейчас демо-счёт." : ""}</div>
        <div class="presets">${
          ps.length
            ? ps.map((p) => `<button class="preset" data-preset="${p.budget}:${p.target}"><b>${fmt(p.budget, 0)}$ → ${fmt(p.target, 0)}$</b><small>риск ${fmt(p.budget, 0)} USDT · 7 дней</small></button>`).join("")
            : `<div class="quiet">${presets ? "Шаблоны недоступны по лимиту бюджета" : "Загрузка шаблонов…"}</div>`
        }</div>
        <div class="sep"></div>
        <div class="quiet">Своя миссия${presets && presets.max_budget ? ` · бюджет до ${fmt(presets.max_budget, 0)} USDT` : ""}</div>
        <div class="row" style="gap:6px">
          <div class="field grow"><label>Бюджет</label><input data-m="budget" inputmode="decimal" placeholder="10"></div>
          <div class="field grow"><label>Цель</label><input data-m="target" inputmode="decimal" placeholder="100"></div>
          <div class="field" style="width:86px"><label>Дней</label><input data-m="days" inputmode="numeric" placeholder="7"></div>
        </div>
        <button class="primary block" data-act="start-mission" style="margin-top:10px">Запустить миссию</button></div>`;
    }

    async function startMission(budget, target, days) {
      if (!(budget > 0 && target > budget)) return toast("Цель должна быть больше бюджета", true);
      const ok = await confirmSheet(
        "Запустить миссию?",
        `Бюджет риска <b style="color:#e9eef0">${fmt(budget, 2)} USDT</b> (расчётный), цель <b style="color:#e9eef0">${fmt(target, 2)} USDT</b>, срок ${fmt(days || 7, 0)} дн. Агенты будут открывать сделки сами. Фактический убыток может превысить бюджет, а достижение цели не гарантировано.`,
        "Запустить",
      );
      if (!ok) return;
      try {
        const body = { budget, target };
        if (days > 0) body.days = days;
        const r = await api("mission/start", body);
        toast(`Миссия #${r.mission_id} запущена`);
        await loadState();
      } catch (e) {
        toast(e.message, true);
      }
    }

    async function submit() {
      if (busy) return;
      const amount = val("amount"), stop = val("stop"), target = val("target");
      if (!(amount > 0)) return toast("Введите сумму", true);
      if (!(stop > 0 && target > 0)) return toast("Укажите стоп-лосс и тейк-профит — без стопа сделка не проходит риск-проверку", true);
      busy = true;
      renderHeader();
      try {
        const quoteStarted = Date.now();
        const q = await api("demo/preview", { symbol: shared.symbol, side: shared.side, amount, stop, target });
        const long = q.side === "Buy";
        const rr = Math.abs(q.target - q.entry) / Math.abs(q.entry - q.stop);
        sheet(
          `<h3>${long ? "Лонг" : "Шорт"} ${esc(q.symbol)} · демо</h3>
          <div style="display:grid;grid-template-columns:1fr 1fr;gap:10px 14px;font-size:14px">
            <div><small style="color:#5e6d73;display:block">Объём</small>${fmt(q.qty, q.qty < 1 ? 5 : 3)} ${esc(base(q.symbol))}</div>
            <div><small style="color:#5e6d73;display:block">Сумма</small>${fmt(q.qty * q.entry, 2)} USDT</div>
            <div><small style="color:#5e6d73;display:block">Цена входа ≈</small>${price(q.entry)}</div>
            <div><small style="color:#5e6d73;display:block">Прибыль / риск</small>${fmt(rr, 2)}</div>
            <div><small style="color:#5e6d73;display:block">Стоп-лосс</small><span style="color:#f0566a">${price(q.stop)}</span></div>
            <div><small style="color:#5e6d73;display:block">Тейк-профит</small><span style="color:#22c38e">${price(q.target)}</span></div>
            <div><small style="color:#5e6d73;display:block">Риск с комиссией</small>${fmt(q.risk, 2)} USDT</div>
            <div><small style="color:#5e6d73;display:block">Комиссии</small>${fmt(q.fees, 4)} USDT</div>
          </div>
          ${bad(q.gap) ? "" : `<div style="margin-top:10px;font-size:13px">Убыток при разрыве на 2 ATR за стопом · ${fmt(q.gap, 4)} USDT</div>`}
          <div style="color:#a6b7ba;font-size:12px;margin-top:10px"><span data-expiry>Расчёт действует 30 секунд.</span> Заявка рыночная, плечо 1×, исполняется на демо-счёте.</div>
          <div class="btns"><button data-close style="flex:1;background:#1b2428;color:#e9eef0;border:0;border-radius:10px;padding:11px;font:inherit">Отмена</button>
          <button data-ok style="flex:1;border:0;border-radius:10px;padding:11px;font:inherit;font-weight:700;color:#fff;background:${long ? "#22c38e" : "#f0566a"}">Подтвердить</button></div>`,
          (body, close) => {
            const ok = body.querySelector("[data-ok]");
            const expiry = body.querySelector("[data-expiry]");
            const expires = quoteStarted + 30000;
            const remaining = () => {
              if (!body.isConnected) { clearInterval(clock); return; }
              const seconds = Math.max(0, Math.ceil((expires - Date.now()) / 1000));
              if (expiry) expiry.textContent = seconds ? `Расчёт действует ещё ${seconds} с.` : "Расчёт истёк. Рассчитайте заявку заново.";
              if (!seconds) { ok.disabled = true; clearInterval(clock); }
            };
            const clock = setInterval(remaining, 500);
            remaining();
            ok.onclick = async () => {
              if (Date.now() >= expires) { remaining(); return; }
              clearInterval(clock);
              ok.disabled = true;
              ok.textContent = "Отправка…";
              try {
                const r = await api("demo/confirm", { token: q.token });
                close();
                toast(`Исполнено по ${price(r.price)}`);
                shared.tradeTab = "positions";
                paintTabs();
                loadState();
              } catch (e) {
                close();
                toast(e.message, true);
              }
            };
          },
        );
      } catch (e) {
        toast(e.message, true);
      } finally {
        busy = false;
        renderHeader();
      }
    }

    async function loadState() {
      try {
        state = await api("state");
      } catch (e) {
        state = { mode: "?", positions: [], open_orders: [], account_error: e.message };
      }
      if (!alive) return;
      renderHeader();
      renderTab();
      const amt = el.querySelector('[data-in="amount"]');
      if (amt && !amt.value && +state.available_usdt > 0) setPct(pctAmount);
    }
    async function loadBook() {
      try {
        book = await api(`book?symbol=${encodeURIComponent(shared.symbol)}`);
      } catch (e) {
        book = { error: e.message };
      }
      if (alive) renderBook();
    }
    async function loadQuote() {
      try {
        await tickers(api);
      } catch (_) {}
      if (alive) {
        renderHeader();
        recalc();
      }
    }
    async function loadAnalysis() {
      try {
        const d = await api(`chart?symbol=${encodeURIComponent(shared.symbol)}&interval=15`);
        analysis = d.analysis || null;
      } catch (_) {
        analysis = null;
      }
      if (!alive) return;
      const p = shared.preset;
      if (p && p.symbol === shared.symbol) {
        setVal("stop", price(p.stop).replace(/,/g, ""));
        setVal("target", price(p.target).replace(/,/g, ""));
        $("src").textContent = "по сигналу агента";
        shared.preset = null;
        recalc();
      } else if (!val("stop") && !val("target")) autoLevels(true);
    }
    async function loadMissionMeta() {
      try {
        presets = await api("mission/presets");
      } catch (_) {
        presets = { presets: [] };
      }
      try {
        auto = await api("autopilot");
      } catch (_) {
        auto = null;
      }
      if (alive && shared.tradeTab === "mission") renderTab();
    }

    async function onClick(e) {
      const b = e.target.closest("button");
      if (!b || !el.contains(b)) return;
      if (b.dataset.side) {
        shared.side = b.dataset.side;
        paintSide();
        autoLevels(true);
      } else if (b.dataset.pct) setPct(+b.dataset.pct);
      else if (b.dataset.tab) {
        shared.tradeTab = b.dataset.tab;
        paintTabs();
      } else if (b.dataset.closePos) {
        if (closeInFlight) return;
        const sym = b.dataset.closePos, visit = closeVisit;
        const p = state?.positions?.find(row => row.symbol === sym);
        if (!p) return;
        const paper = state.mode === "paper";
        const last = tickerOf(sym)?.price;
        const notional = p.qty * p.entry;
        const ratio = Number.isFinite(notional) && notional > 0 && Number.isFinite(p.unrealized)
          ? p.unrealized / notional * 100 : NaN;
        const pnl = closeMoney(p.unrealized) + (!hidden() && Number.isFinite(ratio) ? ` (${pct(ratio)})` : "");
        const rows = closeRows([
          ["Пара", sym], ["Сторона", p.side === "Buy" ? "Лонг" : p.side === "Sell" ? "Шорт" : "—"],
          ["Объём", closeQty(p.qty)], ["Цена входа", price(p.entry)], ["Последняя цена", price(last)],
          ["Нереализ. P&L", pnl],
        ]);
        closeInFlight = true;
        try {
          if (!(await confirmSheet("Закрыть позицию?", rows +
              "<div>Полное закрытие по рынку. Это оценка: цена исполнения, комиссии и итог могут отличаться.</div>", "Закрыть", true,
              cancel => { dismissClosePrompt = cancel; }))) return;
          dismissClosePrompt = null;
          if (!alive || visit !== closeVisit) return;
          const current = state?.positions?.find(row => row.symbol === sym);
          if (!current || current.opened !== p.opened || current.side !== p.side ||
              current.qty !== p.qty || current.entry !== p.entry || (state.mode === "paper") !== paper) {
            toast("Позиция изменилась. Проверьте данные и откройте подтверждение заново.", true);
            return;
          }
          const out = await api("close", paper && Number.isSafeInteger(p.opened) ? { symbol: sym, opened: p.opened } : { symbol: sym });
          if (!alive || visit !== closeVisit) return;
          const r = out?.receipt;
          if (out?.ok === true && out.status === "filled" && r?.symbol === sym && Number.isFinite(r.pnl)
              && Number.isFinite(r.exit) && r.exit > 0 && Number.isFinite(r.qty) && r.qty > 0) {
            const filled = [["Пара", sym], ["Исполненный объём", closeQty(r.qty)], ["Цена входа", price(r.entry)],
                            ["Цена исполнения", price(r.exit)], ["Реализованный P&L", closeMoney(r.pnl)]];
            if (Number.isFinite(r.fee_usdt)) filled.push([r.fee_estimated ? "Комиссии (оценка)" : "Комиссии (вход и выход)", money(r.fee_usdt, 6) + " USDT"]);
            dismissCloseSummary = closeSummary("Демо-позиция закрыта", closeRows(filled));
          } else if (out?.ok === true && out.status === "submitted") {
            dismissCloseSummary = closeSummary("Заявка отправлена", "Исполнение и P&L пока не подтверждены. Проверьте позиции и историю.");
          } else {
            toast("Нет подтверждения результата. Проверьте позиции и историю.", true);
          }
          loadState();
        } catch (err) {
          if (!alive || visit !== closeVisit) return;
          toast(`${err.message}. Проверьте позиции и историю перед повтором.`, true);
          loadState();
        } finally {
          if (visit === closeVisit) {
            dismissClosePrompt = null;
            closeInFlight = false;
          }
        }
      } else if (b.dataset.preset) {
        const [bu, ta] = b.dataset.preset.split(":").map(Number);
        startMission(bu, ta);
      } else if (b.dataset.act === "start-mission") {
        const g = (k) => parseFloat(String(el.querySelector(`[data-m="${k}"]`).value).replace(",", "."));
        startMission(g("budget"), g("target"), g("days"));
      } else if (b.dataset.act === "stop-mission") {
        if (!(await confirmSheet("Остановить миссию?", "Агенты закроют позиции миссии и прекратят торговлю по ней.", "Остановить", true))) return;
        try {
          await api("mission/stop", {});
          toast("Миссия остановлена");
        } catch (err) {
          toast(err.message, true);
        }
        loadState();
      } else if (b.dataset.act === "autopilot" && auto) {
        const next = !auto.enabled;
        if (next && !(await confirmSheet("Включить автотрейдинг?", "Агенты будут сами искать пары по рынку и открывать сделки в рамках лимитов риска.", "Включить"))) return;
        try {
          auto = await api("autopilot", { enabled: next });
        } catch (err) {
          toast(err.message, true);
        }
        renderTab();
      } else if (b.dataset.act === "auto") autoLevels(false);
      else if (b.dataset.act === "submit") submit();
      else if (b.dataset.act === "chart") go(ctx, "chart");
      else if (b.dataset.act === "pair") {
        const sym = await pickPair(api, shared.symbol);
        if (!sym || !alive) return;
        setSymbol(ctx, sym);
        analysis = null;
        book = null;
        layout();
        renderHeader();
        loadBook();
        loadQuote();
        loadAnalysis();
        if (state && +state.available_usdt > 0) setPct(pctAmount);
      }
    }
    function onInput(e) {
      const k = e.target.dataset && e.target.dataset.in;
      if (!k) return;
      if (k === "pct") setPct(+e.target.value);
      else {
        if (k === "amount") {
          const avail = state ? +state.available_usdt : NaN;
          const r = el.querySelector('[data-in="pct"]');
          if (r && avail > 0) r.value = Math.min(100, (val("amount") / avail) * 100) || 0;
        }
        if (k === "stop" || k === "target") $("src").textContent = "вручную";
        recalc();
      }
    }

    return {
      mount(node, c) {
        el = node;
        ctx = c || {};
        api = apiOf(ctx);
        shared.symbol = symbolOf(ctx);
        alive = true;
        el.classList.add("uit");
        layout();
        el.addEventListener("click", onClick);
        el.addEventListener("input", onInput);
        loadQuote();
        loadState();
        loadBook();
        loadAnalysis();
        loadMissionMeta();
        timers.push(setInterval(() => !document.hidden && loadBook(), 2000));
        timers.push(setInterval(() => !document.hidden && loadQuote(), 5000));
        timers.push(setInterval(() => !document.hidden && loadState(), 8000));
        timers.push(setInterval(() => !document.hidden && shared.tradeTab === "mission" && loadMissionMeta(), 15000));
      },
      unmount() {
        ++closeVisit;
        closeInFlight = false;
        dismissClosePrompt?.();
        dismissClosePrompt = null;
        dismissCloseSummary?.();
        dismissCloseSummary = null;
        alive = false;
        timers.forEach(clearInterval);
        timers = [];
        if (el) {
          el.removeEventListener("click", onClick);
          el.removeEventListener("input", onInput);
          el.innerHTML = "";
          el.classList.remove("uit");
        }
      },
    };
  }

  // ============================================================
  // ЭКРАН «АКТИВЫ»
  // ============================================================
  function AssetsScreen() {
    let el, ctx, api, alive = false, timers = [], state = null, tab = "assets", err = "";
    const $ = (p) => el.querySelector(`[data-part="${p}"]`);

    function spark(hist) {
      const pts = (hist || []).filter((x) => Array.isArray(x) && Number.isFinite(+x[1])).map((x) => +x[1]);
      if (pts.length < 2) return "";
      const min = Math.min(...pts), max = Math.max(...pts), w = 110, h = 44;
      const span = max - min || 1;
      const d = pts.map((v, i) => `${((i / (pts.length - 1)) * w).toFixed(1)},${(h - 4 - ((v - min) / span) * (h - 8)).toFixed(1)}`).join(" ");
      const color = pts[pts.length - 1] >= pts[0] ? "#22c38e" : "#f0566a";
      return `<svg class="spark" viewBox="0 0 ${w} ${h}" preserveAspectRatio="none" aria-label="Капитал за неделю"><polyline points="${d}" fill="none" stroke="${color}" stroke-width="1.6" stroke-linejoin="round"/></svg>`;
    }

    function render() {
      if (!el) return;
      const s = state;
      if (!s) {
        el.innerHTML = err ? `<div class="note err">${esc(err)}</div>` : `<div class="empty">Загрузка счёта…</div>`;
        return;
      }
      const eq = +s.equity_usdt, av = +s.available_usdt;
      const used = eq - av;
      const btc = tickerOf("BTCUSDT");
      const perf = s.performance || {};
      const dayPct = +perf.day_pnl_pct;
      const dayUsd = Number.isFinite(dayPct) && eq > 0 ? eq - eq / (1 + dayPct / 100) : NaN;
      const pos = s.positions || [];
      const unreal = pos.reduce((a, p) => a + (+p.unrealized || 0), 0);
      const closed = s.closed || [];
      const hide = hidden();
      el.innerHTML = `
        ${s.account_error ? `<div class="note err" style="margin-bottom:10px">${esc(s.account_error)}</div>` : ""}
        ${err ? `<div class="note warn" style="margin-bottom:10px">${esc(err)}</div>` : ""}
        <div class="row" style="align-items:flex-start">
          <div class="total grow">
            <small>${s.personal_demo ? "Мой демо-счёт" : "Общие активы"} <button class="eye" data-act="hide" aria-label="${hide ? "Показать суммы" : "Скрыть суммы"}" aria-pressed="${hide}">${hide ? ICON.eyeOff : ICON.eye}</button>
              <span class="tag ${s.mode === "live" ? "live" : "demo"}">${s.mode === "paper" ? "Демо" : s.mode === "live" ? "Реальный" : esc(s.mode)}</span></small>
            <div class="big">${money(eq)}<span>USDT</span></div>
            <div class="btc">≈ ${hide ? "••••" : btc && eq > 0 ? fmt(eq / +btc.price, 6) : "—"} BTC</div>
          </div>
          ${hide ? "" : spark(s.equity_history)}
        </div>
        <div style="margin-top:6px;font-size:13px">P&L за сегодня <span class="${tone(dayUsd)}">${bad(dayUsd) ? "—" : `${moneySigned(dayUsd)} USDT (${pct(dayPct)})`}</span></div>
        <div class="pair2">
          <div><small>Доступно</small><b>${money(av)}</b> <span class="quiet">USDT</span></div>
          <div><small>В позициях и ордерах</small><b>${money(used)}</b> <span class="quiet">USDT</span></div>
          <div><small>Нереализованный P&L</small><b class="${tone(unreal)}">${moneySigned(unreal)}</b></div>
          <div><small>Просадка от пика</small><b>${bad(perf.dd_pct) ? "—" : fmt(perf.dd_pct, 2) + "%"}</b></div>
        </div>
        <div class="actions">
          <button data-go="trade"><span class="ic main">${ICON.trade}</span>Торговать</button>
          <button data-go="chart"><span class="ic">${ICON.chart}</span>График</button>
          ${s.personal_demo ? `<button data-go="desk"><span class="ic">${ICON.robot}</span>Анализ</button>` : `<button data-go="mission"><span class="ic">${ICON.target}</span>Миссия</button>`}
          <button data-act="kill"><span class="ic" style="color:var(--u-down)">${ICON.stop}</span>Стоп всё</button>
        </div>
        ${s.mission_full && s.mission_full.status === "active" ? missionCard(s.mission_full) : ""}
        <div class="tabs" role="tablist">
          <button role="tab" data-tab="assets" aria-selected="${tab === "assets"}">Активы</button>
          <button role="tab" data-tab="history" aria-selected="${tab === "history"}">История (${closed.length})</button>
          <button role="tab" data-tab="limits" aria-selected="${tab === "limits"}">Лимиты</button>
          ${window.TradeStats ? `<button role="tab" data-tab="stats" aria-selected="${tab === "stats"}">Статистика</button>` : ""}
        </div>
        <div>${tab === "assets" ? assetList(s) : tab === "history" ? history(closed) : tab === "stats" && window.TradeStats ? window.TradeStats.html(api, render, hide) : limits(s)}</div>`;
    }

    function missionCard(m) {
      const eq = +m.equity, b = +m.budget, t = +m.target;
      const prog = t > b ? Math.max(0, Math.min(100, ((eq - b) / (t - b)) * 100)) : 0;
      return `<button class="card block" data-go="mission" style="text-align:left;margin-top:12px">
        <div class="row"><b class="grow">Миссия #${esc(m.id)}: ${money(b, 0)} → ${money(t, 0)} USDT</b><span class="quiet">${fmt(prog, 0)}%</span></div>
        <div class="progress"><i style="width:${prog.toFixed(1)}%"></i></div>
        <div class="quiet">Капитал миссии ${money(eq)} · реализовано <span class="${tone(m.realized)}">${moneySigned(m.realized)}</span></div></button>`;
    }

    function assetList(s) {
      const pos = s.positions || [];
      const rows = [
        `<div class="asset">${coin("USDTUSDT")}<div class="grow"><b>USDT</b><div class="quiet">Tether · доступно ${money(s.available_usdt)}</div></div>
          <div class="r"><b>${money(s.equity_usdt)}</b><div class="quiet">${money(s.equity_usdt)} USD</div></div></div>`,
      ];
      for (const p of pos) {
        const t = tickerOf(p.symbol);
        const mark = t ? +t.price : +p.entry;
        const value = p.qty * mark;
        const roi = p.entry > 0 && !bad(p.unrealized) ? (p.unrealized / (p.qty * p.entry)) * 100 : NaN;
        rows.push(`<button class="asset block" data-sym="${esc(p.symbol)}" style="text-align:left">${coin(p.symbol)}
          <div class="grow"><b>${esc(base(p.symbol))}</b> <span class="badge ${p.side === "Buy" ? "up" : "down"} ${p.side === "Buy" ? "up" : "down"}">${p.side === "Buy" ? "Лонг" : "Шорт"}</span>
            <div class="quiet">${fmt(p.qty, p.qty < 1 ? 4 : 3)} · вход ${price(p.entry)}</div></div>
          <div class="r"><b>${money(value)}</b><div class="${tone(p.unrealized)}" style="font-size:12px">${moneySigned(p.unrealized)} ${bad(roi) ? "" : "(" + pct(roi) + ")"}</div></div></button>`);
      }
      return rows.join('<div class="sep" style="margin:0"></div>') + (pos.length ? "" : `<div class="quiet" style="padding:6px 0 10px">Открытых позиций нет — весь капитал в USDT.</div>`);
    }

    function history(closed) {
      if (!closed.length) return `<div class="empty">Закрытых сделок пока нет</div>`;
      const total = closed.reduce((a, c) => a + (+c.pnl || 0), 0);
      const wins = closed.filter((c) => +c.pnl > 0).length;
      return `<div class="card grid3" style="margin:0 0 6px"><div><small>Итог</small><b class="${tone(total)}">${moneySigned(total)}</b></div>
          <div><small>Сделок</small><b>${closed.length}</b></div><div class="r"><small>В плюс</small><b>${fmt((wins / closed.length) * 100, 0)}%</b></div></div>
        ${closed
          .slice(0, 50)
          .map(
            (c) => `<div class="item row">${coin(c.symbol, "sm")}<div class="grow"><b>${esc(c.symbol)}</b><div class="quiet">${when(c.ts)} · ${price(c.entry)} → ${price(c.exit)}</div></div>
              <b class="${tone(c.pnl)}">${moneySigned(c.pnl)}</b></div>`,
          )
          .join("")}`;
    }

    function limits(s) {
      const L = s.limits || {};
      const pctv = (x) => (bad(x) ? "—" : fmt(x, 2) + "%");
      const rows = [
        ["Риск на сделку", bad(L.risk_per_trade_pct) ? "—" : fmt(L.risk_per_trade_pct, 2) + "% капитала"],
        ["Дневной лимит убытка", pctv(L.daily_loss_pct)],
        ["Стоп по просадке", pctv(L.max_drawdown_pct)],
        ["Макс. позиций", bad(L.max_open_positions) ? "—" : fmt(L.max_open_positions, 0)],
        ["Ордеров сегодня", `${bad(s.orders_today) ? "—" : fmt(s.orders_today, 0)} из ${bad(L.max_orders_per_day) ? "—" : fmt(L.max_orders_per_day, 0)}`],
        ["Макс. плечо", bad(L.max_leverage) ? "—" : fmt(L.max_leverage, 1) + "×"],
        ["Мин. прибыль/риск", bad(L.min_reward_risk) ? "—" : fmt(L.min_reward_risk, 1)],
        ["Тормоза", s.brakes || "нет"],
      ];
      return `<div class="card">${rows.map(([k, v]) => `<div class="kv" style="font-size:13px"><span>${esc(k)}</span><b>${esc(v)}</b></div>`).join("")}</div>
        ${s.paused ? `<button class="secondary block" data-act="resume" style="margin-top:10px">Снять паузу</button>` : ""}`;
    }

    async function load() {
      try {
        await tickers(api).catch(() => null);
        state = await api("state");
        err = "";
      } catch (e) {
        err = "Счёт не обновлён: " + e.message;
      }
      if (alive) render();
    }

    async function onClick(e) {
      const b = e.target.closest("button");
      if (!b || !el.contains(b)) return;
      if (b.dataset.tab) {
        tab = b.dataset.tab;
        render();
      } else if (window.TradeStats && window.TradeStats.click(b, api, render)) {
        // период статистики (модуль trade-stats)
      } else if (b.dataset.act === "hide") {
        try {
          localStorage.setItem(HIDE_KEY, hidden() ? "0" : "1");
        } catch (_) {}
        render();
      } else if (b.dataset.go) {
        if (b.dataset.go === "mission") {
          shared.tradeTab = "mission";
          go(ctx, "trade");
        } else go(ctx, b.dataset.go);
      } else if (b.dataset.sym) {
        setSymbol(ctx, b.dataset.sym);
        go(ctx, "chart");
      } else if (b.dataset.act === "kill") {
        if (!(await confirmSheet("Аварийная остановка", "Закрыть все позиции, остановить миссию и торговлю агентов?", "Остановить всё", true))) return;
        try {
          const r = await api("kill", {});
          toast("Остановлено. Закрыто: " + ((r.closed || []).join(", ") || "нет позиций"));
        } catch (err2) {
          toast(err2.message, true);
        }
        load();
      } else if (b.dataset.act === "resume") {
        try {
          await api("resume", {});
          toast("Пауза снята");
        } catch (err2) {
          toast(err2.message, true);
        }
        load();
      }
    }

    return {
      mount(node, c) {
        el = node;
        ctx = c || {};
        api = apiOf(ctx);
        alive = true;
        el.classList.add("uit");
        el.addEventListener("click", onClick);
        render();
        load();
        timers.push(setInterval(() => !document.hidden && load(), 8000));
      },
      unmount() {
        alive = false;
        timers.forEach(clearInterval);
        timers = [];
        if (el) {
          el.removeEventListener("click", onClick);
          el.innerHTML = "";
          el.classList.remove("uit");
        }
      },
    };
  }

  // Один экземпляр на экран: оболочка зовёт mount при входе на вкладку и unmount при уходе.
  function screen(factory) {
    let inst = null;
    return {
      mount(el, ctx) {
        if (inst) inst.unmount();
        inst = factory();
        inst.mount(el, ctx);
      },
      unmount() {
        if (inst) inst.unmount();
        inst = null;
      },
    };
  }
  window.UITrade = {
    version: 1,
    chart: screen(ChartScreen),
    trade: screen(TradeScreen),
    assets: screen(AssetsScreen),
    _test: { sma, ema, boll, fmt, price },
  };
})();
