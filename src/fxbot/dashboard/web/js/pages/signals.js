// Signals: every candidate with time, direction, rule score, checks, verification, sentiment, Jev answer
// (all probabilities), final outcome and reason. Filters and a detail drawer (PLAN 4.2 item 3).

import { api } from "../api.js";
import { prefs } from "../prefs.js";
import { badge, card, clear, pageHead, el, errorBox, fmtFrac, fmtMoney, fmtNum, fmtPrice, isNum, kv, loading, openDrawer,
  sideBadge, table, timeEl, fill } from "../ui.js";

const OUTCOMES = ["", "traded", "skipped", "pending", "paper", "failed"];
const DIRECTIONS = ["", "buy", "sell"];
const LIMITS = ["50", "100", "250", "1000"];

export function outcomeBadge(o) {
  const kind = { traded: "ok", skipped: "", pending: "warn", paper: "info", failed: "bad" }[o] || "";
  return badge(o || "-", kind, { plain: true });
}

function checksCount(checks) {
  const vals = Object.values(checks || {});
  if (!vals.length) return "-";
  return `${vals.filter(Boolean).length}/${vals.length}`;
}

function jevShort(j) {
  if (!j) return el("span", { class: "muted" }, "-");
  if (!j.ok) return badge("AI error", "bad", { plain: true, title: j.error || "" });
  return el("span", null, `${j.decision} `, el("span", { class: "muted small" }, `${fmtNum(j.confidence10, 1)}/10`));
}

export function mount(root) {
  // Filters are remembered in this browser; unknown saved values fall back to the defaults.
  const saved = prefs.get("signals", { outcome: "", direction: "", limit: "100" });
  const f = {
    outcome: OUTCOMES.includes(saved.outcome) ? saved.outcome : "",
    direction: DIRECTIONS.includes(saved.direction) ? saved.direction : "",
    limit: LIMITS.includes(String(saved.limit)) ? String(saved.limit) : "100",
  };
  const listBox = el("div", null, loading());
  const count = el("span", { class: "muted small", role: "status" });

  const sel = (name, label, options) => {
    const id = "sf-" + name;
    const s = el("select", { id }, options.map(([v, t]) => el("option", { value: v, selected: f[name] === v }, t)));
    s.addEventListener("change", () => { f[name] = s.value; prefs.set("signals", f); load(); });
    return el("div", { class: "field" }, el("label", { for: id }, label), s);
  };

  root.append(
    pageHead("Signals", "Every setup the strategy found, with its checks, sentiment, Jev AI answer and outcome. Click a row for details.",
      el("button", { class: "btn", type: "button", onclick: () => load() }, "Refresh")),
    card(null, el("div", { class: "filters" },
      sel("outcome", "Outcome", OUTCOMES.map((o) => [o, o || "All"])),
      sel("direction", "Direction", [["", "Both"], ["buy", "Buy"], ["sell", "Sell"]]),
      sel("limit", "Show", [["50", "Last 50"], ["100", "Last 100"], ["250", "Last 250"], ["1000", "Last 1000"]]),
      count)),
    el("div", { style: "height:24px" }),
    card("Candidates", listBox, { id: "sig-list", flush: true }));

  async function load() {
    fill(listBox, loading());
    try {
      const r = await api.get("/api/signals", { limit: f.limit, outcome: f.outcome, direction: f.direction });
      const rows = r.signals || [];
      count.textContent = `${rows.length} signals`;
      fill(listBox, table([
        { label: "Time", render: (s) => timeEl(s.created_at) },
        { label: "Dir", render: (s) => sideBadge(s.direction) },
        { label: "TF", render: (s) => s.timeframe },
        { label: "Score", align: "r", render: (s) => fmtNum(s.rule_score, 2) },
        { label: "Checks", align: "r", render: (s) => checksCount(s.checks) },
        { label: "Verify", render: (s) => !s.verification ? "-" : s.verification.passed
          ? el("span", { class: "check-ok" }, "passed") : el("span", { class: "check-bad" }, "failed") },
        { label: "Sentiment", render: (s) => s.sentiment ? s.sentiment.text : "-" },
        { label: "Jev", render: (s) => jevShort(s.jev) },
        { label: "Outcome", render: (s) => outcomeBadge(s.outcome) },
        { label: "Reason", render: (s) => el("span", { class: "small" }, (s.outcome_reason || "").slice(0, 90)) },
      ], rows, { empty: "No signals match these filters.", onRowClick: detail, caption: "Signals, click a row for details" }));
    } catch (e) {
      fill(listBox, errorBox(e));
    }
  }

  load();
  return () => {};
}

function probBars(probs) {
  const entries = Object.entries(probs || {}).sort((a, b) => b[1] - a[1]);
  return el("div", { class: "stack", style: "gap:6px" }, entries.map(([k, p]) =>
    el("div", { class: "prob-bar" }, el("span", null, k),
      el("span", { class: "bar", role: "img", "aria-label": `${k} ${fmtFrac(p)}` }, el("span", { style: `width:${(p * 100).toFixed(1)}%` })),
      el("span", { class: "num" }, fmtFrac(p)))));
}

export function detail(s) {
  const j = s.jev;
  const body = [
    el("div", { class: "row" }, sideBadge(s.direction), outcomeBadge(s.outcome), el("span", { class: "muted" }, `#${s.id}`)),
    kv([
      ["Created", timeEl(s.created_at, "full")],
      ["Bar time", timeEl(s.bar_time, "full")],
      ["Symbol / TF", `${s.symbol} ${s.timeframe}`],
      ["Entry / SL / TP", `${fmtPrice(s.entry)} / ${fmtPrice(s.sl)} / ${fmtPrice(s.tp)}`],
      ["Reward : risk", fmtNum(s.reward_risk, 2)],
      ["Rule score", fmtNum(s.rule_score, 2)],
      ["Size factor", isNum(s.factor) ? String(s.factor) : "-"],
      ["Lots / risk", isNum(s.lots) ? `${s.lots} lots, ${fmtMoney(s.risk_amount)}` : "-"],
      ["Ticket", s.ticket ? String(s.ticket) : "-"],
      ["Approval", s.approval_id || "-"],
      ["Leg", s.leg_id || "-"],
      ["Outcome reason", s.outcome_reason || "-"],
    ]),
    el("section", null, el("h3", null, "Rule reasons"),
      (s.reasons || []).length ? el("ul", null, s.reasons.map((r) => el("li", null, r))) : el("p", { class: "muted" }, "None recorded.")),
    el("section", null, el("h3", null, "Checks"),
      Object.keys(s.checks || {}).length
        ? el("ul", { class: "list-plain" }, Object.entries(s.checks).map(([k, v]) => el("li", { class: v ? "check-ok" : "check-bad" }, `${k}: ${v ? "pass" : "fail"}`)))
        : el("p", { class: "muted" }, "None recorded.")),
    el("section", null, el("h3", null, "Verification"),
      !s.verification ? el("p", { class: "muted" }, "Not reached.")
        : s.verification.passed ? el("p", { class: "check-ok" }, "Passed")
          : el("ul", null, s.verification.failures.map((x) => el("li", { class: "check-bad" }, x)))),
    el("section", null, el("h3", null, "Sentiment"),
      s.sentiment ? kv([["Filter", s.sentiment.text], ["Factor", String(s.sentiment.factor)],
        ["XAU", fmtNum(s.sentiment.XAU, 2)], ["USD", fmtNum(s.sentiment.USD, 2)]]) : el("p", { class: "muted" }, "Not reached.")),
    el("section", { class: "stack", style: "gap:8px" }, el("h3", null, "Jev AI gate"),
      !j ? el("p", { class: "muted" }, "Not reached or not configured.")
        : [
          !j.ok ? el("div", { class: "error-box" }, "AI error: " + (j.error || "unknown")) : null,
          kv([["Decision", j.decision || "-"], ["Action", j.action || "-"], ["Reason", j.reason || "-"],
            ["Confidence", isNum(j.confidence10) ? `${fmtNum(j.confidence10, 1)} / 10` : "-"],
            ["News risk", j.news_risk || "-"], ["Trend aligned", fmtFrac(j.trend_aligned_p)],
            ["Model", j.model || "-"], ["Latency", isNum(j.latency_ms) ? j.latency_ms + " ms" : "-"],
            ["Cost", isNum(j.cost_usd) ? "$" + j.cost_usd.toFixed(4) : "-"]]),
          el("div", null, el("div", { class: "small muted", style: "margin-bottom:6px" }, "Decision probabilities"), probBars(j.probs)),
          j.text ? el("p", { class: "small muted" }, j.text) : null,
        ]),
  ];
  openDrawer(`Signal #${s.id}`, body);
}
