"use strict";
/*
 * Экраны «Главная» и «Рынки» Mini App.
 * Контракт: window.UIHome = { home, markets }, у каждого mount(el, ctx) / unmount().
 * ctx = { api(path, opts) → Promise<JSON>, symbol, setSymbol(sym), go(screen) }.
 * Плюс общий помощник window.UICoin.icon(symbol, size) — иконка по базовому тикеру из локального
 * набора SVG (CC0), запасной вариант — кружок с буквами. Внешних запросов модуль не делает.
 */
(() => {
  const ROOT = new URL(".", document.currentScript?.src || location.href).href;
  // Иконки, которые лежат в ui-home/coins/*.svg. Проверяется тестом tests/test_ui_home.py.
  const COINS = new Set(
    (
    "0xbtc 1inch 2give aave abt actn ada add adx ae aeon aeur agi agrs aion algo amb amp ampl ankr " +
    "ant appc ardr arg ark arn ary ast atlas atom audr aury avax aywa bab bal band bat bay " +
    "bcbc bcc bcd bch bcio bcn bco bcpt bdl beam bela bix blcn blk block blz bnb bnt bnty booty bos bpt " +
    "bq brd bsd btc btcd btch btcp btcz btdx btg btm bts btt btx burst bze call cc cdn cdt cenz chain " +
    "chat chips chsb chz cix clam cloak cmm cmt cnd cnx cny cob colx comp coqui cred crpt crv crw cs ctr " +
    "ctxc cvc dai dash dat data dbc dcn dcr deez dent dew dgb dgd dlt dnt dock doge dot drgn drop dta dth " +
    "dtr ebst eca edg edo edoge ela elec elf elix ella emb emc emc2 eng enj entrp eon eop eos eqli equa " +
    "etc eth ethos etn etp eur evx exmo exp fair fida fil fjc fldc flo flux fsn ftc fuel fun game gas gbp " +
    "gbx gbyte generic gin glxt gmt gno gnt gold grc grin grs grt gsc gto gup gusd gvt gxs gzr hight hns " +
    "hodl hot hpb hsr ht html huc husd hush icn icp icx ignis ilk ink ins ion iop iost iotx iq itc jnt " +
    "jpy kcs kin kmd knc krb ksm lbc lend leo link lkk loom lpt lrc lsk ltc lun maid mana matic max mcap " +
    "mco mda mds med meetone mft miota mith mkr mln mnx mnz moac mod mona msr mth mtl music mzc nano nas " +
    "nav ndz nebl neo neos neu nexo ngc nio nkn nlc2 nlg nmc npxs ntbc nuls nxs nxt oax ok omg omni one " +
    "ong ont oot ost ox oxt oxy part pasc pasl pax paxg pay payx pink pirl pivx plr poa poe polis poly " +
    "pot powr ppc ppp ppt pre prl pungo pura qash qiwi qlc qnt qrl qsp qtum r rads rap ray rcn rdd rdn " +
    "ren rep repv2 req rhoc ric rise rlc rpx rub rvn ryo safe safemoon sai salt san sand sbd sberbank sc " +
    "ser shift sib sin skl sky slr sls smart sngls snm snt snx soc sol spacehbit spank sphtx stak start " +
    "steem storj storm stox stq strat stx sub sumo sushi sys taas tau tbx tel ten tern tgch theta tix tkn " +
    "tks tnb tnc tnt tomo tpay trig trtl trx tusd tzc ubq uma uni unity usd usdc usdt utk veri vet via " +
    "vib vibe vivo vrc vrsc vtc vtho wabi wan waves wax wbtc wgr wicc wings wpr wtc x xas xbc xbp xby xcp " +
    "xdn xem xin xlm xmcc xmg xmo xmr xmy xp xpa xpm xpr xrp xsg xtz xuc xvc xvg xzc yfi yoyow zcl zec " +
    "zel zen zest zil zilla zrx "
    )
      .trim()
      .split(/\s+/),
  );
  const MEMES = new Set(
    "DOGE SHIB PEPE FLOKI BONK WIF BOME MEME TURBO NEIRO POPCAT MEW BRETT MOG BABYDOGE PNUT GOAT ACT CHILLGUY FARTCOIN SPX MOODENG TRUMP PENGU DOGS NOT HMSTR CAT SATS ORDI MYRO WEN SLERF PONKE GIGA LADYS COQ AIDOGE".split(" "),
  );

  const esc = (x) =>
    String(x ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" })[c]);
  const finite = (x) => x != null && x !== "" && Number.isFinite(+x);
  const fixed = (x, d) =>
    finite(x) ? Number(x).toLocaleString("en-US", { minimumFractionDigits: d, maximumFractionDigits: d }) : "—";
  const money = (x) => fixed(x, 2);
  const digits = (x) => Math.min(10, Math.max(2, 4 - Math.floor(Math.log10(Math.abs(+x) || 1))));
  const price = (x) => (finite(x) ? fixed(x, digits(x)) : "—");
  const compact = (x) =>
    finite(x) ? Intl.NumberFormat("en-US", { notation: "compact", maximumFractionDigits: 2 }).format(+x) : "—";
  const pct = (x) => (finite(x) ? (+x > 0 ? "+" : "") + fixed(x, 2) + "%" : "—");
  const signed = (x) => (finite(x) ? (+x > 0 ? "+" : "") + money(x) : "—");
  const tone = (x) => (!finite(x) || +x === 0 ? "" : +x > 0 ? "up" : "down");
  const changePct = (t) => (finite(t.change) ? +t.change * 100 : null);
  const ago = (ts) => {
    const s = Math.max(0, Math.round(Date.now() / 1000 - ts));
    return s < 5 ? "только что" : s < 60 ? s + " с назад" : Math.round(s / 60) + " мин назад";
  };

  // --- Иконки монет ---------------------------------------------------------------------------
  function baseOf(symbol) {
    let base = String(symbol || "").toUpperCase().replace(/(USDT|USDC|PERP)$/, "");
    // Множители Bybit: 1000PEPE, 10000SATS, SHIB1000 → PEPE, SATS, SHIB.
    const trimmed = base.replace(/^1(0{2,})(?=[A-Z])/, "").replace(/(?<=[A-Z])1(0{2,})$/, "");
    return trimmed || base || "?";
  }
  const PALETTE = ["#2e6a6e", "#3b5888", "#634c8c", "#8a6638", "#357a5c", "#7c4665", "#4d6b2f", "#8a4a3a"];
  function coinIcon(symbol, size = 32) {
    const base = baseOf(symbol);
    const key = base.toLowerCase();
    const letters = base.replace(/[^A-Z0-9]/g, "").slice(0, 3) || "?";
    const color = PALETTE[[...base].reduce((h, c) => (31 * h + c.charCodeAt(0)) >>> 0, 7) % PALETTE.length];
    const fs = Math.round(size * (letters.length > 2 ? 0.3 : 0.38));
    const img = COINS.has(key)
      ? `<img src="${ROOT}coins/${key}.svg" alt="" loading="lazy" decoding="async" onerror="this.remove()">`
      : "";
    return `<span class="uh-coin" style="--uh-size:${size}px" aria-hidden="true"><i style="background:${color};font-size:${fs}px">${esc(letters)}</i>${img}</span>`;
  }
  window.UICoin = { icon: coinIcon, base: baseOf, has: (symbol) => COINS.has(baseOf(symbol).toLowerCase()) };

  // --- Иконки интерфейса (свои, чтобы модуль не зависел от спрайта index.html) -------------------
  const ICONS = {
    home: '<path d="M3 11.5 12 4l9 7.5M5.5 9.5V20h5v-6h3v6h5V9.5"/>',
    search: '<circle cx="10.5" cy="10.5" r="6.5"/><path d="m16 16 5 5"/>',
    eye: '<path d="M2 12s3.6-7 10-7 10 7 10 7-3.6 7-10 7S2 12 2 12Z"/><circle cx="12" cy="12" r="3"/>',
    eyeOff: '<path d="M3 3l18 18M10.6 5.1A10.7 10.7 0 0 1 12 5c6.4 0 10 7 10 7a17 17 0 0 1-3.2 4M6.6 6.6A17 17 0 0 0 2 12s3.6 7 10 7a10 10 0 0 0 5.4-1.6M9.9 9.9a3 3 0 0 0 4.2 4.2"/>',
    candles: '<path d="M7 3v4m0 9v5M17 3v7m0 8v3"/><rect x="4" y="7" width="6" height="9" rx="1"/><rect x="14" y="10" width="6" height="8" rx="1"/>',
    market: '<path d="M3 20V4m0 16h18M7 14l4-5 4 3 6-8"/>',
    robot: '<rect x="4" y="8" width="16" height="12" rx="3"/><path d="M12 4v4M9 13h.01M15 13h.01M9 17h6"/>',
    spark: '<path d="M10 3c1 7 2 8 9 9-7 1-8 2-9 9-1-7-2-8-9-9 7-1 8-2 9-9Z"/>',
    wallet: '<path d="M20 9V7H5a2 2 0 1 1 0-4h12v4M3 5v13q0 2 2 2h15v-4"/><rect x="14" y="10" width="8" height="6" rx="2"/>',
    target: '<circle cx="12" cy="12" r="9"/><circle cx="12" cy="12" r="5"/><circle cx="12" cy="12" r="1"/>',
    star: '<path d="m12 2.8 2.9 5.9 6.5.9-4.7 4.6 1.1 6.5-5.8-3.1-5.8 3.1 1.1-6.5-4.7-4.6 6.5-.9z"/>',
    chevron: '<path d="m9 6 6 6-6 6"/>',
    sort: '<path d="m8 9 4-4 4 4M8 15l4 4 4-4"/>',
    fire: '<path d="M12 3s5 4.5 5 9.5a5 5 0 0 1-10 0c0-2 1-3.5 1-3.5s.5 2 2 2.5C10 8 12 3 12 3Z"/>',
  };
  const svg = (name, cls = "") =>
    `<svg class="uh-i ${cls}" viewBox="0 0 24 24" aria-hidden="true">${ICONS[name] || ""}</svg>`;

  // --- Общие помощники экранов ----------------------------------------------------------------
  function toast(root, text) {
    let el = root.querySelector(".uh-toast");
    if (!el) {
      el = document.createElement("div");
      el.className = "uh-toast";
      el.setAttribute("role", "status");
      root.append(el);
    }
    el.textContent = text;
    el.hidden = false;
    clearTimeout(el._t);
    el._t = setTimeout(() => (el.hidden = true), 3500);
  }
  function poller(fn, ms) {
    let timer = null;
    let alive = true;
    const tick = async () => {
      if (!alive) return;
      if (!document.hidden) await fn().catch(() => {});
      if (alive) timer = setTimeout(tick, ms);
    };
    tick();
    return () => {
      alive = false;
      clearTimeout(timer);
    };
  }
  function sparkline(points, w = 120, h = 36) {
    const values = (points || []).map((p) => +(Array.isArray(p) ? p[1] : p)).filter(Number.isFinite);
    if (values.length < 2) return "";
    const lo = Math.min(...values),
      hi = Math.max(...values),
      span = hi - lo || 1;
    const path = values
      .map((v, i) => `${i ? "L" : "M"}${((i / (values.length - 1)) * w).toFixed(1)} ${(h - 3 - ((v - lo) / span) * (h - 6)).toFixed(1)}`)
      .join(" ");
    const cls = values.at(-1) >= values[0] ? "up" : "down";
    return `<svg class="uh-spark ${cls}" viewBox="0 0 ${w} ${h}" preserveAspectRatio="none" aria-hidden="true"><path d="${path}"/></svg>`;
  }
  const PRIVACY_KEY = "uh-hide-money";
  const isHidden = () => {
    try {
      return localStorage.getItem(PRIVACY_KEY) === "1";
    } catch {
      return false;
    }
  };
  const setHidden = (v) => {
    try {
      localStorage.setItem(PRIVACY_KEY, v ? "1" : "0");
    } catch {}
  };
  const liquid = (t) => finite(t.turnover) && +t.turnover >= 1e6 && finite(t.price) && finite(t.change);
  const MODES = { paper: "Демо", live: "Реальный счёт", testnet: "Testnet" };

  // ============================================================================================
  // Главная
  // ============================================================================================
  const home = (() => {
    let el, ctx, stops = [];
    let tickers = [], marketTime = 0, marketError = "";
    let account = null, accountError = "";
    let favorites = [], presets = null, autopilot = null;
    let movers = "up", widget = "top", confirming = null, busy = false;

    async function loadMarkets() {
      try {
        const data = await ctx.api("markets");
        tickers = Array.isArray(data.tickers) ? data.tickers : [];
        marketTime = data.time || Date.now() / 1000;
        marketError = tickers.length ? "" : "Котировки недоступны";
      } catch (e) {
        marketError = e.message || "Котировки недоступны";
      }
      renderMarket();
    }
    async function loadAccount() {
      try {
        account = await ctx.api("state");
        accountError = account.account_error || "";
      } catch (e) {
        accountError = e.message || "Состояние счёта недоступно";
      }
      renderAccount();
    }
    async function loadExtras() {
      const [fav, pre, ap] = await Promise.allSettled([ctx.api("favorites"), ctx.api("mission/presets"), ctx.api("autopilot")]);
      if (fav.status === "fulfilled") favorites = fav.value.symbols || [];
      if (pre.status === "fulfilled") presets = pre.value;
      if (ap.status === "fulfilled") autopilot = ap.value;
      renderAccount();
      renderMarket();
    }

    function skeleton() {
      el.innerHTML = `
        <div class="uh-home">
          <button class="uh-searchbar" data-uh-go="markets" data-uh-focus="1">${svg("search")}<span>Найти монету или пару</span></button>
          <section class="uh-card uh-balance" data-uh-part="balance"></section>
          <nav class="uh-actions" aria-label="Быстрые действия">
            ${[
              ["trade", "candles", "Терминал"],
              ["markets", "market", "Рынки"],
              ["lab", "robot", "Автотрейд"],
              ["agent", "spark", "Агент"],
              ["assets", "wallet", "Активы"],
            ]
              .map(([go, ic, label]) => `<button data-uh-go="${go}"><span class="uh-action-ic">${svg(ic)}</span>${label}</button>`)
              .join("")}
          </nav>
          <section class="uh-card" data-uh-part="mission"></section>
          <section data-uh-part="positions"></section>
          <section class="uh-card" data-uh-part="movers"></section>
          <section class="uh-card" data-uh-part="widget"></section>
          <p class="uh-foot">Данные рынка — публичные котировки биржи, USDT-бессрочные контракты. Торговля по умолчанию в демо-режиме.</p>
        </div>`;
    }
    const part = (name) => el?.querySelector(`[data-uh-part="${name}"]`);

    function renderAccount() {
      if (!el) return;
      const a = account;
      const hide = isHidden();
      const mask = (v) => (hide ? "••••" : v);
      const positions = Array.isArray(a?.positions) ? a.positions : [];
      const upnl = positions.reduce((s, p) => s + (+p.unrealized || 0), 0);
      const day = a?.performance?.day_pnl_pct;
      const bal = part("balance");
      if (!a && !accountError) bal.innerHTML = `<div class="uh-skel"></div><div class="uh-skel short"></div>`;
      else if (accountError && !finite(a?.equity_usdt))
        bal.innerHTML = `<div class="uh-row"><span class="uh-muted">Общий капитал</span></div><div class="uh-empty">Баланс недоступен. ${esc(accountError)}</div>`;
      else
        bal.innerHTML = `
          <div class="uh-row">
            <span class="uh-muted">Общий капитал</span>
            <button class="uh-ghost" data-uh-privacy aria-pressed="${hide}" aria-label="${hide ? "Показать суммы" : "Скрыть суммы"}">${svg(hide ? "eyeOff" : "eye")}</button>
            <span class="uh-mode ${a.mode === "live" ? "live" : ""}">${esc(MODES[a.mode] || a.mode || "")}</span>
          </div>
          <div class="uh-equity-row">
            <div>
              <div class="uh-equity">${mask(money(a.equity_usdt))}<small> USDT</small></div>
              <div class="uh-sub">Открытый P&amp;L <b class="${hide ? "" : tone(upnl)}">${mask(signed(upnl))}</b>
                · за день <b class="${hide ? "" : tone(day)}">${mask(pct(day))}</b></div>
            </div>
            ${hide ? "" : sparkline((a.equity_history || []).slice(-48))}
          </div>
          <div class="uh-row uh-balance-foot">
            <div><small>Доступно</small><b>${mask(money(a.available_usdt))}</b></div>
            <div><small>Позиций</small><b>${positions.length}</b></div>
            <button class="uh-primary" data-uh-go="trade">Торговать</button>
          </div>
          ${a.halted || a.paused ? `<div class="uh-warn">${esc(a.halted || a.paused)}</div>` : ""}`;
      renderMission();
      renderPositions();
    }

    function renderMission() {
      const box = part("mission");
      if (!box) return;
      const m = account?.mission_full;
      const apOn = autopilot?.enabled ?? account?.autotrade;
      const ap = `<button class="uh-strip" data-uh-go="lab">${svg("robot")}<span>Автотрейд: <b class="${apOn ? "up" : ""}">${apOn ? "включён" : "выключен"}</b>${
        autopilot ? ` · позиций ${(autopilot.positions || []).length}/${autopilot.max_positions ?? "—"} · ордеров сегодня ${autopilot.orders_today ?? 0}` : ""
      }</span>${svg("chevron")}</button>`;
      if (m && m.status === "active") {
        const start = +m.budget || 0,
          goal = +m.target || 0,
          eq = +m.equity || 0;
        const progress = goal > 0 ? Math.max(0, Math.min(100, (eq / goal) * 100)) : 0;
        box.innerHTML = `
          <div class="uh-row"><h3>${svg("target")} Миссия</h3><button class="uh-link" data-uh-go="agent">Подробнее ${svg("chevron")}</button></div>
          <p class="uh-muted uh-clip">${esc(m.goal || `${start}$ → ${goal}$`)}</p>
          <div class="uh-bar"><i style="width:${progress.toFixed(1)}%"></i></div>
          <div class="uh-row uh-small"><span>Сейчас <b>${money(eq)}$</b></span><span>Цель <b>${money(goal)}$</b></span><span>Бюджет риска <b>${money(start)}$</b></span></div>
          ${ap}`;
        return;
      }
      const list = presets?.presets || [];
      const paper = account?.mode === "paper";
      const chips = list
        .map((p) => {
          const key = p.budget + ":" + p.target;
          const label = `${p.budget}$ → ${p.target}$`;
          if (confirming === key)
            return `<span class="uh-confirm"><button class="uh-primary" data-uh-start="${esc(key)}" ${busy ? "disabled" : ""}>Запустить ${esc(label)}</button><button class="uh-ghost" data-uh-cancel>Отмена</button></span>`;
          return `<button class="uh-chip" data-uh-preset="${esc(key)}" ${paper ? "" : "disabled"}>${esc(label)}</button>`;
        })
        .join("");
      box.innerHTML = `
        <div class="uh-row"><h3>${svg("target")} Миссии «возьми X → сделай Y»</h3></div>
        ${
          list.length
            ? `<div class="uh-chips">${chips}</div><small class="uh-muted">${
                paper
                  ? "Бюджет — максимальный убыток миссии. Команда агентов ведёт её через риск-менеджер."
                  : "Запуск миссий с главной доступен только в демо-режиме."
              }</small>`
            : `<small class="uh-muted">${presets ? "Шаблоны недоступны при текущем лимите." : "Загрузка шаблонов…"}</small>`
        }
        ${ap}`;
    }

    function renderPositions() {
      const box = part("positions");
      if (!box) return;
      const list = Array.isArray(account?.positions) ? account.positions : [];
      if (!list.length) {
        box.innerHTML = "";
        box.className = "";
        return;
      }
      const hide = isHidden();
      box.className = "uh-card";
      box.innerHTML = `<div class="uh-row"><h3>Открытые позиции</h3><button class="uh-link" data-uh-go="assets">Все ${svg("chevron")}</button></div>
        ${list
          .slice(0, 4)
          .map(
            (p) => `<button class="uh-line" data-uh-sym="${esc(p.symbol)}">${coinIcon(p.symbol, 26)}
            <span class="uh-name"><b>${esc(baseOf(p.symbol))}</b><small class="${p.side === "Buy" ? "up" : "down"}">${p.side === "Buy" ? "Лонг" : "Шорт"} · вход ${price(p.entry)}</small></span>
            <b class="${hide ? "" : tone(p.unrealized)}">${hide ? "••••" : signed(p.unrealized)}</b></button>`,
          )
          .join("")}`;
    }

    function renderMarket() {
      if (!el) return;
      const box = part("movers");
      const pool = tickers.filter(liquid);
      let top;
      if (movers === "vol") top = pool.slice().sort((a, b) => +b.turnover - +a.turnover);
      else {
        const sign = movers === "up" ? 1 : -1;
        top = pool.filter((t) => +t.change * sign > 0).sort((a, b) => sign * (+b.change - +a.change));
      }
      const tabs = [
        ["up", "Лидеры роста"],
        ["down", "Лидеры падения"],
        ["vol", "По объёму"],
      ];
      box.innerHTML = `
        <div class="uh-tabs" role="tablist">${tabs
          .map(([k, l]) => `<button role="tab" data-uh-movers="${k}" aria-selected="${movers === k}">${l}</button>`)
          .join("")}</div>
        ${
          top.length
            ? `<div class="uh-movers">${top
                .slice(0, 6)
                .map((t) => {
                  const ch = changePct(t);
                  return `<button class="uh-mover" data-uh-sym="${esc(t.symbol)}">${coinIcon(t.symbol, 34)}<b>${esc(baseOf(t.symbol))}</b>${
                    movers === "vol"
                      ? `<small>${compact(t.turnover)}</small>`
                      : `<small class="${tone(ch)}">${pct(ch)}</small>`
                  }</button>`;
                })
                .join("")}</div>`
            : `<div class="uh-empty">${esc(marketError || (tickers.length ? "Сейчас нет таких пар" : "Загрузка котировок…"))}</div>`
        }`;
      renderWidget();
    }

    function renderWidget() {
      const box = part("widget");
      if (!box) return;
      let rows;
      if (widget === "fav") rows = favorites.map((s) => tickers.find((t) => t.symbol === s)).filter(Boolean);
      else if (widget === "hot")
        rows = tickers
          .filter(liquid)
          .sort((a, b) => Math.abs(+b.change) * Math.log10(+b.turnover) - Math.abs(+a.change) * Math.log10(+a.turnover));
      else rows = tickers.slice();
      const tabs = [
        ["fav", "Избранное"],
        ["top", "Популярные"],
        ["hot", "Волатильные"],
      ];
      box.innerHTML = `
        <div class="uh-tabs" role="tablist">${tabs
          .map(([k, l]) => `<button role="tab" data-uh-widget="${k}" aria-selected="${widget === k}">${l}</button>`)
          .join("")}</div>
        <div class="uh-thead"><span>Пара / оборот</span><span>Цена</span><span>24 ч</span></div>
        ${
          rows.slice(0, 6).map(row).join("") ||
          `<div class="uh-empty">${esc(
            marketError || (widget === "fav" ? "Добавьте пары в избранное звёздочкой в «Рынках»" : "Загрузка котировок…"),
          )}</div>`
        }
        <button class="uh-more" data-uh-go="markets">Все рынки ${svg("chevron")}</button>
        ${marketTime ? `<small class="uh-muted uh-stamp">Обновлено ${ago(marketTime)}</small>` : ""}`;
    }

    function row(t) {
      const ch = changePct(t);
      return `<button class="uh-mrow" data-uh-sym="${esc(t.symbol)}">${coinIcon(t.symbol, 30)}
        <span class="uh-name"><b>${esc(baseOf(t.symbol))}<small>/USDT</small></b><small>${compact(t.turnover)} USDT</small></span>
        <span class="uh-price">${price(t.price)}</span><span class="uh-badge ${tone(ch)}">${pct(ch)}</span></button>`;
    }

    async function startMission(key) {
      const [budget, target] = key.split(":").map(Number);
      busy = true;
      renderMission();
      try {
        const r = await ctx.api("mission/start", { body: { budget, target } });
        toast(el, `Миссия запущена: ${r.budget ?? budget}$ → ${r.target ?? target}$`);
        confirming = null;
        await loadAccount();
      } catch (e) {
        toast(el, e.message || "Миссия не запущена");
      } finally {
        busy = false;
        renderMission();
      }
    }

    function onClick(event) {
      const b = event.target.closest("button");
      if (!b || !el.contains(b)) return;
      const d = b.dataset;
      if (d.uhGo) ctx.go(d.uhGo, d.uhFocus ? { focus: true } : undefined);
      else if (d.uhSym) ctx.setSymbol(d.uhSym);
      else if (d.uhMovers) {
        movers = d.uhMovers;
        renderMarket();
      } else if (d.uhWidget) {
        widget = d.uhWidget;
        renderWidget();
      } else if (d.uhPrivacy !== undefined) {
        setHidden(!isHidden());
        renderAccount();
      } else if (d.uhPreset) {
        confirming = d.uhPreset;
        renderMission();
      } else if (d.uhCancel !== undefined) {
        confirming = null;
        renderMission();
      } else if (d.uhStart && !busy) startMission(d.uhStart);
    }

    return {
      mount(target, context) {
        if (el) this.unmount();
        el = target;
        ctx = context;
        skeleton();
        renderAccount();
        renderMarket();
        el.addEventListener("click", onClick);
        stops = [poller(loadMarkets, 6000), poller(loadAccount, 10000), poller(loadExtras, 30000)];
      },
      unmount() {
        stops.forEach((s) => s());
        stops = [];
        el?.removeEventListener("click", onClick);
        el = null;
        confirming = null;
      },
    };
  })();

  // ============================================================================================
  // Рынки
  // ============================================================================================
  const markets = (() => {
    let el, ctx, stops = [];
    let tickers = [], marketTime = 0, marketError = "", favorites = [];
    let query = "", chip = "all", sortKey = "turnover", sortDir = -1, limit = 50;

    const CHIPS = [
      ["all", "Все"],
      ["fav", "Избранное"],
      ["up", "Рост"],
      ["down", "Падение"],
      ["meme", "Мемы"],
      ["new", "Малый объём"],
    ];

    async function load() {
      try {
        const data = await ctx.api("markets");
        tickers = Array.isArray(data.tickers) ? data.tickers : [];
        marketTime = data.time || Date.now() / 1000;
        marketError = tickers.length ? "" : "Котировки недоступны";
      } catch (e) {
        marketError = e.message || "Котировки недоступны";
      }
      renderList();
    }
    async function loadFavorites() {
      try {
        favorites = (await ctx.api("favorites")).symbols || [];
        renderList();
      } catch {}
    }

    function skeleton(focus) {
      el.innerHTML = `
        <div class="uh-markets">
          <div class="uh-row uh-head"><h1>Рынки</h1><span class="uh-muted">USDT-бессрочные · 24 ч</span></div>
          <label class="uh-search">${svg("search")}<input type="search" placeholder="Поиск: BTC, SOL, PEPE…" autocomplete="off" aria-label="Поиск пары" value="${esc(query)}"></label>
          <div class="uh-chips uh-scroll" role="tablist">${CHIPS.map(
            ([k, l]) => `<button class="uh-chip" role="tab" data-uh-chip="${k}" aria-selected="${chip === k}">${k === "fav" ? svg("star") : ""}${l}</button>`,
          ).join("")}</div>
          <div class="uh-breadth" data-uh-part="breadth"></div>
          <div class="uh-thead uh-sortable">
            <button data-uh-sort="turnover">Пара / оборот ${svg("sort")}</button>
            <button data-uh-sort="price">Цена ${svg("sort")}</button>
            <button data-uh-sort="change">24 ч ${svg("sort")}</button>
          </div>
          <div data-uh-part="list" class="uh-list"></div>
          <button class="uh-more" data-uh-more hidden>Показать ещё</button>
          <small class="uh-muted uh-stamp" data-uh-part="stamp"></small>
        </div>`;
      const input = el.querySelector(".uh-search input");
      input.addEventListener("input", () => {
        query = input.value;
        limit = 50;
        renderList();
      });
      if (focus) setTimeout(() => input.focus(), 50);
    }

    function filtered() {
      const q = query.replace(/[^a-z0-9]/gi, "").toUpperCase();
      let rows = tickers.filter((t) => !q || t.symbol.includes(q) || baseOf(t.symbol).includes(q));
      if (chip === "fav") rows = rows.filter((t) => favorites.includes(t.symbol));
      if (chip === "up") rows = rows.filter((t) => +t.change > 0);
      if (chip === "down") rows = rows.filter((t) => +t.change < 0);
      if (chip === "meme") rows = rows.filter((t) => MEMES.has(baseOf(t.symbol)));
      if (chip === "new") rows = rows.filter((t) => finite(t.turnover) && +t.turnover < 5e6);
      let key = sortKey,
        dir = sortDir;
      // Для «Рост»/«Падение» без явной сортировки — сразу лидеры.
      if (chip === "up" && key === "turnover" && dir === -1) (key = "change"), (dir = -1);
      if (chip === "down" && key === "turnover" && dir === -1) (key = "change"), (dir = 1);
      return rows.slice().sort((a, b) => dir * ((+a[key] || 0) - (+b[key] || 0)));
    }

    function renderList() {
      if (!el) return;
      const rows = filtered();
      const list = el.querySelector('[data-uh-part="list"]');
      list.innerHTML =
        rows
          .slice(0, limit)
          .map((t) => {
            const ch = changePct(t);
            const fav = favorites.includes(t.symbol);
            return `<div class="uh-mrow-wrap">
              <button class="uh-star" data-uh-fav="${esc(t.symbol)}" aria-pressed="${fav}" aria-label="${fav ? "Убрать из избранного" : "В избранное"}">${svg("star")}</button>
              <button class="uh-mrow" data-uh-sym="${esc(t.symbol)}">${coinIcon(t.symbol, 30)}
                <span class="uh-name"><b>${esc(baseOf(t.symbol))}<small>/USDT</small>${
                  MEMES.has(baseOf(t.symbol)) ? `<em class="uh-tag">мем</em>` : ""
                }</b><small>${compact(t.turnover)} USDT</small></span>
                <span class="uh-price">${price(t.price)}</span><span class="uh-badge ${tone(ch)}">${pct(ch)}</span></button></div>`;
          })
          .join("") ||
        `<div class="uh-empty">${esc(
          marketError ||
            (!tickers.length
              ? "Загрузка котировок…"
              : chip === "fav" && !favorites.length
                ? "Нажмите звезду у пары, чтобы добавить её в избранное"
                : "Нет подходящих пар"),
        )}</div>`;
      el.querySelector("[data-uh-more]").hidden = rows.length <= limit;
      const up = tickers.filter((t) => +t.change > 0).length,
        down = tickers.filter((t) => +t.change < 0).length;
      const total = up + down || 1;
      el.querySelector('[data-uh-part="breadth"]').innerHTML = tickers.length
        ? `<span class="up">Растут ${up}</span><span class="uh-breadth-bar"><i style="width:${((up / total) * 100).toFixed(1)}%"></i></span><span class="down">Падают ${down}</span>`
        : "";
      el.querySelector('[data-uh-part="stamp"]').textContent = marketTime
        ? `${rows.length} пар · обновлено ${ago(marketTime)}`
        : "";
      el.querySelectorAll("[data-uh-sort]").forEach((b) => {
        const on = b.dataset.uhSort === sortKey;
        b.classList.toggle("on", on);
        b.dataset.dir = on ? (sortDir > 0 ? "asc" : "desc") : "";
      });
    }

    async function toggleFavorite(sym, button) {
      const next = favorites.includes(sym) ? favorites.filter((s) => s !== sym) : [...favorites, sym];
      button.disabled = true;
      try {
        favorites = (await ctx.api("favorites", { body: { symbols: next } })).symbols || next;
      } catch (e) {
        toast(el, e.message || "Избранное не сохранено");
      } finally {
        button.disabled = false;
        renderList();
      }
    }

    function onClick(event) {
      const b = event.target.closest("button");
      if (!b || !el.contains(b)) return;
      const d = b.dataset;
      if (d.uhSym) ctx.setSymbol(d.uhSym);
      else if (d.uhFav) toggleFavorite(d.uhFav, b);
      else if (d.uhChip) {
        chip = d.uhChip;
        limit = 50;
        el.querySelectorAll("[data-uh-chip]").forEach((c) => c.setAttribute("aria-selected", String(c === b)));
        renderList();
      } else if (d.uhSort) {
        if (sortKey === d.uhSort) sortDir = -sortDir;
        else (sortKey = d.uhSort), (sortDir = -1);
        renderList();
      } else if (d.uhMore !== undefined) {
        limit += 50;
        renderList();
      }
    }

    return {
      mount(target, context, opts = {}) {
        if (el) this.unmount();
        el = target;
        ctx = context;
        skeleton(!!opts.focus);
        renderList();
        el.addEventListener("click", onClick);
        stops = [poller(load, 6000), poller(loadFavorites, 60000)];
      },
      unmount() {
        stops.forEach((s) => s());
        stops = [];
        el?.removeEventListener("click", onClick);
        el = null;
      },
    };
  })();

  window.UIHome = { home, markets, icons: ICONS, svg };
})();
