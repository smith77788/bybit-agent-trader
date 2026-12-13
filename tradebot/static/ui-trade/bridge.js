"use strict";
/*
 * Мост экранов UITrade к оболочке терминала (index.html + terminal.js, зона dot).
 * Делает новые экраны основными: берёт на себя секции #trade → «График», #agent → «Торговать»
 * (ордера/позиции/миссия/автотрейд-тумблер) и #account → «Активы». Ничего не меняет в terminal.js:
 * переключение идёт по атрибуту hidden, который ставит navigation() терминала. Старый DOM секций
 * скрыт через CSS (.ut-takeover) и остаётся на месте, чтобы render-функции терминала не падали.
 * Вкладки «Терминал»/«Агент» внизу переименованы в «График»/«Торговать» (текст, иконки сохранены).
 * «Услуги» остаются доступны через кнопки в шапке (services.js). Зона ui-home (#home, #markets)
 * и зона dot (#lab/Автотрейд) не трогаются.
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

  // Переменные terminal.js — классические глобальные let/function; читаем осторожно.
  const peek = (read, fallback) => {
    try {
      return read();
    } catch {
      return fallback;
    }
  };

  // Экран → секция оболочки, которую переключает navigation() терминала.
  // chart (График) живёт в #trade, trade/mission (Торговать) — в #agent, assets — в #account.
  const SCREENS = {
    chart: "trade",
    trade: "agent",
    mission: "agent",
    assets: "account",
    account: "account",
    markets: "markets",
    home: "home",
  };

  const ctx = {
    api,
    get symbol() {
      return peek(() => symbol, "BTCUSDT");
    },
    setSymbol(sym) {
      if (typeof window.choose !== "function") return;
      // Пара применяется к терминалу; экран остаётся на #trade (График).
      window.choose(sym, "trade");
    },
    go(screen) {
      if (typeof window.navigation !== "function") return;
      window.navigation(SCREENS[screen] || screen);
    },
  };

  function watch(section, screen, host) {
    let mounted = false;
    const sync = () => {
      const visible = !section.hidden;
      if (visible && !mounted) {
        mounted = true;
        screen.mount(host, ctx);
      } else if (!visible && mounted) {
        mounted = false;
        screen.unmount();
      }
    };
    new MutationObserver(sync).observe(section, { attributes: true, attributeFilter: ["hidden"] });
    sync();
  }

  function takeover(section) {
    const host = document.createElement("div");
    host.className = "ut-host";
    section.prepend(host);
    section.classList.add("ut-takeover");
    return host;
  }

  function relabel(go, text) {
    const btn = document.querySelector(`nav button[data-go="${go}"]`);
    if (!btn) return;
    // Сохраняем иконку (<svg>), меняем только текстовую подпись.
    for (const node of btn.childNodes) {
      if (node.nodeType === Node.TEXT_NODE && node.textContent.trim()) {
        node.textContent = text;
        return;
      }
    }
    btn.appendChild(document.createTextNode(text));
  }

  let installed = false;
  function install() {
    if (installed) return;
    const trade = $("trade");
    const agent = $("agent");
    const account = $("account");
    if (!trade || !agent || !account || !window.UITrade) return;
    installed = true;

    relabel("trade", "График");
    relabel("agent", "Торговать");

    watch(trade, window.UITrade.chart, takeover(trade));
    watch(agent, window.UITrade.trade, takeover(agent));
    watch(account, window.UITrade.assets, takeover(account));
  }

  function whenReady() {
    const main = document.querySelector("main");
    if (!main) return;
    const go = () => {
      if (main.hidden) return false;
      install();
      return true;
    };
    if (go()) return;
    const mo = new MutationObserver(() => go() && mo.disconnect());
    mo.observe(main, { attributes: true, attributeFilter: ["hidden"] });
  }
  if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", whenReady);
  else whenReady();
})();
