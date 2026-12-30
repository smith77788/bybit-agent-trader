"use strict";
// Один экземпляр на экран. При обновлении сохраняем масштаб и положение курсора.
function createMarketChart(root, legend) {
  const L = window.LightweightCharts;
  if (!L) throw Error("Не загрузился график. Переоткройте терминал.");
  const css = getComputedStyle(document.documentElement);
  const palette = (token) => css.getPropertyValue(token).trim();
  const up = palette("--green"), down = palette("--red"), accent = palette("--blue");
  const chart = L.createChart(root, {
    autoSize: true,
    layout: {
      background: { color: palette("--bg") },
      textColor: palette("--quiet"),
      fontFamily: "Inter, sans-serif",
      fontSize: 10,
    },
    grid: { vertLines: { color: "#1a282d" }, horzLines: { color: "#223238" } },
    timeScale: { timeVisible: true, secondsVisible: false, borderVisible: false, rightOffset: 4 },
    rightPriceScale: { borderVisible: false, scaleMargins: { top: 0.12, bottom: 0.24 } },
    handleScroll: { vertTouchDrag: false },
    localization: { locale: "ru-RU" },
  });
  const candles = chart.addCandlestickSeries({
    upColor: up,
    downColor: down,
    wickUpColor: up,
    wickDownColor: down,
    borderVisible: false,
  });
  const volume = chart.addHistogramSeries({
    priceScaleId: "volume",
    priceLineVisible: false,
    lastValueVisible: false,
  });
  volume.priceScale().applyOptions({ scaleMargins: { top: 0.84, bottom: 0 } });
  const moving = [
    [20, palette("--gold")],
    [50, "#a890ff"],
  ].map(([period, color]) => ({
    period,
    color,
    series: chart.addLineSeries({
      color,
      lineWidth: 1,
      priceLineVisible: false,
      lastValueVisible: false,
      crosshairMarkerVisible: false,
    }),
  }));
  let key,
    digits = 2,
    lines = [],
    latest = "",
    visible = true;
  function reset() {
    key = null;
    latest = "";
    candles.setMarkers([]);
    lines.forEach((l) => candles.removePriceLine(l));
    lines = [];
    [volume, candles, ...moving.map((m) => m.series)].forEach((s) => s.setData([]));
    legend.textContent = "";
  }
  chart.subscribeCrosshairMove((event) => {
    const c = event.seriesData.get(candles);
    if (c)
      legend.textContent = `О ${c.open.toFixed(digits)}   В ${c.high.toFixed(digits)}   Н ${c.low.toFixed(digits)}   З ${c.close.toFixed(digits)}`;
    else legend.innerHTML = visible ? latest : "";
  });
  function draw(data) {
    const bars = data.candles;
    if (!bars.length) throw Error("Нет свечей по этой паре");
    const nextKey = data.symbol + ":" + data.interval;
    const changed = key !== nextKey;
    if (changed) reset();
    const last = bars.at(-1).close;
    const precision = (digits = Math.min(10, Math.max(2, 4 - Math.floor(Math.log10(last)))));
    const priceFormat = { type: "price", precision, minMove: 10 ** -precision };
    candles.applyOptions({ priceFormat });
    candles.setData(bars);
    volume.setData(
      bars.map((b) => ({
        time: b.time,
        value: b.volume,
        color: b.close >= b.open ? "#1b6558" : "#743043",
      })),
    );
    latest = moving
      .map(({ series, period, color }) => {
        let v = 0;
        series.applyOptions({ priceFormat });
        if (bars.length < period) {
          series.setData([]);
          return `<span style="color:${color}" title="Недостаточно свечей">EMA${period} н/д</span>`;
        }
        series.setData(
          bars
            .map(({ time, close }, i) => {
              v = i < period ? v + close / period : v + ((close - v) * 2) / (period + 1);
              return { time, value: v };
            })
            .slice(period - 1),
        );
        return `<span style="color:${color}">EMA${period} ${v.toFixed(precision)}</span>`;
      })
      .join("");
    legend.innerHTML = visible ? latest : "";
    const markers = data.markers
      .filter((m) => m.time >= bars[0].time)
      .map((m) => {
        // Telegram WebViews without Array.prototype.findLast still need markers.
        // The preceding filter ensures the first candle is a valid fallback.
        let i = bars.length - 1;
        while (i > 0 && bars[i].time > m.time) i--;
        const time = bars[i].time;
        if (m.kind === "entry") {
          const buy = m.side === "Buy";
          return {
            time,
            position: buy ? "belowBar" : "aboveBar",
            color: accent,
            shape: buy ? "arrowUp" : "arrowDown",
            text: buy ? "L" : "S",
          };
        }
        return {
          time,
          position: "aboveBar",
          color: m.pnl >= 0 ? up : down,
          shape: "circle",
          text: m.text,
        };
      });
    candles.setMarkers(markers);
    lines.forEach((l) => candles.removePriceLine(l));
    lines = [];
    if (data.position) {
      for (const [field, color, title] of [
        ["entry", accent, "Вход"],
        ["stop", down, "SL"],
        ["tp", up, "TP"],
      ]) {
        const price = data.position[field];
        if (price > 0) lines.push(candles.createPriceLine({ price, color, lineWidth: 1, title }));
      }
    }
    if (changed) {
      key = nextKey;
      chart
        .timeScale()
        .setVisibleLogicalRange({
          from: Math.max(0, bars.length - Math.max(42, Math.floor(root.clientWidth / 8))),
          to: bars.length + 3,
        });
    }
  }
  return {
    draw,
    reset,
    toggle() {
      visible = !visible;
      moving.forEach((m) => m.series.applyOptions({ visible }));
      legend.innerHTML = visible ? latest : "";
      return visible;
    },
  };
}
