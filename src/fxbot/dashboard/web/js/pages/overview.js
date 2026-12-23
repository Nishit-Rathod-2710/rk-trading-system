// Overview: hero (equity, today's P/L, balance) with a summary card (price, open risk, counts), risk gauges, open positions with Close,
// pending orders (trades that need an approval on top, with countdown), live event feed (PLAN 4.2 item 1). The status bar and STOP ALL live in the header (app.js).

import { api } from "../api.js";
import { cleanSeries, createChart, toSec } from "../charts.js";
import { answerApproval, approvalSummary, closeAll, closePosition, pause, resume, stopAll } from "../actions.js";
import {
  badge, busyWhile, card, clear, el, errorBox, fmtDuration, fmtMoney, fmtNum, fmtPct, fmtPrice, fmtRelative, gauge, isNum,
  loading, parseTime, pnl, rSpan, sideBadge, table, timeEl, fill, cssVar, PENDING_EVERY_MS, pendingBadge, pendingNotes,
} from "../ui.js";

export function mount(root, { store }) {
  const eyebrowBox = el("div", { class: "row" });
  const figureBox = el("div", { class: "hero-figure num", "aria-live": "off" }, "-");
  const leadBox = el("p", { class: "lead" });
  const summaryBox = el("div", { class: "summary-body" });
  const gaugesBox = el("div", { class: "grid", style: "gap:24px" });
  const posBox = el("div");
  const apprBox = el("div");
  const pendingBox = el("div", null, loading());
  const feed = el("ol", { class: "feed", "aria-live": "polite", "aria-relevant": "additions", "aria-label": "Live events, newest first" });
  const pauseBtn = el("button", { class: "btn", type: "button" }, "Pause");
  const closeAllBtn = el("button", { class: "btn small", type: "button", onclick: () => closeAll() }, "Close all");

  // Small price chart (last bars of the entry timeframe) with a button to the full Chart page.
  const miniBox = el("div", { class: "chart-box mini is-loading", role: "img", "aria-label": "XAUUSD price chart, last bars" });
  const miniInfo = el("div", { class: "small muted", role: "status" });
  const miniCard = el("section", { class: "card mini-chart-card", "aria-labelledby": "ov-mini-title" },
    el("div", { class: "card-head" }, el("h2", { id: "ov-mini-title" }, "XAUUSD chart"), el("span", { class: "spacer" }),
      el("a", { class: "btn small", href: "#/chart" }, "Open chart")),
    el("div", { class: "card-body mini-body" }, miniBox, miniInfo));

  pauseBtn.addEventListener("click", busyWhile(pauseBtn, () => (store.status && store.status.paused ? resume() : pause())));

  root.append(
    el("section", { class: "hero", "aria-labelledby": "ov-title" },
      el("div", { class: "hero-main" },
        el("div", { class: "eyebrow" }, el("h1", { id: "ov-title" }, "Overview"), eyebrowBox),
        el("div", null, el("div", { class: "hero-label" }, "Equity"), figureBox),
        leadBox,
        el("div", { class: "hero-actions" }, pauseBtn,
          el("button", { class: "btn danger", type: "button", onclick: () => stopAll() }, "STOP ALL"))),
      miniCard,
      el("aside", { class: "card featured summary-card", "aria-label": "Market and limits" }, summaryBox)),
    el("div", { class: "stack" },
      card("Open positions", posBox, { id: "ov-positions", flush: true, actions: closeAllBtn }),
      el("div", { class: "grid ov-lower" },
        card("Risk limits", gaugesBox, { id: "ov-gauges" }),
        card("Pending orders", [apprBox, pendingBox], { id: "ov-pending", flush: true,
          actions: el("a", { class: "btn small", href: "#/trades" }, "Details") }),
        card("Live events", feed, { id: "ov-feed", flush: true }))));

  const digits = () => (store.status && store.status.digits) || 2;
  const cur = () => (store.status && store.status.currency) || "USD";

  let prevBid = null;
  function renderStatus(s) {
    if (!s) { fill(leadBox, "Waiting for status..."); fill(summaryBox, el("div", { class: "loading" }, "Waiting for status...")); return; }
    pauseBtn.textContent = s.paused ? "Resume" : "Pause";
    pauseBtn.setAttribute("aria-label", s.paused ? "Resume new entries" : "Pause new entries");
    fill(eyebrowBox,
      s.account === "LIVE" ? badge("LIVE account", "live") : badge("DEMO account", "info"),
      badge(s.symbol || "XAUUSD", "", { plain: true }));
    fill(figureBox, fmtMoney(s.equity), s.currency ? el("span", { class: "unit" }, s.currency) : null);
    fill(leadBox,
      el("span", null, "Today ", pnl(s.today_pnl), " (", pnl(s.today_pnl_pct, { suffix: " %" }), ")"),
      el("span", null, "Balance ", el("span", { class: "num" }, fmtMoney(s.balance, s.currency))),
      el("span", null, "Free margin ", el("span", { class: "num" }, fmtMoney(s.margin_free))));
    const row = (k, v) => el("div", null, el("dt", null, k), el("dd", null, v));
    // brief green / red flash when the bid moves (the arrow-free price itself stays the source of truth)
    const tick = isNum(prevBid) && isNum(s.bid) && s.bid !== prevBid ? (s.bid > prevBid ? " tick-up" : " tick-down") : "";
    prevBid = s.bid;
    fill(summaryBox,
      el("div", null,
        el("div", { class: "tile-label" }, `${s.symbol || "XAUUSD"} bid`),
        el("div", { class: "figure" + tick }, fmtPrice(s.bid, s.digits)),
        el("div", { class: "tile-sub" }, "Spread " + fmtNum(s.spread, s.digits))),
      el("dl", { class: "summary-list" },
        row("Open risk", `${fmtPct(s.open_risk_pct)} of ${fmtPct(s.open_risk_cap_pct)}`),
        row("Trades today", `${s.trades_today} of ${s.max_trades_per_day}`),
        row("Positions open", `${s.positions} of ${s.max_positions}`),
        row("Mode", String(s.mode || "-").replace("_", "-"))));
    fill(gaugesBox, 
      gauge("Daily loss", s.daily_loss_pct, s.daily_loss_limit_pct),
      gauge("Total drawdown", s.total_drawdown_pct, s.total_drawdown_limit_pct),
      gauge("Open risk", s.open_risk_pct, s.open_risk_cap_pct),
      gauge("Positions", s.positions, s.max_positions, (v) => (isNum(v) ? String(v) : "-")));
  }

  function renderPositions(list) {
    const focusedTicket = document.activeElement && document.activeElement.dataset ? document.activeElement.dataset.ticket : null;
    closeAllBtn.disabled = list.length === 0;
    const now = Date.now();
    fill(posBox, table([
      { label: "Ticket", render: (p) => el("span", { class: "num" }, String(p.ticket)) },
      { label: "Side", render: (p) => sideBadge(p.side) },
      { label: "Lots", align: "r", render: (p) => fmtNum(p.volume, 2) },
      { label: "Open", align: "r", render: (p) => fmtPrice(p.open_price, digits()) },
      { label: "Now", align: "r", render: (p) => fmtPrice(p.current_price, digits()) },
      { label: "SL", align: "r", render: (p) => el("span", null, fmtPrice(p.sl, digits()), p.breakeven ? el("span", { class: "muted small" }, " BE") : null) },
      { label: "TP", align: "r", render: (p) => fmtPrice(p.tp, digits()) },
      { label: "P/L", align: "r", render: (p) => pnl(p.profit) },
      { label: "Swap", align: "r", hide: true, render: (p) => pnl(p.swap) },
      { label: "R", align: "r", render: (p) => rSpan(p.r_multiple) },
      { label: "Risk", align: "r", hide: true, render: (p) => fmtPct(p.risk_pct) },
      { label: "Age", align: "r", render: (p) => {
        const d = parseTime(p.opened_at);
        return el("span", { class: "num", title: d ? d.toISOString() : "" }, d ? fmtDuration((now - d.getTime()) / 1000) : "-");
      } },
      { label: "", render: (p) => el("button", { class: "btn small", type: "button", dataset: { ticket: String(p.ticket) },
        "aria-label": `Close position ${p.ticket}`, onclick: () => closePosition(p, digits()) }, "Close") },
    ], list, { empty: "No open positions.", caption: "Open positions", stackOnMobile: true }));
    if (focusedTicket) {
      const b = posBox.querySelector(`button[data-ticket="${CSS.escape(focusedTicket)}"]`);
      if (b) b.focus();
    }
  }

  function renderApprovals(list) {
    clear(apprBox);
    for (const a of list) {
      const cd = el("span", { class: "countdown badge warn plain", dataset: { expires: a.expires_at } }, "");
      const buttons = el("div", { class: "row" },
        el("button", { class: "btn primary small", type: "button", onclick: () => answer(a, "approve") },
          a.suggested_factor < 1 ? "Approve (half, suggested)" : "Approve"),
        a.suggested_factor < 1 ? null : el("button", { class: "btn small", type: "button", onclick: () => answer(a, "half") }, "Approve half"),
        el("button", { class: "btn small", type: "button", onclick: () => answer(a, "reject") }, "Reject"));
      apprBox.append(el("article", { class: "approval", "aria-label": `Approval ${a.id}` },
        el("div", { class: "approval-title" }, badge("Needs approval", "warn"), sideBadge(a.side), a.symbol, el("span", { class: "muted small" }, "#" + a.id),
          el("span", { style: "flex:1" }), cd),
        approvalSummary(a, cur(), digits()),
        a.reasons && a.reasons.length ? el("ul", null, a.reasons.slice(0, 5).map((r) => el("li", null, r))) : null,
        (a.notes || []).length ? el("div", { class: "small muted" }, a.notes.join(" | ")) : null,
        buttons));
    }
    tickCountdowns();
  }

  async function answer(a, action) {
    for (const b of apprBox.querySelectorAll("button")) b.disabled = true;
    await answerApproval(a, action);
    for (const b of apprBox.querySelectorAll("button")) b.disabled = false;
  }

  // Trades the bot is waiting to open (view only). Approvals are left out: they are listed above with their buttons.
  function renderPending(d) {
    const items = d.items.filter((i) => i.kind !== "approval");
    const price = (v) => fmtPrice(v, digits());
    fill(pendingBox, pendingNotes(d),
      items.map((i) => el("article", { class: "pending-item" },
        el("div", { class: "approval-title" }, i.side ? sideBadge(i.side) : null, i.name + (i.timeframe ? ` (${i.timeframe})` : "")),
        el("div", { class: "row small" }, pendingBadge(i),
          i.expires_at ? el("span", { class: "muted num", title: i.expires_at }, "Expires " + fmtRelative(i.expires_at)) : null),
        i.level === null ? null : el("div", { class: "small num" },
          `Entry ${price(i.level)} | SL ${price(i.sl)} | TP ${price(i.tp)}` + (isNum(i.lots) ? ` | up to ${fmtNum(i.lots, 2)} lots` : "")),
        el("div", { class: "small muted" }, i.status))),
      items.length || store.approvals.size ? null
        : el("div", { class: "empty" }, "Nothing is waiting right now. An entry appears when a strategy spots a setup."));
  }

  let ptoken = 0;
  async function loadPending() {
    const my = ++ptoken;
    try {
      const d = await api.get("/api/pending", null, { quiet: true });
      if (my === ptoken) renderPending(d);
    } catch (e) {
      if (my === ptoken) fill(pendingBox, errorBox(e));
    }
  }

  function tickCountdowns() {
    for (const n of apprBox.querySelectorAll("[data-expires]")) {
      const d = parseTime(n.dataset.expires);
      const left = d ? (d.getTime() - Date.now()) / 1000 : 0;
      n.textContent = left > 0 ? "Expires in " + fmtDuration(left) : "Expired";
      n.className = "countdown badge plain " + (left > 120 ? "warn" : "bad");
    }
  }

  function eventItem(ev) {
    return el("li", { class: ev.level || "info" },
      el("span", { class: "ev-time" }, timeEl(ev.time, "time")),
      el("span", { class: "ev-text" },
        ev.level === "critical" ? badge("CRITICAL", "bad", { plain: true }) : ev.level === "warning" ? badge("WARNING", "warn", { plain: true }) : null,
        ev.level && ev.level !== "info" ? " " : null,
        ev.text));
  }

  function renderFeed() {
    clear(feed);
    const list = store.events.slice(-100).reverse();
    if (!list.length) feed.append(el("li", { class: "empty", style: "display:block" }, "No events yet."));
    for (const ev of list) feed.append(eventItem(ev));
  }

  function onEvent(ev) {
    const empty = feed.querySelector(".empty");
    if (empty) empty.remove();
    feed.prepend(eventItem(ev));
    while (feed.children.length > 100) feed.lastChild.remove();
  }

  renderStatus(store.status);
  renderPositions(store.positionList());
  renderApprovals(store.approvalList());
  renderFeed();
  loadPending();
  const offs = [
    store.on("status", renderStatus),
    store.on("positions", renderPositions),
    store.on("approvals", (list) => { renderApprovals(list); loadPending(); }),
    store.on("event", onEvent),
  ];
  const timer = setInterval(tickCountdowns, 1000);
  const pendingTimer = setInterval(loadPending, PENDING_EVERY_MS);

  let mini = null, miniSeries = null, miniTimer = null, miniToken = 0;
  try {
    mini = createChart(miniBox, {
      handleScroll: false, handleScale: false,
      timeScale: { timeVisible: true, secondsVisible: false, borderVisible: false },
      rightPriceScale: { borderVisible: false },
    });
    miniSeries = mini.chart.addCandlestickSeries({ priceLineVisible: true, borderVisible: false });
  } catch (e) {
    fill(miniBox, el("div", { class: "empty" }, "Chart unavailable."));
    miniBox.classList.remove("is-loading");
  }
  const miniColours = () => miniSeries && miniSeries.applyOptions({
    upColor: cssVar("--chart-up"), downColor: cssVar("--chart-down"), borderVisible: false,
    wickUpColor: cssVar("--chart-up"), wickDownColor: cssVar("--chart-down") });
  async function loadMini() {
    if (!miniSeries) return;
    const token = ++miniToken;
    const tf = (store.status && store.status.timeframes && store.status.timeframes.entry) || "M15";
    try {
      const d = await api.get("/api/bars", { tf, n: 80 }, { quiet: true });
      if (token !== miniToken) return;
      miniSeries.setData(cleanSeries(d.candles.map((c) => ({ time: toSec(c.time), open: c.open, high: c.high, low: c.low, close: c.close }))));
      requestAnimationFrame(() => mini && mini.chart.timeScale().fitContent());
      miniBox.classList.remove("is-loading");
      fill(miniInfo, `${d.symbol} ${d.tf}, last ${d.candles.length} bars. Refreshes every 30 s.`);
    } catch (e) {
      miniBox.classList.remove("is-loading");
      fill(miniInfo, "Chart data is not available right now.");
    }
  }
  let ro = null;
  if (mini && window.ResizeObserver) { ro = new ResizeObserver(() => mini.chart.timeScale().fitContent()); ro.observe(miniBox); }
  miniColours();
  loadMini();
  miniTimer = setInterval(loadMini, 30000);
  const onTheme = () => miniColours();
  window.addEventListener("goldbot:theme", onTheme);

  return () => {
    offs.forEach((f) => f()); clearInterval(timer); clearInterval(pendingTimer); clearInterval(miniTimer); miniToken++; ptoken++;
    window.removeEventListener("goldbot:theme", onTheme);
    if (ro) ro.disconnect();
    if (mini) mini.destroy();
  };
}
