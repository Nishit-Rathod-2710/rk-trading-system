// Control actions shared by several pages. All go through runAction (two-step confirm where needed).

import { api, runAction } from "./api.js";
import { el, fmtMoney, fmtPrice, formDialog, kv, pnl, toast } from "./ui.js";

export function stopAll() {
  return runAction("/api/control/stop-all", { reason: "dashboard STOP ALL" }, {
    title: "STOP ALL",
    danger: true,
    confirmLabel: "STOP ALL now",
    renderDetails: (d) => kv([
      ["Open positions", String(d.positions ?? "-")],
      ["Floating P/L", pnl(d.floating_pnl)],
      ["Kill switch", "will be turned ON"],
    ]),
  });
}

export async function pause() {
  const v = await formDialog({
    title: "Pause new entries",
    intro: "Open trades keep being managed (stops, targets, trailing). Only new entries stop.",
    fields: [
      { name: "reason", label: "Reason (optional)", type: "text", value: "" },
      { name: "minutes", label: "For how long", type: "select", value: "", options: [
        { value: "", label: "Until I resume" }, { value: "30", label: "30 minutes" }, { value: "60", label: "1 hour" },
        { value: "240", label: "4 hours" }, { value: "1440", label: "24 hours" }] },
    ],
    submitLabel: "Pause",
  });
  if (!v) return null;
  return runAction("/api/control/pause", { reason: v.reason || null, minutes: v.minutes ? Number(v.minutes) : null });
}

export function resume() {
  return runAction("/api/control/resume", {});
}

export function closePosition(p, digits = 2) {
  return runAction(`/api/positions/${encodeURIComponent(p.ticket)}/close`, {}, {
    title: `Close #${p.ticket}`,
    danger: true,
    confirmLabel: "Close position",
    renderDetails: (d) => kv([
      ["Ticket", String(d.ticket ?? p.ticket)],
      ["Side", String(d.side ?? p.side).toUpperCase()],
      ["Volume", String(d.volume ?? p.volume) + " lots"],
      ["Open price", fmtPrice(p.open_price, digits)],
      ["Floating P/L", pnl(d.profit ?? p.profit)],
    ]),
  });
}

export function closeAll() {
  return runAction("/api/positions/close-all", {}, {
    title: "Close all positions",
    danger: true,
    confirmLabel: "Close all",
    renderDetails: (d) => kv([["Open positions", String(d.positions ?? "-")], ["Floating P/L", pnl(d.floating_pnl)],
      ["Kill switch", "not changed (use STOP ALL for that)"]]),
  });
}

export async function answerApproval(a, action) {
  try {
    const r = await api.post(`/api/approvals/${encodeURIComponent(a.id)}`, { action });
    toast(r.message || "Done.", r.ok === false ? "warn" : "ok");
    return r;
  } catch {
    return null;
  }
}

export function approvalSummary(a, currency = "USD", digits = 2) {
  return kv([
    ["Entry / SL / TP", `${fmtPrice(a.entry, digits)} / ${fmtPrice(a.sl, digits)} / ${fmtPrice(a.tp, digits)}`],
    ["Full size", `${a.lots_full} lots, risk ${fmtMoney(a.risk_full, currency)}`],
    ["Reward : risk", String(a.reward_risk)],
    ["Suggested size", a.suggested_factor < 1 ? "half" : "full"],
    ["AI", el("span", null, a.gate_summary || "-")],
  ]);
}
