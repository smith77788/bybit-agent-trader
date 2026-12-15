"use strict";
/*
 * Мост экранов UIHome к оболочке терминала (index.html + terminal.js, зона dot).
 * Ничего не меняет в terminal.js: добавляет секцию #home и вкладку «Главная», монтирует «Рынки»
 * в существующую секцию #markets и переключает экраны по атрибуту hidden, который ставит
 * navigation() терминала. Выбор пары уходит в существующий choose() терминала.
 */
(() => {
  const tg = window.Telegram?.WebApp;
  const $ = (id) => document.getElementById(id);

  async function api(path, opts = {}) {
    if (!tg?.initData) throw Error("Откройте приложение командой /app в Telegram.");
    const method = opts.method || (opts.body === undefined ? "GET" : "POST");
    const signal = typeof AbortSignal.timeout === "function" ? AbortSignal.timeout(20000) : undefined;
    const r = await fetch("/api/" + path, {
      method,
      signal,
      cache: "no-store",
      headers: { "X-Init-Data": tg.initData, "Content-Type": "application/json" },
      body: opts.body === undefined ? undefined : JSON.stringify(opts.body),
    }).catch(() => {
      throw Error(method === "GET" ? "Нет связи с сервером" : "Ответ не получен. Проверьте состояние счёта перед повтором.");
    });
    const data = await r.json().catch(() => null);
    if (!r.ok || !data) throw Error(data?.error || "Ответ сервера недоступен · " + r.status);
    return data;
  }

  // Переменные terminal.js (let в общем глобальном окружении классических скриптов) читаем осторожно.
  const peek = (read, fallback) => {
    try {
      return read();
    } catch {
      return fallback;
    }
  };
  const SCREENS = { home: "home", markets: "markets", trade: "trade", chart: "trade", lab: "lab", autotrade: "lab", agent: "agent", assets: "account", account: "account" };
  let marketsOpts = {};
  const ctx = {
    api,
    get symbol() {
      return peek(() => symbol, "BTCUSDT");
    },
    setSymbol(sym) {
      if (typeof window.choose !== "function") return;
      const from = peek(() => pageBeforeMarkets, "trade");
      const onMarkets = peek(() => tab, "") === "markets";
      window.choose(sym, onMarkets && ["desk","lab"].includes(from) ? from : "trade");
    },
    go(screen, opts) {
      if (typeof window.navigation !== "function") return;
      marketsOpts = opts || {};
      window.navigation(SCREENS[screen] || screen);
    },
  };

  function watch(section, screen, host) {
    let mounted = false;
    const sync = () => {
      const visible = !section.hidden;
      if (visible && !mounted) {
        mounted = true;
        screen.mount(host, ctx, marketsOpts);
        marketsOpts = {};
      } else if (!visible && mounted) {
        mounted = false;
        screen.unmount();
      }
    };
    new MutationObserver(sync).observe(section, { attributes: true, attributeFilter: ["hidden"] });
    sync();
  }

  function install() {
    const main = document.querySelector("main");
    const nav = document.querySelector("nav");
    const marketsSection = $("markets");
    if (!main || !nav || !marketsSection || !window.UIHome || $("home")) return;

    const home = document.createElement("section");
    home.id = "home";
    home.className = "page uh-root";
    home.hidden = true;
    main.prepend(home);

    const tabButton = document.createElement("button");
    tabButton.dataset.go = "home";
    tabButton.innerHTML = window.UIHome.svg("home") + "Главная";
    nav.prepend(tabButton);
    nav.classList.add("uh-nav");

    const host = document.createElement("div");
    host.id = "uiMarkets";
    host.className = "uh-root";
    marketsSection.prepend(host);
    marketsSection.classList.add("uh-takeover");

    watch(home, window.UIHome.home, home);
    watch(marketsSection, window.UIHome.markets, host);
  }

  // Терминал показывает main после первой загрузки состояния. Тогда ставим мост и открываем «Главную».
  function whenReady() {
    const main = document.querySelector("main");
    if (!main) return;
    const go = () => {
      if (main.hidden) return false;
      install();
      ctx.go("home");
      return true;
    };
    if (go()) return;
    const mo = new MutationObserver(() => go() && mo.disconnect());
    mo.observe(main, { attributes: true, attributeFilter: ["hidden"] });
  }
  if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", whenReady);
  else whenReady();
})();
