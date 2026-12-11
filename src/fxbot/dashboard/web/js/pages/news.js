// News: upcoming USD high-impact events with blackout windows, current XAU and USD sentiment with key drivers,
// latest headlines (PLAN 4.2 item 5).

import { api } from "../api.js";
import { prefs } from "../prefs.js";
import { badge, card, clear, pageHead, el, errorBox, fmtFrac, fmtNum, fmtRelative, isNum, kv, loading, table, timeEl, fill } from "../ui.js";

const REFRESH_MS = 60000;

function scoreText(v) {
  if (!isNum(v)) return el("span", { class: "muted" }, "no score");
  const word = v >= 0.5 ? "strongly bullish" : v >= 0.15 ? "bullish" : v > -0.15 ? "neutral" : v > -0.5 ? "bearish" : "strongly bearish";
  const cls = v >= 0.15 ? "pos" : v <= -0.15 ? "neg" : "flat";
  const arrow = v >= 0.15 ? "▲ " : v <= -0.15 ? "▼ " : "";
  return el("span", { class: "num " + cls }, `${arrow}${v > 0 ? "+" : ""}${fmtNum(v, 2)} (${word})`);
}

export function mount(root) {
  const st = { all: prefs.get("news.all", false) === true };
  const bannerBox = el("div");
  const sentBox = el("div", { class: "grid cols-2" });
  const evBox = el("div", null, loading());
  const hlBox = el("div", null, loading());
  const allId = "news-all";
  const allCb = el("input", { type: "checkbox", id: allId, checked: st.all });
  allCb.addEventListener("change", () => { st.all = allCb.checked; prefs.set("news.all", st.all); render(); });

  root.append(
    pageHead("News", "Economic calendar with blackout windows, XAU and USD sentiment and the latest headlines.",
      el("button", { class: "btn", type: "button", onclick: () => load() }, "Refresh")),
    el("div", { class: "stack" },
      bannerBox,
      sentBox,
      card("Economic calendar", evBox, { id: "nw-events", flush: true,
        actions: el("label", { for: allId, class: "check" }, allCb, "Show all impacts and currencies") }),
      card("Latest headlines", hlBox, { id: "nw-headlines", flush: true })));

  let data = null;

  function render() {
    if (!data) return;
    const d = data;
    const b = d.blackout || {};
    clear(bannerBox);
    if (b.active) {
      bannerBox.append(el("div", { class: "banner warn", role: "status", style: "border-radius:12px" },
        `News blackout active: no new entries until `, timeEl(b.until, "time"),
        b.event ? ` (${b.event.currency} ${b.event.title})` : ""));
    }
    const rules = d.blackout_rules || {};
    fill(sentBox, ...["XAU", "USD"].map((code) => {
      const s = (d.sentiment || {})[code];
      return card(`${code} sentiment`, !s ? el("p", { class: "muted" }, "No usable score yet.") : el("div", { class: "stack", style: "gap:8px" },
        el("div", { class: "figure" }, scoreText(s.score)),
        kv([["Confidence", fmtFrac(s.confidence)], ["Updated", el("span", null, timeEl(s.updated_at), s.stale ? " " : null,
          s.stale ? badge("stale", "warn", { plain: true }) : null)]]),
        el("div", null, el("div", { class: "small muted" }, "Key drivers"),
          (s.drivers || []).length ? el("ul", null, s.drivers.map((x) => el("li", null, x))) : el("p", { class: "muted" }, "None given."))),
      { id: "nw-sent-" + code });
    }));

    const evs = (d.events || []).filter((e) => st.all || (e.impact === "high" && (rules.currencies || ["USD"]).includes(e.currency)) || e.blocks_trading);
    fill(evBox, 
      el("p", { class: "small muted", style: "padding:0 20px 12px" },
        `Blackout: ${rules.high_minutes_before ?? "-"} min before to ${rules.high_minutes_after ?? "-"} min after high-impact ${(rules.currencies || []).join(", ")} events` +
        ((rules.always_avoid || []).length ? `; always avoided: ${rules.always_avoid.join(", ")}.` : ".")),
      table([
        { label: "Time", render: (e) => timeEl(e.time) },
        { label: "When", render: (e) => fmtRelative(e.time) },
        { label: "Cur", render: (e) => e.currency },
        { label: "Impact", render: (e) => badge(e.impact, e.impact === "high" ? "bad" : e.impact === "medium" ? "warn" : "", { plain: true }) },
        { label: "Event", render: (e) => e.title },
        { label: "Fcst / prev / actual", render: (e) => `${e.forecast || "-"} / ${e.previous || "-"} / ${e.actual || "-"}` },
        { label: "Blackout window", render: (e) => e.blocks_trading
          ? el("span", null, timeEl(e.blackout_start, "time"), " to ", timeEl(e.blackout_end, "time")) : el("span", { class: "muted" }, "none") },
      ], evs, { empty: "No events in the window.", maxHeight: 520, caption: "Economic calendar" }));

    fill(hlBox, table([
      { label: "Time", render: (h) => timeEl(h.published_at) },
      { label: "Source", render: (h) => h.source },
      { label: "Headline", render: (h) => h.link && /^https?:\/\//.test(h.link)
        ? el("a", { href: h.link, target: "_blank", rel: "noopener noreferrer" }, h.title) : h.title },
      { label: "Tags", render: (h) => (h.currencies || []).join(", ") },
    ], d.headlines || [], { empty: "No headlines.", maxHeight: 520, caption: "Headlines" }));
  }

  async function load() {
    try {
      data = await api.get("/api/news");
      render();
    } catch (e) {
      fill(evBox, errorBox(e));
    }
  }

  load();
  const timer = setInterval(load, REFRESH_MS);
  return () => clearInterval(timer);
}
