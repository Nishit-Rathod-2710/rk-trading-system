// System: health checks, loop errors, AI cost this month vs budget, audit log (who changed what, from which
// channel), log tail, links to backtest reports in reports/ (PLAN 4.2 item 7).

import { api } from "../api.js";
import { prefs } from "../prefs.js";
import { badge, card, clear, pageHead, el, errorBox, fmtDuration, fmtMoney, gauge, isNum, kv, loading, table, timeEl, fill } from "../ui.js";

const REFRESH_MS = 15000;

export function mount(root) {
  const healthBox = el("div", null, loading());
  const loopsBox = el("div", null, loading());
  const errorsBox = el("div", null, loading());
  const costBox = el("div", null, loading());
  const auditBox = el("div", null, loading());
  const logBox = el("pre", { class: "logbox", tabindex: "0", "aria-label": "Log tail" }, "Loading...");
  const reportsBox = el("div", null, loading());
  const CHANNELS = ["", "dashboard", "telegram", "mt5_panel", "system"];
  const LINES = ["100", "200", "500", "1000"];
  // Remembered in this browser: audit channel and log lines.
  const saved = prefs.get("system", { channel: "", lines: "200" });
  const pref = { channel: CHANNELS.includes(saved.channel) ? saved.channel : "", lines: LINES.includes(String(saved.lines)) ? String(saved.lines) : "200" };
  const audit = { channel: pref.channel, entries: [], hasMore: false };

  const chanSel = el("select", { id: "au-channel" }, CHANNELS.map((c) =>
    el("option", { value: c, selected: c === pref.channel }, c || "All channels")));
  chanSel.addEventListener("change", () => { audit.channel = pref.channel = chanSel.value; prefs.set("system", pref); loadAudit(true); });
  const logN = el("select", { id: "log-n" }, LINES.map((n) => el("option", { value: n, selected: n === pref.lines }, n + " lines")));
  logN.addEventListener("change", () => { pref.lines = logN.value; prefs.set("system", pref); loadLogs(); });

  root.append(
    pageHead("System", "Health checks, loops, recent errors, AI spend, the audit log and the bot's log.",
      el("button", { class: "btn", type: "button", onclick: () => loadAll() }, "Refresh")),
    el("div", { class: "stack" },
      el("div", { class: "grid cols-2" },
        card("Health checks", healthBox, { id: "sy-health", flush: true }),
        card("AI cost this month", costBox, { id: "sy-cost" })),
      card("Loops", loopsBox, { id: "sy-loops", flush: true }),
      card("Recent errors", errorsBox, { id: "sy-errors", flush: true }),
      card("Audit log", auditBox, { id: "sy-audit", flush: true,
        actions: el("div", { class: "row" }, el("label", { for: "au-channel", class: "sr-only" }, "Channel"), chanSel) }),
      el("div", { class: "grid main-side" },
        card("Log tail", logBox, { id: "sy-log", flush: true,
          actions: el("div", { class: "row" }, el("label", { for: "log-n", class: "sr-only" }, "Lines"), logN,
            el("button", { class: "btn small", type: "button", onclick: loadLogs }, "Reload")) }),
        card("Backtest reports", reportsBox, { id: "sy-reports", flush: true }))));

  async function loadHealth() {
    try {
      const h = await api.get("/api/health", null, { quiet: true });
      fill(healthBox, 
        el("div", { style: "padding:4px 20px 20px" }, kv([
          ["Overall", h.ok ? badge("healthy", "ok") : badge("problem", "bad")],
          ["Version", h.version || "-"],
          ["Started", timeEl(h.started_at, "full")],
          ["Uptime", fmtDuration(h.uptime_s)],
        ])),
        table([
          { label: "Check", render: (c) => c.name.replace(/_/g, " ") },
          { label: "State", render: (c) => (c.ok ? badge("ok", "ok") : badge("problem", "bad")) },
          { label: "Detail", render: (c) => c.detail || "-" },
          { label: "Checked", render: (c) => timeEl(c.checked_at, "time") },
        ], h.checks || [], { caption: "Health checks" }));
      fill(loopsBox, table([
        { label: "Loop", render: (l) => l.name },
        { label: "State", render: (l) => (l.ok ? badge("ok", "ok") : badge("error", "bad")) },
        { label: "Every", align: "r", render: (l) => (isNum(l.interval_s) ? fmtDuration(l.interval_s) : "-") },
        { label: "Last run", render: (l) => timeEl(l.last_run_at, "time") },
        { label: "Errors 24h", align: "r", render: (l) => String(l.errors_24h ?? 0) },
        { label: "Last error", render: (l) => (l.last_error ? el("span", null, timeEl(l.last_error_at), " ", l.last_error) : "-") },
      ], h.loops || [], { empty: "No loop data.", caption: "Loops" }));
      fill(errorsBox, table([
        { label: "Time", render: (e) => timeEl(e.time, "full") },
        { label: "Source", render: (e) => e.source },
        { label: "Message", render: (e) => el("span", { class: "small" }, e.message) },
      ], h.recent_errors || [], { empty: "No recent errors.", maxHeight: 300, caption: "Recent errors" }));
    } catch (e) {
      fill(healthBox, errorBox(e));
    }
  }

  async function loadCost() {
    try {
      const c = await api.get("/api/ai-cost", null, { quiet: true });
      fill(costBox, el("div", { class: "stack", style: "gap:12px" },
        isNum(c.budget_usd)
          ? gauge(`Spend in ${c.month}`, c.total_usd, c.budget_usd, (v) => fmtMoney(v, "USD"))
          : el("p", null, `Spend in ${c.month}: ${fmtMoney(c.total_usd, "USD")} (no budget set)`),
        kv([["Calls", String(c.calls)], ["Errors", String(c.errors)]]),
        table([
          { label: "Kind", render: (k) => k.kind },
          { label: "Calls", align: "r", render: (k) => String(k.calls) },
          { label: "Errors", align: "r", render: (k) => String(k.errors ?? 0) },
          { label: "Cost", align: "r", render: (k) => "$" + k.cost_usd.toFixed(4) },
        ], c.by_kind || [], { caption: "AI cost by kind" }),
        el("details", null, el("summary", null, "By day"), table([
          { label: "Date", render: (d) => d.date },
          { label: "Calls", align: "r", render: (d) => String(d.calls) },
          { label: "Cost", align: "r", render: (d) => "$" + d.cost_usd.toFixed(4) },
        ], c.by_day || [], { maxHeight: 260, caption: "AI cost by day" }))));
    } catch (e) {
      fill(costBox, errorBox(e));
    }
  }

  async function loadAudit(reset) {
    if (reset) { audit.entries = []; audit.hasMore = false; }
    const before = !reset && audit.entries.length ? audit.entries[audit.entries.length - 1].id : null;
    try {
      const r = await api.get("/api/audit", { limit: 100, channel: audit.channel, before_id: before }, { quiet: !reset });
      audit.entries = audit.entries.concat(r.entries || []);
      audit.hasMore = !!r.has_more;
      fill(auditBox, table([
        { label: "Time", render: (a) => timeEl(a.created_at, "full") },
        { label: "Channel", render: (a) => badge(a.channel, a.channel === "dashboard" ? "accent" : a.channel === "telegram" ? "info" : "", { plain: true }) },
        { label: "Actor", render: (a) => a.actor },
        { label: "Action", render: (a) => a.action },
        { label: "Detail", render: (a) => el("code", { class: "small" }, JSON.stringify(a.detail || {})) },
      ], audit.entries, { empty: "No audit entries.", maxHeight: 420, caption: "Audit log" }),
      audit.hasMore ? el("div", { style: "padding:12px 20px" }, el("button", { class: "btn small", type: "button", onclick: () => loadAudit(false) }, "Load older")) : null);
    } catch (e) {
      if (reset) fill(auditBox, errorBox(e));
    }
  }

  async function loadLogs() {
    try {
      const r = await api.get("/api/logs", { n: logN.value }, { quiet: true });
      const atBottom = logBox.scrollTop + logBox.clientHeight >= logBox.scrollHeight - 20;
      logBox.textContent = (r.lines || []).join("\n") || "(empty)";
      if (atBottom || logBox.dataset.first !== "no") { logBox.scrollTop = logBox.scrollHeight; logBox.dataset.first = "no"; }
    } catch (e) {
      logBox.textContent = "Could not load the log: " + e.message;
    }
  }

  async function loadReports() {
    try {
      const r = await api.get("/api/reports", null, { quiet: true });
      fill(reportsBox, table([
        { label: "Report", render: (x) => el("a", { href: x.url, target: "_blank", rel: "noopener" }, x.name) },
        { label: "Modified", render: (x) => timeEl(x.modified_at) },
        { label: "Size", align: "r", render: (x) => `${Math.max(1, Math.round(x.size_bytes / 1024))} KB` },
      ], r.reports || [], { empty: "No reports in reports/.", maxHeight: 420, caption: "Backtest reports" }));
    } catch (e) {
      fill(reportsBox, errorBox(e));
    }
  }

  function loadAll() {
    loadHealth(); loadCost(); loadAudit(true); loadLogs(); loadReports();
  }

  loadAll();
  const timer = setInterval(() => { loadHealth(); loadLogs(); }, REFRESH_MS);
  return () => clearInterval(timer);
}
