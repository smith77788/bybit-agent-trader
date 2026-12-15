// Экраны «Услуги», «Центр пользователя» и «Настройки» + общая библиотека иконок (зона ui-services).
// Монтируется сам: добавляет две кнопки в шапку и полноэкранный слой поверх терминала.
// Для других экранов: window.Services.open("deposit" | "withdraw" | "transfer" | "convert" | "alerts" | ... , opts)
// и window.Services.icon("name"). Каждая кнопка здесь ведёт в рабочий эндпоинт или реальный экран приложения.
(() => {
  "use strict";
  const tg = window.Telegram?.WebApp;
  const $ = (id) => document.getElementById(id);
  const esc = (s) =>
    String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" })[c]);
  const fmt = (n, d = 2) =>
    n === null || n === undefined || !isFinite(+n)
      ? "—"
      : (+n).toLocaleString("ru-RU", { minimumFractionDigits: d, maximumFractionDigits: d });
  const num = (v) => +String(v ?? "").replace(",", ".").trim();

  // ---------- иконки (свои, линейные 24×24) ----------
  const P = {
    grid: "M4 4h6v6H4zM14 4h6v6h-6zM4 14h6v6H4zM14 14h6v6h-6z",
    user: "M12 12a4 4 0 1 0 0-8 4 4 0 0 0 0 8Zm-8 9c0-4 4-6 8-6s8 2 8 6",
    back: "M15 5l-7 7 7 7",
    chevron: "m9 6 6 6-6 6",
    deposit: "M12 3v12m-5-5 5 5 5-5M4 19h16",
    withdraw: "M12 21V9m-5 5 5-5 5 5M4 5h16",
    transfer: "M4 8h14l-4-4M20 16H6l4 4",
    convert: "M20 7a8 8 0 0 0-14-2M4 17a8 8 0 0 0 14 2M20 3v4h-4M4 21v-4h4",
    bell: "M6 16V11a6 6 0 1 1 12 0v5l2 2H4zM10 20a2 2 0 0 0 4 0",
    calc: "M6 3h12v18H6zM9 7h6M9 11h1m2 0h1m2 0h0M9 15h1m2 0h1m2 0v3",
    pulse: "M3 12h4l3-7 4 14 3-7h4",
    robot: "M8 8h8a3 3 0 0 1 3 3v6H5v-6a3 3 0 0 1 3-3Zm4-4v4M9 13h.1m5.9 0h.1M3 12v3m18-3v3",
    target: "M12 21a9 9 0 1 0 0-18 9 9 0 0 0 0 18Zm0-4a5 5 0 1 0 0-10 5 5 0 0 0 0 10Zm0-4a1 1 0 1 0 0-2",
    chart: "M3 20V4m0 16h18M7 14l4-5 4 3 6-8",
    candles: "M7 3v4m0 9v5M17 3v7m0 8v3M4 7h6v9H4zM14 10h6v8h-6z",
    wallet: "M20 9V7H5a2 2 0 1 1 0-4h12v4M3 5v13q0 2 2 2h15v-4M14 10h8v6h-8z",
    export: "M12 3v12m-5-5 5 5 5-5M5 21h14",
    reset: "M4 12a8 8 0 1 0 3-6.3M4 4v5h5",
    shield: "M12 2 3 6v6q0 6 9 10 9-4 9-10V6zM8 12l3 3 5-6",
    key: "M14 10a4 4 0 1 0-3.5 4L9 16v2H7v2H4v-3l6.5-6.5",
    lock: "M6 11h12v10H6zM8 11V7a4 4 0 0 1 8 0v4",
    help: "M12 21a9 9 0 1 0 0-18 9 9 0 0 0 0 18ZM9.5 9a2.5 2.5 0 1 1 3.5 2.3c-.6.3-1 .9-1 1.7m0 3h.1",
    info: "M12 21a9 9 0 1 0 0-18 9 9 0 0 0 0 18Zm0-10v6m0-9h.1",
    palette: "M12 3a9 9 0 1 0 0 18c1 0 1.5-.8 1.2-1.7-.4-1 .3-2.3 1.5-2.3H17a4 4 0 0 0 4-4c0-5.5-4-10-9-10ZM7.5 11h.1M10 7h.1M15 7h.1",
    sun: "M12 17a5 5 0 1 0 0-10 5 5 0 0 0 0 10ZM12 1v2m0 18v2M4.2 4.2l1.4 1.4m12.8 12.8 1.4 1.4M1 12h2m18 0h2M4.2 19.8l1.4-1.4M18.4 5.6l1.4-1.4",
    clock: "M12 21a9 9 0 1 0 0-18 9 9 0 0 0 0 18Zm0-14v5l3 3",
    stop: "M8 3h8l5 5v8l-5 5H8l-5-5V8zM9 9l6 6m0-6-6 6",
    copy: "M9 9h11v11H9zM5 15H4V4h11v1",
    id: "M3 5h18v14H3zM7 9h4M7 13h6M15 10h2",
    star: "m12 2 3.1 6.3 7 1-5 5 1.1 7-6.2-3.4-6.2 3.4 1.1-7-5-5 7-1z",
    close: "m6 6 12 12M6 18 18 6",
    report: "M5 3h10l4 4v14H5zM9 13h6M9 17h6M9 9h2",
    percent: "M19 5 5 19M7 9a2 2 0 1 0 0-4 2 2 0 0 0 0 4Zm10 10a2 2 0 1 0 0-4 2 2 0 0 0 0 4Z",
    logout: "M15 4h4v16h-4M10 8l-4 4 4 4M6 12h11",
    search: "M10 17a7 7 0 1 0 0-14 7 7 0 0 0 0 14Zm5-2 6 6",
    swap: "M7 4v16l-3-3M17 20V4l3 3",
  };
  const icon = (name, cls = "") =>
    `<svg class="svc-i ${cls}" viewBox="0 0 24 24" aria-hidden="true"><path d="${P[name] || P.info}"/></svg>`;

  // ---------- состояние ----------
  let me = null,
    prefs = null,
    stack = [],
    wakeLock = null,
    toastTimer;
  const paper = () => me?.mode === "paper";
  const personal = () => me?.personal_demo === true;

  async function api(path, body) {
    if (!tg?.initData) throw Error("Откройте приложение из Telegram.");
    const r = await fetch("/api/" + path, {
      method: body === undefined ? "GET" : "POST",
      headers: { "X-Init-Data": tg.initData, "Content-Type": "application/json" },
      body: body === undefined ? undefined : JSON.stringify(body),
      cache: "no-store",
    }).catch(() => {
      throw Error("Нет связи с сервером");
    });
    const data = await r.json().catch(() => null);
    if (!r.ok || !data) throw Error(data?.error || "Ошибка сервера · " + r.status);
    return data;
  }
  async function loadMe(force) {
    if (!me || force) {
      me = await api("me");
      prefs = me.prefs;
      applyPrefs();
    }
    return me;
  }
  async function savePrefs(patch) {
    prefs = await api("prefs", patch);
    if (me) me.prefs = prefs;
    applyPrefs();
    return prefs;
  }
  function toast(text) {
    const t = $("svcToast");
    t.textContent = text;
    t.hidden = false;
    clearTimeout(toastTimer);
    toastTimer = setTimeout(() => (t.hidden = true), 3500);
    tg?.HapticFeedback?.notificationOccurred?.("success");
  }
  async function copy(text) {
    try {
      await navigator.clipboard.writeText(text);
      toast("Скопировано");
    } catch {
      toast("Не удалось скопировать — выделите вручную");
    }
  }

  // ---------- применение настроек ----------
  function applyPrefs() {
    if (!prefs) return;
    document.documentElement.classList.toggle("svc-red-up", prefs.colors === "red-up");
    setWake(prefs.wake_lock);
  }
  async function setWake(on) {
    if (on && !wakeLock && "wakeLock" in navigator && document.visibilityState === "visible") {
      try {
        wakeLock = await navigator.wakeLock.request("screen");
        wakeLock.addEventListener("release", () => (wakeLock = null));
      } catch {
        wakeLock = null;
      }
    } else if (!on && wakeLock) {
      wakeLock.release();
      wakeLock = null;
    }
  }
  document.addEventListener("visibilitychange", () => prefs?.wake_lock && setWake(true));

  // ---------- переходы на экраны приложения ----------
  function goApp(screen, after) {
    close();
    const btn = document.querySelector(`nav [data-go="${screen}"]`) || document.querySelector(`[data-go="${screen}"]`);
    if (btn) btn.click();
    if (after) setTimeout(after, 150);
  }
  const hasScreen = (s) => !!document.querySelector(`[data-go="${s}"]`);
  const currentSymbol = () => (($("pair")?.textContent || "").match(/[A-Z0-9]{2,24}USDT/) || ["BTCUSDT"])[0];

  // ---------- каталог услуг ----------
  const CATS = [
    ["funds", "Средства"],
    ["trade", "Торговля"],
    ["analytics", "Аналитика"],
    ["account", "Аккаунт"],
    ["help", "Помощь"],
  ];
  const SERVICES = [
    { id: "deposit", t: "Депозит", i: "deposit", c: "funds", k: "пополнить внести адрес" },
    { id: "withdraw", t: "Вывод", i: "withdraw", c: "funds", k: "снять вывести" },
    { id: "transfer", t: "Перевод", i: "transfer", c: "funds", k: "между счетами funding unified", live: true },
    { id: "convert", t: "Конвертация", i: "convert", c: "funds", k: "обмен своп", live: true },
    { id: "demo", t: "Демо-счёт", i: "reset", c: "funds", k: "сброс paper виртуальный", paper: true },
    { id: "trade", t: "Терминал", i: "candles", c: "trade", k: "график лонг шорт", go: "trade" },
    { id: "markets", t: "Рынки", i: "chart", c: "trade", k: "пары монеты список", go: "markets" },
    { id: "autopilot", t: "Автотрейдинг", i: "robot", c: "trade", k: "бот агенты автомат", go: "lab" },
    { id: "missions", t: "Миссии", i: "target", c: "trade", k: "цель бюджет агент", go: "agent" },
    { id: "calc", t: "Калькулятор позиции", i: "calc", c: "trade", k: "риск стоп объём размер" },
    { id: "alerts", t: "Оповещения о цене", i: "bell", c: "trade", k: "алерт уведомление цена" },
    { id: "pulse", t: "Пульс рынка", i: "pulse", c: "analytics", k: "лидеры роста падения объём фандинг" },
    { id: "desk", t: "Анализ агентов", i: "robot", c: "analytics", k: "анализ пары сигналы агенты" , go: "desk" },
    { id: "assets", t: "Активы", i: "wallet", c: "analytics", k: "баланс позиции история", go: "account" },
    { id: "export", t: "Экспорт сделок", i: "export", c: "analytics", k: "csv выгрузка история" },
    { id: "report", t: "Отчёт в чат", i: "report", c: "analytics", k: "сводка капитал" },
    { id: "profile", t: "Центр пользователя", i: "user", c: "account", k: "профиль никнейм uid" },
    { id: "security", t: "Безопасность", i: "shield", c: "account", k: "pin ключи api защита" },
    { id: "notifications", t: "Уведомления", i: "bell", c: "account", k: "отчёт оповещения" },
    { id: "fees", t: "Мои комиссии", i: "percent", c: "account", k: "комиссия тариф vip" },
    { id: "settings", t: "Общие настройки", i: "palette", c: "account", k: "цвет экран тема" },
    { id: "kill", t: "Аварийная остановка", i: "stop", c: "account", k: "стоп закрыть всё" },
    { id: "help", t: "Справка", i: "help", c: "help", k: "помощь вопросы faq" },
    { id: "about", t: "О приложении", i: "info", c: "help", k: "версия сборка" },
  ];
  const byId = Object.fromEntries(SERVICES.map((s) => [s.id, s]));
  const operatorOnly = new Set(["autopilot", "missions", "alerts", "export", "report", "notifications", "keys", "transfer", "convert"]);
  const available = (s) => (!personal() || !operatorOnly.has(s.id)) && (!s.go || hasScreen(s.go)) && !(s.paper && me && !paper());

  // ---------- оболочка слоя ----------
  function mount() {
    if ($("svc")) return;
    const root = document.createElement("div");
    root.id = "svc";
    root.hidden = true;
    root.innerHTML = `<header class="svc-head"><button class="svc-icon" id="svcBack" aria-label="Назад">${icon("back")}</button>
      <h1 id="svcTitle"></h1><div id="svcActions"></div></header><div id="svcBody" class="svc-body"></div>`;
    document.body.append(root);
    const t = document.createElement("div");
    t.id = "svcToast";
    t.hidden = true;
    t.setAttribute("role", "status");
    document.body.append(t);
    $("svcBack").onclick = back;

    const head = document.querySelector("header.top");
    if (head) {
      const avatar = document.createElement("button");
      avatar.className = "svc-entry svc-avatar";
      avatar.id = "svcAvatar";
      avatar.setAttribute("aria-label", "Центр пользователя");
      avatar.innerHTML = icon("user");
      avatar.onclick = () => open("profile");
      head.prepend(avatar);
      const grid = document.createElement("button");
      grid.className = "svc-entry";
      grid.setAttribute("aria-label", "Услуги");
      grid.innerHTML = icon("grid");
      grid.onclick = () => open("services");
      const settings = $("settings");
      settings ? head.insertBefore(grid, settings) : head.append(grid);
    }
  }
  function render(title, html, actions = "") {
    $("svcTitle").textContent = title;
    $("svcActions").innerHTML = actions;
    $("svcBody").innerHTML = html;
    $("svcBody").scrollTop = 0;
  }
  function busy(btn, fn) {
    return async (e) => {
      e?.preventDefault?.();
      if (btn.disabled) return;
      btn.disabled = true;
      const err = btn.closest(".svc-body")?.querySelector(".svc-error");
      if (err) err.textContent = "";
      try {
        await fn();
      } catch (x) {
        if (err) err.textContent = x.message;
        else toast(x.message);
        tg?.HapticFeedback?.notificationOccurred?.("error");
      } finally {
        btn.disabled = false;
      }
    };
  }
  const row = (ic, title, value = "", attrs = "", arrow = true) =>
    `<button class="svc-row" ${attrs}>${icon(ic)}<span class="svc-row-t">${title}</span><span class="svc-row-v">${value}</span>${
      arrow ? icon("chevron", "svc-chev") : ""
    }</button>`;
  const toggle = (ic, title, id, on, note = "") =>
    `<label class="svc-row">${icon(ic)}<span class="svc-row-t">${title}${note ? `<small>${note}</small>` : ""}</span>
     <input type="checkbox" class="svc-switch" id="${id}" ${on ? "checked" : ""}></label>`;
  const field = (label, id, attrs = "") =>
    `<label class="svc-field"><small>${label}</small><input id="${id}" autocomplete="off" ${attrs}></label>`;
  const pinField = () => (me?.pin_set ? field("Финансовый PIN", "svcPin", 'type="password" inputmode="numeric" maxlength="8"') : "");
  const pinVal = () => $("svcPin")?.value || undefined;
  const err = '<p class="svc-error" role="alert"></p>';

  // ---------- навигация ----------
  const ALIAS = { security: ["profile", { tab: "security" }], settings: ["profile", { tab: "general" }] };
  async function open(id, opts = {}) {
    mount();
    if (operatorOnly.has(id)) {
      try {
        await loadMe();
      } catch (e) {
        return toast(e.message);
      }
      if (personal()) return toast("Раздел недоступен в личном демо-счёте");
    }
    if (ALIAS[id]) [id, opts] = [ALIAS[id][0], { ...ALIAS[id][1], ...opts }];
    if (id !== "services" && byId[id]?.go) return goApp(byId[id].go);
    if (id === "kill") return goApp("account", () => $("kill")?.click());
    const screen = SCREENS[id];
    if (!screen) return toast("Раздел недоступен");
    $("svc").hidden = false;
    document.documentElement.classList.add("svc-open");
    stack.push([id, opts]);
    await show(id, opts);
  }
  async function show(id, opts) {
    const screen = SCREENS[id];
    render(screen.title || byId[id]?.t || "", '<p class="svc-muted">Загрузка…</p>');
    try {
      await loadMe();
      await screen.draw(opts);
    } catch (e) {
      render(screen.title || byId[id]?.t || "", `<p class="svc-error">${esc(e.message)}</p>
        <button class="svc-btn" id="svcRetry">Повторить</button>`);
      $("svcRetry").onclick = () => show(id, opts);
    }
  }
  function back() {
    stack.pop();
    const prev = stack[stack.length - 1];
    if (prev) show(prev[0], prev[1]);
    else close();
  }
  function close() {
    stack = [];
    const root = $("svc");
    if (root) root.hidden = true;
    document.documentElement.classList.remove("svc-open");
  }
  function bindRows() {
    $("svcBody")
      .querySelectorAll("[data-open]")
      .forEach((b) => (b.onclick = () => open(b.dataset.open)));
  }

  // ---------- экраны ----------
  const SCREENS = {};

  SCREENS.services = {
    title: "Услуги",
    async draw() {
      let editing = false;
      let quick = prefs.quick.filter((id) => !personal() || !operatorOnly.has(id));
      const tile = (s) => {
        const off = s.live && paper();
        return `<button class="svc-tile${off ? " svc-off" : ""}" data-svc="${s.id}">${icon(s.i)}<span>${esc(s.t)}</span>${
          off ? "<em>счёт биржи</em>" : ""
        }${editing ? `<b class="svc-pick${quick.includes(s.id) ? " on" : ""}">${icon("star")}</b>` : ""}</button>`;
      };
      const draw = () => {
        const q = ($("svcQuery")?.value || "").toLowerCase().trim();
        const list = SERVICES.filter(available).filter((s) => !q || (s.t + " " + s.k).toLowerCase().includes(q));
        const fav = quick.map((id) => byId[id]).filter((s) => s && available(s));
        $("svcGrid").innerHTML =
          CATS.map(([c, name]) => {
            const items = list.filter((s) => s.c === c);
            return items.length
              ? `<h2 class="svc-cat" id="svc-cat-${c}">${name}</h2><div class="svc-tiles">${items.map(tile).join("")}</div>`
              : "";
          }).join("") || '<p class="svc-muted">Ничего не найдено</p>';
        $("svcFav").innerHTML = fav.length
          ? fav.map((s) => `<button class="svc-mini" data-svc="${s.id}" aria-label="${esc(s.t)}">${icon(s.i)}</button>`).join("")
          : '<span class="svc-muted">Добавьте ярлыки</span>';
        $("svcEdit").textContent = editing ? "Готово" : "Изменить";
        $("svcBody")
          .querySelectorAll("[data-svc]")
          .forEach(
            (b) =>
              (b.onclick = async () => {
                const id = b.dataset.svc;
                if (!editing || b.classList.contains("svc-mini")) return open(id);
                const next = quick.includes(id) ? quick.filter((x) => x !== id) : [...quick, id];
                if (next.length > 8) return toast("Не больше 8 ярлыков");
                quick = next;
                draw();
              }),
          );
      };
      render(
        "Услуги",
        `<label class="svc-search">${icon("search")}<input id="svcQuery" type="search" placeholder="Поиск по услугам" autocomplete="off"></label>
        <div class="svc-favbox"><div><b>Избранное</b><div id="svcFav" class="svc-favs"></div></div><button class="svc-btn svc-accent" id="svcEdit">Изменить</button></div>
        <div class="svc-chips">${CATS.map(([c, n]) => `<button data-cat="${c}">${n}</button>`).join("")}</div>
        <div id="svcGrid"></div>`,
      );
      $("svcQuery").oninput = draw;
      $("svcEdit").onclick = busy($("svcEdit"), async () => {
        if (editing) {
          await savePrefs({ quick });
          toast("Избранное сохранено");
        }
        editing = !editing;
        draw();
      });
      $("svcBody")
        .querySelectorAll("[data-cat]")
        .forEach((b) => (b.onclick = () => $("svc-cat-" + b.dataset.cat)?.scrollIntoView({ behavior: "smooth" })));
      draw();
    },
  };

  SCREENS.profile = {
    title: "Центр пользователя",
    async draw(opts) {
      const u = me.user;
      const name = prefs.nickname || [u.first_name, u.last_name].filter(Boolean).join(" ") || (personal() ? "Участник" : "Оператор");
      const mode = personal() ? "Личный демо-счёт" : { paper: "Демо-счёт", testnet: "Testnet", live: "Реальный счёт" }[me.mode] || me.mode;
      const initials = name.trim().slice(0, 2).toUpperCase();
      const tabs = [
        ["data", "Мои данные"],
        ["security", "Безопасность"],
        ...(personal() ? [] : [["params", "Параметры"]]),
        ["general", "Общее"],
      ];
      let tab = tabs.some(([k]) => k === opts.tab) ? opts.tab : "data";
      render(
        "Центр пользователя",
        `<div class="svc-profile"><div class="svc-ava">${
          u.photo_url ? `<img src="${esc(u.photo_url)}" alt="" referrerpolicy="no-referrer">` : esc(initials)
        }</div><div><h2>${esc(name)}</h2><span class="svc-tag">${esc(mode)}</span>${
          u.username ? ` <span class="svc-muted">@${esc(u.username)}</span>` : ""
        }</div></div>
        <div class="svc-tabs">${tabs.map(([k, n]) => `<button data-tab="${k}">${n}</button>`).join("")}</div>
        <div id="svcTab"></div>`,
      );
      const drawTab = () => {
        $("svcBody")
          .querySelectorAll("[data-tab]")
          .forEach((b) => b.classList.toggle("on", b.dataset.tab === tab));
        $("svcTab").innerHTML = TABS[tab]();
        bindRows();
        TABS_BIND[tab]?.();
      };
      $("svcBody")
        .querySelectorAll("[data-tab]")
        .forEach((b) => (b.onclick = () => ((tab = b.dataset.tab), drawTab())));
      drawTab();
    },
  };
  const verification = () =>
    paper() ? "Демо · ключи не нужны" : me.keys_set ? (me.exchange?.error ? "Ключ не проверен" : "Ключ подключён") : "Ключи не подключены";
  const TABS = {
    data: () =>
      row("user", "Никнейм", esc(prefs.nickname || me.user.first_name || "—"), 'id="svcNick"') +
      row("id", "Telegram ID", esc(me.user.id), `id="svcCopyId"`, false) +
      (me.exchange?.uid ? row("id", "UID биржи", esc(me.exchange.uid), 'id="svcCopyUid"', false) : "") +
      (personal() ? row("wallet", "Демо-счёт", "Управление", 'data-open="demo"') :
        row("shield", "Статус счёта", verification(), 'data-open="keys"') +
        row("export", "Экспорт данных", "CSV в чат", 'data-open="export"')) +
      row("percent", "Мои комиссии", me.exchange?.vip ? esc(me.exchange.vip) : "", 'data-open="fees"') +
      (personal() ? "" : row("report", "Отчёт в чат", "", 'data-open="report"')) +
      `<button class="svc-btn svc-wide" id="svcLogout">${icon("logout")}Закрыть приложение</button>`,
    security: () =>
      (personal() ? "" :
        `<h3 class="svc-sub">Доступ</h3>` +
        row("key", "Ключи биржи", esc(me.key_hint || (paper() ? "демо" : "нет")), 'data-open="keys"') +
        row("user", "Операторы бота", esc(me.operators), "", false)) +
      `<h3 class="svc-sub">Защита средств</h3>` +
      row("lock", "Финансовый PIN", me.pin_set ? "Включён" : "Не настроен", 'data-open="pin"') +
      row("clock", "Журнал действий", "", 'data-open="activity"') +
      row("stop", "Аварийная остановка", "", 'data-open="kill"'),
    params: () =>
      row("clock", "Часовой пояс отчёта", tzLabel(prefs.tz_offset_min), 'id="svcTz"') +
      row("bell", "Настройки уведомлений", "", 'data-open="notifications"') +
      row("bell", "Оповещения о цене", "", 'data-open="alerts"') +
      row("deposit", "Куда приходят депозиты", paper() ? "Демо-счёт" : "Финансирование", 'data-open="deposit"'),
    general: () =>
      row("palette", "Цвет роста / падения", prefs.colors === "red-up" ? "🟥 рост · 🟩 падение" : "🟩 рост · 🟥 падение", 'id="svcColors"') +
      toggle("sun", "Не гасить экран", "svcWake", prefs.wake_lock, "wakeLock" in navigator ? "" : "не поддерживается этим устройством") +
      row("help", "Справка", "", 'data-open="help"') +
      row("info", "О приложении", "", 'data-open="about"'),
  };
  const tzLabel = (m) => "UTC" + (m >= 0 ? "+" : "−") + String(Math.floor(Math.abs(m) / 60)).padStart(2, "0") + ":" + String(Math.abs(m) % 60).padStart(2, "0");
  const browserTz = () => -new Date().getTimezoneOffset();
  const TABS_BIND = {
    data() {
      $("svcCopyId").onclick = () => copy(String(me.user.id));
      if ($("svcCopyUid")) $("svcCopyUid").onclick = () => copy(me.exchange.uid);
      $("svcLogout").onclick = () => (tg?.close ? tg.close() : close());
      $("svcNick").onclick = () => open("nickname");
    },
    params() {
      $("svcTz").onclick = busy($("svcTz"), async () => {
        await savePrefs({ tz_offset_min: browserTz() });
        toast("Часовой пояс устройства: " + tzLabel(browserTz()));
        show("profile", { tab: "params" });
      });
    },
    general() {
      $("svcColors").onclick = busy($("svcColors"), async () => {
        await savePrefs({ colors: prefs.colors === "red-up" ? "green-up" : "red-up" });
        show("profile", { tab: "general" });
        toast("Цвета изменены. График применит их при следующей загрузке.");
      });
      $("svcWake").onchange = busy($("svcWake"), async () => {
        await savePrefs({ wake_lock: $("svcWake").checked });
      });
    },
  };

  SCREENS.nickname = {
    title: "Никнейм",
    async draw() {
      render("Никнейм", `<form class="svc-form" id="svcF">${field("Никнейм (до 32 символов)", "svcN", `maxlength="32" value="${esc(prefs.nickname)}"`)}
        ${err}<button class="svc-btn svc-accent">Сохранить</button></form>`);
      $("svcF").onsubmit = busy($("svcF").querySelector("button"), async () => {
        await savePrefs({ nickname: $("svcN").value });
        toast("Никнейм сохранён");
        back();
      });
    },
  };

  SCREENS.deposit = {
    title: "Депозит",
    async draw(opts) {
      if (paper()) {
        render(
          "Депозит",
          `<p class="svc-note">Виртуальные USDT увеличат баланс демо-счёта. Пополнение не учитывается как прибыль.</p>
          <form class="svc-form" id="svcF">${field("Сумма, USDT", "svcAmt", 'inputmode="decimal" required')}
          <div class="svc-chips">${[100, 500, 1000, 5000].map((v) => `<button type="button" data-v="${v}">+${v}</button>`).join("")}</div>
          ${err}<button class="svc-btn svc-accent">Пополнить демо-счёт</button></form>
          <button class="svc-btn svc-wide" data-open="demo">${icon("reset")}Сбросить демо-счёт</button>`,
        );
        $("svcBody").querySelectorAll("[data-v]").forEach((b) => (b.onclick = () => ($("svcAmt").value = b.dataset.v)));
        bindRows();
        $("svcF").onsubmit = busy($("svcF").querySelector(".svc-accent"), async () => {
          const r = await api("funds/paper", { action: "deposit", amount: num($("svcAmt").value) });
          toast(`Зачислено ${fmt(r.delta)} USDT · капитал ${fmt(r.equity)}`);
          $("svcAmt").value = "";
        });
        return;
      }
      const coin = (opts.coin || "USDT").toUpperCase();
      render(
        "Депозит",
        `<form class="svc-form" id="svcF">${field("Монета", "svcCoin", `value="${esc(coin)}" maxlength="12"`)}
        <button class="svc-btn">Показать адрес</button></form>${err}<div id="svcAddr"></div>`,
      );
      const load = busy($("svcF").querySelector("button"), async () => {
        const d = await api("funds/deposit?coin=" + encodeURIComponent($("svcCoin").value.trim().toUpperCase()));
        $("svcAddr").innerHTML = d.chains.length
          ? d.chains
              .map(
                (c, i) => `<div class="svc-card"><b>${esc(d.coin)} · ${esc(c.chain)}</b>
              <code>${esc(c.address)}</code>${c.tag ? `<p>Тег/мемо: <code>${esc(c.tag)}</code></p>` : ""}
              <button class="svc-btn" data-copy="${i}">${icon("copy")}Копировать адрес</button></div>`,
              )
              .join("") + '<p class="svc-note">Отправляйте только эту монету в выбранной сети. Средства придут на счёт «Финансирование» — затем «Перевод» на торговый.</p>'
          : '<p class="svc-muted">Для этой монеты нет адреса депозита.</p>';
        $("svcAddr").querySelectorAll("[data-copy]").forEach((b) => {
          const c = d.chains[+b.dataset.copy];
          b.onclick = () => copy(c.address);
        });
      });
      $("svcF").onsubmit = load;
      load();
    },
  };

  SCREENS.withdraw = {
    title: "Вывод",
    async draw() {
      if (paper()) {
        render(
          "Вывод",
          `<p class="svc-note">С демо-счёта можно списать только свободные виртуальные USDT. Реальные деньги не переводятся.</p>
          <form class="svc-form" id="svcF">${field("Сумма, USDT", "svcAmt", 'inputmode="decimal" required')}${pinField()}
          ${err}<button class="svc-btn svc-accent">Списать с демо-счёта</button></form>`,
        );
        $("svcF").onsubmit = busy($("svcF").querySelector("button"), async () => {
          const r = await api("funds/paper", { action: "withdraw", amount: num($("svcAmt").value), pin: pinVal() });
          toast(`Списано ${fmt(-r.delta)} USDT · капитал ${fmt(r.equity)}`);
          $("svcAmt").value = "";
        });
        return;
      }
      render(
        "Вывод",
        `<p class="svc-note">Ключ бота принимается только <b>без права вывода</b> — так украденный ключ не уведёт деньги.
        Вывод на внешний адрес делается в кабинете биржи с её 2FA.</p>
        <button class="svc-btn svc-accent svc-wide" id="svcExt">Открыть вывод на бирже ↗</button>
        <button class="svc-btn svc-wide" data-open="transfer">${icon("transfer")}Перевести на счёт финансирования</button>`,
      );
      bindRows();
      $("svcExt").onclick = () => {
        const url = "https://www.bybit.com/user/assets/withdraw";
        tg?.openLink ? tg.openLink(url) : window.open(url, "_blank", "noopener");
      };
    },
  };

  function needsExchange(title) {
    render(
      title,
      `<p class="svc-note">Работает со счётом биржи (testnet или live). Сейчас включён демо-режим, где один виртуальный USDT-счёт.</p>
      <button class="svc-btn svc-wide" data-open="deposit">${icon("deposit")}Пополнить демо-счёт</button>
      <button class="svc-btn svc-wide" data-open="keys">${icon("key")}Подключение биржи</button>`,
    );
    bindRows();
  }

  SCREENS.transfer = {
    title: "Перевод",
    async draw(opts) {
      if (paper()) return needsExchange("Перевод");
      const w = await api("wallet");
      const names = { UNIFIED: "Единый торговый", FUND: "Финансирование" };
      let from = opts.from || "FUND";
      const bal = (acc, coin) => w.accounts.find((a) => a.type === acc)?.coins.find((c) => c.coin === coin)?.available ?? 0;
      render(
        "Перевод",
        `<div class="svc-card svc-fromto"><div><small>Откуда</small><b id="svcFrom"></b></div>
        <button type="button" class="svc-icon" id="svcSwap" aria-label="Поменять">${icon("swap")}</button>
        <div><small>Куда</small><b id="svcTo"></b></div></div>
        <form class="svc-form" id="svcF">${field("Монета", "svcCoin", 'value="USDT" maxlength="12"')}
        ${field("Сумма", "svcAmt", 'inputmode="decimal" required')}<p class="svc-muted" id="svcAvail"></p>${pinField()}
        ${err}<button class="svc-btn svc-accent">Перевести</button></form>`,
      );
      const upd = () => {
        const to = from === "FUND" ? "UNIFIED" : "FUND";
        $("svcFrom").textContent = names[from];
        $("svcTo").textContent = names[to];
        const coin = $("svcCoin").value.trim().toUpperCase();
        $("svcAvail").innerHTML = `Доступно: <a href="#" id="svcMax">${fmt(bal(from, coin), 4)} ${esc(coin)}</a>`;
        $("svcMax").onclick = (e) => (e.preventDefault(), ($("svcAmt").value = bal(from, coin)));
      };
      $("svcSwap").onclick = () => ((from = from === "FUND" ? "UNIFIED" : "FUND"), upd());
      $("svcCoin").oninput = upd;
      upd();
      $("svcF").onsubmit = busy($("svcF").querySelector("button"), async () => {
        const to = from === "FUND" ? "UNIFIED" : "FUND";
        await api("funds/transfer", { coin: $("svcCoin").value.trim().toUpperCase(), amount: num($("svcAmt").value), from, to, pin: pinVal() });
        toast("Перевод выполнен");
        show("transfer", { from });
      });
    },
  };

  SCREENS.convert = {
    title: "Конвертация",
    async draw() {
      if (paper()) return needsExchange("Конвертация");
      render(
        "Конвертация",
        `<form class="svc-form" id="svcF"><div class="svc-pair">${field("Отдаю", "svcFromC", 'value="USDT" maxlength="12"')}
        ${field("Получаю", "svcToC", 'value="BTC" maxlength="12"')}</div>${field("Сумма", "svcAmt", 'inputmode="decimal" required')}
        ${err}<button class="svc-btn">Получить курс</button></form><div id="svcQuote"></div>`,
      );
      let timer;
      $("svcF").onsubmit = busy($("svcF").querySelector("button"), async () => {
        clearInterval(timer);
        const q = await api("convert/quote", { from: $("svcFromC").value.trim().toUpperCase(), to: $("svcToC").value.trim().toUpperCase(), amount: num($("svcAmt").value) });
        $("svcQuote").innerHTML = `<div class="svc-card"><p>${fmt(q.from_amount, 8)} ${esc(q.from)} → <b>${fmt(q.to_amount, 8)} ${esc(q.to)}</b></p>
          <p class="svc-muted">Курс ${fmt(q.rate, 8)} · <span id="svcLeft"></span></p>${pinField()}
          <button class="svc-btn svc-accent svc-wide" id="svcGo">Подтвердить обмен</button></div>`;
        const tick = () => {
          const left = Math.round((q.expires - Date.now()) / 1000);
          $("svcLeft").textContent = left > 0 ? `действует ${left} с` : "курс устарел — запросите новый";
          $("svcGo").disabled = left <= 0;
          if (left <= 0) clearInterval(timer);
        };
        if (q.expires) timer = setInterval(tick, 1000), tick();
        $("svcGo").onclick = busy($("svcGo"), async () => {
          const r = await api("convert/confirm", { quote_id: q.quote_id, pin: pinVal() });
          clearInterval(timer);
          toast("Обмен отправлен · " + r.status);
          $("svcQuote").innerHTML = "";
        });
      });
    },
  };

  SCREENS.demo = {
    title: "Демо-счёт",
    async draw() {
      const w = await api("wallet");
      render(
        "Демо-счёт",
        `<div class="svc-card"><small>Капитал</small><h2>${fmt(w.accounts[0].equity)} USDT</h2>
        <p class="svc-muted">Стартовый капитал: ${fmt(me.paper_start_equity)} USDT</p></div>
        <form class="svc-form" id="svcF">${pinField()}${err}
        <button class="svc-btn svc-danger svc-wide">Сбросить к ${fmt(me.paper_start_equity, 0)} USDT</button></form>
        <p class="svc-note">Сброс доступен без открытых позиций. Пик капитала и дневная база риск-менеджера начнутся заново.</p>`,
      );
      $("svcF").onsubmit = busy($("svcF").querySelector("button"), async () => {
        if (!confirm("Сбросить демо-счёт?")) return;
        const r = await api("funds/paper", { action: "reset", pin: pinVal() });
        toast("Демо-счёт сброшен: " + fmt(r.equity) + " USDT");
        show("demo", {});
      });
    },
  };

  SCREENS.alerts = {
    title: "Оповещения о цене",
    async draw(opts) {
      const { alerts } = await api("alerts");
      const active = alerts.filter((a) => !a.hit),
        done = alerts.filter((a) => a.hit).reverse();
      const item = (a) => `<div class="svc-alert"><div><b>${esc(a.symbol)}</b> ${a.dir === "above" ? "≥" : "≤"} ${esc(a.price)}
        ${a.note ? `<small>${esc(a.note)}</small>` : ""}${a.hit ? `<small>сработало по ${esc(a.hit_price)} · ${new Date(a.hit * 1000).toLocaleString("ru-RU")}</small>` : ""}</div>
        <button class="svc-icon" data-del="${esc(a.id)}" aria-label="Удалить">${icon("close")}</button></div>`;
      render(
        "Оповещения о цене",
        `<form class="svc-form" id="svcF"><div class="svc-pair">${field("Пара", "svcSym", `value="${esc(opts.symbol || currentSymbol())}" maxlength="28"`)}
        ${field("Цена", "svcPx", 'inputmode="decimal" required')}</div>${field("Заметка (необязательно)", "svcNote", 'maxlength="60"')}
        ${err}<button class="svc-btn svc-accent">Создать оповещение</button></form>
        ${toggle("bell", "Присылать оповещения в Telegram", "svcOn", prefs.alerts_on)}
        <h3 class="svc-sub">Активные · ${active.length}</h3>${active.map(item).join("") || '<p class="svc-muted">Нет активных</p>'}
        ${done.length ? `<h3 class="svc-sub">Сработавшие</h3>${done.map(item).join("")}` : ""}`,
      );
      $("svcF").onsubmit = busy($("svcF").querySelector("button"), async () => {
        const r = await api("alerts", { symbol: $("svcSym").value.trim().toUpperCase(), price: num($("svcPx").value), note: $("svcNote").value });
        toast(`Сообщу, когда ${r.alert.symbol} ${r.alert.dir === "above" ? "поднимется до" : "опустится до"} ${r.alert.price}`);
        show("alerts", { symbol: r.alert.symbol });
      });
      $("svcOn").onchange = busy($("svcOn"), () => savePrefs({ alerts_on: $("svcOn").checked }));
      $("svcBody").querySelectorAll("[data-del]").forEach(
        (b) =>
          (b.onclick = busy(b, async () => {
            await api("alerts", { delete: b.dataset.del });
            show("alerts", opts);
          })),
      );
    },
  };

  SCREENS.calc = {
    title: "Калькулятор позиции",
    async draw() {
      let equity = 0;
      try {
        equity = (await api("wallet")).accounts[0]?.equity || 0;
      } catch {}
      const L = me.limits;
      render(
        "Калькулятор позиции",
        `<p class="svc-note">Размер от стопа: сколько купить, чтобы на стопе потерять не больше заданного % капитала. Те же правила, что у риск-менеджера.</p>
        <form class="svc-form" id="svcF">${field("Капитал, USDT", "cEq", `inputmode="decimal" value="${equity ? +equity.toFixed(2) : ""}"`)}
        ${field(`Риск на сделку, % (лимит ${L.risk_per_trade_pct}%)`, "cRisk", `inputmode="decimal" value="${L.risk_per_trade_pct}"`)}
        <div class="svc-pair">${field("Вход", "cEntry", 'inputmode="decimal"')}${field("Стоп", "cStop", 'inputmode="decimal"')}</div>
        ${field("Тейк (необязательно)", "cTp", 'inputmode="decimal"')}</form><div id="cOut" class="svc-card"></div>`,
      );
      const calc = () => {
        const eq = num($("cEq").value), risk = num($("cRisk").value), e = num($("cEntry").value), s = num($("cStop").value), tp = num($("cTp").value);
        if (!(eq > 0 && risk > 0 && e > 0 && s > 0 && e !== s)) return ($("cOut").innerHTML = '<p class="svc-muted">Заполните капитал, риск, вход и стоп</p>');
        const fee = me.fee_bps / 1e4, perUnit = Math.abs(e - s) + (e + s) * fee, lossCap = (eq * Math.min(risk, L.risk_per_trade_pct)) / 100;
        let qty = lossCap / perUnit;
        const capNotional = Math.min((eq * L.max_position_pct) / 100, L.max_notional_usdt || Infinity);
        const capped = qty * e > capNotional;
        if (capped) qty = capNotional / e;
        const long = s < e, rr = tp > 0 ? Math.abs(tp - e) / Math.abs(e - s) : null;
        $("cOut").innerHTML = `<p>${long ? "Лонг" : "Шорт"} · количество <b>${fmt(qty, 6)}</b></p>
          <p>Номинал: <b>${fmt(qty * e)} USDT</b> · плечо ×${fmt((qty * e) / eq, 2)} (лимит ×${L.max_leverage})</p>
          <p class="svc-red">Убыток на стопе с комиссиями: ${fmt(qty * perUnit)} USDT</p>
          ${rr !== null ? `<p class="${rr >= L.min_reward_risk ? "svc-green" : "svc-red"}">Прибыль/риск ${fmt(rr, 2)} (минимум ${L.min_reward_risk})</p>` : ""}
          ${capped ? `<p class="svc-note">Урезано лимитом номинала ${L.max_position_pct}% капитала${L.max_notional_usdt ? " / " + L.max_notional_usdt + " USDT" : ""}.</p>` : ""}
          ${risk > L.risk_per_trade_pct ? `<p class="svc-note">Риск выше лимита — посчитано по ${L.risk_per_trade_pct}%.</p>` : ""}`;
      };
      $("svcF").oninput = calc;
      calc();
    },
  };

  SCREENS.pulse = {
    title: "Пульс рынка",
    async draw() {
      const { tickers } = await api("markets");
      const rows = tickers.filter((t) => +t.turnover > 1e6);
      const block = (title, list, val) =>
        `<h3 class="svc-sub">${title}</h3>${list
          .map((t) => `<button class="svc-mrow" data-sym="${esc(t.symbol)}"><b>${esc(t.symbol.replace(/USDT$/, ""))}</b><span>${esc(t.price)}</span>${val(t)}</button>`)
          .join("")}`;
      const pct = (t) => `<span class="${+t.change >= 0 ? "svc-green" : "svc-red"}">${(+t.change >= 0 ? "+" : "") + fmt(t.change * 100)}%</span>`;
      const by = (f, d = -1) => [...rows].sort((a, b) => d * (f(a) - f(b))).slice(0, 6);
      render(
        "Пульс рынка",
        `<p class="svc-muted">USDT-перпетуалы с оборотом больше 1 млн $ за 24 ч · ${rows.length} пар</p>
        ${block("Лидеры роста", by((t) => +t.change), pct)}
        ${block("Лидеры падения", by((t) => +t.change, 1), pct)}
        ${block("Самый большой оборот", by((t) => +t.turnover), (t) => `<span>${fmt(t.turnover / 1e6, 0)} млн $</span>`)}
        ${block("Высокий фандинг (лонги платят)", by((t) => +t.funding), (t) => `<span>${fmt(t.funding * 100, 4)}%</span>`)}
        ${block("Отрицательный фандинг (шорты платят)", by((t) => +t.funding, 1), (t) => `<span>${fmt(t.funding * 100, 4)}%</span>`)}
        <p class="svc-note">Нажмите на пару, чтобы найти её в «Рынках».</p>`,
      );
      $("svcBody").querySelectorAll("[data-sym]").forEach(
        (b) =>
          (b.onclick = () =>
            goApp("markets", () => {
              const f = $("filter");
              if (f) {
                f.value = b.dataset.sym.replace(/USDT$/, "");
                f.dispatchEvent(new Event("input", { bubbles: true }));
              }
            })),
      );
    },
  };

  SCREENS.export = {
    title: "Экспорт сделок",
    async draw() {
      render(
        "Экспорт сделок",
        `<p class="svc-note">Бот пришлёт CSV со всеми закрытыми сделками (время UTC, пара, сторона, объём, вход, выход, P&L, причина) в ваш чат Telegram.</p>
        ${err}<button class="svc-btn svc-accent svc-wide" id="svcGo">${icon("export")}Отправить CSV в чат</button>`,
      );
      $("svcGo").onclick = busy($("svcGo"), async () => {
        const r = await api("export", {});
        toast(`Отправлено: ${r.file} · сделок ${r.rows}`);
      });
    },
  };

  SCREENS.report = {
    title: "Отчёт в чат",
    async draw() {
      render(
        "Отчёт в чат",
        `<p class="svc-note">Сводка: капитал, изменение за день, открытые позиции, заявки за сегодня. Ежедневную отправку включите в «Уведомлениях».</p>
        ${err}<button class="svc-btn svc-accent svc-wide" id="svcGo">${icon("report")}Прислать сейчас</button>
        <button class="svc-btn svc-wide" data-open="notifications">${icon("bell")}Ежедневный отчёт</button>`,
      );
      bindRows();
      $("svcGo").onclick = busy($("svcGo"), async () => {
        await api("report", {});
        toast("Отчёт отправлен в чат");
      });
    },
  };

  SCREENS.notifications = {
    title: "Уведомления",
    async draw() {
      const hours = Array.from({ length: 24 }, (_, h) => `<option value="${h}" ${h === prefs.report_hour ? "selected" : ""}>${String(h).padStart(2, "0")}:00</option>`).join("");
      render(
        "Уведомления",
        `${toggle("bell", "Ценовые оповещения", "nAl", prefs.alerts_on, "сообщение в Telegram при пересечении цены")}
        ${toggle("report", "Ежедневный личный отчёт", "nRep", prefs.report)}
        <label class="svc-row">${icon("clock")}<span class="svc-row-t">Время отчёта<small>${tzLabel(prefs.tz_offset_min)}</small></span>
        <select id="nHour" class="svc-select">${hours}</select></label>
        ${row("clock", "Взять часовой пояс устройства", tzLabel(browserTz()), 'id="nTz"', false)}
        ${row("bell", "Мои оповещения о цене", "", 'data-open="alerts"')}
        <p class="svc-note">Сигналы и сделки бот присылает всем операторам всегда — это часть контроля риска.</p>`,
      );
      bindRows();
      const save = (patch) =>
        savePrefs(patch).then(
          () => toast("Сохранено"),
          (e) => toast(e.message),
        );
      $("nAl").onchange = () => save({ alerts_on: $("nAl").checked });
      $("nRep").onchange = () => save({ report: $("nRep").checked, tz_offset_min: prefs.tz_offset_min || browserTz() });
      $("nHour").onchange = () => save({ report_hour: +$("nHour").value });
      $("nTz").onclick = async () => (await savePrefs({ tz_offset_min: browserTz() }), show("notifications", {}));
    },
  };


  SCREENS.pin = {
    title: "Финансовый PIN",
    async draw() {
      render(
        "Финансовый PIN",
        `<p class="svc-note">PIN нужен для ${personal() ? "списания виртуальных USDT и сброса демо-счёта" : "вывода, перевода, конвертации и сброса демо-счёта"}. После 5 ошибок ввод блокируется на 10 минут.</p>
        <form class="svc-form" id="svcF">${me.pin_set ? field("Текущий PIN", "pOld", 'type="password" inputmode="numeric" maxlength="8"') : ""}
        ${field(me.pin_set ? "Новый PIN (пусто — отключить)" : "Новый PIN, 4–8 цифр", "pNew", 'type="password" inputmode="numeric" maxlength="8"')}
        ${err}<button class="svc-btn svc-accent">${me.pin_set ? "Изменить" : "Включить"}</button></form>`,
      );
      $("svcF").onsubmit = busy($("svcF").querySelector("button"), async () => {
        const r = await api("pin", { pin: $("pNew").value, old: $("pOld")?.value });
        me.pin_set = r.pin_set;
        toast(r.pin_set ? "PIN сохранён" : "PIN отключён");
        back();
      });
    },
  };

  SCREENS.keys = {
    title: "Подключение биржи",
    async draw() {
      const x = me.exchange;
      const warn = [];
      if (x && !x.error) {
        if (!x.ips?.length) warn.push("Нет белого списка IP — привяжите ключ к IP сервера.");
        if (x.withdraw) warn.push("У ключа есть право вывода — пересоздайте ключ без него.");
        if (x.read_only) warn.push("Ключ только для чтения — бот не сможет торговать.");
      }
      const perms = x?.permissions ? Object.entries(x.permissions).map(([k, v]) => `${esc(k)}: ${esc([].concat(v).join(", "))}`).join("<br>") : "";
      render(
        "Подключение биржи",
        `<div class="svc-card"><p>Режим: <b>${{ paper: "демо (виртуальный счёт на реальных котировках)", testnet: "testnet", live: "реальный счёт" }[me.mode]}</b></p>
        ${me.mode === "live" ? `<p>Реальная торговля подтверждена: <b>${me.live_confirmed ? "да" : "нет"}</b></p>` : ""}
        <p>Ключ: <b>${esc(me.key_hint || "не подключён")}</b></p>
        ${x?.error ? `<p class="svc-red">${esc(x.error)}</p>` : ""}
        ${perms ? `<p class="svc-muted">${perms}</p>` : ""}
        ${x?.ips?.length ? `<p>IP: ${esc(x.ips.join(", "))}</p>` : ""}${x?.expires ? `<p>Действует до: ${esc(x.expires)}</p>` : ""}</div>
        ${warn.map((w) => `<p class="svc-note svc-red">${w}</p>`).join("")}
        ${paper() ? '<p class="svc-note">В демо-режиме ключи не нужны. Переход на testnet/live — переменная TRADING_MODE на сервере.</p>' : `<button class="svc-btn svc-wide" id="svcRe">${icon("key")}Переподключить ключи</button>`}`,
      );
      if ($("svcRe")) $("svcRe").onclick = () => (close(), $("settings")?.click());
    },
  };

  SCREENS.fees = {
    title: "Мои комиссии",
    async draw() {
      const f = me.exchange?.fees;
      render(
        "Мои комиссии",
        `<div class="svc-card">${
          f
            ? `<p>Тейкер: <b>${fmt(f.taker * 100, 4)}%</b></p><p>Мейкер: <b>${fmt(f.maker * 100, 4)}%</b></p><p class="svc-muted">USDT-перпетуалы, по данным биржи${me.exchange.vip ? " · " + esc(me.exchange.vip) : ""}</p>`
            : `<p>Модель комиссии: <b>${fmt(me.fee_bps / 100, 4)}%</b> на сторону</p><p class="svc-muted">${paper() ? "Демо-счёт списывает её на входе и выходе, как биржа." : "Ставки биржи недоступны — используется модель."}</p>`
        }</div>
        <p class="svc-note">Комиссия учитывается в риске: калькулятор позиции и риск-менеджер считают убыток на стопе вместе с ней.</p>
        <button class="svc-btn svc-wide" data-open="calc">${icon("calc")}Калькулятор позиции</button>`,
      );
      bindRows();
    },
  };

  SCREENS.activity = {
    title: "Журнал действий",
    async draw() {
      const s = await api("state");
      const list = (s.activity || [])
        .map(
          (a) => `<div class="svc-alert"><div><b>${esc(a.action)}</b><small>${new Date(a.ts * 1000).toLocaleString("ru-RU")} · ${a.mine ? "вы" : "другой оператор"} · ${esc(a.mode)}</small></div>
          <span class="${a.status === "ok" ? "svc-green" : a.status === "rejected" ? "svc-red" : "svc-muted"}">${esc(a.status)}</span></div>`,
        )
        .join("");
      const note = personal() ? "Действия в вашем личном демо-счёте." : "Здесь видны сделки, закрытия, остановки и смена ключей всех операторов.";
      render("Журнал действий", `<p class="svc-note">${note}</p>${list || '<p class="svc-muted">Пока пусто</p>'}`);
    },
  };

  SCREENS.help = {
    title: "Справка",
    async draw() {
      const qa = personal() ? [
        ["Как устроен мой счёт?", "У вас отдельный баланс и история сделок. Цены поступают с Bybit, а заявки исполняются в симуляторе. Пополнение и списание меняют только виртуальный баланс."],
        ["Как проверить идею?", "На главной нажмите «Агенты» для разбора пары. В разделе «Стратегии» проверьте результат на истории. Прошлая доходность не гарантирует будущую прибыль."],
        ["Зачем финансовый PIN?", "PIN защищает списание виртуальных USDT и сброс счёта. Настройте его в разделе «Безопасность» профиля."],
        ["Что делает «Аварийная остановка»?", "Она блокирует новые сделки и закрывает позиции в вашем симуляторе. Проверьте состояние счёта в разделе «Активы»."],
      ] : [
        ["Это реальные деньги?", "Нет, пока сервер в демо-режиме (TRADING_MODE=paper): виртуальный счёт на реальных котировках. Реальная торговля включается только владельцем на сервере."],
        ["Как работает Автотрейдинг?", "Агенты ищут пары по обороту и спреду, а сделки проходят через риск-менеджер: стоп обязателен, размер от стопа, дневные лимиты и аварийная остановка."],
        ["Что такое миссия?", "«Возьми X → сделай Y»: бюджет — максимальный убыток миссии, цель — капитал, к которому ведут агенты. Запуск кнопкой, без ИИ-ключа."],
        ["Зачем финансовый PIN?", "Второй барьер перед выводом, переводом, конвертацией и сбросом демо-счёта, даже если кто-то получит доступ к вашему Telegram."],
        ["Почему нельзя вывести через бота?", "Ключ бота принимается только без права вывода. Это защищает средства при утечке ключа."],
        ["Как работают оповещения о цене?", "Сервер проверяет цены каждые 20 секунд и пишет вам в Telegram один раз, когда цена пересекает уровень."],
        ["Что делает «Аварийная остановка»?", "Останавливает новые сделки, отменяет заявки и закрывает позиции по рынку. Снять — «Снять паузу» в Активах."],
      ];
      render("Справка", qa.map(([q, a]) => `<details class="svc-qa"><summary>${q}</summary><p>${a}</p></details>`).join(""));
    },
  };

  SCREENS.about = {
    title: "О приложении",
    async draw() {
      const rel = document.querySelector("meta[name=release]")?.content || "local";
      render(
        "О приложении",
        `<div class="svc-card"><p>Сборка: <b>${esc(rel)}</b></p><p>Режим: <b>${esc(me.mode)}</b></p>
        <p>Telegram WebApp: ${esc(tg?.version || "—")} · ${esc(tg?.platform || "—")}</p></div>
        <p class="svc-note">${personal() ? "Личный демо-счёт с котировками Bybit. Все сделки моделируются без участия реальных средств." : "Закрытый торговый терминал для разрешённых Telegram-аккаунтов. Котировки поступают через API биржи."}</p>`,
      );
    },
  };

  // ---------- старт ----------
  async function boot() {
    mount();
    if (!tg?.initData) return;
    try {
      prefs = await api("prefs");
      applyPrefs();
      const m = await loadMe();
      if (m.user.photo_url) $("svcAvatar").innerHTML = `<img src="${esc(m.user.photo_url)}" alt="" referrerpolicy="no-referrer">`;
    } catch {
      /* терминал сам покажет экран доступа */
    }
  }
  window.Services = { open, close, icon, list: () => SERVICES.filter(available).map(({ id, t }) => ({ id, title: t })) };
  document.readyState === "loading" ? document.addEventListener("DOMContentLoaded", boot) : boot();
})();
