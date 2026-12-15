// Встроенный обмен (своп), только non-custodial (зона swap). Монтируется сам: кнопка «Обмен» в шапке и
// полноэкранный слой. Котировки — GET /api/swap/quotes от нескольких провайдеров, лучшая помечена.
// Обмен идёт напрямую между кошельком пользователя и провайдером: приложение не принимает и не хранит монеты.
// Для других экранов: window.Swap.open({from, to, amount}), window.Swap.close().
(() => {
  "use strict";
  const tg = window.Telegram?.WebApp;
  const $ = (id) => document.getElementById(id);
  const esc = (s) =>
    String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" })[c]);
  const amt = (n) => {
    if (!isFinite(+n)) return "—";
    const v = +n;
    const d = v >= 1000 ? 2 : v >= 1 ? 4 : v >= 0.01 ? 6 : 8;
    return v.toLocaleString("ru-RU", { maximumFractionDigits: d });
  };
  const ICON = {
    swap: "M7 4v16l-3-3M17 20V4l3 3",
    back: "M15 5l-7 7 7 7",
    flip: "M8 3v14l-4-4M16 21V7l4 4",
    shield: "M12 2 3 6v6q0 6 9 10 9-4 9-10V6zM8 12l3 3 5-6",
    refresh: "M4 12a8 8 0 1 0 3-6.3M4 4v5h5",
  };
  const icon = (n) => `<svg class="sw-i" viewBox="0 0 24 24" aria-hidden="true"><path d="${ICON[n]}"/></svg>`;
  const KIND = { dex: "DEX · подпись в кошельке", instant: "Мгновенный обмен" };

  async function api(path, body) {
    const r = await fetch("/api/swap/" + path, {
      method: body ? "POST" : "GET",
      headers: { "X-Init-Data": tg?.initData || "", "Content-Type": "application/json" },
      body: body ? JSON.stringify(body) : undefined,
    });
    let data = {};
    try {
      data = await r.json();
    } catch {}
    if (!r.ok) throw new Error(data.error || "Запрос не выполнен");
    return data;
  }

  let meta = null,
    state = { from: "USDT", to: "BTC", amount: "100", pick: null, last: null },
    timer = 0,
    seq = 0;

  function mount() {
    if ($("swap")) return;
    const root = document.createElement("div");
    root.id = "swap";
    root.hidden = true;
    root.innerHTML = `<header class="sw-head"><button class="sw-btn" id="swBack" aria-label="Назад">${icon("back")}</button>
      <h1>Обмен</h1><button class="sw-btn" id="swRefresh" aria-label="Обновить котировки">${icon("refresh")}</button></header>
      <div class="sw-body" id="swBody"></div>`;
    document.body.append(root);
    $("swBack").onclick = () => (state.pick && !$("swQuotes") ? render() : close());
    $("swRefresh").onclick = () => quote(true);

    const head = document.querySelector("header.top");
    if (head && !$("swEntry")) {
      const b = document.createElement("button");
      b.id = "swEntry";
      b.className = "sw-entry";
      b.setAttribute("aria-label", "Обмен");
      b.innerHTML = icon("swap");
      b.onclick = () => open();
      const anchor = head.querySelector('[aria-label="Услуги"]') || $("settings");
      anchor ? head.insertBefore(b, anchor) : head.append(b);
    }
  }

  const options = (sel) =>
    (meta?.assets || []).map((a) => `<option value="${esc(a.code)}" ${a.code === sel ? "selected" : ""}>${esc(a.code)}</option>`).join("");
  const net = (code) => meta?.assets.find((a) => a.code === code)?.network || "";

  function render() {
    state.pick = null;
    $("swBody").innerHTML = `
      ${meta?.demo ? `<div class="sw-demo" role="note"><b>ДЕМО</b> Котировки от демо-провайдеров, реальный обмен не выполняется.</div>` : ""}
      <div class="sw-card">
        <label class="sw-row"><small>Отдаёте</small>
          <div class="sw-line"><input id="swAmt" inputmode="decimal" autocomplete="off" value="${esc(state.amount)}">
          <select id="swFrom" aria-label="Отдаёте">${options(state.from)}</select></div>
          <span class="sw-net" id="swFromNet">${esc(net(state.from))}</span></label>
        <button class="sw-flip" id="swFlip" aria-label="Поменять местами">${icon("flip")}</button>
        <label class="sw-row"><small>Получаете (лучшая цена)</small>
          <div class="sw-line"><output id="swOut">—</output>
          <select id="swTo" aria-label="Получаете">${options(state.to)}</select></div>
          <span class="sw-net" id="swToNet">${esc(net(state.to))}</span></label>
      </div>
      <div class="sw-sub"><span>Предложения провайдеров</span><span id="swAge"></span></div>
      <div id="swQuotes" class="sw-quotes" aria-live="polite"></div>
      <p class="sw-note">${icon("shield")}<span>Non-custodial: монеты идут напрямую между вашим кошельком и выбранным
        провайдером. Приложение не принимает и не хранит ваши средства. Курс и комиссии — по данным провайдера;
        приложение может получать от провайдера партнёрскую комиссию.</span></p>`;
    $("swAmt").oninput = (e) => {
      state.amount = e.target.value;
      seq++; // старые ответы больше не показываем
      $("swQuotes").classList.add("sw-loading");
      debounce();
    };
    $("swFrom").onchange = (e) => set("from", e.target.value);
    $("swTo").onchange = (e) => set("to", e.target.value);
    $("swFlip").onclick = () => {
      [state.from, state.to] = [state.to, state.from];
      render();
    };
    quote();
  }
  function set(side, code) {
    const other = side === "from" ? "to" : "from";
    if (state[other] === code) state[other] = state[side];
    state[side] = code;
    render();
  }
  function debounce() {
    clearTimeout(timer);
    timer = setTimeout(quote, 350);
  }

  async function quote(force) {
    clearTimeout(timer);
    const box = $("swQuotes");
    if (!box) return;
    const amount = String(state.amount).replace(",", ".").trim();
    if (!(+amount > 0)) {
      box.classList.remove("sw-loading");
      box.innerHTML = `<p class="sw-empty">Введите сумму</p>`;
      $("swOut").textContent = "—";
      return;
    }
    const my = ++seq;
    box.classList.add("sw-loading");
    try {
      const q = new URLSearchParams({ from: state.from, to: state.to, amount });
      if (force) q.set("_", Date.now());
      const r = await api("quotes?" + q);
      if (my !== seq || !$("swQuotes")) return;
      state.last = r;
      $("swOut").textContent = r.quotes[0] ? amt(r.quotes[0].amount_out) : "—";
      $("swAge").textContent = "обновлено " + new Date(r.ts * 1000).toLocaleTimeString("ru-RU", { hour: "2-digit", minute: "2-digit", second: "2-digit" });
      box.innerHTML =
        r.quotes.map((x, i) => card(x, i, r)).join("") +
        r.unavailable.map((u) => `<div class="sw-q sw-off"><b>${esc(u.name)}</b><span>${esc(u.error)}</span></div>`).join("") ||
        `<p class="sw-empty">Нет предложений для этой пары</p>`;
      box.querySelectorAll("[data-pick]").forEach((b) => (b.onclick = () => handoff(r.quotes[+b.dataset.pick], r)));
    } catch (e) {
      if (my === seq) box.innerHTML = `<p class="sw-err" role="alert">${esc(e.message)}</p>`;
    } finally {
      if (my === seq) box.classList.remove("sw-loading");
    }
  }
  function card(x, i, r) {
    const best = r.quotes[0].amount_out;
    const pct = best ? (x.amount_out / best - 1) * 100 : 0;
    const diff = i ? (pct > -0.005 ? "≈ лучшей" : pct.toFixed(2) + "%") : "";
    return `<button class="sw-q ${x.best ? "sw-best" : ""}" data-pick="${i}" data-provider="${esc(x.provider)}">
      <div class="sw-q-top"><b>${esc(x.name)}</b>${x.best ? `<span class="sw-tag">Лучшая цена</span>` : `<span class="sw-diff ${pct > -0.005 ? "sw-even" : ""}">${diff}</span>`}
        ${x.demo ? `<span class="sw-tag sw-tag-demo">демо</span>` : ""}</div>
      <div class="sw-q-out">${amt(x.amount_out)} <small>${esc(r.to)}</small></div>
      <div class="sw-q-meta"><span>1 ${esc(r.from)} = ${amt(x.rate)} ${esc(r.to)}</span>
        <span>${x.fee_pct == null ? "комиссия в курсе" : "комиссия " + x.fee_pct + "%"}</span>
        ${x.network_fee == null ? "" : `<span>сеть ≈ ${amt(x.network_fee)} ${esc(r.to)}</span>`}
        ${x.gas_usd == null ? "" : `<span>газ ≈ $${amt(x.gas_usd)}</span>`}<span>~${x.eta_min} мин</span>
        <span>${x.fixed_rate ? "фикс. курс" : "плавающий курс"}</span><span>${esc(KIND[x.kind] || x.kind)}</span></div>
    </button>`;
  }

  function handoff(q, r) {
    state.pick = q;
    $("swBody").innerHTML = `
      ${q.demo ? `<div class="sw-demo" role="note"><b>ДЕМО</b> Провайдер не подключён — адрес и ссылка не выдаются, ничего не отправляйте.</div>` : ""}
      <div class="sw-card sw-sum"><small>${esc(q.name)} · ${esc(KIND[q.kind] || q.kind)}</small>
        <div>${amt(r.amount)} ${esc(r.from)} → <b>${amt(q.amount_out)} ${esc(r.to)}</b></div></div>
      <form id="swForm" class="sw-card">
        <label class="sw-row"><small>Ваш адрес ${esc(r.to)} для получения · ${esc(net(r.to))}</small>
          <input id="swPayout" autocomplete="off" spellcheck="false" required></label>
        <label class="sw-row"><small>${q.kind === "dex" ? `Ваш кошелёк-отправитель ${esc(r.from)} (обязательно)` : `Адрес возврата ${esc(r.from)} (по желанию)`} · ${esc(net(r.from))}</small>
          <input id="swRefund" autocomplete="off" spellcheck="false" ${q.kind === "dex" ? "required" : ""}></label>
        <p class="sw-err" role="alert" id="swErr"></p>
        <button class="sw-go" id="swGo">Продолжить у провайдера</button>
      </form>
      <div id="swSteps"></div>
      <p class="sw-note">${icon("shield")}<span>Проверьте адрес и сеть: провайдер пришлёт монеты прямо на него. Приложение
        не видит ваших ключей и не может остановить или вернуть перевод.</span></p>`;
    $("swForm").onsubmit = async (e) => {
      e.preventDefault();
      const btn = $("swGo");
      btn.disabled = true;
      $("swErr").textContent = "";
      try {
        const res = await api("prepare", {
          provider: q.provider, from: r.from, to: r.to, amount: r.amount,
          payout_address: $("swPayout").value.trim(), refund_address: $("swRefund").value.trim(),
        });
        const h = res.handoff;
        const copy = (label, v) => v ? `<div class="sw-copy"><small>${label}</small><code>${esc(v)}</code>
          <button type="button" class="sw-btn" data-copy="${esc(v)}" aria-label="Скопировать">⧉</button></div>` : "";
        $("swSteps").innerHTML = `<ol class="sw-steps ${h.demo ? "sw-steps-demo" : ""}">${h.steps.map((s) => `<li>${esc(s)}</li>`).join("")}</ol>` +
          (h.deposit_address ? `<div class="sw-card sw-deposit">
            ${copy(`Адрес ${esc(q.name)} для ${amt(r.amount)} ${esc(r.from)} · ${esc(net(r.from))}`, h.deposit_address)}
            ${copy("Memo / Tag (обязательно укажите)", h.deposit_extra_id)}${copy("Номер заявки", h.order_id)}</div>` : "") +
          (h.status_url ? `<a class="sw-link" href="${esc(h.status_url)}" target="_blank" rel="noopener">Статус заявки у ${esc(q.name)}</a>` : "") +
          (h.redirect_url ? `<a class="sw-go" href="${esc(h.redirect_url)}" target="_blank" rel="noopener">Открыть обмен в кошельке</a>` : "");
        $("swSteps").querySelectorAll("[data-copy]").forEach((b) => (b.onclick = async () => {
          try {
            await navigator.clipboard.writeText(b.dataset.copy);
            b.textContent = "✓";
          } catch {}
        }));
        $("swGo").hidden = true;
        tg?.HapticFeedback?.notificationOccurred?.("success");
      } catch (x) {
        $("swErr").textContent = x.message;
        tg?.HapticFeedback?.notificationOccurred?.("error");
      } finally {
        btn.disabled = false;
      }
    };
  }

  async function open(opts = {}) {
    mount();
    Object.assign(state, Object.fromEntries(Object.entries(opts).filter(([k]) => ["from", "to", "amount"].includes(k))));
    $("swap").hidden = false;
    document.documentElement.classList.add("sw-open");
    try {
      meta = meta || (await api("assets"));
      render();
    } catch (e) {
      $("swBody").innerHTML = `<p class="sw-err" role="alert">${esc(e.message)}</p>`;
    }
  }
  function close() {
    clearTimeout(timer);
    if ($("swap")) $("swap").hidden = true;
    document.documentElement.classList.remove("sw-open");
  }

  window.Swap = { open, close };
  if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", mount);
  else mount();
})();
