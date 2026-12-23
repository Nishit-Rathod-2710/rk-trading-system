// Trades and performance: pending trades (what the bot is waiting to open), closed trades, stats (win rate, profit
// factor, expectancy, max drawdown, by session / direction / exit reason), equity curve, report export (PDF, Word,
// Excel, CSV) and a period picker (PLAN 4.2 item 4), plus the monthly report (PLAN G9) for a chosen calendar month
// in broker server time.

import { api } from "../api.js";
import { prefs } from "../prefs.js";
import { cleanSeries, createChart, toSec } from "../charts.js";
import { badge, card, clear, pageHead, cssVar, el, errorBox, fmtDuration, fmtFrac, fmtMoney, fmtNum, fmtPct, fmtPrice,
  fmtRelative, loading, menuButton, pnl,
  rSpan, sideBadge, table, tile, timeEl, fill } from "../ui.js";

const EVENT_LABELS = { kill_switch: "Kill switch ON", kill_switch_reset: "Kill switch reset", daily_limit: "Daily loss limit" };

function isoMonth(d) {
  return d.toISOString().slice(0, 7);
}

const EXPORTS = [["pdf", "PDF", "To read or print"], ["docx", "Word (DOCX)", "To edit or share"],
  ["xlsx", "Excel (XLSX)", "Summary and all trade fields"], ["csv", "CSV", "Raw data"]];
const PENDING_KINDS = { waiting: ["Waiting for price", "info"], scheduled: ["Scheduled", ""],
  approval: ["Needs approval", "warn"], broker: ["MT5 order", "info"] };
const PENDING_EVERY_MS = 30000;

const PERIODS = [["today", "Today"], ["week", "This week"], ["month", "This month"], ["all", "All"], ["custom", "Custom"]];

function pf(row) {
  if (row.profit_factor_infinite) return "∞ (no losses)";
  return fmtNum(row.profit_factor, 2);
}

function isoDate(d) {
  return d.toISOString().slice(0, 10);
}

export function mount(root, { store }) {
  const st = { period: "month", from: isoDate(new Date(Date.now() - 30 * 864e5)), to: isoDate(new Date()) };
  let saved = null;
  try { saved = localStorage.getItem("goldbot.trades.period"); } catch { /* storage blocked */ }
  if (saved && PERIODS.some(([p]) => p === saved)) st.period = saved;
  const range = prefs.get("trades.custom", null);
  if (range && /^\d{4}-\d{2}-\d{2}$/.test(range.from) && /^\d{4}-\d{2}-\d{2}$/.test(range.to)) { st.from = range.from; st.to = range.to; }

  const seg = el("div", { class: "seg", role: "group", "aria-label": "Period" });
  const fromIn = el("input", { type: "date", id: "tp-from", value: st.from });
  const toIn = el("input", { type: "date", id: "tp-to", value: st.to });
  const customBox = el("div", { class: "filters" },
    el("div", { class: "field" }, el("label", { for: "tp-from" }, "From"), fromIn),
    el("div", { class: "field" }, el("label", { for: "tp-to" }, "To"), toIn),
    el("button", { class: "btn", type: "button", onclick: () => {
      st.from = fromIn.value; st.to = toIn.value;
      prefs.set("trades.custom", { from: st.from, to: st.to });
      return load();
    } }, "Apply"));
  let exportRange = null; // the period on screen, so the file always matches the table
  const exporter = menuButton("Export", EXPORTS.map(([format, label, hint]) => ({ label, hint, onSelect: () => {
    const a = el("a", { download: "", href: "/api/trades?" + new URLSearchParams({ ...exportRange, format, limit: "5000" }) });
    document.body.append(a); a.click(); a.remove();
  } })), { label: "Export the closed trades of this period" });
  exporter.button.disabled = true;
  const pendingBox = el("div", null, loading());
  const tilesBox = el("div", { class: "grid tiles" });
  const breakBox = el("div", { class: "grid cols-3" });
  const tradesBox = el("div", null, loading());
  const eqBox = el("div", { class: "chart-box small", role: "img", "aria-label": "Equity curve" });
  const eqNote = el("div", { class: "small muted", style: "margin-top:10px" });
  const monthIn = el("input", { type: "month", id: "mr-month", value: isoMonth(new Date()), max: isoMonth(new Date()),
    "aria-label": "Report month", onchange: () => loadMonthly() });
  const monthBox = el("div", null, loading());

  root.append(
    pageHead("Trades and performance", "Pending orders, closed trades, performance stats, the equity curve and the monthly report.", seg, exporter.root),
    customBox,
    el("div", { class: "stack" },
      tilesBox,
      card("Pending orders", pendingBox, { id: "tr-pending", flush: true }),
      card("Equity curve", el("div", null, eqBox, eqNote), { id: "tr-equity" }),
      breakBox,
      card("Closed trades", tradesBox, { id: "tr-list", flush: true }),
      card("Monthly report", monthBox, { id: "tr-monthly",
        actions: el("div", { class: "field" }, el("label", { for: "mr-month", class: "sr-only" }, "Month"), monthIn) })));

  function renderSeg() {
    fill(seg, ...PERIODS.map(([p, label]) => el("button", { type: "button", "aria-pressed": String(st.period === p),
      onclick: () => {
        st.period = p;
        try { localStorage.setItem("goldbot.trades.period", p); } catch { /* storage blocked */ }
        renderSeg(); load();
      } }, label)));
    customBox.hidden = st.period !== "custom";
  }

  let eq = null, eqSeries = null, balSeries = null;
  try {
    eq = createChart(eqBox, { rightPriceScale: { borderVisible: false } });
    eqSeries = eq.chart.addAreaSeries({ lineWidth: 2, priceLineVisible: false });
    balSeries = eq.chart.addLineSeries({ lineWidth: 1, priceLineVisible: false, lastValueVisible: false, lineStyle: 2 });
  } catch (e) {
    fill(eqBox, errorBox(e));
  }
  function eqColours() {
    if (!eqSeries) return;
    const c = cssVar("--chart-equity");
    eqSeries.applyOptions({ lineColor: c, topColor: c + "33", bottomColor: c + "05" });
    balSeries.applyOptions({ color: cssVar("--chart-balance") });
  }

  function renderStats(s, cur) {
    fill(tilesBox, 
      tile("Net P/L", pnl(s.net_profit), `${s.trades} trades, return ${fmtPct(s.return_pct)}`),
      tile("Swap / commission", el("span", null, pnl(s.swap), " / ", pnl(s.commission)), "Already inside net P/L"),
      tile("Win rate", fmtFrac(s.win_rate, 1), `${s.wins} won, ${s.losses} lost`),
      tile("Profit factor", pf(s), `Gross ${fmtMoney(s.gross_profit)} / ${fmtMoney(s.gross_loss)}`),
      tile("Expectancy", rSpan(s.expectancy_r), `Avg win ${fmtNum(s.avg_win_r, 2)}R, avg loss ${fmtNum(s.avg_loss_r, 2)}R`),
      tile("Max drawdown", fmtPct(s.max_drawdown_pct), `Max losing streak ${s.max_consecutive_losses ?? "-"}`),
      tile("Best / worst", el("span", null, pnl(s.best_trade), " / ", pnl(s.worst_trade)), `Avg hold ${fmtDuration(s.avg_duration_s)}`),
      tile("AI cost", fmtMoney(s.ai_cost, "USD", 2), "In this period"));
    const cols = [
      { label: "Group", render: (r) => String(r.key).replace("_", " ") },
      { label: "Trades", align: "r", render: (r) => String(r.trades) },
      { label: "Win", align: "r", render: (r) => fmtFrac(r.win_rate) },
      { label: "Exp.", align: "r", render: (r) => rSpan(r.expectancy_r) },
      { label: "PF", align: "r", render: (r) => pf(r) },
      { label: "Net " + cur, align: "r", render: (r) => pnl(r.net_profit) },
    ];
    fill(breakBox, 
      card("By session", table(cols, s.by_session || [], { empty: "No trades." }), { flush: true }),
      card("By direction", table(cols, s.by_direction || [], { empty: "No trades." }), { flush: true }),
      card("By exit reason", table(cols, s.by_exit_reason || [], { empty: "No trades." }), { flush: true }));
  }

  function renderTrades(list, digits) {
    fill(tradesBox, table([
      { label: "Closed", render: (t) => timeEl(t.closed_at) },
      { label: "Ticket", render: (t) => String(t.ticket) },
      { label: "Side", render: (t) => sideBadge(t.side) },
      { label: "Lots", align: "r", render: (t) => fmtNum(t.volume, 2) },
      { label: "Open", align: "r", render: (t) => fmtPrice(t.open_price, digits) },
      { label: "Close", align: "r", render: (t) => fmtPrice(t.close_price, digits) },
      { label: "P/L", align: "r", render: (t) => pnl(t.profit) },
      { label: "Swap", align: "r", hide: true, render: (t) => pnl(t.swap) },
      { label: "Comm.", align: "r", hide: true, render: (t) => pnl(t.commission) },
      { label: "R", align: "r", render: (t) => rSpan(t.r_multiple) },
      { label: "Duration", align: "r", render: (t) => fmtDuration(t.duration_s) },
      { label: "Exit", render: (t) => String(t.exit_reason || "-").replace("_", " ") },
      { label: "Session", render: (t) => String(t.session || "-").replace("_", " ") },
      { label: "Source", render: (t) => t.source },
    ], list, { empty: "No closed trades in this period.", maxHeight: 560, caption: "Closed trades" }));
  }

  function renderPending(d) {
    const digits = (store.status && store.status.digits) || 2;
    const price = (v) => fmtPrice(v, digits);
    const notes = [];
    if (d.blocked) notes.push(el("p", { class: "pending-note" }, badge("New trades on hold", "warn"), " ", d.blocked));
    if (d.errors.length) notes.push(el("p", { class: "pending-note" }, badge("Incomplete", "warn"), " ", `Could not check: ${d.errors.join(", ")}.`));
    fill(pendingBox, notes, table([
      { label: "Type", render: (i) => { const [t, k] = PENDING_KINDS[i.kind] || [i.kind, ""]; return badge(t, k); } },
      { label: "Setup", render: (i) => i.name + (i.timeframe ? ` (${i.timeframe})` : "") },
      { label: "Side", render: (i) => (i.side ? sideBadge(i.side) : "-") },
      { label: "Entry level", align: "r", render: (i) => (i.level === null ? "Market" : price(i.level)) },
      { label: "SL", align: "r", render: (i) => price(i.sl) },
      { label: "TP", align: "r", render: (i) => price(i.tp) },
      { label: "Max lots", align: "r", render: (i) => fmtNum(i.lots, 2) },
      { label: "Status", render: (i) => el("span", { class: "pending-status" }, i.status) },
      { label: "Expires", align: "r", render: (i) => (i.expires_at ? el("span", { class: "num", title: i.expires_at }, fmtRelative(i.expires_at)) : "-") },
    ], d.items, { empty: "Nothing is waiting right now. A row appears when a strategy spots a setup.", stackOnMobile: true,
      caption: "Pending orders" }),
    el("p", { class: "small muted pending-note" }, "The bot opens these at market price when price returns to the level. "
      + "SL, TP and lots are estimates, and Jev can still make a trade smaller or skip it."));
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

  function renderMonthly(r, cur) {
    const best = r.best_trade, worst = r.worst_trade;
    const sg = r.signals, jev = r.jev, ai = r.ai;
    const budget = ai.budget_usd ? ` of ${fmtMoney(ai.budget_usd, "USD", 2)} (${fmtPct(ai.pct_of_budget, 0)})` : "";
    const note = el("div", { class: "small muted", style: "margin-bottom:16px" },
      `${r.month}, broker server time, ${r.complete ? "full month" : "month to date"}. Net P/L already includes swap and commission.`);
    const tiles = el("div", { class: "grid tiles" },
      tile("Net P/L", pnl(r.net_profit), `${r.trades} trades, return ${fmtPct(r.return_pct)}`),
      tile("Win rate", fmtFrac(r.win_rate, 1), `${r.wins} won, ${r.losses} lost`),
      tile("Profit factor", pf(r), `Gross ${fmtMoney(r.gross_profit)} / ${fmtMoney(r.gross_loss)}`),
      tile("Expectancy", rSpan(r.expectancy_r), "Per trade, net of costs"),
      tile("Max drawdown", fmtPct(r.max_drawdown_pct), "From equity snapshots"),
      tile("Swap / commission", el("span", null, pnl(r.swap), " / ", pnl(r.commission)), cur),
      tile("Best / worst", el("span", null, pnl(best ? best.profit : null), " / ", pnl(worst ? worst.profit : null)),
        best && worst ? `#${best.ticket} / #${worst.ticket}` : "No trades"),
      tile("AI cost", fmtMoney(ai.cost_usd, "USD", 2), `${ai.calls} calls${budget}`));
    const sigTable = table([
      { label: "Outcome", render: (x) => x[0] },
      { label: "Signals", align: "r", render: (x) => String(x[1]) },
    ], [["Evaluated", sg.evaluated], ["Traded", sg.traded], ["Skipped", sg.skipped], ["Paper", sg.paper],
      ["Pending", sg.pending], ["Failed", sg.failed]], { caption: "Signals by outcome" });
    const skipTable = table([
      { label: "Skip reason", render: (x) => x.reason },
      { label: "Count", align: "r", render: (x) => String(x.count) },
    ], sg.skip_reasons || [], { empty: "No skipped signals.", caption: "Top skip reasons" });
    const jevTable = table([
      { label: "Jev verdict", render: (x) => x[0] },
      { label: "Count", align: "r", render: (x) => String(x[1]) },
    ], [["Take", jev.full], ["Half size", jev.half], ["Skip", jev.skip], ["Error (AI down)", jev.errors]],
    { caption: "Jev verdicts" });
    const evTable = table([
      { label: "Time", render: (x) => timeEl(x.time) },
      { label: "Event", render: (x) => EVENT_LABELS[x.kind] || x.kind },
      { label: "By", render: (x) => x.actor },
      { label: "Reason", render: (x) => x.reason || "-" },
    ], r.events || [], { empty: "No kill switch or daily limit events.", caption: "Limit events" });
    fill(monthBox, note, tiles,
      el("div", { class: "grid cols-3", style: "margin-top:24px" },
        card("Signals", sigTable, { flush: true }), card("Top skip reasons", skipTable, { flush: true }),
        card("Jev verdicts", jevTable, { flush: true })),
      el("div", { style: "margin-top:24px" }, card("Kill switch and daily limit events", evTable, { flush: true })));
  }

  let mtoken = 0;
  async function loadMonthly() {
    const my = ++mtoken;
    if (!/^\d{4}-\d{2}$/.test(monthIn.value)) return;
    fill(monthBox, loading());
    try {
      const r = await api.get("/api/report/monthly", { month: monthIn.value });
      if (my !== mtoken) return;
      renderMonthly(r, (store.status && store.status.currency) || "USD");
    } catch (e) {
      if (my === mtoken) fill(monthBox, errorBox(e));
    }
  }

  let token = 0;
  async function load() {
    const my = ++token;
    fill(tradesBox, loading());
    const q = st.period === "custom" ? { period: "custom", from: st.from, to: st.to } : { period: st.period };
    try {
      const stats = await api.get("/api/stats", q);
      if (my !== token) return;
      const range = { from: stats.from, to: stats.to };
      exportRange = range;
      exporter.button.disabled = false;
      const [tr, eqr] = await Promise.all([
        api.get("/api/trades", { ...range, limit: 5000 }),
        api.get("/api/equity", { ...range, max_points: 1000 }),
      ]);
      if (my !== token) return;
      const cur = (store.status && store.status.currency) || eqr.currency || "USD";
      renderStats(stats, cur);
      renderTrades(tr.trades || [], (store.status && store.status.digits) || 2);
      if (eqSeries) {
        const pts = eqr.points || [];
        eqSeries.setData(cleanSeries(pts.map((p) => ({ time: toSec(p.time), value: p.equity }))));
        balSeries.setData(cleanSeries(pts.map((p) => ({ time: toSec(p.time), value: p.balance }))));
        eq.chart.timeScale().fitContent();
        const first = pts[0], last = pts[pts.length - 1];
        eqNote.textContent = pts.length
          ? `Equity (filled) and balance (dashed), ${pts.length} points. Start ${fmtMoney(first.equity, cur)}, now ${fmtMoney(last.equity, cur)}.`
          : "No equity snapshots in this period.";
      }
    } catch (e) {
      if (my === token) fill(tradesBox, errorBox(e));
    }
  }

  renderSeg();
  eqColours();
  load();
  loadMonthly();
  loadPending();
  const pendingTimer = setInterval(loadPending, PENDING_EVERY_MS);
  const offs = [store.on("approvals", loadPending)];
  const onTheme = () => eqColours(); // the chart itself (background, grid, text) recolours in charts.js
  window.addEventListener("goldbot:theme", onTheme);
  return () => {
    window.removeEventListener("goldbot:theme", onTheme);
    clearInterval(pendingTimer);
    ptoken++;
    offs.forEach((off) => off());
    exporter.destroy();
    if (eq) eq.destroy();
  };
}
