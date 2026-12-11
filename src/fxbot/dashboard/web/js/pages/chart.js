// Chart page: XAUUSD candles on the entry and trend timeframes, EMA 9/36/200, the current Fibonacci leg
// and zone, S/R levels, trend lines, entry/SL/TP lines of open trades, markers for past entries/exits and
// news events (PLAN 4.2 item 2). Upcoming news (in the future, past the last candle) is listed under the chart.
// Overlays start off (a clean price chart) and the browser remembers which ones you turn on and the timeframe.

import { api } from "../api.js";
import { cleanSeries, createChart, lib, snapToBar, toSec } from "../charts.js";
import { prefs } from "../prefs.js";
import { card, pageHead, cssVar, el, errorBox, fmtPrice, fmtRelative, sideBadge, table, timeEl, fill } from "../ui.js";

const REFRESH_MS = 15000;
const OVERLAYS = [
  ["ema", "EMA 9/36/200"], ["fib", "Fibonacci"], ["sr", "S/R and trend lines"],
  ["positions", "Open trades"], ["trades", "Past trades"], ["news", "News"],
];

const OVERLAY_OFF = Object.fromEntries(OVERLAYS.map(([k]) => [k, false]));

function shorten(text, max) {
  const t = String(text || "");
  return t.length > max ? t.slice(0, max - 1).trimEnd() + "\u2026" : t;
}

export function mount(root, { store }) {
  const tfs = (store.status && store.status.timeframes) || { entry: "M15", trend: "H1" };
  const saved = prefs.get("chart", { which: "entry", show: OVERLAY_OFF });
  const which = saved.which === "trend" ? "trend" : "entry";
  const show = Object.fromEntries(OVERLAYS.map(([k]) => [k, !!(saved.show && saved.show[k])]));
  const state = { which, tf: tfs[which], show, data: null, first: true };
  const save = () => prefs.set("chart", { which: state.which, show: state.show });

  const seg = el("div", { class: "seg", role: "group", "aria-label": "Timeframe" });
  const box = el("div", { class: "chart-box is-loading", role: "img", "aria-label": "XAUUSD candlestick chart" });
  const legend = el("div", { class: "legend", "aria-hidden": "true" });
  const clearBtn = el("button", { class: "btn small ghost", type: "button" }, "Hide all");
  const info = el("div", { class: "small muted", role: "status" });
  const newsBox = el("div");
  const levelsBox = el("div");
  const boxes = {};
  const toggles = el("div", { class: "chart-toolbar", role: "group", "aria-label": "Overlays" },
    el("span", { class: "toolbar-label", "aria-hidden": "true" }, "Overlays"),
    OVERLAYS.map(([k, label]) => {
      const id = "ov-" + k;
      const cb = el("input", { type: "checkbox", id, checked: state.show[k] });
      boxes[k] = cb;
      cb.addEventListener("change", () => { state.show[k] = cb.checked; save(); syncToolbar(); draw(); });
      return el("label", { for: id, class: "check" }, cb, label);
    }),
    clearBtn);
  clearBtn.addEventListener("click", () => {
    const anyOn = OVERLAYS.some(([k]) => state.show[k]);
    for (const [k] of OVERLAYS) { state.show[k] = !anyOn; boxes[k].checked = !anyOn; }
    save(); syncToolbar(); draw();
  });
  function syncToolbar() {
    clearBtn.textContent = OVERLAYS.some(([k]) => state.show[k]) ? "Hide all" : "Show all";
    renderLegend();
  }

  root.append(
    pageHead("XAUUSD chart", "Candles with the strategy's EMAs, the Fibonacci zone, key levels and your trades.", seg),
    el("div", { class: "stack" },
      card(null, el("div", { class: "stack", style: "gap:16px" }, toggles, legend, box, info)),
      el("div", { class: "grid cols-2" },
        card("Upcoming news", newsBox, { id: "ch-news", flush: true }),
        card("Levels on the chart", levelsBox, { id: "ch-levels", flush: true }))));

  function renderSeg() {
    const t = (store.status && store.status.timeframes) || tfs;
    fill(seg, ...[["entry", t.entry], ["trend", t.trend]].map(([w, tf]) =>
      el("button", { type: "button", "aria-pressed": String(state.which === w),
        onclick: () => { if (state.which === w) return; state.which = w; state.tf = tf; state.first = true; save(); box.classList.add("is-loading"); renderSeg(); load(); } },
      `${tf} (${w})`)));
  }

  let ch;
  try {
    ch = createChart(box);
  } catch (e) {
    fill(root, errorBox(e));
    return () => {};
  }
  const LW = lib();
  const chart = ch.chart;
  // Fibonacci zone as a 10% action band: a baseline series filled between zone.high (values) and zone.low (base).
  // Created first so it sits under the candles.
  const zoneBand = chart.addBaselineSeries({ lineVisible: false, lineWidth: 1, priceLineVisible: false, lastValueVisible: false,
    crosshairMarkerVisible: false, autoscaleInfoProvider: () => null });
  const candles = chart.addCandlestickSeries({ priceLineVisible: true });
  const ema = {
    9: chart.addLineSeries({ lineWidth: 1, priceLineVisible: false, lastValueVisible: false, crosshairMarkerVisible: false }),
    36: chart.addLineSeries({ lineWidth: 1, priceLineVisible: false, lastValueVisible: false, crosshairMarkerVisible: false }),
    200: chart.addLineSeries({ lineWidth: 2, priceLineVisible: false, lastValueVisible: false, crosshairMarkerVisible: false }),
  };
  let trendSeries = [];
  let priceLines = [];

  function colours() {
    candles.applyOptions({
      upColor: cssVar("--chart-up"), downColor: cssVar("--chart-down"), borderVisible: false,
      wickUpColor: cssVar("--chart-up"), wickDownColor: cssVar("--chart-down"),
    });
    ema[9].applyOptions({ color: cssVar("--chart-ema-fast") });
    ema[36].applyOptions({ color: cssVar("--chart-ema-slow") });
    ema[200].applyOptions({ color: cssVar("--chart-ema200") });
    const zf = cssVar("--chart-zone-fill");
    zoneBand.applyOptions({ topFillColor1: zf, topFillColor2: zf, topLineColor: "rgba(0,0,0,0)",
      bottomFillColor1: "rgba(0,0,0,0)", bottomFillColor2: "rgba(0,0,0,0)", bottomLineColor: "rgba(0,0,0,0)" });
    for (const s of trendSeries) s.applyOptions({ color: cssVar("--chart-sr") });
    renderLegend();
  }

  // Legend: only the overlays that are on.
  function renderLegend() {
    const sw = (v, t) => el("span", null, el("span", { class: "sw", style: `background:${cssVar(v)}` }), t);
    const items = [];
    if (state.show.ema) items.push(sw("--chart-ema-fast", "EMA 9"), sw("--chart-ema-slow", "EMA 36"), sw("--chart-ema200", "EMA 200"));
    if (state.show.fib) items.push(sw("--chart-fib", "Fib level"),
      el("span", null, el("span", { class: "sw band", style: `background:${cssVar("--chart-zone-fill")}` }), "Fib zone"));
    if (state.show.sr) items.push(sw("--chart-sr", "S/R and trend lines"));
    if (state.show.positions) items.push(sw("--chart-entry", "Entry"), sw("--chart-sl", "SL"), sw("--chart-tp", "TP"));
    if (state.show.trades) items.push(sw("--chart-entry", "Past entry (arrow)"), sw("--chart-text", "Past exit (square)"));
    if (state.show.news) items.push(sw("--chart-sl", "High-impact news"), sw("--chart-muted", "Other news"));
    fill(legend, items);
    legend.hidden = items.length === 0;
  }

  function line(price, color, title, style = LW.LineStyle.Dashed, width = 1) {
    priceLines.push(candles.createPriceLine({ price, color, lineWidth: width, lineStyle: style, axisLabelVisible: true, title }));
  }

  function draw() {
    const d = state.data;
    if (!d) return;
    const digits = d.digits || 2;
    for (const pl of priceLines) candles.removePriceLine(pl);
    priceLines = [];
    for (const s of trendSeries) chart.removeSeries(s);
    trendSeries = [];

    const bars = cleanSeries(d.candles.map((c) => ({ time: toSec(c.time), open: c.open, high: c.high, low: c.low, close: c.close })));
    candles.setData(bars);
    const times = bars.map((b) => b.time);
    for (const k of ["9", "36", "200"]) {
      const pts = state.show.ema ? cleanSeries(((d.ema || {})[k] || []).map((p) => ({ time: toSec(p.time), value: p.value }))) : [];
      ema[k].setData(pts);
    }

    const z = state.show.fib && d.fib && d.fib.zone;
    if (z && Number.isFinite(z.low) && Number.isFinite(z.high) && times.length) {
      zoneBand.applyOptions({ baseValue: { type: "price", price: Math.min(z.low, z.high) } });
      zoneBand.setData(times.map((t) => ({ time: t, value: Math.max(z.low, z.high) })));
    } else {
      zoneBand.setData([]);
    }
    if (state.show.fib && d.fib) {
      for (const lv of d.fib.levels || []) {
        const inZone = d.fib.zone && lv.ratio >= d.fib.zone.from_ratio && lv.ratio <= d.fib.zone.to_ratio;
        line(lv.price, inZone ? cssVar("--chart-zone") : cssVar("--chart-fib"),
          `Fib ${(lv.ratio * 100).toFixed(1)}%${inZone ? " zone" : ""}`, LW.LineStyle.Dashed, 1);
      }
    }
    if (state.show.sr) {
      for (const s of d.sr_levels || []) line(s.price, cssVar("--chart-sr"), `${s.kind === "support" ? "S" : "R"}${s.strength ? " x" + s.strength : ""}`, LW.LineStyle.LargeDashed);
      for (const t of d.trendlines || []) {
        const a = snapToBar(times, toSec(t.from.time)), b = snapToBar(times, toSec(t.to.time));
        if (a === null || b === null || a === b) continue;
        const s = chart.addLineSeries({ color: cssVar("--chart-sr"), lineWidth: 1, lineStyle: LW.LineStyle.Dashed,
          priceLineVisible: false, lastValueVisible: false, crosshairMarkerVisible: false });
        s.setData(cleanSeries([{ time: a, value: t.from.price }, { time: b, value: t.to.price }]));
        trendSeries.push(s);
      }
    }
    if (state.show.positions) {
      for (const p of store.positionList()) {
        const tag = `#${p.ticket} ${p.side.toUpperCase()}`;
        line(p.open_price, cssVar("--chart-entry"), tag + " entry", LW.LineStyle.Solid, 2);
        if (p.sl) line(p.sl, cssVar("--chart-sl"), tag + " SL", LW.LineStyle.Dashed, 1);
        if (p.tp) line(p.tp, cssVar("--chart-tp"), tag + " TP", LW.LineStyle.Dashed, 1);
      }
    }

    const markers = [];
    if (state.show.trades) {
      for (const m of d.markers || []) {
        const t = snapToBar(times, toSec(m.time));
        if (t === null) continue;
        const buy = m.side === "buy";
        if (m.kind === "entry") {
          markers.push({ time: t, position: buy ? "belowBar" : "aboveBar", color: cssVar("--chart-entry"),
            shape: buy ? "arrowUp" : "arrowDown", text: m.text || (buy ? "BUY" : "SELL") });
        } else {
          markers.push({ time: t, position: buy ? "aboveBar" : "belowBar", color: cssVar("--chart-text"), shape: "square", text: m.text || "exit" });
        }
      }
    }
    if (state.show.news) {
      const last = times[times.length - 1];
      for (const n of d.news || []) {
        const ts = toSec(n.time);
        if (ts === null || ts > last + 1) continue;
        const t = snapToBar(times, ts);
        if (t === null) continue;
        markers.push({ time: t, position: "aboveBar", color: n.impact === "high" ? cssVar("--chart-sl") : cssVar("--chart-muted"),
          shape: "circle", text: `${n.currency} ${shorten(n.title, 18)}` });
      }
    }
    markers.sort((a, b) => a.time - b.time);
    candles.setMarkers(markers);

    if (state.first) { chart.timeScale().fitContent(); state.first = false; }
    box.classList.remove("is-loading");
    const lastBar = d.candles[d.candles.length - 1];
    fill(info, `${d.symbol} ${d.tf}: ${d.candles.length} bars, last close ${fmtPrice(lastBar && lastBar.close, digits)} at `,
      timeEl(lastBar && lastBar.time), ". Times are in your local time zone. Refreshes every 15 s.");
    renderSide(d, digits);
  }

  function renderSide(d, digits) {
    const now = Date.now();
    const upcoming = (d.news || []).filter((n) => Date.parse(n.time) > now);
    fill(newsBox, table([
      { label: "Time", render: (n) => timeEl(n.time) },
      { label: "In", render: (n) => fmtRelative(n.time) },
      { label: "Event", render: (n) => `${n.currency} ${n.title}` },
      { label: "Impact", render: (n) => n.impact },
    ], upcoming, { empty: "No upcoming events in range." }));
    const rows = [];
    if (d.fib) for (const lv of d.fib.levels || []) rows.push({ what: `Fib ${(lv.ratio * 100).toFixed(1)}% (${d.fib.direction} leg)`, price: lv.price });
    for (const s of d.sr_levels || []) rows.push({ what: `${s.kind}${s.strength ? ", strength " + s.strength : ""}`, price: s.price });
    for (const p of store.positionList()) {
      rows.push({ what: el("span", null, sideBadge(p.side), ` #${p.ticket} entry`), price: p.open_price });
      rows.push({ what: `#${p.ticket} SL`, price: p.sl });
      rows.push({ what: `#${p.ticket} TP`, price: p.tp });
    }
    rows.sort((a, b) => (b.price || 0) - (a.price || 0));
    fill(levelsBox, table([
      { label: "Level", render: (r) => r.what },
      { label: "Price", align: "r", render: (r) => fmtPrice(r.price, digits) },
    ], rows, { empty: "No levels.", maxHeight: 360 }));
  }

  let loadToken = 0;
  async function load() {
    const token = ++loadToken;
    try {
      const d = await api.get("/api/bars", { tf: state.tf, n: 300 }, { quiet: !state.first });
      if (token !== loadToken) return;
      state.data = d;
      draw();
    } catch (e) {
      box.classList.remove("is-loading");
      if (state.first) fill(info, errorBox(e));
    }
  }

  colours();
  syncToolbar();
  renderSeg();
  load();
  const onTheme = () => { colours(); draw(); };
  window.addEventListener("goldbot:theme", onTheme);
  const offPos = store.on("positions", () => draw());
  const timer = setInterval(load, REFRESH_MS);
  return () => {
    clearInterval(timer);
    offPos();
    window.removeEventListener("goldbot:theme", onTheme);
    ch.destroy();
  };
}
