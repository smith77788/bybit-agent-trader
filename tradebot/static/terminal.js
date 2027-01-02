"use strict";
const tg = window.Telegram?.WebApp;
const $ = (id) => document.getElementById(id);
const all = (selector) => [...document.querySelectorAll(selector)];
const esc = (x) =>
  String(x ?? "").replace(
    /[&<>"']/g,
    (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" })[c],
  );
const icon = (name) => `<svg aria-hidden="true"><use href="#${name}"/></svg>`;
const missing = (x) => x == null || x === "" || !Number.isFinite(+x);
const num = (x, d = 2) =>
  missing(x)
    ? "—"
    : Number(x).toLocaleString("en-US", { minimumFractionDigits: d, maximumFractionDigits: d });
const prec = (x) => Math.min(10, Math.max(2, 4 - Math.floor(Math.log10(+x || 1))));
const px = (x) => num(x, prec(x));
const signed = (x) => (missing(x) ? "—" : (x > 0 ? "+" : "") + num(x));
const tone = (x) => (missing(x) || +x === 0 ? "" : x > 0 ? "green" : "red");
const pct = (x) => (missing(x) ? "—" : signed(x) + "%");
const date = (x) =>
  new Date(x * 1000).toLocaleString("ru-RU", {
    day: "2-digit",
    month: "short",
    hour: "2-digit",
    minute: "2-digit",
  });
const period = (iv) => ({ 60: "1ч", 240: "4ч", D: "1д" })[iv] || iv + "м";
const line = (k, v, cls = "") =>
  `<div class="line"><span>${esc(k)}</span><b class="${cls}">${esc(v)}</b></div>`;
const facts = (items) =>
  `<div class="facts">${items.map(([k, v]) => `<div><small>${esc(k)}</small><b>${esc(v)}</b></div>`).join("")}</div>`;
const empty = (text) => `<div class="empty">${esc(text)}</div>`;
const modes = { paper: "Демо", live: "Реальный счёт", testnet: "Testnet" };
let account,
  tab = "trade",
  symbol = "BTCUSDT",
  interval = "15",
  tool = "signal",
  list = "all",
  log = "positions";
let tickers = [],
  favorites = [],
  limit = 40,
  marketError = "",
  marketTime = 0,
  candles,
  chart,
  book,
  chartError = "",
  bookError = "",
  bookDeadline = 0,
  bookViewProof,
  bookRestReceipt = null;
let sending = false,
  pendingText = "",
  pendingChatProof = null,
  hiddenMoney = false,
  toastTimer,
  pageBeforeMarkets = "trade";
let chartOpenedFromLab = false;
let deskObservedProof = tg?.initData || null;
let terminalLocked = false, startupPending = false, shellStarted = false;
let stateError = "",
  lastState = 0,
  lastStateMono = null,
  accountRequest = null,
  accountRequestProof = null,
  accountProof = null,
  paperCloseAttemptProof = null,
  paperCloseAttempts = new Set(),
  marketBusy = false,
  chartRequest = 0,
  legacyChartProof = null,
  bookPending = null;
const mobile = matchMedia("(width < 950px)");
const BOOK_MAX_AGE_MS = 8_000;
const BOOK_STALE_MESSAGE = "Стакан устарел · ждём обновления";
const BOOK_REST_LIMIT = 2;
let bookRestInFlight = 0;
const BOOK_STREAM_SILENCE_MS = 24_000;
let bookExpiryTimer = null;
let bookSocket, bookSocketProof, bookSocketTimer, streamNext = 0, streamDelay = 1_000;
let bookStreamReceipt = null;
function onBookView() {
  return tab === "trade" && tool === "book" && !document.hidden && $("gate").hidden;
}
function retireBookRead() {
  const pending = bookPending;
  bookPending = null;
  pending?.controller.abort();
}
function scheduleBookExpiry() {
  clearTimeout(bookExpiryTimer);
  const snapshot = book, cutoff = bookDeadline;
  // Only the visible label/rows expire here. The normal refresh owns reads.
  const expire = () => {
    bookExpiryTimer = null;
    if (book !== snapshot || bookDeadline !== cutoff || !onBookView()) return;
    const remaining = cutoff - performance.now();
    if (remaining > 0) {
      bookExpiryTimer = setTimeout(expire, Math.ceil(remaining));
      return;
    }
    book = null;
    bookError = BOOK_STALE_MESSAGE;
    renderTool();
  };
  bookExpiryTimer = setTimeout(expire, Math.max(0, Math.ceil(cutoff - performance.now())));
}
function stopBookStream() {
  clearTimeout(bookExpiryTimer);
  bookExpiryTimer = null;
  retireBookRead();
  const socket = bookSocket;
  clearTimeout(bookSocketTimer);
  bookSocket = null;
  bookSocketProof = undefined;
  bookStreamReceipt = null;
  streamNext = 0;
  streamDelay = 1_000;
  if (socket) socket.close();
  if (book?.source === "ws") book = null;
}
function positiveBookNumber(value) {
  const n = typeof value === "number" ? value
    : typeof value === "string" && /^[0-9]{1,20}(?:\.[0-9]{1,20})?$/.test(value) ? Number(value) : NaN;
  return Number.isFinite(n) && n > 0;
}
function validStreamBookSide(side) {
  // The stream contract only emits snapshots with both sides present.
  // An empty side must not displace REST or extend the WS freshness timer.
  return Array.isArray(side) && side.length > 0 && side.every(row => Array.isArray(row)
    && positiveBookNumber(row[0]) && positiveBookNumber(row[1]));
}
// Parsed only after the book's positive-value shape check. For decimal strings
// use the quoted digits, not Number(), which can collapse neighboring levels.
// JSON numeric quotes retain their own represented value, including e-notation.
function bookQuoteParts(value) {
  const m = /^([0-9]{1,21})(?:\.([0-9]{1,25}))?(?:e([+-]?[0-9]{1,3}))?$/.exec(String(value));
  if (!m) return null;
  const fraction = m[2] || "";
  return {units: BigInt(m[1] + fraction), power: Number(m[3] || 0) - fraction.length};
}
function bookQuoteDelta(a, b) {
  const x = bookQuoteParts(a), y = bookQuoteParts(b);
  if (!x || !y) return null;
  const power = Math.min(x.power, y.power);
  const scaled = (q) => q.units * 10n ** BigInt(q.power - power);
  return {units: scaled(x) - scaled(y), power};
}
// The first level represents the best quote only if both sides are sorted.
function bookDepthConsistent({bids, asks}) {
  const le = (a, b) => (bookQuoteDelta(a, b)?.units ?? 1n) <= 0n;
  return bids.every((row, i) => !i || le(row[0], bids[i - 1][0]))
    && asks.every((row, i) => !i || le(asks[i - 1][0], row[0]))
    && (!bids.length || !asks.length || le(bids[0][0], asks[0][0]));
}
function connectBookStream() {
  if (!onBookView()) return;
  const proof = tg?.initData;
  if (bookSocket && bookSocketProof !== proof) {
    stopBookStream();
    renderTool();
  }
  if (!proof || bookSocket || performance.now() < streamNext || !window.WebSocket) return;
  const sym = symbol;
  // A dropped connection retires the rows, not the timestamp floor for
  // this open book. Intentional view/proof changes own a new receipt.
  if (bookStreamReceipt?.proof !== proof || bookStreamReceipt?.symbol !== sym) {
    bookStreamReceipt = {proof, symbol: sym, ts: 0, deadline: 0};
  }
  const receipt = bookStreamReceipt;
  let socket;
  function lost() {
    if (bookSocket !== socket) return;
    clearTimeout(bookSocketTimer);
    bookSocket = null;
    bookSocketProof = undefined;
    streamNext = performance.now() + streamDelay;
    streamDelay = Math.min(30_000, streamDelay * 2);
    if (book?.source === "ws") book = null;
    if (onBookView()) {
      renderTool();
      loadBook();
    }
  }
  try {
    const url = new URL("/market-stream", location.href);
    url.protocol = url.protocol === "https:" ? "wss:" : "ws:";
    socket = new WebSocket(url);
    bookSocket = socket;
    bookSocketProof = proof;
  } catch {
    streamNext = performance.now() + 30_000;
    return;
  }
  function expectFrame(ms) {
    clearTimeout(bookSocketTimer);
    bookSocketTimer = setTimeout(() => {
      if (bookSocket !== socket) return;
      lost();
      socket.close();
    }, ms);
  }
  expectFrame(8_000);
  socket.onopen = () => {
    if (bookSocket !== socket) return;
    if (tg?.initData !== proof || !onBookView()) {
      socket.close();
      return;
    }
    // TCP/WebSocket open isn't proof that the subscription can deliver.
    expectFrame(BOOK_STREAM_SILENCE_MS);
    socket.send(JSON.stringify({init: proof, symbol: sym}));
  };
  socket.onclose = lost;
  socket.onerror = () => socket.close();
  socket.onmessage = ({data}) => {
    if (bookSocket !== socket || proof !== tg?.initData || sym !== symbol || !onBookView()) return;
    let next;
    try { next = JSON.parse(data); } catch { socket.close(); return; }
    if (next?.symbol !== sym) return;
    if (next.type === "unavailable") {
      expectFrame(BOOK_STREAM_SILENCE_MS);
      if (book?.source === "ws") {
        book = null;
        renderTool();
      }
      loadBook();
      return;
    }
    if (next.type !== "book") return;
    // The server sends integer millisecond timestamps. Subtraction alone
    // would treat nulls, booleans and numeric strings as a fresh book.
    const validClock = Number.isSafeInteger(next.ts) && next.ts > 0
      && Number.isSafeInteger(next.server_ts) && next.server_ts > 0;
    const age = validClock ? next.server_ts - next.ts : NaN;
    if (validClock && (next.ts < receipt.ts || age < -1000 || age >= BOOK_MAX_AGE_MS)) return;
    if (!validClock || !validStreamBookSide(next.bids) || !validStreamBookSide(next.asks)
      || !bookDepthConsistent(next)) {
      if (book?.source === "ws") {
        book = null;
        renderTool();
      }
      loadBook();
      return;
    }
    // Redelivery of the same exchange instant cannot make the depth younger.
    const deadline = performance.now() + BOOK_MAX_AGE_MS - Math.max(0, age);
    receipt.deadline = next.ts === receipt.ts ? Math.min(receipt.deadline, deadline) : deadline;
    receipt.ts = next.ts;
    if (performance.now() >= receipt.deadline) return;
    expectFrame(BOOK_STREAM_SILENCE_MS);
    book = {...next, source: "ws"};
    bookError = "";
    bookDeadline = receipt.deadline;
    scheduleBookExpiry();
    streamDelay = 1_000;
    renderTool();
  };
}
function syncTradeView() {
  const showBook = tool === "book";
  $("trade").classList.toggle("mobile-book", showBook);
  all("[data-mobile-view]").forEach((b) =>
    b.setAttribute("aria-pressed", String(b.dataset.mobileView === (showBook ? "book" : "chart"))));
  const hasBack = !terminalLocked && (tab !== "trade" || chartOpenedFromLab ||
    document.body.classList.contains("wide") || (mobile.matches && showBook));
  if (hasBack) tg?.BackButton?.show();
  else tg?.BackButton?.hide();
}
mobile.addEventListener("change", syncTradeView);
const botName = document.querySelector("meta[name=bot]").content;
const release = document.querySelector("meta[name=release]").content;
tg?.ready();
tg?.expand();
if (tg?.isVersionAtLeast?.("6.9")) {
  tg.setHeaderColor("#0e1518");
  tg.setBackgroundColor("#0e1518");
}

function gate(message) {
  terminalLocked = true;
  chartOpenedFromLab = false;
  tg?.BackButton?.hide();
  stopBookStream();
  document.querySelector("main").hidden = document.querySelector("body > nav").hidden = true;
  $("gate").hidden = false;
  $("gateText").textContent = message;
  $("mode").textContent = "Закрытый доступ";
  $("mode").removeAttribute("aria-label");
  $("settings").hidden = true;
  $("retry").hidden = !tg?.initData;
  if (botName) {
    $("openBot").href = "https://t.me/" + encodeURIComponent(botName);
    $("openBot").hidden = false;
  }
}
$("retry").onclick = () => {
  if (terminalLocked) location.reload();
  else void start();
};
async function api(path, body, options = {}) {
  if (terminalLocked) throw Error("Доступ к терминалу закрыт. Откройте его заново.");
  if (!tg?.initData) throw Error("Откройте терминал командой /app в Telegram.");
  const requestProof = tg.initData;
  const signal = options.signal ?? (
    typeof AbortSignal.timeout === "function"
      ? AbortSignal.timeout(path === "lab" || path === "chat" || path === "desk/review" ? 180000 : 20000)
      : undefined
  );
  const r = await fetch("/api/" + path, {
    signal,
    method: body === undefined ? "GET" : "POST",
    headers: { "X-Init-Data": requestProof, "Content-Type": "application/json", ...(options.labSymbol ? {"X-Lab-Symbol":options.labSymbol} : {}) },
    body: JSON.stringify(body),
    cache: "no-store",
  }).catch(() => {
    const error = Error(
      body === undefined
        ? "Нет связи с сервером"
        : "Ответ не получен. Проверьте состояние счёта перед повтором.",
    );
    error.temporaryReadFailure = body === undefined;
    throw error;
  });
  const data = await r.json().catch(() => null);
  // Do not repaint from an old read. An already-issued write still owns its receipt.
  if (terminalLocked && body === undefined) throw Error("Доступ к терминалу закрыт. Откройте его заново.");
  if (body === undefined && requestProof !== tg?.initData) throw Error("Запрос больше не актуален");
  if (options.current && !options.current()) throw Error("Запрос больше не актуален");
  if (!terminalLocked && r.status === 403) {
    $("sheet").close();
    gate("Вход недоступен. Откройте новую ссылку через /app с разрешённого Telegram-аккаунта.");
  }
  if (!r.ok || !data) {
    const error = Error(data?.error || "Ответ сервера недоступен · " + r.status);
    error.httpStatus = r.status;
    if (typeof data?.error === "string") error.apiError = data.error;
    error.temporaryReadFailure = body === undefined && r.status >= 500;
    throw error;
  }
  return data;
}
function toast(text) {
  clearTimeout(toastTimer);
  $("toast").textContent = text;
  $("toast").hidden = false;
  toastTimer = setTimeout(() => ($("toast").hidden = true), 4000);
}
function select(attr, value) {
  all("[" + attr + "]").forEach((b) => {
    const selected = b.getAttribute(attr) === value;
    b.classList.toggle("selected", selected);
    b.setAttribute("aria-pressed", String(selected));
  });
}
const coinMarks = new Map([["BTC", "₿"], ["ETH", "♦"], ["SOL", "≋"]]);
function coin(sym) {
  const base = sym.slice(0, -4);
  const mark = coinMarks.get(base);
  const palette = [...base].reduce((h, c) => (31 * h + c.charCodeAt(0)) % 6, 0);
  const style = mark ? base.toLowerCase() : "fallback coin-tone-" + palette;
  return `<span class="coin ${style}" aria-hidden="true">${esc(mark || base.slice(0, 3) || "·")}</span>`;
}
function pair(sym) {
  return coin(sym) + `<span class="pair-label">${esc(sym.slice(0, -4))}/USDT</span>` + icon("down");
}
function ticker() {
  return tickers.find((t) => t.symbol === symbol);
}
const MARKET_QUOTE_MAX_AGE_MS = 25_000;
let marketQuoteExpiryTimer = null;
let legacyMarketFreshUntil = null;
let legacyMarketLatestStamp = 0;
function marketQuoteIsFresh() {
  const age = Date.now() - marketTime * 1000;
  return !marketError && Number.isSafeInteger(marketTime) && marketTime > 0 &&
    Number.isFinite(age) && age >= -5000 && age < MARKET_QUOTE_MAX_AGE_MS;
}
function clearMarketQuoteExpiry() {
  clearTimeout(marketQuoteExpiryTimer);
  marketQuoteExpiryTimer = null;
}
function legacyMarketListActive() {
  return tab === "markets" && !$("markets").classList.contains("uh-takeover");
}
function marketQuoteViewActive() {
  return tab === "trade" || legacyMarketListActive();
}
function acceptLegacyMarketSample() {
  const age = Date.now() - marketTime * 1000;
  // Backend may return the same cached timestamp on exchange failure. An
  // identical or older sample cannot reset the monotonic lifetime. Reject an
  // implausibly future timestamp without advancing the accepted watermark.
  if (!Number.isSafeInteger(marketTime) || marketTime <= 0 ||
      !Number.isFinite(age) || age < -5000 || marketTime < legacyMarketLatestStamp) {
    legacyMarketFreshUntil = null;
    return;
  }
  if (marketTime === legacyMarketLatestStamp) {
    if (!marketQuoteIsFresh()) legacyMarketFreshUntil = null;
    return;
  }
  // Even an already expired, plausible timestamp is a retired sample; a wall
  // clock rollback and repeated cache response must not revive it later.
  legacyMarketLatestStamp = marketTime;
  legacyMarketFreshUntil = marketQuoteIsFresh()
    ? performance.now() + MARKET_QUOTE_MAX_AGE_MS - age : null;
}
function legacyMarketListFresh() {
  if (marketTime !== legacyMarketLatestStamp || legacyMarketFreshUntil === null || performance.now() >= legacyMarketFreshUntil ||
      !marketQuoteIsFresh()) {
    // A wall-clock correction cannot revive this receipt. Only a newly
    // accepted fresh response below creates a new monotonic deadline.
    legacyMarketFreshUntil = null;
    return false;
  }
  return true;
}
function marketQuoteViewFresh() {
  return legacyMarketListActive() ? legacyMarketListFresh() : marketQuoteIsFresh();
}
function scheduleMarketQuoteExpiry() {
  clearMarketQuoteExpiry();
  if (!marketQuoteViewActive() || document.hidden || terminalLocked || !marketQuoteViewFresh()) return;
  const stamp = marketTime;
  const wallRemaining = stamp * 1000 + MARKET_QUOTE_MAX_AGE_MS - Date.now();
  const remaining = legacyMarketListActive()
    ? Math.min(wallRemaining, legacyMarketFreshUntil - performance.now()) : wallRemaining;
  marketQuoteExpiryTimer = setTimeout(() => {
    marketQuoteExpiryTimer = null;
    if (marketTime !== stamp || !marketQuoteViewActive() || document.hidden || terminalLocked) return;
    if (marketQuoteViewFresh()) {
      scheduleMarketQuoteExpiry();
      return;
    }
    if (legacyMarketListActive()) renderMarkets();
    else {
      renderQuote();
      if (tool === "context") renderTool();
    }
  }, Math.ceil(remaining));
}
function quoteReady() {
  return (
    !!accountProof && accountProof === tg?.initData &&
    ticker() &&
    marketQuoteIsFresh() &&
    !stateError &&
    !account?.account_error &&
    Date.now() - lastState < 30000
  );
}
function renderWarningText() {
  // Account diagnostics belong to the signed snapshot. A replacement proof
  // can be observed before its account read; do not show the previous reason.
  const accountMessages = account && !accountProjectionCurrent()
    ? ["Данные счёта текущего сеанса не подтверждены."]
    : [stateError, account?.account_error, account?.halted || account?.paused];
  const messages = [...accountMessages, marketError];
  $("warning").textContent = messages.filter(Boolean).join(" · ");
  $("warning").hidden = !$("warning").textContent;
}
function warnings() {
  renderWarningText();
  $("tradeActions").hidden = account?.mode !== "paper";
  all("[data-order]").forEach(
    (b) =>
      (b.disabled =
        !quoteReady() ||
        !!account?.halted ||
        !!account?.paused ||
        account?.mission_full?.status === "active"),
  );
}
function navigation(next, preserveScroll = false) {
  if (terminalLocked || !account) return;
  retireDeskReadProjection();
  if (next === "agent" && !$("agent").classList.contains("ut-takeover")) next = "desk";
  if (tab === "desk" && next !== tab) deskVersion++;
  if (next !== "trade") {
    chartOpenedFromLab = false;
    clearMarketQuoteExpiry();
  }
  if (next === "markets" && tab !== "markets") pageBeforeMarkets = tab;
  if (next !== "trade" && document.body.classList.contains("wide")) $("wide").click();
  if (next !== tab) {
    invalidateAutopilotStatus();
    if (tab === "lab") retireLabReport();
  }
  tab = next;
  if (tab !== "trade") retireLegacyChartRead();
  if (legacyTicketView) legacyTicketActive(legacyTicketView);
  if (!onBookView()) stopBookStream();
  all("main>section").forEach((el) => (el.hidden = el.id !== tab));
  all("nav button").forEach((b) => b.classList.toggle("selected", b.dataset.go === tab));
  if (tab === "trade") {
    renderQuote();
    renderTool();
    loadChart();
    if (tool === "book") loadBook();
  }
  syncTradeView();
  if (tab === "markets") {
    renderMarkets();
    loadMarkets();
  }
  if (tab === "account") renderAccount();
  if (tab === "desk") showDesk(deskTab);
  if (tab === "lab") {
    $("labSymbol").innerHTML = pair(symbol);
    syncLabResearchControls();
    if (accountProjectionCurrent()) updateLabIntervalLabel(account.interval);
    if ($("labResearch").open) refreshLabReport();
    else if (account.personal_demo) $("labResearch").open=true;
    $("autopilotData").replaceChildren();
    loadAutopilotStatus();
  }
  if (!preserveScroll) window.scrollTo(0, 0);
}
function back() {
  if (terminalLocked) return;
  if ($("sheet").open) {
    $("sheet").close();
    return;
  }
  if (document.body.classList.contains("wide")) {
    $("wide").click();
    return;
  }
  if (tab === "trade" && chartOpenedFromLab &&
      (!legacyChartActive() || !mobile.matches || tool !== "book")) {
    navigation("lab");
    return;
  }
  if (tab === "trade" && mobile.matches && tool === "book") {
    switchTool("signal");
    return;
  }
  navigation(tab === "markets" ? pageBeforeMarkets : "trade");
}
tg?.BackButton?.onClick(back);
function choose(sym, target = "trade", preserveScroll = false) {
  if (symbol !== sym) {
    retireLabReport();
    stopBookStream();
    symbol = sym;
    bookRestReceipt = null;
    book = null;
    bookDeadline = 0;
    candles = null;
    bookError = chartError = "";
    chartRequest++;
    chart?.reset();
  }
  $("filter").value = "";
  navigation(target, preserveScroll);
}

function accountProjectionCurrent() {
  return !!accountProof && accountProof === tg?.initData;
}
function retireDeskReadProjection() {
  const proof = tg?.initData || null;
  if (proof === deskObservedProof) return;
  deskObservedProof = proof;
  // Same generation retirement used when leaving the desk. Never replay its
  // read or its review action; the current user can explicitly refresh.
  if (typeof deskVersion !== "number" || !$("deskResult")) return;
  deskVersion++;
  $("deskResult").innerHTML = empty("Сеанс изменился. Обновите разбор.");
  $("deskRefresh").disabled = false;
}
function retireStaleAccountProjection() {
  // Observe desk proof independently of the account snapshot (A→B→A).
  retireDeskReadProjection();
  if (!account || accountProjectionCurrent()) return;
  // The header badge describes a signed account snapshot, not the WebView.
  $("mode").textContent = "—";
  $("mode").setAttribute("aria-label", "Тип счёта не подтверждён. Открыть Активы");
  $("mode").classList.remove("live");
  renderWarningText();
  renderAccount();
  // Agent conversation and mission are also part of the signed account projection.
  renderAgent();
  if (tool === "positions") renderTool();
  if (tab === "lab") {
    retireStaleLabReportProjection(tg?.initData || null);
    syncLabResearchControls();
  }
  const statusProof = autopilotStatusProof || autopilotStopProof;
  if (tab === "lab" && statusProof && statusProof !== tg?.initData) {
    // Do not leave prior signed status or cycle history visible while the
    // replacement account snapshot is still in flight.
    invalidateAutopilotStatus();
    $("autopilotData").replaceChildren();
  }
}
function accountProjectionPlaceholder() {
  return empty(stateError ? "Данные счёта недоступны" : "Обновляем данные счёта…");
}
const ACCOUNT_READ_LIMIT = 2;
let accountReadInFlight = 0;
function showAccountReadRetry() {
  $("gateText").textContent = "Не удалось загрузить счёт. Проверьте соединение и нажмите «Повторить».";
  $("mode").textContent = "Нет связи";
  $("retry").hidden = false;
}
function retireAccountRead() {
  const request = accountRequest;
  accountRequest = null;
  lastState = 0;
  lastStateMono = null;
  request?.abort();
}
async function loadState() {
  if (autopilotPageSuspended || terminalLocked) return;
  retireSettingsReadProjection();
  retireStaleAccountProjection();
  const proof = tg?.initData || null;
  if (account && accountProof !== proof) warnings();
  if (accountRequest && accountRequestProof !== proof) retireAccountRead();
  if (!proof || accountRequest) return;
  // Some WebViews ignore cancellation. Re-enable Retry without letting
  // repeated refreshes pile up unbounded requests.
  if (accountReadInFlight >= ACCOUNT_READ_LIMIT) {
    if (!account) showAccountReadRetry();
    return;
  }
  const autopilotWasReady = autopilotAccountReady();
  // Release the UI deadline even when the transport does not honor abort.
  const controller = new AbortController();
  accountRequest = controller;
  accountRequestProof = proof;
  const current = () => accountRequest === controller && proof === tg?.initData && !autopilotPageSuspended;
  let expired = false, timeout;
  const usable = () => !expired && current();
  const deadline = new Promise((_, reject) => {
    timeout = setTimeout(() => {
      expired = true;
      reject(Error("Счёт не ответил вовремя"));
      controller.abort();
    }, 20000);
  });
  try {
    accountReadInFlight++;
    const transport = api("state", undefined, {signal: controller.signal, current: usable})
      .finally(() => { accountReadInFlight--; });
    const snapshot = await Promise.race([transport, deadline]);
    if (!usable()) return;
    if (!Object.prototype.hasOwnProperty.call(modes, snapshot.mode) || !Array.isArray(snapshot.symbols))
      throw Error("Не получено состояние счёта");
    const replacedAccountProof = accountProof !== proof;
    account = snapshot;
    accountProof = proof;
    if (paperCloseAttemptProof !== proof) {
      paperCloseAttemptProof = proof;
      paperCloseAttempts = new Set();
    }
    lastState = Date.now();
    lastStateMono = performance.now();
    stateError = "";
    $("mode").textContent = account.personal_demo ? "Личный демо" : modes[account.mode];
    $("mode").removeAttribute("aria-label");
    const personal = !!account.personal_demo;
    const personalChanged = personal !== autopilotAudiencePersonal;
    if (personalChanged) {
      autopilotAudiencePersonal = personal;
      autopilotAudienceEpoch++;
      document.querySelector("#lab h1").textContent = personal ? "Стратегии" : "Автотрейдинг";
      document.querySelector(".autopilot-summary").hidden = personal;
      const btn = document.querySelector('body > nav [data-go="lab"]');
      if (btn?.lastChild?.nodeType === Node.TEXT_NODE)
        btn.lastChild.textContent = personal ? "Стратегии" : "Автотрейд";
      invalidateAutopilotStatus();
      $("autopilotData").replaceChildren();
      $("autopilotRefresh").disabled = false;
    }
    if (account.personal_demo) document.querySelector("#deskTabs").hidden = true;
    $("mode").classList.toggle("live", account.mode === "live");
    if (tab === "account") renderAccount();
    if (tab === "desk" && deskTab === "chat" && (!sending || pendingChatProof !== proof)) renderAgent();
    if (tab === "lab") {
      syncLabResearchControls();
      if (updateLabIntervalLabel(account.interval) || (replacedAccountProof && labRunningPair === null)) {
        // Resume the read after a replacement snapshot even if a reservation
        // settled while it was pending and still needs to be reconciled.
        retireLabReport();
        refreshLabReport();
      }
      if (personalChanged || !autopilotWasReady || !autopilotAccountReady()) loadAutopilotStatus();
      else updateAutopilotAvailability();
    }
    if (tab === "trade" && tool === "positions") renderTool();
  } catch (e) {
    if (!current()) return;
    stateError = "Состояние счёта не обновлено. " + e.message;
    if (terminalLocked) return;
    if (!account) {
      showAccountReadRetry();
      return;
    }
    if (tab === "account") renderAccount();
    else if (tab === "trade" && tool === "positions") renderTool();
    else if (tab === "lab") loadAutopilotStatus();
  } finally {
    clearTimeout(timeout);
    if (accountRequest === controller) {
      accountRequest = null;
      if (proof === tg?.initData) warnings();
      else if (shellStarted && tg?.initData) void loadState();
    }
  }
}
const MARKET_READ_LIMIT = 2;
let marketReadsInFlight = 0;
async function loadMarkets() {
  const proof = tg?.initData;
  if (marketBusy || !proof || terminalLocked || marketReadsInFlight >= MARKET_READ_LIMIT) return;
  const sameProof = () => proof === tg?.initData;
  const controller = new AbortController();
  let expired = false, timeout;
  // A retired request cannot update quotes or lock the current shell, even
  // when the WebView ignores abort. Keep a slot until the transport settles.
  const current = () => sameProof() && !expired;
  marketBusy = true;
  const deadline = new Promise((_, reject) => {
    timeout = setTimeout(() => {
      expired = true;
      reject(Error("Котировки не ответили вовремя"));
      controller.abort();
    }, 20000);
  });
  try {
    marketReadsInFlight++;
    const transport = api("markets", undefined, {current, signal: controller.signal})
      .finally(() => { marketReadsInFlight--; });
    const data = await Promise.race([transport, deadline]);
    if (!current() || terminalLocked) return;
    tickers = data.tickers;
    marketTime = data.time;
    marketError = tickers.length ? "" : "Котировки недоступны";
    acceptLegacyMarketSample();
  } catch (e) {
    if (!sameProof() || terminalLocked) return;
    marketError = e.message;
    tickers = [];
  } finally {
    clearTimeout(timeout);
    marketBusy = false;
    if (sameProof() && !terminalLocked) warnings();
  }
  if (tab === "trade") {
    renderQuote();
    if (tool === "context") renderTool();
  }
  if (tab === "markets") renderMarkets();
}
function renderQuote() {
  scheduleMarketQuoteExpiry();
  $("pair").innerHTML = pair(symbol);
  $("favorite").setAttribute("aria-pressed", String(favorites.includes(symbol)));
  if (!marketQuoteIsFresh()) {
    $("quote").innerHTML = empty("Нет свежих котировок");
    renderMarketRail();
    warnings();
    return;
  }
  const q = ticker();
  const change = missing(q?.change) ? null : q.change * 100;
  const stats = [
    ["Макс. 24ч", px(q?.high)],
    ["Мин. 24ч", px(q?.low)],
    ["Фандинг", missing(q?.funding) ? "—" : num(q.funding * 100, 4) + "%"],
  ];
  $("quote").innerHTML = `<div><div class="price">${px(q?.price)}</div>
    <div class="change"><span class="badge ${tone(change)}">${pct(change)}</span>за 24 ч</div></div>
    <div class="stat">${stats.map(([k, v]) => `<span>${k}</span><span>${v}</span>`).join("")}</div>`;
  renderMarketRail();
  warnings();
}
const desktopRail = matchMedia("(min-width: 1180px)");
function renderMarketRail() {
  if (!desktopRail.matches || document.body.classList.contains("wide")) return;
  const host = $("railPairs");
  const query = $("railQuery").value.replace(/[^a-z0-9]/gi, "").toUpperCase();
  const focus = host.contains(document.activeElement) ? document.activeElement.dataset.symbol : "";
  const scroll = host.scrollTop;
  const fav = new Set(favorites);
  const filtered = tickers.filter((t) => t.symbol.includes(query));
  const rows = [
    ...filtered.filter((t) => fav.has(t.symbol)),
    ...filtered.filter((t) => !fav.has(t.symbol)),
  ].slice(0, 40);
  const age = Date.now() / 1000 - marketTime;
  host.innerHTML = marketError || !Number.isFinite(age) || age >= 25 || age < -5
    ? empty(marketError ? "Котировки недоступны" : "Ожидаем свежие котировки")
    : rows.map((t) => {
      const current = t.symbol === symbol;
      const change = missing(t.change) ? null : t.change * 100;
      return `<button class="rail-pair" data-symbol="${esc(t.symbol)}" aria-current="${current}">
        <span><b>${esc(t.symbol.slice(0, -4))} <small>USDT</small></b><small>${px(t.price)}</small></span>
        <span class="badge ${tone(change)}">${pct(change)}</span></button>`;
    }).join("") || empty("Пары не найдены");
  if (focus) [...host.querySelectorAll("button")].find((b) => b.dataset.symbol === focus)?.focus({preventScroll:true});
  host.scrollTop = scroll;
}
$("railQuery").oninput = renderMarketRail;
desktopRail.addEventListener("change", () => {
  if (tab === "trade" && account) renderMarketRail();
});
function renderMarkets() {
  if (legacyMarketListActive()) {
    scheduleMarketQuoteExpiry();
    if (!legacyMarketListFresh()) {
      $("instruments").innerHTML = empty(marketError || "Нет свежих котировок");
      $("more").hidden = true;
      return;
    }
  }
  const query = $("filter")
    .value.replace(/[^a-z0-9]/gi, "")
    .toUpperCase();
  let rows = tickers.filter((t) => t.symbol.includes(query));
  if (list === "fav") rows = rows.filter((t) => favorites.includes(t.symbol));
  if (list === "up" || list === "down") {
    const sign = list === "up" ? 1 : -1;
    rows = rows.filter((t) => t.change * sign > 0).sort((a, b) => sign * (b.change - a.change));
  }
  $("instruments").innerHTML =
    rows
      .slice(0, limit)
      .map((t) => {
        const sym = esc(t.symbol),
          change = missing(t.change) ? null : t.change * 100;
        const vol = missing(t.turnover)
          ? "—"
          : Intl.NumberFormat("ru-RU", { notation: "compact", maximumFractionDigits: 1 }).format(
              t.turnover,
            );
        return `<button class="marketrow" data-symbol="${sym}"><span class="title">${coin(t.symbol)}
      <span class="instrument-name"><span class="instrument-base">${sym.slice(0, -4)}</span><small>${vol} USDT</small></span></span>
      <span>${px(t.price)}</span><span class="badge ${tone(change)}">${pct(change)}</span></button>`;
      })
      .join("") ||
    empty(
      marketError ||
        (list === "fav" && !favorites.length
          ? "Нажмите звезду рядом с парой в терминале"
          : "Нет подходящих пар"),
    );
  $("more").hidden = rows.length <= limit;
}
$("filter").oninput = () => {
  limit = 40;
  renderMarkets();
};
$("more").onclick = () => {
  limit += 40;
  renderMarkets();
};
$("favorite").onclick = async () => {
  const next = favorites.includes(symbol) ? favorites.filter((x) => x !== symbol) : [...favorites, symbol];
  $("favorite").disabled = true;
  try {
    favorites = (await api("favorites", { symbols: next })).symbols;
    renderQuote();
  } catch (e) {
    toast(e.message);
  } finally {
    $("favorite").disabled = false;
  }
};
function legacyChartActive() {
  // The integrated chart owns its reads and interval buttons after takeover.
  // Keep the old chart available if the bridge did not load.
  return tab === "trade" && $("gate").hidden && !document.hidden && !autopilotPageSuspended &&
    !$("trade").classList.contains("ut-takeover");
}
function syncLegacyChartProof(proof) {
  if (legacyChartProof === proof) return;
  legacyChartProof = proof;
  candles = null;
  chartError = "";
  chart?.reset();
  if (sheet.open && sheet.querySelector("#checkInLab")) sheet.close();
  $("agentInfo").querySelector("[data-legacy-chart-analysis]")?.remove();
}
function currentLegacyChartAnalysis() {
  if (legacyChartProof !== null) syncLegacyChartProof(tg?.initData);
  return candles?.analysis;
}
const LEGACY_CHART_READ_MS = 8_000;
const LEGACY_CHART_READ_LIMIT = 2;
let legacyChartRead = null, legacyChartInFlight = 0;
function retireLegacyChartRead() {
  const pending = legacyChartRead;
  legacyChartRead = null;
  pending?.controller.abort();
}
function failLegacyChart(message) {
  candles = null;
  chart?.reset();
  chartError = message;
  $("chartError").textContent = message;
  $("chartError").hidden = false;
  if (tool === "signal") renderTool();
}
async function loadChart() {
  if (!legacyChartActive()) return;
  const proof = tg?.initData;
  // The fallback response includes signed position lines and trade markers.
  syncLegacyChartProof(proof);
  if (legacyChartRead?.current()) return;
  retireLegacyChartRead();
  // A WebView that ignores abort must not let refreshes pile up forever.
  if (legacyChartInFlight >= LEGACY_CHART_READ_LIMIT) {
    failLegacyChart("Обновление графика задерживается");
    return;
  }
  const id = ++chartRequest;
  const wantedSymbol = symbol, wantedInterval = interval;
  const controller = new AbortController();
  let expired = false, timer;
  const owns = () => legacyChartRead === request && id === chartRequest && proof === tg?.initData
    && symbol === wantedSymbol && interval === wantedInterval && legacyChartActive();
  const current = () => !expired && owns();
  const request = {controller, current};
  legacyChartRead = request;
  if (tool === "signal" && !candles) renderTool();
  select("data-iv", interval);
  if (!candles) {
    $("chartError").textContent = "Загрузка свечей…";
    $("chartError").hidden = false;
  }
  const deadline = new Promise((_, reject) => {
    timer = setTimeout(() => {
      expired = true;
      reject(Error("График не ответил вовремя"));
      controller.abort();
    }, LEGACY_CHART_READ_MS);
  });
  try {
    legacyChartInFlight++;
    const transport = api(
      `chart?symbol=${encodeURIComponent(wantedSymbol)}&interval=${wantedInterval}`,
      undefined,
      {current, signal:controller.signal},
    ).finally(() => { legacyChartInFlight--; });
    const data = await Promise.race([transport, deadline]);
    if (!current()) return;
    if (data?.symbol !== wantedSymbol || data.interval !== wantedInterval) {
      throw new Error("Ответ графика не соответствует паре или интервалу");
    }
    if (!chart) chart = createMarketChart($("chart"), $("legend"));
    chart.draw(data);
    candles = data;
    chartError = "";
    $("chartError").hidden = true;
  } catch (e) {
    if (!owns()) {
      if (id === chartRequest && legacyChartActive() && proof !== tg?.initData) {
        syncLegacyChartProof(tg?.initData);
        if (tool === "signal") renderTool();
      }
      return;
    }
    failLegacyChart(e.message);
    return;
  } finally {
    clearTimeout(timer);
    if (legacyChartRead === request) legacyChartRead = null;
  }
  if (tool === "signal") renderTool();
}

$("wide").onclick = () => {
  const wide = document.body.classList.toggle("wide");
  $("wide").innerHTML = icon(wide ? "close" : "expand");
  $("wide").setAttribute("aria-label", wide ? "Свернуть график" : "Развернуть график");
  if (!wide) renderMarketRail();
  syncTradeView();
  window.scrollTo(0, 0);
};
$("indicator").onclick = () => {
  if (chart) $("indicator").setAttribute("aria-pressed", String(chart.toggle()));
};
// The fallback may contain a partial or corrupt upstream snapshot. Reject
// the entire pair of sides rather than calculating depth from broken levels.
function validFallbackBookSide(side) {
  return Array.isArray(side) && side.every((row) =>
    Array.isArray(row) && positiveBookNumber(row[0]) && positiveBookNumber(row[1]));
}
async function loadBook() {
  if (!onBookView()) return;
  const sym = symbol, proof = tg?.initData;
  // Retire settled rows and errors as well as in-flight reads, including
  // fallback-only WebViews where there may never have been a socket.
  if (bookViewProof !== proof) {
    bookViewProof = proof;
    bookRestReceipt = null;
    book = null;
    bookError = "";
    bookDeadline = 0;
    renderTool();
  }
  // An obsolete credential must not occupy the REST slot until its timeout.
  if (bookPending && bookPending.proof !== proof) retireBookRead();
  if (book && bookExpiryTimer === null) scheduleBookExpiry();
  connectBookStream();
  const freshStream = () => book?.source === "ws" && performance.now() < bookDeadline;
  if (bookPending !== null || freshStream()) return;
  // Abort may not settle a request in an older WebView. Bound orphaned
  // REST reads across visits; a fresh stream still wins above.
  if (bookRestInFlight >= BOOK_REST_LIMIT) {
    if (!book && !bookError) {
      bookError = "Обновление стакана задерживается";
      renderTool();
    }
    return;
  }
  const request = {controller: new AbortController(), proof};
  bookPending = request;
  let expired = false, timeout;
  const ownsRead = () => bookPending === request && onBookView() && sym === symbol && proof === tg?.initData;
  const current = () => !expired && ownsRead();
  const started = performance.now();
  const deadline = new Promise((_, reject) => {
    timeout = setTimeout(() => {
      expired = true;
      reject(Error("Стакан не ответил вовремя"));
      request.controller.abort();
    }, 20_000);
  });
  try {
    // api() must check the origin before handling a stale 403 globally.
    bookRestInFlight++;
    const transport = api("book?symbol=" + encodeURIComponent(sym), undefined,
      {current, signal:request.controller.signal}).finally(() => { bookRestInFlight--; });
    const data = await Promise.race([transport, deadline]);
    if (!current() || freshStream()) return;
    const validClock = Number.isSafeInteger(data?.ts) && data.ts > 0
      && Number.isSafeInteger(data?.server_ts) && data.server_ts > 0;
    const age = validClock ? data.server_ts - data.ts : NaN;
    if (!validClock || age < -1000
      || !validFallbackBookSide(data.bids) || !validFallbackBookSide(data.asks) || !bookDepthConsistent(data)) {
      book = null;
      bookError = "Свежесть стакана не подтверждена";
    } else {
      // A new HTTP response may still hold an older cached market snapshot.
      // This watermark is REST-only; do not compare independent stream clocks.
      if (bookRestReceipt && data.ts < bookRestReceipt.ts) return;
      // Use server time and subtract request duration conservatively; phone clock is irrelevant.
      const deadline = started + BOOK_MAX_AGE_MS - Math.max(0, age);
      bookDeadline = data.ts === bookRestReceipt?.ts ? Math.min(bookRestReceipt.deadline, deadline) : deadline;
      bookRestReceipt = {ts: data.ts, deadline: bookDeadline};
      // This result came from HTTP; only a socket frame may mark depth as live.
      book = {...data, source:"rest"};
      bookError = "";
      scheduleBookExpiry();
    }
  } catch (e) {
    if (!ownsRead() || freshStream()) return;
    bookError = expired ? "Стакан не ответил вовремя" : e.message;
    book = null;
  } finally {
    clearTimeout(timeout);
    if (bookPending === request) bookPending = null;
  }
  if (onBookView()) renderTool();
}
function bookQuotePrice(value) {
  const raw = String(value);
  const parts = /^([0-9]{1,21})(?:\.([0-9]{1,25}))?$/.exec(raw);
  if (!parts) return typeof value === "number" && positiveBookNumber(value) ? raw : px(value);
  // Preserve quoted decimal digits; rounding separate levels may make them look identical.
  const whole = parts[1].replace(/^0+(?=\d)/, "").replace(/\B(?=(\d{3})+(?!\d))/g, ",");
  const fractional = (parts[2] || "").replace(/0+$/, "").padEnd(prec(value), "0");
  return whole + "." + fractional;
}
function bookSpread(ask, bid) {
  const delta = bookQuoteDelta(ask, bid);
  if (!delta || delta.units < 0n) return "—";
  if (delta.units === 0n) return bookQuotePrice("0");
  const digits = delta.units.toString();
  const point = digits.length + delta.power;
  if (point > 20 || delta.power < -20) {
    // Numeric quotes can use small or large exponents. Bound the display
    // length rather than letting a nonzero spread appear as zero.
    const sig = digits.replace(/0+$/, "");
    const rest = sig.slice(1, 8);
    return (sig.length > 8 ? "≈ " : "") + sig[0] +
      (rest ? "." + rest : "") + "e" + (point - 1);
  }
  const plain = point <= 0 ? "0." + "0".repeat(-point) + digits
    : point >= digits.length ? digits + "0".repeat(point - digits.length)
    : digits.slice(0, point) + "." + digits.slice(point);
  return bookQuotePrice(plain);
}
function renderBook() {
  if (bookViewProof !== tg?.initData) return empty("Ожидаем свежий стакан…");
  if (book && performance.now() >= bookDeadline) return empty(BOOK_STALE_MESSAGE);
  if (!book?.bids.length || !book.asks.length)
    return empty(bookError || (book ? "Нет уровней в стакане" : "Ожидаем свежий стакан…"));
  const max = Math.max(...book.bids.concat(book.asks).map((r) => Number(r[1])));
  const cell = (row, bid) => {
    if (!row) return "<div></div>";
    const p = `<span class="${bid ? "green" : "red"}">${bookQuotePrice(row[0])}</span>`;
    const size = `<span>${esc(row[1])}</span>`;
    return `<div style="--depth:${100 * (Number(row[1]) / max)}%">${bid ? size + p : p + size}</div>`;
  };
  return (
    `<p class="book-status">${book.source === "ws" ? "WebSocket Bybit" : "Снимок Bybit · резерв"} · ${esc(symbol)}</p><div class="row muted"><span>Покупка</span><span class="book-spread">Спред ${bookSpread(book.asks[0][0], book.bids[0][0])}</span><span>Продажа</span></div>` +
    Array.from({length: Math.max(book.bids.length, book.asks.length)}, (_, i) =>
      `<div class="bookrow">${cell(book.bids[i], true)}${cell(book.asks[i], false)}</div>`)
      .join("")
  );
}
function renderMarketContext() {
  const age = Date.now() / 1000 - marketTime;
  const q = ticker()?.context;
  if (marketError || !q || !Number.isFinite(age) || age >= 25 || age < -5)
    return empty("Нет свежих данных Bybit для " + symbol);
  const compact = (value) => missing(value) ? "—" : Number(value).toLocaleString("ru-RU", {
    notation: "compact", maximumFractionDigits: 2,
  });
  const next = q.next_funding_ms > Date.now() ? date(q.next_funding_ms / 1000) : "—";
  return `<div class="market-context">
    <div class="row"><h3>Контекст рынка</h3><small>Bybit V5 · ${esc(symbol)}</small></div>
    ${facts([
      ["Цена маркировки", px(q.mark)], ["Индексная цена", px(q.index)],
      ["Открытый интерес", compact(q.open_interest)], ["Стоимость интереса", missing(q.open_interest_value) ? "—" : compact(q.open_interest_value) + " USDT"],
      ["Фандинг", missing(q.funding) ? "—" : num(q.funding * 100, 4) + "%"],
      ["След. фандинг", next],
    ])}
    <p class="muted">Снимок получен ${esc(date(marketTime))} · местное время</p>
  </div>`;
}
function renderTool() {
  let html;
  const a = currentLegacyChartAnalysis();
  if (tool === "book") html = renderBook();
  else if (tool === "positions") html = positions();
  else if (tool === "context") html = renderMarketContext();
  else if (!a)
    html = empty(
      chartError || (candles ? "Не хватает свежих закрытых свечей для анализа" : "Анализирую свечи…"),
    );
  else {
    const side = a.side === "Buy" ? "Лонг" : a.side === "Sell" ? "Шорт" : "Нет входа";
    html = `<div class="signal">
      <div class="row"><h3>${icon("spark")}${esc(a.regime)}</h3>
      <span class="badge ${a.side ? (a.side === "Buy" ? "green" : "red") : ""}">${side}</span></div>
      <p>${esc(a.note)}</p>
      ${
        a.side
          ? facts([
              ["Вход", px(a.entry)],
              ["Стоп", px(a.stop)],
              ["Цель", px(a.target)],
              ["R/R", num(a.rr)],
            ])
          : ""
      }
      <div class="row"><small>RSI ${num(a.rsi, 1)} · ATR ${px(a.atr)}</small>
      <button class="blue" data-action="analysis">Подробнее ${icon("arrow")}</button></div>
    </div>`;
  }
  if (tool === "signal" && a)
    html += `<div class="desktop-risk">
    <h3>Параметры сделки</h3>
    ${line("Свеча", period(interval) + " · " + date(a.close_time))}
    ${line("Риск стратегии", pct(account.limits.risk_per_trade_pct).replace("+", ""))}
    ${line("Дневной лимит потерь", account.limits.daily_loss_pct + "%")}
    ${line("Ордеров за день", account.orders_today + " / " + account.limits.max_orders_per_day)}
    <p>${esc(a.why)}</p><button class="secondary" data-go="lab" data-research>Проверить на истории</button></div>`;
  $("insight").innerHTML = html;
}

const PAPER_CLOSE_VIEW_LIMIT = 256;
function paperCloseKey(pair, opened) {
  return JSON.stringify([account.personal_demo === true, pair, opened]);
}
function paperCloseReadOnlyReason(pair, opened) {
  if (paperCloseAttemptProof !== accountProof) return "";
  if (paperCloseAttempts.has(paperCloseKey(pair, opened))) return "attempted";
  return paperCloseAttempts.size >= PAPER_CLOSE_VIEW_LIMIT ? "capacity" : "";
}
function paperCloseReadOnly(pair, opened) {
  return Boolean(paperCloseReadOnlyReason(pair, opened));
}
function refreshPaperClosePanel() {
  if (tab === "trade" && tool === "positions") renderTool();
  if (tab === "account" && log === "positions") renderAccount();
}

function positions() {
  if (!accountProjectionCurrent()) return accountProjectionPlaceholder();
  if (stateError || account.account_error) return empty("Данные позиций недоступны");
  if (hiddenMoney) return empty("Показ сумм выключен во вкладке «Активы»");
  return (
    account.positions
      .map((p) => {
        const paper = account.mode === "paper";
        const identified = Number.isSafeInteger(p.opened) && p.opened >= 0;
        const locked = paper && identified && paperCloseReadOnly(p.symbol, p.opened);
        const attempted = locked && paperCloseAttempts.has(paperCloseKey(p.symbol, p.opened));
        const closeHint = !paper ? "" : !identified ? "Не удалось подтвердить позицию. Обновите данные." :
          attempted ? "Повтор закрытия недоступен. Проверьте позиции и историю." :
          locked ? "Достигнут лимит проверок закрытия в этом окне. Новые закрытия здесь недоступны." : "";
        return `<div class="position">
    <div class="row"><button data-symbol="${esc(p.symbol)}">${coin(p.symbol)}${esc(p.symbol)}</button>
      <span class="badge ${p.side === "Buy" ? "green" : "red"}">${p.side === "Buy" ? "Лонг" : "Шорт"}</span>
      <b class="${tone(p.unrealized)}">${signed(p.unrealized)} USDT</b></div>
    ${facts([
      ["Объём", p.qty],
      ["Вход", px(p.entry)],
      ["Стоп", px(p.stop)],
      ["Цель", p.take_profit ? px(p.take_profit) : "—"],
    ])}
    <button class="secondary" data-close="${esc(p.symbol)}"${paper
      ? (identified && !locked ? ' data-paper-opened="' + p.opened + '"' : " disabled")
      : ""}>Закрыть по рынку</button>
    ${closeHint ? '<p class="muted">' + closeHint + '</p>' : ""}
  </div>`;
      })
      .join("") || empty("Нет открытых позиций")
  );
}
function sparkline(rows) {
  if (!Array.isArray(rows)) return "";
  rows = rows.filter((r) => Array.isArray(r) && Number.isFinite(r[0]) && Number.isFinite(r[1]));
  if (rows.length < 2 || rows.some((r, i) => i && r[0] <= rows[i - 1][0])) return "";
  const values = rows.map((r) => r[1]),
    min = Math.min(...values),
    max = Math.max(...values);
  const path = rows
    .map(
      ([t, v], i) =>
        `${i ? "L" : "M"}${(400 * (t - rows[0][0])) / (rows.at(-1)[0] - rows[0][0] || 1)} ${min === max ? 35 : 65 - (60 * (v - min)) / (max - min)}`,
    )
    .join(" ");
  return `<svg viewBox="0 0 400 70" preserveAspectRatio="none" aria-label="История капитала">
    <defs><linearGradient id="shade" x2="0" y2="1"><stop stop-color="#5299ff" stop-opacity=".36"/><stop offset="1" stop-color="#5299ff" stop-opacity="0"/></linearGradient></defs>
    <path d="${path} L400 70 L0 70Z" fill="url(#shade)" stroke="none"/><path d="${path}" stroke="#72baff" stroke-width="2" vector-effect="non-scaling-stroke"/></svg>`;
}
function openPnl(positions) {
  if (!Array.isArray(positions) || positions.some((p) => !Number.isFinite(p?.unrealized))) return null;
  const total = positions.reduce((sum, p) => sum + p.unrealized, 0);
  return Number.isFinite(total) ? total : null;
}
function renderAccount() {
  if (!accountProjectionCurrent()) {
    $("balance").innerHTML = accountProjectionPlaceholder();
    $("ledger").innerHTML = accountProjectionPlaceholder();
    $("limits").replaceChildren();
    $("resume").hidden = true;
    return;
  }
  const s = account,
    l = s.limits,
    perf = s.performance;
  const hide = hiddenMoney;
  const pnl = openPnl(s.positions);
  $("balance").innerHTML =
    stateError || s.account_error
      ? empty("Данные баланса недоступны")
      : `<div class="row"><span class="muted">Общий капитал</span>
          <span class="badge">${esc(modes[s.mode] || "Режим неизвестен")}</span></div>
        <div class="price">${hide ? "••••" : num(s.equity_usdt)} <span class="muted">USDT</span></div>
        ${hide ? "" : sparkline(s.equity_history)}
        <div class="assets-metrics">
          <div><small>Доступно</small><b>${hide ? "••••" : num(s.available_usdt)}</b></div>
          <div><small>Нереализованный P&L</small><b class="${hide ? "" : tone(pnl)}">${hide ? "••••" : missing(pnl) ? "—" : signed(pnl) + " USDT"}</b></div>
          <div><small>День UTC · по журналу</small><b class="${hide ? "" : tone(perf?.day_pnl_pct)}">${hide ? "••••" : pct(perf?.day_pnl_pct)}</b></div>
          <div><small>Просадка · по журналу</small><b>${hide ? "••••" : pct(perf?.dd_pct)}</b></div>
        </div>`;
  if (log === "positions") $("ledger").innerHTML = positions();
  else if (hide) $("ledger").innerHTML = empty("Суммы скрыты");
  else if (log === "activity") {
    const status = {
      ok: "Принято",
      rejected: "Отклонено",
      started: "Нет итога",
      unknown: "Проверьте счёт",
    };
    $("ledger").innerHTML =
      "<small>Запросы Mini App. Принятие запроса не гарантирует исполнения на бирже.</small>" +
      (s.activity
        .map(
          (
            e,
          ) => `<div class="line"><div>${esc(e.action)}<small>${date(e.ts)} · ${e.mine ? "Вы" : "Другой оператор"} · ${modes[e.mode]}</small></div>
      <b class="${e.status === "ok" ? "green" : "red"}">${status[e.status]}</b></div>`,
        )
        .join("") || empty("Пока нет команд"));
  } else if (log === "orders")
    $("ledger").innerHTML =
      stateError || s.account_error
        ? empty("Заявки недоступны")
        : s.open_orders
            .map((o) =>
              line(o.symbol + " · " + (o.side === "Buy" ? "Лонг" : "Шорт"), o.qty + " × " + px(o.price)),
            )
            .join("") || empty("Активных заявок нет");
  else
    $("ledger").innerHTML =
      s.closed
        .map(
          (c) => `<div class="row"><div><b>${esc(c.symbol)}</b><small>${date(c.ts)}</small></div>
    <span class="muted">${px(c.entry)} → ${px(c.exit)}</span><b class="${tone(c.pnl)}">${signed(c.pnl)}</b></div>`,
        )
        .join("") || empty("В журнале пока нет закрытых сделок");
  $("limits").innerHTML = `<div><h3>Контроль риска</h3>
    ${line("Сигналы", s.autotrade ? "Автоисполнение" : "По подтверждению")}
    ${line("Риск стратегии на сделку", pct(l.risk_per_trade_pct).replace("+", ""))}
    ${line("Лимит потерь за день", l.daily_loss_pct + "%")}
    ${line("Лимит просадки", l.max_drawdown_pct + "%")}
    ${line("Ордеров за день", s.orders_today + " / " + l.max_orders_per_day)}
    ${line("Статус", s.halted || s.paused || "Нет паузы")}</div>`;
  $("resume").hidden = !(s.halted || s.paused);
}
$("privacy").onclick = () => {
  hiddenMoney = !hiddenMoney;
  $("privacy").textContent = hiddenMoney ? "Показать суммы" : "Скрыть суммы";
  $("privacy").setAttribute("aria-pressed", String(hiddenMoney));
  renderAccount();
};
const MISSION_PRESETS = [
  [5, 50],
  [10, 100],
  [20, 200],
  [50, 500],
];
function missionControls(active) {
  if (active)
    return '<div class="panel"><h3>Задачи-миссии</h3><small>Идёт миссия — дождитесь её завершения или остановите её выше.</small></div>';
  const presets = MISSION_PRESETS.map(
    ([b, t]) => `<button data-mstart="${b}:${t}">${b}→${t}$</button>`,
  ).join("");
  return `<div class="panel"><h3>Задачи-миссии</h3>
    <small>Возьми X → сделай Y. Бюджет — это максимальный убыток; агенты сами найдут пару и поведут миссию к цели (paper).</small>
    <div class="segments mission-presets">${presets}</div>
    <div class="row mission-custom">
      <input id="mBudget" inputmode="decimal" autocomplete="off" placeholder="бюджет $" />
      <input id="mTarget" inputmode="decimal" autocomplete="off" placeholder="цель $" />
      <button class="primary" data-mstart="custom">Старт</button>
    </div></div>`;
}
function renderAgent() {
  if (!accountProjectionCurrent()) {
    $("agentInfo").innerHTML = accountProjectionPlaceholder();
    $("mission").replaceChildren();
    $("messages").replaceChildren();
    $("ideas").replaceChildren();
    $("question").value = "";
    $("chatForm").hidden = true;
    $("clearChat").disabled = true;
    return;
  }
  const s = account,
    m = s.mission_full;
  $("agentInfo").innerHTML = `<div class="signal"><div class="row"><h3>${icon("spark")} Агент BITCHANGE</h3>
    <small>${s.agent_enabled ? esc(s.model) : "Модель отключена"}</small></div>
    <p>${s.agent_enabled ? "Агент может выполнять торговые действия на общем счёте. Проверьте текст перед отправкой." : "Анализ по правилам работает в терминале без языковой модели. Для чата нужен ключ Claude на сервере."}</p></div>`;
  const a = currentLegacyChartAnalysis();
  if (!s.agent_enabled && a) {
    $("agentInfo").innerHTML += `<section class="panel" data-legacy-chart-analysis><div class="row">
      <h3 class="title">${coin(symbol)}${esc(symbol)}</h3><small>${period(interval)} · ${date(a.close_time)}</small></div>
      <b>${esc(a.regime)}</b><p>${esc(a.why)}</p>
      ${facts([
        ["RSI", num(a.rsi, 1)],
        ["ATR", px(a.atr)],
        ["Сигнал", a.side === "Buy" ? "Лонг" : a.side === "Sell" ? "Шорт" : "Нет входа"],
      ])}
      <p>${esc(a.note)}</p></section>`;
  }
  function lastCall(key) {
    const event = s.agent_events[key];
    if (event) return event.status + " · " + date(event.time);
    return key === "analysis" || s.agent_enabled ? "Вызовов нет" : "Отключён";
  }
  $("agentInfo").innerHTML += `<div class="panel"><div><h3>После запуска бота</h3>
    ${line("Анализ стратегии", lastCall("analysis"))}
    ${line("Claude · агент", lastCall("chat"))}
    ${line("Claude · комитет", lastCall("committee"))}</div>
    <small>Сканер проверяет пары по расписанию. Комитет вызывается для оценки сделки. Просмотр графика не запускает Claude.</small></div>`;
  $("mission").innerHTML = (m
    ? `<div class="panel"><div class="row"><h3>Миссия №${m.id}</h3><span class="tag">${esc({ active: "Активна", done: "Выполнена", stopped: "Остановлена", failed: "Убыток", expired: "Срок истёк" }[m.status] || m.status)}</span></div>
    <b>${esc(m.goal)}</b>
    ${facts([
      ["Бюджет", num(m.budget)],
      ["Капитал", num(m.equity)],
      ["Цель", num(m.target) + " USDT"],
    ])}
    <div class="meter"><i style="width:${Math.min(100, Math.max(0, (m.equity / m.target) * 100))}%"></i></div>
    <small>До ${date(m.deadline)} · Расходы модели $${num(m.llm_cost, 4)}</small>
    <details><summary>План и журнал</summary><p>${esc(m.plan)}</p>${m.log
      .slice()
      .reverse()
      .map((l) => line(date(l.ts), l.text))
      .join("")}</details>
    ${m.status === "active" ? '<button class="danger" data-action="stop">Остановить миссию</button>' : ""}</div>`
    : "") + missionControls(m?.status === "active");
  const messages = s.chat.concat(
    sending && pendingChatProof === tg?.initData
      ? [
          { role: "user", text: pendingText },
          { role: "agent", text: "Готовлю ответ…" },
        ]
      : [],
  );
  $("messages").innerHTML = messages
    .map(
      (m) =>
        `<div class="bubble ${m.role === "user" ? "me" : ""}"><small>${m.role === "user" ? "Вы" : "Агент"} · ${m.ts ? date(m.ts) : "сейчас"}</small>${esc(m.text)}${m.actions?.length ? `<details><summary>Действия</summary>${esc(m.actions.join("\n"))}</details>` : ""}</div>`,
    )
    .join("");
  $("ideas").innerHTML = s.agent_enabled
    ? ["Разбор " + symbol, "Риски позиций", "Итоги миссии"]
        .map((x, i) => `<button data-prompt="${i}">${esc(x)}</button>`)
        .join("")
    : '<button data-go="trade">К разбору пары</button><button data-go="lab">Проверить стратегию</button>';
  $("chatForm").hidden = !s.agent_enabled;
  $("clearChat").disabled = sending || !s.chat.length;
}
$("question").oninput = () => {
  const q = $("question");
  q.style.height = "auto";
  q.style.height = q.scrollHeight + "px";
};
$("chatForm").onsubmit = async (event) => {
  event.preventDefault();
  const text = $("question").value.trim();
  if (!text || sending || !account.agent_enabled) return;
  if (
    account.mode === "live" &&
    !confirm("Агент может исполнить действия на реальном счёте. Отправить запрос?")
  )
    return;
  pendingText = text;
  pendingChatProof = tg?.initData;
  sending = true;
  $("question").value = "";
  $("chatForm").querySelector("button").disabled = true;
  renderAgent();
  window.scrollTo(0, document.body.scrollHeight);
  try {
    await api("chat", { text });
  } catch (e) {
    if (pendingChatProof === tg?.initData) {
      toast(e.message);
      if (!$("question").value) $("question").value = text;
    }
  } finally {
    pendingText = "";
    pendingChatProof = null;
    sending = false;
    $("chatForm").querySelector("button").disabled = false;
    await loadState();
    if (tab === "desk" && deskTab === "chat") {
      renderAgent();
      window.scrollTo(0, document.body.scrollHeight);
    }
  }
};

const regimeNames = { calm: "Тренд", nervous: "Волатильность", ranging: "Боковик" };
// Lab periods are defined by the research service in UTC. Keep the year and
// timezone explicit, without changing local timestamps on other screens.
function labDate(ms, seconds = false) {
  return new Date(ms).toLocaleString("ru-RU", {
    timeZone: "UTC", year: "numeric", month: "2-digit", day: "2-digit",
    hour: "2-digit", minute: "2-digit", hourCycle: "h23",
    ...(seconds ? { second: "2-digit" } : {}),
  }) + " UTC";
}
function report({ report: r, symbol: s, ts }) {
  if (!r) {
    $("result").innerHTML = empty("Здесь появится результат первого исследования");
    return;
  }
  const row = (label, x) => x.trades ? line(label, pct(x.ret_pct) + " · " + x.trades + " сд.", tone(x.ret_pct)) : line(label, "Нет сделок");
  $("result").innerHTML = walkReport(r.walk,r.max_dd)+`<div class="panel">
    <div class="row"><h3>${esc(s)} · ${esc(period(r.interval))}</h3><small>${labDate(ts * 1000)}</small></div>
    <small>Проверка · ${labDate(r.holdout_ts)} — ${labDate(r.last_ts)}</small>
    <div>${row("Базовая стратегия", r.baseline)}
    ${r.check ? row("Выбранный вариант", r.check) + row("Расходы ×2", r.stress) : ""}</div>
    ${
      r.check?.trades
        ? facts([
            ["Винрейт", pct(r.check.winrate * 100).replace("+", "")],
            ["Просадка", pct(r.check.max_dd_pct).replace("+", "")],
            ["Средний R", signed(r.check.avg_r)],
          ])
        : r.check ? '<small>Нет сделок для расчёта винрейта и среднего R.</small>' : ""
    }
    <p>${r.selected ? "Режимы: " + r.selected.map((k) => regimeNames[k]).join(", ") + ". " : ""}${esc(r.summary.split("\n").at(-2))}</p>
    <details><summary>Отбор · доходность на двух периодах</summary>
    ${r.trials.map((t) => line(t.regimes.map((k) => regimeNames[k]).join(" + "), pct(t.first.ret_pct) + " / " + pct(t.second.ret_pct))).join("")}
    <p>Минимум ${r.min_trades} сделок и положительная доходность в каждом периоде. Просадка ниже ${r.max_dd}%. Выбирается лучший по худшему периоду.</p></details>
    <small>${r.bars} свечей · комиссия ${r.assumptions.fee_bps} б.п. · проскальзывание ${r.assumptions.slip_bps} б.п. на сторону. Фандинг исключён. Симуляция не меняет торговлю и не гарантирует прибыль.</small>
  </div>`;
}
const AUTOPILOT_READ_TIMEOUT_MS = 12000;
// Some WebViews do not stop fetch on abort. Allow one retry without
// letting status polling accumulate unbounded outstanding reads.
const AUTOPILOT_READ_LIMIT = 2;
let autopilotReadInFlight = 0;
const AUTOPILOT_WRITE_TIMEOUT_MS = 20000;
let autopilotAudiencePersonal = false, autopilotAudienceEpoch = 0;
let autopilotView = 0, autopilotRequest = null, autopilotStatus = null, autopilotSaving = false;
let autopilotWriteOverdue = false;
let autopilotPageSuspended = false;
let autopilotStatusProof = null, autopilotStopProof = null, autopilotStatusObserved = null;
let autopilotCycleReading = null, autopilotCycleDraft = null;
function autopilotControlIntent() {
  if (!paperAutopilotControlView() || !tg?.initData) return null;
  if (autopilotStatusProof === tg.initData && autopilotStatus?.paper_control === true)
    return autopilotStatus.enabled ? "stop" : "start";
  return autopilotStopProof === tg.initData ? "stop" : null;
}
function autopilotAccountReady() {
  return !!accountProof && accountProof === tg?.initData &&
    account?.mode === "paper" && !stateError && !account.account_error;
}
function foregroundAutopilotView() {
  return !autopilotPageSuspended && !document.hidden && tab === "lab" && $("gate").hidden;
}
function paperAutopilotControlView() {
  return foregroundAutopilotView() && account?.mode === "paper" && !account.personal_demo;
}
function paperAutopilotView() {
  return paperAutopilotControlView() && autopilotAccountReady();
}
const AUTOPILOT_START_ACCOUNT_MAX_AGE_MS = 30_000;
const AUTOPILOT_START_STATUS_MAX_AGE_MS = 30_000;
const AUTOPILOT_START_CONSENT_MAX_AGE_MS = 30_000;
const AUTOPILOT_START_CONFIG_FIELDS = Object.freeze([
  "scan_top", "max_positions", "max_orders_per_day", "min_turnover_musd", "max_spread_bps",
]);
function autopilotAccountStale() {
  return !lastState || lastStateMono === null ||
    ![Date.now() - lastState, performance.now() - lastStateMono]
      .every(age => age >= 0 && age < AUTOPILOT_START_ACCOUNT_MAX_AGE_MS);
}
function autopilotStatusStale() {
  if (!autopilotStatus) return false;
  return !autopilotStatusObserved ||
    ![Date.now() - autopilotStatusObserved.wall, performance.now() - autopilotStatusObserved.mono]
      .every(age => age >= 0 && age < AUTOPILOT_START_STATUS_MAX_AGE_MS);
}
function autopilotMalformedLimits(status) {
  if (!status) return false;
  // Older responses may omit the detail fields; malformed values that
  // are present cannot count as an observed Start configuration.
  return ["max_positions", "min_turnover_musd", "max_spread_bps"].some(key => {
    if (!Object.prototype.hasOwnProperty.call(status, key)) return false;
    const value = status[key];
    return !Number.isFinite(value) || value < 0 ||
      (key === "max_positions" && !Number.isSafeInteger(value));
  });
}
function autopilotStartPolicyBlocked() {
  return !!cycleCreatePending || !autopilotAccountReady() || autopilotAccountStale() || !!(account.halted || account.paused)
    || autopilotMalformedLimits(autopilotStatus) || autopilotCycleStartBlocked(autopilotStatus);
}
function autopilotStartBlocked() {
  return autopilotStartPolicyBlocked() || autopilotStatusStale();
}
function autopilotPairs(status) {
  const positions = status?.positions;
  return Array.isArray(positions) && positions.length > 0 && positions.length <= 50 &&
    positions.every(symbol => typeof symbol === "string" && /^[A-Z0-9._-]{1,24}$/.test(symbol))
    ? [...new Set(positions)] : [];
}
function autopilotFixedCycleEnded(status) {
  return status?.cycle_setup === "fixed_session" &&
    ["expired", "goal_reached", "loss_limit", "risk_exhausted", "cycle_limit"].includes(status.cycle_session?.status);
}
function paperCycleHistoryValid(session) {
  const spec = session?.spec, max = spec?.max_cycles, rows = session?.cycles;
  // Match the persisted Paper Session shape, not a display-only row count.
  if (!spec || typeof spec.id !== "string" || !/^[A-Za-z0-9_-]{1,48}$/.test(spec.id) ||
      ![spec.deadline, spec.goal_profit, spec.loss_limit].every(n => Number.isFinite(n) && n > 0) ||
      !Number.isInteger(max) || max < 1 || max > 100 || !Array.isArray(rows) || rows.length > max ||
      !rows.every((row, i) => row?.cycle === i + 1 &&
        (row.state === "closed" || (row.state === "open" && i === rows.length - 1)))) return false;
  // The ledger reports position_open before testing any terminal condition.
  // A mismatched configuration may still carry the previous ledger's rows.
  const open = rows[rows.length - 1]?.state === "open";
  if (session.status === "session_mismatch") return true;
  if (session.status === "position_open") return open;
  if (session.status === "ready") return !open && rows.length < max;
  // The server cannot consume the cycle limit before every planned cycle
  // closes, or reach a strictly positive profit target without a closed row.
  if (session.status === "cycle_limit") return !open && rows.length === max;
  if (session.status === "goal_reached") return !open && rows.length > 0;
  return !open && ["loss_limit", "risk_exhausted", "expired"].includes(session.status);
}
function paperCycleTermsConfirmed(session) {
  // Only called after structural validation. Match the monetary precedence
  // in paper_cycles.terms; an open position and a previous session are not
  // terminal receipts. Never infer expiry from the WebView clock.
  const monetary = ["goal_reached", "loss_limit", "risk_exhausted"];
  if (!monetary.includes(session.status) &&
      !["ready", "expired", "cycle_limit"].includes(session.status)) return true;
  let total = 0, losses = 0;
  for (const row of session.cycles) {
    if (!Number.isFinite(row.pnl)) return false;
    total += row.pnl;
    losses += Math.min(row.pnl, 0);
  }
  if (!Number.isFinite(total) || !Number.isFinite(losses)) return false;
  const limit = -session.spec.loss_limit + 1e-9;
  const reason = total >= session.spec.goal_profit ? "goal_reached"
    : total <= limit ? "loss_limit" : losses <= limit ? "risk_exhausted" : null;
  return reason === null ? !monetary.includes(session.status) : reason === session.status;
}
function autopilotCycleTermsBlocked(status) {
  const session = status?.cycle_session;
  return (status?.cycle_control === true || status?.cycle_setup === "fixed_session") &&
    paperCycleHistoryValid(session) && !paperCycleTermsConfirmed(session);
}
function autopilotCycleHistoryBlocked(status) {
  const session = status?.cycle_session;
  return (status?.cycle_control === true || status?.cycle_setup === "fixed_session") &&
    session?.status !== "not_configured" && !paperCycleHistoryValid(session);
}
function autopilotCycleStartBlocked(status) {
  return ["single_owner_required", "owner_only", "broker_unavailable", "invalid_config"].includes(status?.cycle_setup)
    || status?.cycle_session?.status === "session_mismatch" || autopilotFixedCycleEnded(status)
    || autopilotCycleHistoryBlocked(status) || autopilotCycleTermsBlocked(status)
    || (status?.cycle_control === true && status.cycle_session?.status !== "ready");
}
function autopilotCycleSetupNote(status) {
  const blocker = {
    single_owner_required: "Демо-циклы включены, но нужен один Telegram-оператор. При нескольких операторах создание сессии недоступно.",
    owner_only: "Демо-циклы доступны только оператору этого демосчёта.",
    broker_unavailable: "Демо-циклы недоступны: демо-брокер не подтверждён.",
    invalid_config: "Демо-циклы недоступны: настройки сессии на сервере некорректны.",
    off: "Настройка демо-циклов на сервере выключена.",
    fixed_session: "Демо-сессия задана на сервере: форма создания новой сессии недоступна.",
  }[status?.cycle_setup];
  if (typeof blocker === "string") return line("Демо-циклы", blocker);
  if (status?.cycle_control === true && status.cycle_session?.status === "not_configured" && status.enabled === true)
    return line("Демо-циклы", "Новые сделки не открываются без сессии. Остановите демо-автотрейд, чтобы появилась форма.");
  return "";
}
function autopilotReadinessText() {
  if (autopilotWriteOverdue)
    return "Ответ на изменение настройки не получен. Показанный статус не подтверждает итог запроса; новые действия пока недоступны.";
  if (!autopilotAccountReady()) return "Состояние счёта недоступно. Запуск заблокирован до его обновления.";
  if (account.halted || account.paused) return "Счёт на паузе. Это не подтверждение работы сканера.";
  if (autopilotAccountStale()) return "Данные счёта устарели. Запуск доступен после обновления счёта.";
  const status = autopilotStatus;
  if (status?.enabled === false && autopilotStatusStale())
    return "Статус демо-автотрейда устарел. Обновите его перед запуском.";
  if (status?.enabled === true && autopilotStatusStale())
    return "Статус демо-автотрейда устарел. Текущая работа не подтверждена. Обновите статус.";
  if (status?.enabled === false && cycleCreatePending)
    return "Запуск недоступен, пока не завершится сохранение демо-сессии.";
  if (status?.enabled === false && autopilotMalformedLimits(status))
    return "Некорректные настройки демо-автотрейда. Обновите статус перед запуском.";
  if (status?.enabled === false && status.cycle_session?.status === "session_mismatch")
    return "Настройки и сохранённая демо-сессия не совпадают. Запуск заблокирован.";
  if (status?.enabled === false && autopilotCycleHistoryBlocked(status))
    return "История демо-циклов не подтверждена. Обновите статус перед запуском.";
  if (status?.enabled === false && autopilotCycleTermsBlocked(status))
    return "Состояние демо-сессии не подтверждено суммами журнала. Обновите статус.";
  if (status?.enabled === false && autopilotFixedCycleEnded(status))
    return "Фиксированная демо-сессия завершена. Запуск заблокирован.";
  if (status?.enabled === false && status.cycle_control === true && status.cycle_session?.status === "not_configured")
    return "Сначала сохраните новую демо-сессию. Запустить её можно отдельно.";
  if (status?.paper_control === true && status.enabled === true) {
    if (status.max_orders_per_day === 0)
      return "Лимит демо-заявок установлен в 0. Новые позиции не открываются.";
    if (status.max_positions === 0)
      return "Лимит демо-позиций установлен в 0. Новые позиции не открываются.";
    if (status.scan_top === 0)
      return "Число пар за проход установлено в 0. Новые позиции не открываются.";
    if (status.orders_today >= status.max_orders_per_day)
      return "Дневной лимит исчерпан (по последнему статусу). Обновите статус для актуальной проверки.";
    // An empty list also represents a failed position read. Only positive,
    // validated position evidence can establish an occupied limit.
    const open = autopilotPairs(status).length;
    if (Number.isSafeInteger(status.max_positions) && status.max_positions > 0 &&
        open >= status.max_positions)
      return `Лимит открытых демо-позиций занят: ${open} из ${status.max_positions} по последнему статусу.`;
  }
  return "Статус настройки не подтверждает, что сейчас идёт поиск или открывается позиция.";
}
function updateAutopilotAvailability() {
  updateAutopilotToggle();
  // Scanner receipt age can temporarily disable Start; an in-progress GET may
  // restore freshness, but it does not renew the already-open consent's age.
  if (autopilotStartPolicyBlocked() && !autopilotSaving && sheet.open &&
      sheet.querySelector('#autopilotConfirm[data-intent="start"]')) sheet.close();
  const note = $("autopilotData").querySelector("[data-autopilot-readiness]");
  if (note) {
    const next = autopilotReadinessText();
    if (note.textContent !== next) note.textContent = next;
  }
}
function updateAutopilotToggle() {
  const b = $("autopilotToggle");
  const intent = autopilotControlIntent();
  b.hidden = !intent;
  b.disabled = autopilotSaving || !intent || (intent === "start" && autopilotStartBlocked());
  const label = intent === "stop" ? "Остановить демо-автотрейд" : "Запустить демо-автотрейд";
  if (b.textContent !== label) b.textContent = label;
}
const AUTOPILOT_TICK_OUTCOMES = Object.freeze({
  disabled: "Проход пропущен: рынок не проверялся",
  risk_paused: "Пауза по риску, рынок не проверялся",
  position_limit: "Достигнут лимит позиций",
  daily_limit: "Достигнут дневной лимит",
  no_candidates: "Нет подходящих кандидатов",
  no_entry: "Нет подтверждённого входа",
  partial: "Часть проверок не завершилась",
  data_unavailable: "Данные для прохода недоступны",
  control_changed: "Проход остановлен после изменения настроек",
  recorded_order: "Демо-заявка записана в журнал",
  outcome_unknown: "Итог демо-действия неизвестен. Проверьте журнал",
});
function autopilotTickLine(status) {
  const r = status.last_tick;
  const label = "Последний сохранённый проход";
  // Render only a receipt the worker could have saved. Optional malformed
  // history never changes the independently confirmed Start/Stop setting.
  if (!r || typeof r !== "object" || Array.isArray(r) || typeof r.outcome !== "string" ||
      !Object.prototype.hasOwnProperty.call(AUTOPILOT_TICK_OUTCOMES, r.outcome) ||
      !Number.isFinite(r.started_at) || r.started_at <= 0 ||
      !Number.isFinite(r.finished_at) || r.finished_at < r.started_at || r.finished_at > 8.64e12 ||
      !Number.isSafeInteger(r.checked) || !Number.isSafeInteger(r.candidates) ||
      r.checked < 0 || r.checked > r.candidates || r.candidates > 25 ||
      (["recorded_order", "partial", "outcome_unknown"].includes(r.outcome) && r.checked === 0) ||
      (["disabled", "risk_paused", "no_candidates", "data_unavailable"].includes(r.outcome) && r.candidates !== 0))
    return line(label, "Нет подтверждённой записи");
  const summary = AUTOPILOT_TICK_OUTCOMES[r.outcome] + " · " + date(r.finished_at) +
    (r.candidates ? " · проверено " + r.checked + " из " + r.candidates : "");
  return line(label, summary);
}
const autopilotNumber = new Intl.NumberFormat("ru-RU", { maximumFractionDigits: 6 });
function renderAutopilotDetails(status) {
  const rules = $("autopilotRules"), values = $("autopilotRuleValues"), receipt = $("autopilotReceipt");
  if (!status) {
    rules.hidden = receipt.hidden = true;
    values.replaceChildren();
    receipt.replaceChildren();
    return;
  }
  const reading = (value, unit = "", integral = false) =>
    Number.isFinite(value) && value >= 0 && (!integral || Number.isSafeInteger(value))
      ? autopilotNumber.format(value) + unit
      : "Не получено";
  values.innerHTML =
    line("Лимит демо-позиций", reading(status.max_positions, "", true)) +
    line("Мин. оборот пары за 24 ч", reading(status.min_turnover_musd, " млн USDT")) +
    line("Макс. спред", reading(status.max_spread_bps, " б.п."));
  const now = new Date(), time = document.createElement("time");
  time.dateTime = now.toISOString();
  time.textContent = now.toLocaleTimeString("ru-RU", { hour: "2-digit", minute: "2-digit", second: "2-digit" });
  receipt.replaceChildren("Статус получен в ", time);
  rules.hidden = receipt.hidden = false;
}
function abortAutopilotRead() {
  autopilotRequest?.controller.abort();
  autopilotRequest = null;
}
function rememberOpenPaperCycles(target, proof) {
  if (autopilotStatusProof !== proof) return;
  const sessionId = autopilotStatus?.cycle_session?.spec?.id;
  autopilotCycleReading = typeof sessionId === "string" && sessionId
    ? {proof, sessionId, keys: [...target.querySelectorAll("[data-paper-cycle-row][open]")]
      .map(row => row.dataset.paperCycleRow)}
    : null;
}
function autopilotDraftScope(status) {
  const {status: phase, spec} = status?.cycle_session || {};
  return JSON.stringify([phase, spec?.id, spec?.deadline, spec?.goal_profit, spec?.loss_limit, spec?.max_cycles]);
}
function hasEditedAutopilotDraft(details) {
  return details && [...details.querySelectorAll("input[name]")].some(input => input.value !== input.defaultValue);
}
function rememberAutopilotDraft(target, proof) {
  // Keep only unsent values; the controls themselves disappear while status is unknown.
  const details = target.querySelector("[data-autopilot-cycle-details]");
  const form = details?.querySelector("form");
  if (!form || !(details.open || hasEditedAutopilotDraft(details)) ||
      !proof || autopilotStatusProof !== proof || cycleCreatePending || autopilotSaving) return;
  autopilotCycleDraft = {proof, scope: autopilotDraftScope(autopilotStatus), open: details.open,
    values: Object.fromEntries(new FormData(form))};
}
function restoreAutopilotDraft(details, status, proof) {
  const draft = autopilotCycleDraft;
  autopilotCycleDraft = null;
  if (!draft || !details || draft.proof !== proof || draft.scope !== autopilotDraftScope(status)) return;
  for (const input of details.querySelectorAll("input[name]"))
    if (Object.prototype.hasOwnProperty.call(draft.values, input.name)) input.value = draft.values[input.name];
  details.open = draft.open;
}
function invalidateAutopilotStatus(keepStop = false, keepReading = false) {
  autopilotView++;
  abortAutopilotRead();
  autopilotStatus = autopilotStatusProof = autopilotStatusObserved = null;
  if (!keepStop) autopilotStopProof = null;
  if (!keepReading) autopilotCycleReading = autopilotCycleDraft = null;
  renderAutopilotDetails(null);
  if (sheet.open && sheet.querySelector("#autopilotConfirm")) sheet.close();
  updateAutopilotToggle();
}
function suspendAutopilotPage() {
  if (autopilotPageSuspended) return;
  autopilotPageSuspended = true;
  chartRequest++;
  if (legacyTicketView) legacyTicketActive(legacyTicketView);
  // A prior visit's response cannot authorize a new Paper Start or change
  // access on return. Resume gets a new snapshot; Paper Stop remains allowed.
  retireAccountRead();
  if (tab !== "lab") return;
  // Only retire this visit's read and unsubmitted confirmation.
  // An already-admitted write keeps its existing completion and reconciliation.
  invalidateAutopilotStatus(true);
  retireLabReport();
  $("autopilotData").replaceChildren();
  $("autopilotRefresh").disabled = false;
}
function showAutopilotSaving() {
  const target = $("autopilotData");
  const text = "Сохраняем настройку демо-автотрейда…";
  if (target.textContent !== text) target.textContent = text;
  $("autopilotRefresh").disabled = true;
}
function paperCycleEmptyEnvelope(session) {
  return session.spec == null && (session.cycles == null ||
    (Array.isArray(session.cycles) && session.cycles.length === 0));
}
function autopilotCycleSummary(session) {
  if (!session || typeof session !== "object") return "";
  const labels = new Map([
    ["ready", "Готов к следующему циклу"], ["position_open", "Позиция открыта"],
    ["goal_reached", "Цель достигнута"], ["loss_limit", "Достигнут лимит убытка"],
    ["risk_exhausted", "Бюджет риска исчерпан"], ["expired", "Время сессии истекло"],
    ["cycle_limit", "Достигнут лимит циклов"], ["session_mismatch", "Конфигурация сессии изменилась"],
    ["invalid_config", "Сессия не настроена"], ["not_configured", "Сессия ещё не создана"],
  ]);
  let label = labels.get(session.status) || "Состояние не подтверждено";
  if (["not_configured", "invalid_config"].includes(session.status) && paperCycleEmptyEnvelope(session))
    return `<p class="muted">Демо-циклы: ${esc(label)}</p>`;
  if (!paperCycleHistoryValid(session))
    return '<section aria-label="Демо-циклы"><p><b>Демо-циклы</b> · Состояние не подтверждено</p>' +
      '<p class="muted">История циклов не подтверждена.</p></section>';
  const maxCycles = session.spec.max_cycles, good = session.cycles;
  const closed = good.filter(c => c.state === "closed");
  const recorded = closed.filter(c => Number.isFinite(c.pnl));
  const total = recorded.reduce((sum, c) => sum + c.pnl, 0);
  // Do not let a declared status overrule incomplete or contradictory P&L.
  // Preserve the independently readable rows and subtotal for inspection.
  if (!paperCycleTermsConfirmed(session))
    label = ["goal_reached", "loss_limit", "risk_exhausted"].includes(session.status)
      ? "Итог по лимиту не подтверждён" : "Состояние сессии не подтверждено";
  const amount = v => (v > 0 ? "+" : "") + v.toFixed(2) + " USDT";
  // A close can be visible before its receipt is complete. A subtotal is
  // not the session result, and a session with no recorded result is not flat.
  const pnlSummary = !closed.length ? "P&L: ещё нет закрытых циклов"
    : !recorded.length || !Number.isFinite(total) ? "P&L: не подтверждён"
    : recorded.length < closed.length ? `P&L неполный: ${amount(total)} по ${recorded.length} из ${closed.length}`
    : "P&L: " + amount(total);
  const exit = new Map([["stop", "Стоп"], ["take_profit", "Цель сделки"], ["manual", "Закрыт вручную"]]);
  const rows = good.slice(-12).reverse().map(c => {
    const pnl = c.state === "closed" && Number.isFinite(c.pnl) ? amount(c.pnl) : "Итог не записан";
    const state = c.state === "open" ? "Позиция открыта" : exit.get(c.reason) || "Закрытие";
    const fmt = v => Number.isFinite(v) ? String(v) : "—";
    return `<details data-paper-cycle-row="${c.cycle}"><summary>Цикл ${c.cycle} · ${esc(c.symbol || "—")} · ${esc(pnl)}</summary>
      <p class="muted">${esc(state)} · Вход ${esc(fmt(c.entry))} → Выход ${esc(fmt(c.exit))}</p></details>`;
  }).join("");
  const hidden = good.length > 12 ? "<p class=\"muted\">Показаны 12 последних циклов.</p>" : "";
  const previous = session.status === "session_mismatch"
    ? '<p class="muted">Журнал предыдущей сессии</p>' : "";
  return `<section aria-label="Демо-циклы"><p><b>Демо-циклы</b> · ${esc(label)}</p>
    ${previous}<p class="muted">Закрыто: ${closed.length} / ${maxCycles} · ${esc(pnlSummary)}</p>
    ${rows || '<p class="muted">Записанных циклов пока нет.</p>'}${hidden}</section>`;
}

let cycleCreatePending = null;
function autopilotCycleForm(status) {
  if (status.cycle_control !== true || status.enabled !== false) return "";
  const allowed = ["not_configured", "expired", "goal_reached", "loss_limit", "risk_exhausted", "cycle_limit"];
  const session = status.cycle_session;
  if (!allowed.includes(session?.status)) return "";
  if (session.status === "not_configured" ? !paperCycleEmptyEnvelope(session)
    : !paperCycleHistoryValid(session) || !paperCycleTermsConfirmed(session)) return "";
  return `<details data-autopilot-cycle-details><summary>Новая демо-сессия</summary>
    <form data-autopilot-cycle-form>
      <p class="muted">Сохранение не запускает автотрейд. Лимит считается по плановому стопу; при гэпе потери могут быть больше.</p>
      <label>Цель прибыли, USDT <input name="goal_profit" type="number" step="0.01" min="0.01" max="100000" required></label>
      <label>Лимит риска, USDT <input name="loss_limit" type="number" step="0.01" min="0.01" required></label>
      <label>Количество циклов <input name="max_cycles" type="number" min="1" max="100" value="3" required></label>
      <label>Срок, часов <input name="hours" type="number" min="1" max="167" value="24" required></label>
      <button type="submit" class="secondary">Сохранить демо-сессию</button>
    </form></details>`;
}
function bindAutopilotCycleForm(target, status) {
  const form = target.querySelector("[data-autopilot-cycle-form]");
  if (!form) return;
  const button = form.querySelector("button");
  const proof = autopilotStatusProof, view = autopilotView;
  button.disabled = !!cycleCreatePending || autopilotSaving;
  button.textContent = cycleCreatePending?.overdue && cycleCreatePending.proof === tg?.initData
    ? "Сохранение не подтверждено" : "Сохранить демо-сессию";
  form.onsubmit = async event => {
    event.preventDefault();
    if (!form.isConnected || view !== autopilotView || autopilotStatus !== status) return;
    // The form belongs to the status receipt that rendered it, not whatever
    // Telegram proof is present when a delayed click or submit arrives.
    if (!proof || proof !== tg?.initData) {
      invalidateAutopilotStatus();
      target.replaceChildren();
      $("autopilotRefresh").disabled = false;
      if (tg?.initData && foregroundAutopilotView()) {
        // A replacement proof needs its own account snapshot before status or input.
        if (paperAutopilotView()) void loadAutopilotStatus(true);
        else void loadState();
      }
      return;
    }
    const samePaper = () => proof && proof === tg?.initData && paperAutopilotView();
    const current = () => view === autopilotView && samePaper();
    if (!current() || cycleCreatePending || autopilotSaving || !form.reportValidity()) return;
    if (!globalThis.crypto?.randomUUID) {
      toast("Для создания сессии откройте актуальную версию Telegram.");
      return;
    }
    const formData = new FormData(form);
    const cycle = {id: crypto.randomUUID(), goal_profit: Number(formData.get("goal_profit")),
                   loss_limit: Number(formData.get("loss_limit")), max_cycles: Number(formData.get("max_cycles")),
                   deadline: Math.floor(Date.now() / 1000) + 3600 * Number(formData.get("hours"))};
    const pending = cycleCreatePending = {proof, overdue: false};
    button.disabled = true;
    // End the UI wait even if this WebView ignores AbortSignal. Keep the
    // write reservation until the actual transport settles; a GET can only
    // report observed state, not prove an in-flight write won't commit later.
    const controller = new AbortController();
    const deadline = setTimeout(() => {
      pending.overdue = true;
      controller.abort();
      if (!samePaper()) return;
      toast("Ответ не получен. Проверяю состояние демо-сессии.");
      abortAutopilotRead();
      // Retire the old read's view too, so its abort cannot erase this read.
      void loadAutopilotStatus(true);
    }, AUTOPILOT_WRITE_TIMEOUT_MS);
    updateAutopilotAvailability();
    try {
      const receipt = await api("autopilot", {create_cycle: cycle}, {
        current: () => !pending.overdue && current(), signal: controller.signal,
      });
      const saved = receipt?.cycle_session;
      // Creation of a fresh UUID persists an empty ledger. A later or
      // contradictory ready response is not a receipt of that initial state.
      const confirmed = receipt?.paper_control === true && receipt.cycle_control === true &&
        receipt.enabled === false && saved?.status === "ready" && paperCycleHistoryValid(saved) &&
        saved.cycles.length === 0 && paperCycleTermsConfirmed(saved) &&
        Object.entries(cycle).every(([key, value]) => saved.spec[key] === value);
      if (current() && confirmed)
        toast("Демо-сессия сохранена. Автотрейд выключен в полученном статусе.");
      else if (current()) toast("Сохранение не подтверждено. Проверяю состояние.");
    } catch (error) {
      if (!pending.overdue && current()) toast(error?.message || "Результат неизвестен. Проверяю состояние.");
    } finally {
      clearTimeout(deadline);
      const refresh = paperAutopilotControlView();
      // The old transport settled. New controls still require a fresh signed
      // read, but the currently verified *other* proof may have unsent edits.
      cycleCreatePending = null;
      if (refresh) {
        const currentProof = tg?.initData;
        const differentProof = !!currentProof && currentProof !== proof;
        if (differentProof) rememberAutopilotDraft(target, currentProof);
        invalidateAutopilotStatus(true, differentProof);
        target.replaceChildren();
        void loadAutopilotStatus();
      }
    }
  };
}

async function loadAutopilotStatus(manual = false) {
  syncLabReportProof();
  if (shellStarted && accountProof !== tg?.initData) void loadState();
  if (account?.personal_demo) return;
  let view = autopilotView;
  const proof = tg?.initData;
  const present = () => view === autopilotView && proof === tg?.initData && foregroundAutopilotView();
  const target = $("autopilotData"), refresh = $("autopilotRefresh");
  if (!present()) return;
  // A held read from an old proof must not reserve the new visit's refresh,
  // and its visible receipt is not evidence for the new proof.
  if ((autopilotRequest && autopilotRequest.proof !== proof) ||
      (autopilotStatusProof && autopilotStatusProof !== proof) ||
      (autopilotStopProof && autopilotStopProof !== proof) ||
      (autopilotCycleReading && autopilotCycleReading.proof !== proof) ||
      (autopilotCycleDraft && autopilotCycleDraft.proof !== proof)) {
    invalidateAutopilotStatus();
    view = autopilotView;
    target.replaceChildren();
  }
  if (account?.mode !== "paper") {
    target.textContent = "Сводка доступна только на демосчёте.";
    if (autopilotRequest || autopilotStatus || autopilotStopProof || autopilotCycleReading || autopilotCycleDraft)
      invalidateAutopilotStatus();
    refresh.disabled = false;
    return;
  }
  updateAutopilotAvailability();
  if (autopilotSaving && !autopilotWriteOverdue) { showAutopilotSaving(); return; }
  if (autopilotRequest?.view === view) return;
  if (autopilotReadInFlight >= AUTOPILOT_READ_LIMIT) {
    refresh.disabled = false;
    if (!autopilotStatus && (!target.textContent || target.textContent === "Читаем статус…"))
      target.textContent = "Чтение статуса задерживается. Попробуйте обновить позже.";
    return;
  }
  if (manual) {
    rememberOpenPaperCycles(target, proof);
    rememberAutopilotDraft(target, proof);
    invalidateAutopilotStatus(true, true);
    view = autopilotView;
  }
  const controller = new AbortController();
  const request = {view, proof, controller};
  let expired = false, timeout;
  const current = () => !expired && autopilotRequest === request && present();
  const deadline = new Promise((_, reject) => {
    timeout = setTimeout(() => {
      expired = true;
      const error = new Error("Статус не ответил вовремя");
      error.temporaryReadFailure = true;
      reject(error);
      controller.abort();
    }, AUTOPILOT_READ_TIMEOUT_MS);
  });
  autopilotRequest = request;
  refresh.disabled = true;
  if (manual || !target.textContent) target.textContent = "Читаем статус…";
  try {
    autopilotReadInFlight++;
    const transport = api("autopilot", undefined, {signal: controller.signal, current})
      .finally(() => { autopilotReadInFlight--; });
    const status = await Promise.race([transport, deadline]);
    if (!current() || !paperAutopilotControlView()) return;
    if (status?.paper_control !== true) {
      invalidateAutopilotStatus();
      view = autopilotView;
      target.textContent = "Статус демо-автотрейда не подтверждён сервером.";
      return;
    }
    if (typeof status.enabled !== "boolean" ||
        ![status.scan_top, status.orders_today, status.max_orders_per_day].every(n => Number.isSafeInteger(n) && n >= 0))
      throw new Error("Некорректный статус");
    // Observed permission or intent changes supersede the open confirmation.
    // A normal poll with unchanged controls must not interrupt the user.
    if (sheet.open && sheet.querySelector("#autopilotConfirm") &&
        (status.enabled ? "stop" : "start") !== autopilotControlIntent()) sheet.close();
    // Each refresh renders fresh cycle data. Keep the reader's expansion
    // and summary focus only while this is still the same signed demo session.
    const sessionId = status.cycle_session?.spec?.id;
    const sameCycleSession = autopilotStatusProof === proof && typeof sessionId === "string" &&
      sessionId !== "" && autopilotStatus?.cycle_session?.spec?.id === sessionId;
    const previousCycle = autopilotStatus?.cycle_session;
    const sameCycleDraftScope = autopilotStatusProof === proof &&
      autopilotDraftScope(autopilotStatus) === autopilotDraftScope(status) &&
      (sameCycleSession || (status.cycle_session?.status === "not_configured" &&
        sessionId == null && previousCycle?.spec?.id == null));
    const openCycles = new Set(sameCycleSession
      ? [...target.querySelectorAll("[data-paper-cycle-row][open]")].map(row => row.dataset.paperCycleRow)
      : autopilotCycleReading && autopilotCycleReading.proof === proof && autopilotCycleReading.sessionId === sessionId
        ? autopilotCycleReading.keys : []);
    autopilotCycleReading = null;
    const focusedCycle = sameCycleSession
      ? target.querySelector("[data-paper-cycle-row] > summary:focus")?.parentElement.dataset.paperCycleRow
      : null;
    autopilotStatus = status;
    autopilotStatusProof = proof;
    autopilotStatusObserved = {wall: Date.now(), mono: performance.now()};
    autopilotStopProof = status.paper_control === true && status.enabled === true ? proof : null;
    renderAutopilotDetails(status);
    updateAutopilotAvailability();
    const title = status.enabled ? "Разрешён настройками" : "Выключен настройками";
    const pairs = autopilotPairs(status);
    const focusedPair = target.querySelector("[data-autopilot-pair]:focus")?.dataset.autopilotPair;
    const pairLinks = pairs.length
      ? '<p class="muted">Пары демо-автотрейда</p><div class="autopilot-pairs">' +
        pairs.map(pair => `<button type="button" class="secondary" data-autopilot-pair="${esc(pair)}"
          aria-label="Открыть график ${esc(pair)}">${esc(pair)} ↗</button>`).join("") + "</div>"
      : line("Пары демо-автотрейда", "Пары не получены");
    // The 10-second status poll must not wipe a demo-session form the user is filling in:
    // keep that node (open state, typed values, focus, mobile keyboard) and refresh everything around it.
    const editing = target.querySelector(":scope > details[data-autopilot-cycle-details]");
    const hasDraft = editing && (editing.open || editing.contains(document.activeElement) ||
      hasEditedAutopilotDraft(editing));
    const keepForm = hasDraft && sameCycleDraftScope ? editing : null;
    const html = `<p class="autopilot-state"><b>${title}</b></p>
      ${facts([["Пар за проход (лимит)", status.scan_top],
        ["Демо-заявок на момент статуса / лимит", status.orders_today + " / " + status.max_orders_per_day]])}
      ${status.paper_control === true ? autopilotTickLine(status) : ""}
      ${status.fee_adjusted_rank === true ? line("Отбор входов", "Прибыль к риску после расчётных комиссий") : ""}
      ${status.paper_control === true && autopilotAccountReady() ? autopilotCycleSetupNote(status) + autopilotCycleSummary(status.cycle_session) + autopilotCycleForm(status) : ""}
      ${status.paper_control === true && autopilotAccountReady() ? pairLinks : ""}
      <p class="muted" data-autopilot-readiness>${autopilotReadinessText()}</p>`;
    const tpl = document.createElement("template");
    tpl.innerHTML = html;
    const fresh = [...tpl.content.children].find(node => node.matches("details[data-autopilot-cycle-details]"));
    if (keepForm && fresh) {
      const before = [], after = [];
      let seen = false;
      for (const node of [...tpl.content.childNodes]) {
        if (node === fresh) seen = true;
        else (seen ? after : before).push(node);
      }
      for (const node of [...target.childNodes]) if (node !== keepForm) node.remove();
      keepForm.before(...before);
      keepForm.after(...after);
    } else {
      target.replaceChildren(tpl.content);
      if (hasDraft && fresh && !sameCycleDraftScope)
        toast("Демо-сессия изменилась. Проверьте настройки новой сессии.");
    }
    for (const row of target.querySelectorAll("[data-paper-cycle-row]")) {
      if (openCycles.has(row.dataset.paperCycleRow)) row.open = true;
      if (row.dataset.paperCycleRow === focusedCycle)
        row.querySelector("summary").focus({preventScroll:true});
    }
    restoreAutopilotDraft(fresh, status, proof);
    bindAutopilotCycleForm(target, status);
    for (const button of target.querySelectorAll("[data-autopilot-pair]")) {
      const pair = button.dataset.autopilotPair;
      button.onclick = () => {
        if (!button.isConnected || autopilotStatus !== status) return;
        // The row belongs to the signed snapshot, not to the current WebView.
        if (!proof || proof !== tg?.initData || proof !== autopilotStatusProof) {
          if (foregroundAutopilotView()) void loadAutopilotStatus(true);
          return;
        }
        if (!paperAutopilotView()) return;
        chartOpenedFromLab = true;
        choose(pair, "trade");
      };
      if (pair === focusedPair) button.focus({preventScroll:true});
    }
  } catch (error) {
    if (autopilotRequest === request && present()) {
      const temporary = error?.temporaryReadFailure === true;
      if (temporary) {
        rememberOpenPaperCycles(target, proof);
        rememberAutopilotDraft(target, proof);
      }
      invalidateAutopilotStatus(temporary, temporary);
      view = autopilotView;
      target.textContent = autopilotControlIntent() === "stop"
        ? "Статус недоступен. Доступна только остановка демо-автотрейда."
        : "Статус недоступен";
    }
  } finally {
    clearTimeout(timeout);
    if (autopilotRequest === request) autopilotRequest = null;
    if (present()) refresh.disabled = false;
  }
}
$("autopilotRefresh").onclick = () => {
  if (autopilotAccountStale() || (account?.mode === "paper" && !autopilotAccountReady())) void loadState();
  void loadAutopilotStatus(true);
};
$("autopilotToggle").onclick = () => {
  const intent = autopilotControlIntent(), view = autopilotView, proof = tg?.initData;
  const audience = autopilotAudienceEpoch;
  if (!intent || autopilotSaving) return;
  const enabled = intent === "start";
  if (enabled && autopilotStartBlocked()) {
    updateAutopilotAvailability();
    return;
  }
  // Bind Start to the observed scanner configuration and Paper session terms,
  // not usage counters or Stop. Capture primitives, not the response object.
  const startTerms = status => {
    const spec = status.cycle_session?.spec;
    return [...AUTOPILOT_START_CONFIG_FIELDS.map(field => status[field]),
      status.cycle_setup, status.cycle_control, spec?.id, spec?.deadline,
      spec?.goal_profit, spec?.loss_limit, spec?.max_cycles];
  };
  const observedConfig = enabled ? startTerms(autopilotStatus) : null;
  // Refreshing the account or scanner status must never renew this consent.
  const openedWall = Date.now(), openedMono = performance.now();
  const startConsentCurrent = () =>
    [Date.now() - openedWall, performance.now() - openedMono].every(
      age => age >= 0 && age < AUTOPILOT_START_CONSENT_MAX_AGE_MS);
  modal(
    enabled ? "Запустить демо-автотрейд?" : "Остановить демо-автотрейд?",
    `<p>${enabled
      ? "Робот будет проверять рынок в фоне и при подходящем сигнале открывать виртуальную позицию. Реальные средства не используются."
      : "Автотрейд перестанет запускать новые демо-операции. При этом уже начатая демо-операция может завершиться, а открытые позиции не закрываются."}</p>
      <button type="button" class="primary" id="autopilotConfirm" data-intent="${enabled ? "start" : "stop"}">Подтвердить</button>
      <button type="button" class="secondary" id="autopilotCancel">Отмена</button>`,
  );
  $("autopilotCancel").onclick = () => sheet.close();
  $("autopilotConfirm").onclick = (event) => {
    const button = event.currentTarget;
    if (!sheet.open || !sheet.contains(button) || view !== autopilotView) return;
    return submit(button, async (active) => {
      if (!active()) return;
      if (enabled && !startConsentCurrent()) {
        sheet.close();
        toast("Подтверждение запуска устарело. Откройте его заново.");
        return;
      }
      if (enabled && autopilotStatusStale()) {
        sheet.close();
        updateAutopilotAvailability();
        return;
      }
      if (view !== autopilotView || proof !== tg?.initData || autopilotSaving ||
          autopilotControlIntent() !== intent || (enabled && autopilotStartBlocked())) {
        throw Error("Состояние изменилось. Закройте это окно и обновите статус.");
      }
      if (enabled && !startTerms(autopilotStatus).every(
          (value, i) => Object.is(value, observedConfig[i]))) {
        sheet.close();
        toast("Настройки демо-автотрейда изменились. Подтвердите запуск заново.");
        return;
      }
      autopilotSaving = true;
      showAutopilotSaving();
      button.textContent = "Сохраняем…";
      // Closing this sheet does not cancel the already admitted request.
      $("autopilotCancel").textContent = "Закрыть";
      abortAutopilotRead();
      autopilotView++;
      autopilotStatus = autopilotStatusProof = autopilotStopProof = autopilotCycleReading = autopilotStatusObserved = null;
      renderAutopilotDetails(null);
      updateAutopilotToggle();
      // Older Telegram WebViews have AbortController but no AbortSignal.timeout.
      const controller = new AbortController();
      // Navigation does not cancel an admitted Paper write. A different
      // Telegram proof or account audience, or an expired UI attempt, must not
      // inherit its late receipt or 403.
      const sameProof = () => proof === tg?.initData && audience === autopilotAudienceEpoch;
      const receiptCurrent = () => sameProof() && !autopilotWriteOverdue;
      const deadline = setTimeout(() => {
        autopilotWriteOverdue = true;
        controller.abort();
        if (sameProof() && foregroundAutopilotView()) {
          if (active()) sheet.close();
          toast("Проверьте статус перед повтором: ответ на изменение настройки не получен.");
        }
        // Read observed state, but keep the single-write reservation until
        // the actual transport settles. A GET cannot fence a delayed write.
        void loadAutopilotStatus(true);
      }, AUTOPILOT_WRITE_TIMEOUT_MS);
      try {
        const result = await api("autopilot", {enabled}, {signal: controller.signal, current: receiptCurrent});
        if (!receiptCurrent()) return;
        if (result?.paper_control !== true || result.enabled !== enabled)
          throw Error("Не удалось подтвердить настройку. Проверьте статус перед повтором.");
        if (active()) sheet.close();
        toast(enabled ? "Настройка демо-автотрейда включена. Фоновый запуск не подтверждён." : "Настройка демо-автотрейда выключена.");
      } catch (e) {
        // A lost reply is not evidence that the request failed. Do not replay it.
        if (!receiptCurrent()) return;
        if (active()) sheet.close();
        toast("Проверьте статус перед повтором: " + e.message);
      } finally {
        clearTimeout(deadline);
        if (autopilotWriteOverdue) {
          // A read that began before transport settlement cannot authorize
          // new actions, even if the read is still occupying a request slot.
          invalidateAutopilotStatus();
          $("autopilotData").replaceChildren();
        }
        autopilotSaving = autopilotWriteOverdue = false;
        loadAutopilotStatus(true);
      }
    });
  };
};


const LAB_REPORT_TIMEOUT_MS = 12000, LAB_RUN_TIMEOUT_MS = 180000;
const LAB_REPORT_READ_LIMIT = 2;
let labReportReadsInFlight = 0;
let labRequest = 0, labRunningPair = null, labRead = null, labNeedsRead = null;
let labReportProof, labRunningProof, labRunOverdue = false, labDisplayedInterval = null, labDisplayedIntervalProof = null;
const LAB_STALLED_RUN = "Результат запуска неизвестен. Новый запуск недоступен, пока предыдущий запрос не завершится.";
function abortLabRead() {
  labRead?.abort();
  labRead = null;
}
function clearLabReportProjection() {
  const history = $("labHistory");
  history.hidden = true;
  history.replaceChildren();
  $("result").replaceChildren();
}
function retireLabReport() {
  labRequest++;
  abortLabRead();
  clearLabReportProjection();
  labReportProof = undefined;
}
function retireStaleLabReportProjection(proof) {
  if (labReportProof === undefined || labReportProof === proof) return;
  // Retire this read before abort; its finally cannot start a replacement.
  // A submitted calculation has no labRead, and keeps its write generation.
  if (labRead) {
    labRequest++;
    abortLabRead();
  }
  clearLabReportProjection();
  if (labRunningPair !== null && labRunningProof !== proof) renderLabRunWait();
  // Keep the prior marker for the existing signed refresh sequence.
}
function syncLabReportProof() {
  const proof = tg?.initData || null;
  if (!labReportVisible(symbol) || labReportProof === undefined || labReportProof === proof) return false;
  // A mounted report (and its history handlers) belongs to the previous proof.
  retireLabReport();
  labReportProof = proof;
  // The retired read can observe the proof change between account poll ticks.
  // Retire the old account projection immediately, and admit the replacement
  // report only after the existing signed account read succeeds.
  if (!accountProjectionCurrent()) {
    retireStaleAccountProjection();
    if (proof) void loadState();
  } else if (proof) refreshLabReport();
  return true;
}
$("labHistory").addEventListener("click", event => {
  if (syncLabReportProof()) event.stopImmediatePropagation();
}, true);
function labReportVisible(pair) {
  return foregroundAutopilotView() && symbol === pair && $("labResearch").open;
}
// Intervals emitted by the history experiment (engine.INTERVAL_MIN).
const LAB_INTERVALS = new Set(["1", "3", "5", "15", "30", "60", "120", "240", "360", "720", "D"]);
function updateLabIntervalLabel(interval) {
  // Do not replace the read scope of a submitted or not yet reconciled
  // research run. A later signed account refresh can catch up after it settles.
  if (labRunningPair !== null || labNeedsRead !== null || !LAB_INTERVALS.has(interval)) return false;
  labDisplayedInterval = interval;
  labDisplayedIntervalProof = accountProof;
  const label = $("labInterval"), text = period(interval) + " · до 5000 свечей";
  const changed = label.textContent !== text;
  label.textContent = text;
  syncLabResearchControls();
  return changed;
}
function validLabReport(reading) {
  const r = reading?.report;
  const nonnegative = (n) => Number.isFinite(n) && n >= 0;
  const count = (n) => Number.isSafeInteger(n) && n >= 0;
  const validDate = (ms) => nonnegative(ms) && ms <= 8.64e15;
  // Holdout scores are whole independent simulations, not partial slices
  // of a curve with an open position. With no completed trades no position
  // could have incurred costs or changed strategy equity. Older compact
  // receipts may omit optional metrics, but must not contradict this.
  const summary = (row) => Number.isFinite(row?.ret_pct) && count(row.trades) &&
    (row.trades > 0 || (row.ret_pct === 0 &&
      ["max_dd_pct", "winrate", "avg_r", "sharpe"].every(k =>
        !Object.prototype.hasOwnProperty.call(row, k) || row[k] === 0)));
  const regimes = (list) => Array.isArray(list) && list.length > 0 &&
    list.every((name) => typeof name === "string" && Object.prototype.hasOwnProperty.call(regimeNames, name)) &&
    new Set(list).size === list.length;
  const regimeKey = (list) => [...list].sort().join(",");
  if (!r || typeof reading.symbol !== "string" || !/^[A-Z0-9._-]{1,24}$/.test(reading.symbol) ||
      !nonnegative(reading.ts) || !validDate(reading.ts * 1000) ||
      !LAB_INTERVALS.has(r.interval) || typeof r.summary !== "string" ||
      !validDate(r.holdout_ts) || !validDate(r.last_ts) || r.holdout_ts > r.last_ts ||
      !count(r.min_trades) || !nonnegative(r.max_dd) || !count(r.bars) || r.bars < 1 || r.bars > 5000 ||
      !summary(r.baseline) || !nonnegative(r.assumptions?.fee_bps) || !nonnegative(r.assumptions?.slip_bps) ||
      !Array.isArray(r.trials) || r.trials.length > 7 || !r.trials.every((t) =>
        regimes(t?.regimes) && Number.isFinite(t.first?.ret_pct) && Number.isFinite(t.second?.ret_pct))) return false;
  // The research service tests the seven nonempty subsets of three regimes.
  // Do not present duplicated variants or a selection absent from its own report.
  const tested = new Set(r.trials.map(t => regimeKey(t.regimes)));
  if (tested.size !== r.trials.length) return false;
  if (r.selected == null) return r.check == null && r.stress == null;
  return regimes(r.selected) && tested.has(regimeKey(r.selected)) && summary(r.check) && summary(r.stress) &&
    nonnegative(r.check.winrate) && r.check.winrate <= 1 &&
    nonnegative(r.check.max_dd_pct) && Number.isFinite(r.check.avg_r);
}
function emptyLabReport(reading) {
  // The API returns an empty object when no report was saved.
  return !!reading && typeof reading === "object" && !Array.isArray(reading) &&
    Object.keys(reading).length === 0;
}
function showLabReport(reading, pair) {
  if (reading.report && reading.symbol !== pair) {
    const target = $("result"), savedPair = reading.symbol;
    target.innerHTML = empty("Последняя сохранённая проверка относится к другой паре.");
    // This terminal's pair controls display USDT markets. Do not offer
    // navigation for a saved report outside that namespace.
    if (/^[A-Z0-9._-]+USDT$/.test(savedPair)) {
      const button = document.createElement("button");
      button.type = "button";
      button.className = "secondary";
      button.textContent = "Открыть отчёт " + savedPair;
      button.onclick = () => {
        if (syncLabReportProof() || !button.isConnected || !labReportVisible(pair) || labRunningPair !== null) return;
        // Switching pair performs the normal saved-report GET, never a new run.
        choose(savedPair, "lab", true);
        $("labSymbol").focus({preventScroll: true});
      };
      target.append(button);
    }
    return;
  }
  showExperiments(reading);
}
function renderLabRunWait() {
  // Keep the shared in-flight reservation, but not the previous session's
  // pair or timeout presentation. This function never issues a request.
  const sameProof = labRunningProof === tg?.initData;
  $("experiment").textContent = !sameProof ? "Проверка занята"
    : labRunOverdue ? "Запуск не подтверждён" : "Проверяю " + labRunningPair + "…";
  if (!labReportVisible(symbol)) return;
  $("result").innerHTML = empty(!sameProof ? "Дождитесь завершения текущего запроса."
    : labRunOverdue ? LAB_STALLED_RUN : (labRunningPair === symbol
      ? "Загружаю историю и сравниваю варианты…"
      : "Выполняется проверка другой пары. Дождитесь её завершения."));
}
function syncLabResearchControls() {
  // A replacement proof is not a fresh snapshot of the account settings.
  const ready = accountProjectionCurrent();
  if (!ready || labDisplayedIntervalProof !== accountProof) {
    labDisplayedInterval = null;
    labDisplayedIntervalProof = null;
  }
  const intervalKnown = ready && LAB_INTERVALS.has(account?.interval);
  if (!ready) $("labInterval").textContent = "";
  else if (!intervalKnown) {
    $("labInterval").textContent = labDisplayedInterval === null
      ? "Таймфрейм не подтверждён"
      : "Последний: " + period(labDisplayedInterval) + " · текущий не подтверждён";
  }
  const scopeMatches = intervalKnown && labDisplayedInterval === account.interval;
  if (intervalKnown && !scopeMatches && labRunningPair === null && labNeedsRead === null)
    $("labInterval").textContent = labDisplayedInterval === null
      ? "Ожидаем подтверждение таймфрейма"
      : "Последний: " + period(labDisplayedInterval) + " · ожидаем обновление";
  $("experiment").disabled = !scopeMatches || labRunningPair !== null || labNeedsRead !== null;
}
function refreshLabReport(restoreFocus = false) {
  if (!labReportVisible(symbol)) return;
  if (!accountProjectionCurrent()) {
    retireStaleLabReportProjection(tg?.initData || null);
    // A reserved calculation can still be busy while the new account loads.
    if (labRunningPair !== null)
      $("result").innerHTML = empty("Дождитесь завершения текущего запроса.");
    return;
  }
  if (labRunningPair !== null) {
    renderLabRunWait();
    return;
  }
  void lastExperiment(restoreFocus);
}
$("labResearch").addEventListener("toggle", () => {
  if (tab !== "lab") return;
  if ($("labResearch").open) refreshLabReport();
  else retireLabReport();
});
function focusLabReadResult(target, result, restoreFocus) {
  // Preserve keyboard position only for this retry, never after the user moves.
  if (!restoreFocus || !result || document.activeElement !== target) return;
  if (!result.matches("button")) result.tabIndex = -1;
  result.focus({preventScroll: true});
}
function labReadRetry(target, message, label, current, restoreFocus = false) {
  target.innerHTML = empty(message);
  const retry = document.createElement("button");
  retry.type = "button";
  retry.className = "secondary";
  retry.textContent = label;
  retry.onclick = () => {
    if (!retry.isConnected || syncLabReportProof() || !current()) return;
    const focused = document.activeElement === retry;
    if (focused) {
      target.tabIndex = -1;
      target.focus({preventScroll: true});
    }
    refreshLabReport(focused);
  };
  target.append(retry);
  focusLabReadResult(target, retry, restoreFocus);
}
async function lastExperiment(restoreFocus) {
  const pair = symbol, proof = tg?.initData || null;
  const requestedInterval = labDisplayedInterval;
  if (labReportProof !== undefined && labReportProof !== proof) retireLabReport();
  const id = ++labRequest;
  const sameVisit = () => id === labRequest && labReportVisible(pair);
  const current = () => sameVisit() && proof === tg?.initData;
  abortLabRead();
  labReportProof = proof;
  const target = $("result"), history = $("labHistory");
  history.hidden = true;
  history.replaceChildren();
  if (!proof) { target.replaceChildren(); return; }
  // Keep one retry available, but do not stack network work when a WebView
  // ignores abort. Capacity belongs to the transport, not the panel visit.
  if (labReportReadsInFlight >= LAB_REPORT_READ_LIMIT) {
    labReadRetry(target, "Чтения ещё не завершились. Попробуйте немного позже.", "Повторить чтение",
      current, restoreFocus);
    return;
  }
  const controller = new AbortController();
  labRead = controller;
  // A transport can ignore AbortSignal (including while decoding a response).
  // The UI wait ends on abort regardless, and that old reply cannot gate the shell.
  let onAbort;
  const cancelled = new Promise((_, reject) => {
    onAbort = () => reject(Error("Чтение прервано"));
    controller.signal.addEventListener("abort", onAbort, {once: true});
  });
  const deadline = setTimeout(() => controller.abort(), LAB_REPORT_TIMEOUT_MS);
  target.innerHTML = empty("Читаем сохранённый отчёт…");
  try {
    labReportReadsInFlight++;
    const request = api("lab", undefined, {
      current: () => !controller.signal.aborted && current(),
      signal: controller.signal, labSymbol: pair,
    }).finally(() => { labReportReadsInFlight--; });
    const reading = await Promise.race([request, cancelled]);
    if (!current()) return;
    const emptyReading = emptyLabReport(reading);
    if (!emptyReading && !validLabReport(reading)) throw Error("Некорректный отчёт");
    const pending = labNeedsRead;
    // This endpoint follows the server's current timeframe; an empty reply
    // carries no timeframe at all. Neither can acknowledge a different run.
    if (pending?.proof === proof && pending.pair === pair &&
        (emptyReading || (reading.symbol === pair && reading.report.interval !== pending.interval))) {
      labReadRetry(target, "Нет сохранённого отчёта за исходный таймфрейм. Исход запуска неизвестен.",
        "Повторить чтение", current, restoreFocus);
      return;
    }
    // The GET follows the server's current timeframe, which can change
    // between the signed account read and this request. Don't project that
    // report under the timeframe this view still shows.
    if (!emptyReading && !pending && requestedInterval !== null &&
        reading.symbol === pair && reading.report.interval !== requestedInterval) {
      labReadRetry(target, "Сохранённый отчёт за другой таймфрейм. Обновите чтение.",
        "Повторить чтение", current, restoreFocus);
      return;
    }
    showLabReport(reading, pair);
    if (pending && pending.proof === proof && (pending.pair !== pair ||
        (!emptyLabReport(reading) && reading.symbol !== pair))) {
      const note = document.createElement("p");
      note.className = "muted";
      note.textContent = "Результат предыдущего запуска неизвестен. Сначала прочитайте отчёт исходной пары.";
      const backToReport = document.createElement("button");
      backToReport.type = "button";
      backToReport.className = "secondary";
      backToReport.textContent = "Прочитать отчёт " + pending.pair;
      backToReport.onclick = () => {
        if (syncLabReportProof() || !current() || !backToReport.isConnected || labNeedsRead !== pending) return;
        if (pair === pending.pair) refreshLabReport(document.activeElement === backToReport);
        else {
          choose(pending.pair, "lab", true);
          $("labSymbol").focus({preventScroll: true});
        }
      };
      target.prepend(note, backToReport);
    } else if (pending) {
      const note = document.createElement("p");
      note.className = "muted";
      note.textContent = "Сохранённый отчёт не подтверждает завершение предыдущего запуска.";
      target.prepend(note);
      labNeedsRead = null;
      syncLabResearchControls();
    }
    focusLabReadResult(target, target.querySelector("p.muted, h3, button"), restoreFocus);
  } catch {
    if (!current()) return;
    labReadRetry(target, "Не удалось прочитать сохранённый отчёт.", "Повторить чтение", current, restoreFocus);
  } finally {
    clearTimeout(deadline);
    controller.signal.removeEventListener("abort", onAbort);
    if (labRead === controller) labRead = null;
    // Only a still-open, unsuperseded read transfers to the current proof.
    // The old reply (including a denial) is never rendered or authoritative.
    if (sameVisit() && proof !== tg?.initData) syncLabReportProof();
  }
}
$("experiment").onclick = async () => {
  const b = $("experiment"), pair = symbol, proof = tg?.initData;
  if (!accountProjectionCurrent()) {
    retireStaleLabReportProjection(proof || null);
    syncLabResearchControls();
    return;
  }
  if (syncLabReportProof() || !proof || labRunningPair !== null || labNeedsRead || !labReportVisible(pair)) return;
  // An unknown or malformed interval cannot identify the research receipt.
  // A saved report is still readable, but a new run needs a fresh valid value.
  if (!LAB_INTERVALS.has(account?.interval) || labDisplayedInterval !== account.interval ||
      labDisplayedIntervalProof !== proof) {
    syncLabResearchControls();
    return;
  }
  const interval = account.interval;
  $("labHistory").hidden=true;
  labReportProof = proof;
  labRunningPair = pair;
  labRunningProof = proof;
  b.disabled = true;
  const id = ++labRequest;
  abortLabRead();
  const current = () => id === labRequest && proof === tg?.initData && labReportVisible(pair);
  b.textContent = "Проверяю " + pair + "…";
  $("result").innerHTML = empty("Загружаю историю и сравниваю варианты…");
  const controller = new AbortController();
  const deadline = setTimeout(() => {
    labRunOverdue = true;
    controller.abort();
    // Older WebViews may ignore abort. Keep the reserved transport and
    // show uncertainty only to the proof that started the calculation.
    renderLabRunWait();
  }, LAB_RUN_TIMEOUT_MS);
  let wrongTimeframe = false;
  try {
    const reading = await api("lab", {symbol: pair}, {
      current: () => !labRunOverdue && current(), signal: controller.signal,
    });
    if (!validLabReport(reading) || reading.symbol !== pair) throw Error("Некорректный отчёт");
    // The server chooses its current interval, which may change after the
    // last account snapshot. A report for that interval is not the requested one.
    wrongTimeframe = interval !== null && reading.report.interval !== interval;
    if (wrongTimeframe) throw Error("Отчёт за другой таймфрейм");
    if (current()) showLabReport(reading, pair);
  } catch (error) {
    // The history lock rejects this exact conflict before dispatch. Any other
    // conflict or incomplete response still leaves this request's result unknown.
    if (error?.httpStatus === 409 && error.apiError === "Уже идёт расчёт на истории") {
      if (current()) $("result").innerHTML = empty(
        "Эта проверка не началась: уже идёт другой расчёт. Дождитесь его завершения.");
      return;
    }
    // The server emits this validation error before writing any research receipt.
    // Other 400s may be ambiguous; keep their readback guard unchanged.
    const minBars = error?.httpStatus === 400 &&
      /^Для \/lab нужно минимум ([1-9][0-9]{0,4}) закрытых свечей$/.exec(error.apiError || "");
    if (minBars) {
      if (current()) $("result").innerHTML = empty(
        "Недостаточно закрытых свечей: нужно минимум " + minBars[1] + ". Выберите другую пару или таймфрейм.");
      return;
    }
    // A transport, gateway or invalid reply does not prove the calculation failed.
    // Keep the next user action read-only until a meaningful response is received.
    if (!terminalLocked) {
      labNeedsRead = {pair, proof, interval};
      if (current()) labReadRetry($("result"), wrongTimeframe
        ? "Ответ относится к другому таймфрейму. Результат за исходный таймфрейм не подтверждён."
        : "Результат запуска неизвестен. Расчёт мог продолжиться.",
        "Прочитать сохранённый отчёт", current);
    }
  } finally {
    clearTimeout(deadline);
    labRunningPair = null;
    labRunningProof = undefined;
    labRunOverdue = false;
    syncLabResearchControls();
    b.textContent = "Запустить проверку";
    // The admitted calculation was not repeated or canceled. A different
    // visit may read the current saved report, never render this old reply.
    if (!current() && labReportVisible(symbol)) refreshLabReport();
  }
};

const sheet = $("sheet");
let modalId = 0,
  quoteTimer;
function modal(title, body) {
  clearInterval(quoteTimer);
  modalId++;
  $("sheetTitle").textContent = title;
  $("sheetBody").innerHTML = body + '<p id="modalError" role="alert" class="red"></p>';
  if (!sheet.open) sheet.showModal();
  sheet.scrollTop = 0;
}
$("dismiss").onclick = () => sheet.close();
sheet.onclose = () => {
  clearInterval(quoteTimer);
  modalId++;
  $("sheetBody").innerHTML = "";
};
async function submit(btn, fn) {
  if (btn.disabled) return;
  const id = modalId;
  btn.disabled = true;
  $("modalError").textContent = "";
  try {
    await fn(() => id === modalId && sheet.open);
  } catch (e) {
    if (id === modalId && sheet.open) {
      $("modalError").textContent = e.message;
      if (btn.id === "execute") {
        clearInterval(quoteTimer);
        $("expires").textContent = "Проверьте счёт перед новой заявкой.";
        btn.hidden = true;
      }
    } else toast(e.message);
  } finally {
    btn.disabled = false;
  }
}
const PAPER_CLOSE_TIMEOUT_MS = 20_000;
function confirmAction(title, text, path, body = {}, ownsPaperClose) {
  modal(
    title,
    `<p>${esc(text)}</p><b>${modes[account.mode]} · ${account.personal_demo?"Личный счёт":"Общий счёт"}</b>
    <button class="danger" id="confirm">Подтвердить</button><button class="secondary" id="cancel">Отмена</button>`,
  );
  $("cancel").onclick = () => sheet.close();
  const issued = modalId, confirmButton = $("confirm");
  let consentSpent = false;
  const spendPaperCloseConsent = () => {
    consentSpent = true;
    confirmButton.hidden = true;
    $("cancel").textContent = "Закрыть";
  };
  const unknownPaperClose = () => {
    spendPaperCloseConsent();
    throw Error("Закрытие не подтверждено. Проверьте позиции и историю. Не повторяйте запрос вслепую.");
  };
  confirmButton.onclick = (e) => {
    if (ownsPaperClose && (consentSpent || issued !== modalId || !confirmButton.isConnected)) return;
    return submit(e.currentTarget, async (active) => {
      let overdue = false, timer;
      const current = () => !overdue && active() && ownsPaperClose(true);
      const retired = (forReceipt = false) => {
        if (!ownsPaperClose || (active() && ownsPaperClose(forReceipt))) return false;
        if (active()) sheet.close();
        return true;
      };
      if (retired()) return;
      if (ownsPaperClose) {
        // Keep the admission outside the dialog. Closing or reopening a sheet
        // doesn't give a pending or unconfirmed Paper write a second attempt.
        if (paperCloseReadOnly(body.symbol, body.opened)) return unknownPaperClose();
        paperCloseAttempts.add(paperCloseKey(body.symbol, body.opened));
        refreshPaperClosePanel();
      }
      let result;
      try {
        if (!ownsPaperClose) {
          result = await api(path, body);
        } else {
          const controller = new AbortController();
          const deadline = new Promise((_, reject) => {
            timer = setTimeout(() => {
              // Abort may not stop a received write or unblock an older WebView.
              // Retire its authority before any late response can lock the terminal.
              overdue = true;
              reject(Error("Не получено подтверждение закрытия"));
              controller.abort();
            }, PAPER_CLOSE_TIMEOUT_MS);
          });
          result = await Promise.race([api(path, body, {current, signal: controller.signal}), deadline]);
        }
      } catch (e) {
        if (retired(true)) return;
        if (ownsPaperClose) {
          if (!(e.httpStatus >= 400 && e.httpStatus < 500 && e.apiError)) return unknownPaperClose();
          spendPaperCloseConsent();
        }
        throw e;
      } finally {
        clearTimeout(timer);
      }
      if (retired(true)) return;
      if (ownsPaperClose && result.ok !== true) return unknownPaperClose();
      if (!result.ok) throw Error("Действие не выполнено. Обновите состояние счёта.");
      let notice = "Готово";
      if (ownsPaperClose) {
        const fill = result.receipt;
        if (result.status !== "filled" || fill?.symbol !== body.symbol || !Number.isFinite(fill.pnl))
          return unknownPaperClose();
        notice = "Демо-позиция закрыта · P&L: " + signed(fill.pnl) + " USDT";
      }
      if (active()) sheet.close();
      toast(notice);
      await loadState();
    });
  };
}
$("clearChat").onclick = () =>
  confirmAction(
    "Очистить чат?",
    "Удалится история в памяти агента. Сообщения в Telegram сохранятся. Миссия продолжит работать.",
    "chat/clear",
  );
$("kill").onclick = () =>
  confirmAction(
    "Остановить торговлю?",
    "Бот остановит новые сделки и попробует отменить заявки и закрыть позиции по рынку. Проверьте результат на счёте.",
    "kill",
  );
$("resume").onclick = () =>
  confirmAction(
    "Разрешить сделки?",
    "Будут сняты остановка и пауза, отсчёт пика капитала начнётся заново.",
    "resume",
  );
// The paper Settings summary is a read-only projection of the signed
// account snapshot. Never carry it into a replacement Telegram proof.
let settingsReadProjection = null;
function showPendingSettings() {
  settingsReadProjection = null;
  modal("Настройки", accountProjectionPlaceholder() +
    '<p class="muted">Откройте настройки заново после обновления счёта.</p>');
}
function retireSettingsReadProjection() {
  const view = settingsReadProjection;
  if (!view || view.id !== modalId || !sheet.open) {
    settingsReadProjection = null;
    return;
  }
  if (view.proof !== tg?.initData || !accountProjectionCurrent()) showPendingSettings();
}
$("settings").onclick = async () => {
  settingsReadProjection = null;
  if (!accountProjectionCurrent()) return showPendingSettings();
  modal(
    "Настройки",
    `<div>${line("Режим", modes[account.mode])}${line("Версия", release)}
    ${line("Агент", account.agent_enabled ? account.model : "Модель отключена")}
    ${line("Расход за день", "$" + num(account.llm_cost_today, 4))}</div>
    <p>Закрытый терминал. ${account.personal_demo?"Личный учебный счёт. Реальные средства не используются.":"Общий счёт и миссии доступны только операторам."} Избранное и переписка с ботом привязаны к Telegram ID. Не передавайте ключи в чате.</p>
    <div id="connection"></div><a href="https://www.tradingview.com/" rel="noopener" target="_blank" class="muted">Графики TradingView Lightweight Charts™ ↗</a>
    <small>© 2025 TradingView, Inc. · Apache 2.0</small>`,
  );
  if (account.mode === "paper") {
    settingsReadProjection = {id: modalId, proof: accountProof};
    return;
  }
  const id = modalId;
  try {
    const info = await api("settings");
    if (id !== modalId) return;
    $("connection").innerHTML =
      `<div class="stack"><b>Общий Bybit · ${esc(info.key_hint || "нет ключа")}</b>
      <p>Переподключение изменит счёт для всех операторов. Только торговые разрешения, без вывода средств.</p>
      ${info.vault ? '<input id="key" autocomplete="off" placeholder="API Key"><input type="password" id="secret" autocomplete="off" placeholder="API Secret"><button class="secondary" id="saveKeys">Подключить общий счёт</button>' : "<small>Хранилище ключей выключено</small>"}</div>`;
    if (info.vault)
      $("saveKeys").onclick = (e) =>
        submit(e.currentTarget, async (active) => {
          if (!confirm("Изменить подключение для всех операторов?")) return;
          await api("keys", { key: $("key").value, secret: $("secret").value });
          if (active()) sheet.close();
          toast("Подключение обновлено");
          await loadState();
        });
  } catch (e) {
    if (id === modalId) $("modalError").textContent = e.message;
  }
};
let legacyTicketView;
function legacyTicketReceiptCurrent(view) {
  return !!view.proof && view.proof === tg?.initData && view.proof === accountProof && account?.mode === "paper" &&
    view.personal === (account.personal_demo === true);
}
function legacyTicketActive(view) {
  if (legacyTicketView !== view || view.id !== modalId || !sheet.open) return false;
  if (legacyTicketReceiptCurrent(view) && symbol === view.pair && tab === "trade" &&
      !autopilotPageSuspended && !document.hidden && $("gate").hidden) return true;
  legacyTicketView = null;
  sheet.close();
  return false;
}
function validLegacyPaperQuote(quote, pair, side) {
  if (quote?.symbol !== pair || quote.side !== side ||
      typeof quote.token !== "string" || !quote.token.trim()) return false;
  if (![quote.qty, quote.entry, quote.stop, quote.target, quote.risk]
    .every(value => Number.isFinite(value) && value > 0)) return false;
  if (![quote.fees, quote.gap].every(value => Number.isFinite(value) && value >= 0) ||
      !Number.isFinite(quote.qty * quote.entry)) return false;
  return side === "Buy" ? quote.stop < quote.entry && quote.entry < quote.target
    : quote.target < quote.entry && quote.entry < quote.stop;
}
function ticket(side, previous) {
  if (account.mode !== "paper" || !quoteReady()) return toast("Дождитесь обновления котировок");
  const long = side === "Buy",
    pair = symbol,
    price = +ticker().price;
  const view = { proof: tg?.initData, personal: account.personal_demo === true, pair, id: null };
  const label = (long ? "Лонг" : "Шорт") + " · " + pair;
  const field = (title, id, value) =>
    `<label><small>${title}</small><input id="${id}" inputmode="decimal" autocomplete="off" value="${esc(value)}" required></label>`;
  const step = Math.max(currentLegacyChartAnalysis()?.atr || 0, price * 0.01) * (long ? 1 : -1);
  modal(
    label,
    `<div>${line("Демо · рыночная цена", px(price))}${line("Лимит риска", num((account.equity_usdt * account.limits.risk_per_trade_pct) / 100) + " USDT")}</div>
    <form class="stack" id="orderForm">
    ${field("Объём, USDT", "amount", previous?.amount || "")}
    <div class="row">${field("Стоп-лосс", "stop", previous?.stop || (price - step).toFixed(prec(price)))}
    ${field("Тейк-профит", "target", previous?.target || (price + step * 2).toFixed(prec(price)))}</div>
    <p>${account.personal_demo?"Личный":"Общий"} демо-счёт. Для проверки риска используется интервал стратегии ${period(account.interval)}. Проверьте параметры перед подтверждением.</p>
    <button class="primary" id="preview">Рассчитать риск</button></form>`,
  );
  view.id = modalId;
  legacyTicketView = view;
  $("orderForm").onsubmit = (e) => {
    e.preventDefault();
    if (!legacyTicketActive(view)) return;
    submit($("preview"), async (active) => {
      const value = (id) => $(id).value.trim().replace(",", ".");
      const params = {
        symbol: pair,
        side,
        amount: value("amount"),
        stop: value("stop"),
        target: value("target"),
      };
      const started = Date.now(), monotonicStart = performance.now();
      const current = () => active() && legacyTicketActive(view);
      let q, failed = false, failure;
      try {
        q = await api("demo/preview", params, {current});
      } catch (error) {
        failed = true;
        failure = error;
      }
      if (!current()) return;
      // The form can still be edited while the estimate is in flight.
      // A current access denial is still handled by api before this check.
      if (["amount", "stop", "target"].some(id => value(id) !== params[id])) {
        $("modalError").textContent = "Параметры изменились. Рассчитайте риск заново.";
        return;
      }
      if (failed) throw failure;
      if (!validLegacyPaperQuote(q,pair,side)) {
        throw Error("Расчёт не подтверждён. Проверьте параметры и рассчитайте риск заново.");
      }
      modal(
        label,
        `<div>${line("Количество", q.qty + " " + pair.slice(0, -4))}
        ${line("Ориентир входа", px(q.entry))}${line("Объём", num(q.entry * q.qty) + " USDT")}
        ${line("Стоп-лосс", px(q.stop), "red")}${line("Тейк-профит", px(q.target), "green")}
        ${line("Комиссии при стопе", num(q.fees, 4) + " USDT")}
        ${line("Риск с комиссиями", num(q.risk, 4) + " USDT", "red")}
        ${line("За стопом на 2 ATR", num(q.gap, 4) + " USDT", "red")}</div>
        <p><span id="expires"></span> При разрыве цены убыток может быть больше.</p>
        <button class="${long ? "buy" : "sell"}" id="execute">Открыть демо-позицию</button>
        <button id="edit" class="secondary">Изменить заявку</button>`,
      );
      view.id = modalId;
      function remaining() {
        if (!legacyTicketActive(view)) return false;
        // A delayed WebView tick or a backward wall-clock adjustment must
        // not let an expired estimate send a new confirmation request.
        const elapsed = Math.max(Date.now() - started, performance.now() - monotonicStart);
        const seconds = Math.ceil((30_000 - elapsed) / 1000);
        $("expires").textContent =
          seconds > 0 ? "Расчёт действует ещё " + seconds + " с." : "Расчёт истёк. Обновите заявку.";
        if (seconds <= 0) {
          clearInterval(quoteTimer);
          $("execute").disabled = true;
          return false;
        }
        return true;
      }
      quoteTimer = setInterval(remaining, 500);
      remaining();
      $("edit").onclick = () => { if (legacyTicketActive(view)) ticket(side, params); };
      let confirmAttempted = false;
      const unknownReceipt = "Результат заявки не подтверждён. Проверьте позиции перед новой заявкой.";
      $("execute").onclick = (ev) => {
        if (confirmAttempted || !remaining()) return;
        return submit(ev.currentTarget, async (valid) => {
          confirmAttempted = true;
          const current = () => legacyTicketReceiptCurrent(view);
          let result;
          try {
            result = await api("demo/confirm", { token: q.token }, {current});
          } catch (error) {
            if (!current()) return;
            if (error.httpStatus >= 400 && error.httpStatus < 500) throw error;
            throw Error(unknownReceipt);
          }
          if (!current()) return;
          if (result?.ok !== true || !Number.isFinite(result.price) || result.price <= 0) {
            throw Error(unknownReceipt);
          }
          const showPositions = valid() && legacyTicketActive(view);
          if (showPositions) sheet.close();
          toast("Демо-позиция открыта: " + pair + " по " + px(result.price));
          // A receipt can arrive after the user left this ticket. Refresh the
          // account, but do not reopen or replace their current screen.
          if (showPositions) {
            switchTool("positions");
            loadChart();
          }
          await loadState();
        });
      };
    });
  };
}
function switchTool(name) {
  tool = name;
  if (!onBookView()) stopBookStream();
  select("data-tool", tool);
  syncTradeView();
  renderTool();
  if (tool === "book") loadBook();
}
document.addEventListener("click", (event) => {
  const b = event.target.closest("button");
  if (!b || !account || terminalLocked) return;
  const d = b.dataset;
  if (d.go && !b.closest(".ut-host")) navigation(d.go);
  if (d.desk) {
    retireDeskReadProjection();
    showDesk(d.desk);
  }
  if (d.research !== undefined && tab === "lab") $("labResearch").open = true;
  if (d.symbol) choose(d.symbol, tab === "markets" && ["desk","lab"].includes(pageBeforeMarkets) ? pageBeforeMarkets : "trade",
    !!b.closest("#marketRail"));
  if (d.iv && d.iv !== interval && b.closest("#periods") && legacyChartActive()) {
    interval = d.iv;
    candles = null;
    chartError = "";
    chart?.reset();
    renderTool();
    loadChart();
  }
  if (d.tool) switchTool(d.tool);
  if (d.mobileView && mobile.matches) {
    switchTool(d.mobileView === "book" ? "book" : "signal");
    window.scrollTo(0, 0);
  }
  if (d.list) {
    list = d.list;
    limit = 40;
    select("data-list", list);
    renderMarkets();
  }
  if (d.log) {
    log = d.log;
    select("data-log", log);
    renderAccount();
  }
  if (d.order) ticket(d.order);
  if (d.close) {
    const pair = d.close, closeBody = {symbol: pair};
    let ownsPaperClose;
    if (account.mode === "paper") {
      const marker = b.dataset.paperOpened;
      const opened = marker && /^\d+$/.test(marker) ? Number(marker) : NaN;
      if (!Number.isSafeInteger(opened)) return;
      closeBody.opened = opened;
      const proof = accountProof, personal = account.personal_demo === true;
      const sourceTab = tab, sourcePanel = b.closest("#insight,#ledger");
      // Keep the confirmation on the same signed Paper view. A position
      // symbol alone is not a transferable confirmation across accounts.
      // An observed disappearance can precede its own fill receipt. It only
      // admits that receipt, not a new close or a receipt beside a replacement.
      ownsPaperClose = forReceipt => !!proof && accountProof === proof && proof === tg?.initData
        && account?.mode === "paper" && personal === (account.personal_demo === true)
        && sourceTab === tab && !autopilotPageSuspended && !document.hidden && $("gate").hidden
        && ((tab === "trade" && tool === "positions" && sourcePanel === $("insight"))
          || (tab === "account" && log === "positions" && sourcePanel === $("ledger")))
        && Array.isArray(account.positions)
        && (account.positions.some(p => p.symbol === pair && p.opened === opened)
            || (forReceipt && !account.positions.some(p => p.symbol === pair)));
      if (!b.isConnected || !ownsPaperClose() || paperCloseReadOnly(pair, opened)) return;
    }
    confirmAction("Закрыть " + pair + "?", "Позиция будет закрыта по рыночной цене.", "close",
      closeBody, ownsPaperClose);
  }
  if (d.action === "stop")
    confirmAction("Завершить миссию?", "Все позиции этой миссии будут закрыты по рынку.", "mission/stop");
  if (d.mstart) {
    let budget, target;
    if (d.mstart === "custom") {
      budget = parseFloat($("mBudget").value);
      target = parseFloat($("mTarget").value);
      if (!(budget > 0) || !(target > budget))
        return toast("Нужно: бюджет больше 0 и цель больше бюджета");
    } else [budget, target] = d.mstart.split(":").map(Number);
    confirmAction(
      "Запустить миссию?",
      `Взять ${budget}$ и попробовать сделать ${target}$. Бюджет — это максимальный убыток; агенты сами поведут миссию к цели (paper).`,
      "mission/start",
      { budget, target },
    );
  }
  if (d.action === "analysis") {
    const a = currentLegacyChartAnalysis(), proof = legacyChartProof;
    if (!a) return;
    const stillCurrent = () => sheet.open && proof === tg?.initData;
    modal(
      symbol + " · " + period(interval),
      `<b>${esc(a.regime)}</b><p>${esc(a.why)}</p><p>${esc(a.note)}</p>
      ${facts([
        ["RSI", num(a.rsi, 1)],
        ["ATR", px(a.atr)],
        ["Закрытие", date(a.close_time)],
      ])}
      <p>Это сигнал правил по закрытой свече до проверки размера позиции и лимитов счёта.</p>
      <button id="deskButton" class="primary">Анализ агентов</button><button id="checkInLab" class="secondary">В лабораторию</button>`,
    );
    $("deskButton").onclick=()=>{
      if (!stillCurrent()) return;
      sheet.close(); deskTab="review"; navigation("desk");
    };
    $("checkInLab").onclick = () => {
      if (!stillCurrent()) return;
      sheet.close();
      navigation("lab");
      $("labResearch").open = true;
    };
  }
  if (d.prompt != null) {
    $("question").value =
      [
        "Разбери " + symbol + " на интервале " + period(interval),
        "Оцени риски текущих позиций",
        "Подведи итоги последней миссии",
      ][+d.prompt] + ". Только анализ, без торговых действий.";
    $("question").focus();
    $("question").oninput();
  }
});

async function start() {
  if (terminalLocked || shellStarted || startupPending) return;
  if (!tg?.initData) return gate("Закрытый торговый терминал. Откройте бота в Telegram и отправьте /app.");
  const proof = tg.initData;
  startupPending = true;
  $("settings").hidden = true;
  $("retry").hidden = true;
  $("gateText").textContent = "Подключение к терминалу…";
  $("mode").textContent = "Подключение…";
  document.querySelector("body > nav").hidden = true;
  try {
    await loadState();
  } finally {
    startupPending = false;
  }
  if (!terminalLocked && proof !== tg?.initData) {
    void start();
    return;
  }
  if (terminalLocked || !account) return;
  shellStarted = true;
  $("settings").hidden = false;
  symbol = account.symbols[0] || symbol;
  $("gate").hidden = true;
  document.querySelector("main").hidden = document.querySelector("body > nav").hidden = false;
  navigation("trade");
  loadMarkets();
  api("favorites")
    .then((r) => {
      favorites = r.symbols;
      renderQuote();
    })
    .catch((e) => toast(e.message));
  let tick = 0;
  function refresh() {
    if (document.hidden || !$("gate").hidden) return;
    retireSettingsReadProjection();
    retireStaleAccountProjection();
    if (legacyChartProof !== null && legacyChartProof !== tg?.initData) {
      syncLegacyChartProof(tg?.initData);
      if (legacyChartActive() && tool === "signal") renderTool();
    }
    if (legacyTicketView) legacyTicketActive(legacyTicketView);
    if (tab === "lab") updateAutopilotAvailability();
    if (tick % 5 === 0) {
      loadState();
      if (tab === "trade") loadChart();
      else if (tab === "lab") loadAutopilotStatus();
    }
    if (tick % 3 === 0 && (tab === "markets" || tab === "trade")) loadMarkets();
    if (tab === "trade" && tool === "book") {
      if (book && performance.now() >= bookDeadline) {
        // An empty snapshot expires too; there may be no DOM rows to find.
        book = null;
        bookError = BOOK_STALE_MESSAGE;
        renderTool();
      }
      loadBook();
    }
    if (legacyMarketListActive() && !legacyMarketListFresh() &&
        $("instruments").querySelector(".marketrow")) renderMarkets();
    if (tab === "trade" && !marketQuoteIsFresh()) {
      if ($("quote").querySelector(".price")) renderQuote();
      if (tool === "context" && $("insight").querySelector(".market-context")) renderTool();
      if ($("railPairs").querySelector(".rail-pair")) renderMarketRail();
    }
    tick++;
  }
  setInterval(refresh, 2000);
  const suspend = () => {
    // The same Telegram proof can resume after positions have changed.
    // Retire the signed fallback chart and any response from that visit.
    if (legacyChartProof !== null) {
      retireLegacyChartRead();
      chartRequest++;
      syncLegacyChartProof(null);
      if (tab === "trade" && tool === "signal") renderTool();
    }
    clearMarketQuoteExpiry();
    stopBookStream();
    // A background snapshot must not look fresh while the resumed read waits.
    bookRestReceipt = null;
    book = null;
    bookError = "";
    bookDeadline = 0;
    if (tab === "trade" && tool === "book" && $("gate").hidden) renderTool();
    suspendAutopilotPage();
  };
  window.addEventListener("pagehide", suspend);
  const resume = () => {
    if (document.hidden) return;
    const wasSuspended = autopilotPageSuspended;
    autopilotPageSuspended = false;
    tick = 0;
    refresh();
    scheduleMarketQuoteExpiry();
    if (wasSuspended && labReportVisible(symbol)) refreshLabReport();
  };
  window.addEventListener("pageshow", (event) => {
    if (event.persisted && autopilotPageSuspended) resume();
  });
  document.addEventListener("visibilitychange", () => {
    if (document.hidden) suspend();
    else resume();
  });
}
$("deskRefresh").onclick = () => {
  retireDeskReadProjection();
  return loadDesk();
};
start();
