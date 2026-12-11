// Helpers around the vendored Lightweight Charts library (global LightweightCharts, loaded by index.html).
// The library's attribution logo stays on, as its licence notice asks. Colours come from the --chart-* CSS
// variables and are re-read on every theme change (goldbot:theme event), so live charts recolour without a reload.

import { cssVar } from "./ui.js";

export function lib() {
  if (!window.LightweightCharts) throw new Error("Chart library did not load (js/vendor/lightweight-charts.standalone.production.js).");
  return window.LightweightCharts;
}

/** ISO string to UTC seconds (what the library calls UTCTimestamp). */
export function toSec(iso) {
  const t = Date.parse(iso);
  return Number.isNaN(t) ? null : Math.floor(t / 1000);
}

const tickFmt = {
  date: new Intl.DateTimeFormat(undefined, { day: "2-digit", month: "short" }),
  time: new Intl.DateTimeFormat(undefined, { hour: "2-digit", minute: "2-digit" }),
  full: new Intl.DateTimeFormat(undefined, { weekday: "short", day: "2-digit", month: "short", year: "2-digit", hour: "2-digit", minute: "2-digit" }),
  year: new Intl.DateTimeFormat(undefined, { year: "numeric" }),
  month: new Intl.DateTimeFormat(undefined, { month: "short", year: "2-digit" }),
};

/** Chart options in the current theme. Times are shown in the viewer's local time zone. */
export function themeOptions() {
  return {
    layout: {
      background: { type: "solid", color: cssVar("--chart-bg") },
      textColor: cssVar("--chart-text"),
      fontFamily: getComputedStyle(document.body).fontFamily,
      attributionLogo: true,
    },
    crosshair: {
      vertLine: { color: cssVar("--chart-crosshair"), labelBackgroundColor: cssVar("--chart-text") },
      horzLine: { color: cssVar("--chart-crosshair"), labelBackgroundColor: cssVar("--chart-text") },
    },
    grid: { vertLines: { color: cssVar("--chart-grid") }, horzLines: { color: cssVar("--chart-grid") } },
    rightPriceScale: { borderColor: cssVar("--chart-grid") },
    timeScale: { borderColor: cssVar("--chart-grid") },
  };
}

export function createChart(container, extra = {}) {
  const LW = lib();
  const base = themeOptions();
  const chart = LW.createChart(container, {
    autoSize: true,
    ...base,
    crosshair: { ...base.crosshair, mode: LW.CrosshairMode.Normal },
    timeScale: { ...base.timeScale, timeVisible: true, secondsVisible: false,
      tickMarkFormatter: (time, type) => {
        const d = new Date(time * 1000);
        if (type === LW.TickMarkType.Year) return tickFmt.year.format(d);
        if (type === LW.TickMarkType.Month) return tickFmt.month.format(d);
        if (type === LW.TickMarkType.DayOfMonth) return tickFmt.date.format(d);
        return tickFmt.time.format(d);
      } },
    localization: { timeFormatter: (time) => tickFmt.full.format(new Date(time * 1000)) },
    ...extra,
  });
  const onTheme = () => chart.applyOptions(themeOptions());
  window.addEventListener("goldbot:theme", onTheme);
  return {
    chart,
    destroy() {
      window.removeEventListener("goldbot:theme", onTheme);
      chart.remove();
    },
  };
}

/** Points sorted, strictly increasing time (the library throws otherwise). */
export function cleanSeries(points) {
  const out = [];
  for (const p of points.filter((x) => x.time !== null).sort((a, b) => a.time - b.time)) {
    if (out.length && out[out.length - 1].time === p.time) out[out.length - 1] = p;
    else out.push(p);
  }
  return out;
}

/** Snap a time (seconds) to the open time of the bar that contains it; null if outside the range. */
export function snapToBar(times, t) {
  if (!times.length || t < times[0]) return null;
  let lo = 0, hi = times.length - 1;
  while (lo < hi) {
    const mid = (lo + hi + 1) >> 1;
    if (times[mid] <= t) lo = mid; else hi = mid - 1;
  }
  return times[lo];
}
