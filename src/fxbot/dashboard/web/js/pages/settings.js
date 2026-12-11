// Settings and control: mode switch (second confirm for auto on live), every settable value with its current
// value, hard-limit ceiling, saved on Enter or leaving the field (confirm only when a change raises risk), reset kill switch, manual buy / sell
// (risk % or lots), test signal (demo only). PLAN 4.2 item 6.

import { pause, resume } from "../actions.js";
import { api, runAction } from "../api.js";
import { prefs } from "../prefs.js";
import { badge, card, clear, pageHead, el, errorBox, fmtMoney, fmtPrice, isNum, kv, loading, sideBadge, table, fill, toast } from "../ui.js";

const MODE_HELP = {
  auto: "The bot sends orders on its own.",
  semi_auto: "Every trade needs your approval (dashboard or Telegram).",
  paper: "No orders. Signals are logged and reported only.",
};

function limitsText(it) {
  const parts = [];
  if (isNum(it.min) || isNum(it.max)) parts.push(`range ${isNum(it.min) ? it.min : "-"} to ${isNum(it.max) ? it.max : "-"}`);
  if (isNum(it.ceiling)) parts.push(`hard ceiling ${it.ceiling}`);
  if (isNum(it.floor)) parts.push(`hard floor ${it.floor}`);
  if (it.choices) parts.push(it.choices.join(" | "));
  return parts.join(", ") || "-";
}

export function mount(root, { store }) {
  const controlBox = el("div", null, loading());
  const settingsBox = el("div", null, loading());
  const manualBox = el("div");
  const testBox = el("div");
  let data = null;

  root.append(
    pageHead("Settings and control", "Trading mode, kill switch, manual trades and every value you can change while the bot runs."),
    el("div", { class: "stack" },
      card("Control", controlBox, { id: "st-control" }),
      el("div", { class: "grid cols-2" },
        card("Manual trade", manualBox, { id: "st-manual" }),
        card("Test signal (demo only)", testBox, { id: "st-test" })),
      card("Settings", settingsBox, { id: "st-settings", flush: true })));

  function renderControl() {
    const s = store.status || {};
    const d = data || {};
    const mode = d.mode || s.mode;
    const seg = el("div", { class: "seg", role: "group", "aria-label": "Trading mode" },
      (d.modes || ["auto", "semi_auto", "paper"]).map((m) => el("button", { type: "button", "aria-pressed": String(m === mode),
        onclick: () => m !== mode && changeMode(m) }, m.replace("_", "-"))));
    const kill = d.kill_switch ?? s.kill_switch;
    fill(controlBox, el("div", { class: "grid cols-3" },
      el("div", { class: "stack", style: "gap:8px" },
        el("h3", null, "Mode"), seg, el("p", { class: "small muted" }, MODE_HELP[mode] || ""),
        el("p", { class: "small" }, "Account: ", (d.account || s.account) === "LIVE" ? badge("LIVE", "live") : badge("DEMO", "info"))),
      el("div", { class: "stack", style: "gap:8px" },
        el("h3", null, "Kill switch"),
        kill ? badge("ON", "bad") : badge("off", "ok"),
        kill ? el("p", { class: "small" }, d.kill_reason || s.kill_reason || "") : el("p", { class: "small muted" }, "Engaged by STOP ALL or the risk limits."),
        el("button", { class: "btn", type: "button", disabled: !kill, onclick: resetKill }, "Reset kill switch")),
      el("div", { class: "stack", style: "gap:8px" },
        el("h3", null, "New entries"),
        s.paused ? badge("PAUSED", "warn") : badge("running", "ok"),
        s.paused ? el("p", { class: "small" }, s.paused_reason || "") : el("p", { class: "small muted" }, "Open trades are managed either way."),
        el("button", { class: "btn", type: "button", onclick: () => (s.paused ? resume() : pause()) }, s.paused ? "Resume" : "Pause"))));
  }

  async function changeMode(m) {
    const r = await runAction("/api/control/mode", { mode: m }, {
      title: `Switch mode to ${m.replace("_", "-")}`,
      confirmLabel: "Switch mode",
      danger: m === "auto",
      renderDetails: (d) => kv([["From", d.old], ["To", d.new], ["Account", d.account], ["Effect", MODE_HELP[m]]]),
    });
    if (r) load();
  }

  async function resetKill() {
    const r = await runAction("/api/control/reset-kill", {}, {
      title: "Reset the kill switch",
      confirmLabel: "Reset",
      danger: true,
      renderDetails: (d) => kv([["Engaged because", d.kill_reason || "-"], ["After reset", "the bot can open new trades again"]]),
    });
    if (r) load();
  }

  function renderSettings() {
    const items = (data && data.items) || [];
    const groups = [...new Set(items.map((i) => i.group || "Other"))];
    clear(settingsBox);
    for (const g of groups) {
      const rows = items.filter((i) => (i.group || "Other") === g);
      settingsBox.append(el("h3", { class: "section-label" }, g), table([
        { label: "Setting", render: (it) => el("div", null, el("div", { style: "font-weight:600" }, it.label),
          el("div", { class: "small muted" }, it.description || ""), el("code", { class: "small muted" }, it.key)) },
        { label: "Current", align: "r", render: (it) => el("span", { class: "num" }, String(it.value) + (it.unit && it.unit !== "%" ? " " + it.unit : it.unit || ""),
          it.overridden ? el("span", { class: "small muted", title: "Changed at runtime (overrides file)" }, " *") : null) },
        { label: "Limits", render: (it) => el("span", { class: "small" }, limitsText(it)) },
        { label: "New value", render: (it) => editor(it) },
      ], rows, { caption: g + " settings", stackOnMobile: true }));
    }
    if (!items.length) settingsBox.append(el("div", { class: "empty" }, "No settable values."));
  }

  function editor(it) {
    const id = "set-" + it.key.replace(/\./g, "-");
    let input;
    if (it.type === "choice") {
      input = el("select", { id, class: "setting-input" }, (it.choices || []).map((c) => el("option", { value: c, selected: c === it.value }, c)));
    } else {
      input = el("input", { id, class: "setting-input", type: "number", value: it.value, step: it.step || (it.type === "int" ? 1 : "any"),
        min: isNum(it.floor) ? it.floor : it.min, max: isNum(it.ceiling) ? it.ceiling : it.max, inputmode: it.type === "int" ? "numeric" : "decimal" });
    }
    // Autosave: a change is sent when you press Enter or leave the field (or pick a choice). Changes that do not
    // raise risk save straight away; changes that raise risk still ask for a confirm (server sends risk_up).
    const status = el("span", { class: "setting-status small muted", "aria-live": "polite" });
    let busy = false;
    const commit = async () => {
      if (busy || input.value === "" || String(input.value) === String(it.value)) return;
      busy = true;
      status.textContent = "Saving...";
      const r = await saveSetting(it.key, it.type === "choice" ? input.value : Number(input.value));
      busy = false;
      status.textContent = "";
      if (!r) input.value = it.value; // cancelled or refused: show the value that is really in effect
    };
    input.addEventListener("change", commit);
    input.addEventListener("keydown", (e) => { if (e.key === "Enter") { e.preventDefault(); commit(); } });
    return el("div", { class: "row", style: "flex-wrap:nowrap" }, el("label", { for: id, class: "sr-only" }, "New value for " + it.label), input, status);
  }

  async function saveSetting(key, value) {
    const r = await runAction("/api/settings/preview", { key, value }, {
      applyPath: "/api/settings/apply",
      title: "This change raises risk",
      confirmLabel: "Apply change",
      quietSuccess: true,
      skipConfirm: (step1) => step1.risk_up === false,
      renderDetails: (d) => kv([["Setting", d.label || d.key], ["Old", `${d.old}${d.unit ? " " + d.unit : ""}`],
        ["New", `${d.new}${d.unit ? " " + d.unit : ""}`], ["Hard ceiling", isNum(d.ceiling) ? String(d.ceiling) : "-"]]),
    });
    if (!r) return null;
    const res = r.result || {};
    const meta = ((data && data.items) || []).find((i) => i.key === key) || {};
    const unit = meta.unit ? " " + meta.unit : "";
    toast(`${meta.label || key}: ${res.old}${unit} to ${res.new}${unit}`, "ok", "Saved", 8000,
      isNum(res.old) || typeof res.old === "string" ? { label: "Undo", onClick: () => saveSetting(key, res.old) } : null);
    load();
    return r;
  }

  function renderManual() {
    const m = (data && data.manual) || { default_risk_pct: 1, max_risk_pct: 2, min_lots: 0.01, max_lots: 5, lot_step: 0.01 };
    // Remembered inputs (this browser only). The amount is clamped to today's limits, so a remembered value
    // can never go past a hard limit that was lowered since; the server checks again anyway.
    const mem = prefs.get("manual", { side: "buy", how: "risk", amount: null });
    const memHow = mem.how === "lots" ? "lots" : "risk";
    const lim = (h) => (h === "risk" ? [0.01, m.max_risk_pct] : [m.min_lots, m.max_lots]);
    const def = (h) => (h === "risk" ? m.default_risk_pct : m.min_lots);
    const clampAmt = (h, v) => {
      const [lo, hi] = lim(h);
      return isNum(v) ? Math.min(hi, Math.max(lo, v)) : def(h);
    };
    const side = el("select", { id: "mt-side" }, el("option", { value: "buy", selected: mem.side !== "sell" }, "Buy"),
      el("option", { value: "sell", selected: mem.side === "sell" }, "Sell"));
    const how = el("select", { id: "mt-how" }, el("option", { value: "risk", selected: memHow === "risk" }, "Risk %"),
      el("option", { value: "lots", selected: memHow === "lots" }, "Lots"));
    const amount = el("input", { id: "mt-amount", class: "amount-input", type: "number", value: clampAmt(memHow, mem.amount),
      inputmode: "decimal", "aria-describedby": "mt-hint" });
    const hint = el("p", { class: "hint form-hint", id: "mt-hint" });
    const remember = () => prefs.set("manual", { side: side.value, how: how.value, amount: Number(amount.value) || null });
    const sync = () => {
      const [lo, hi] = lim(how.value);
      amount.min = lo; amount.max = hi;
      amount.step = how.value === "risk" ? 0.05 : m.lot_step;
      hint.textContent = how.value === "risk" ? `Amount: up to ${m.max_risk_pct} % risk (hard limit).` : `Amount: ${m.min_lots} to ${m.max_lots} lots.`;
    };
    how.addEventListener("change", () => { amount.value = def(how.value); sync(); remember(); });
    side.addEventListener("change", remember);
    amount.addEventListener("change", () => {
      if (amount.value !== "") amount.value = clampAmt(how.value, Number(amount.value));
      remember();
    });
    sync();
    const go = async () => {
      const body = { side: side.value, [how.value === "risk" ? "risk_pct" : "lots"]: Number(amount.value) };
      remember();
      await runAction("/api/manual-trade", body, {
        title: `Manual ${side.value.toUpperCase()} XAUUSD`,
        confirmLabel: "Send order",
        danger: true,
        renderDetails: (d) => kv([["Side", sideBadge(d.side)], ["Entry (est.)", fmtPrice(d.entry)], ["SL", fmtPrice(d.sl)], ["TP", fmtPrice(d.tp)],
          ["Lots", String(d.lots)], ["Risk", `${fmtMoney(d.risk_amount)} (${d.risk_pct} %)`], ["Reward : risk", String(d.reward_risk)], ["Mode", d.mode]]),
      });
    };
    fill(manualBox, el("div", { class: "stack", style: "gap:12px" },
      el("p", { class: "small muted" }, "SL goes beyond the last swing (at least 1.5 ATR), TP at 2R, like Telegram /buy and /sell. You see the plan before anything is sent."),
      el("div", { class: "filters form-row" },
        el("div", { class: "field" }, el("label", { for: "mt-side" }, "Side"), side),
        el("div", { class: "field" }, el("label", { for: "mt-how" }, "Size by"), how),
        el("div", { class: "field" }, el("label", { for: "mt-amount" }, "Amount"), amount),
        el("button", { class: "btn primary", type: "button", onclick: go }, "Preview order")),
      hint));
  }

  function renderTest() {
    const allowed = data ? data.test_signal_allowed : true;
    if (!allowed) {
      fill(testBox, el("p", { class: "muted" }, "Not available on a LIVE account."));
      return;
    }
    const side = el("select", { id: "ts-side" }, el("option", { value: "buy" }, "Buy"), el("option", { value: "sell" }, "Sell"));
    const noai = el("input", { type: "checkbox", id: "ts-noai" });
    const go = () => runAction("/api/test-signal", { side: side.value, noai: noai.checked }, {
      title: "Send a test signal",
      confirmLabel: "Send test signal",
      renderDetails: (d) => kv([["Side", sideBadge(d.side)], ["Skip Jev", d.noai ? "yes" : "no"], ["Mode", d.mode], ["Result", d.then]]),
    });
    fill(testBox, el("div", { class: "stack", style: "gap:10px" },
      el("p", { class: "small muted" }, "A forced signal goes through the same steps as a real one: limits, news, sentiment, Jev, sizing and the current mode. Demo account only."),
      el("div", { class: "filters form-row" },
        el("div", { class: "field" }, el("label", { for: "ts-side" }, "Side"), side),
        el("label", { for: "ts-noai", class: "check" }, noai, "Skip the Jev AI gate (noai)"),
        el("button", { class: "btn", type: "button", onclick: go }, "Preview test signal"))));
  }

  async function load() {
    try {
      data = await api.get("/api/settings");
      renderControl();
      renderSettings();
      renderManual();
      renderTest();
    } catch (e) {
      fill(settingsBox, errorBox(e));
    }
  }

  renderControl();
  load();
  // Re-render the control card only when something it shows changed (keeps keyboard focus otherwise).
  let lastKey = "";
  const off = store.on("status", (s) => {
    if (data) { data.mode = s.mode; data.kill_switch = s.kill_switch; data.kill_reason = s.kill_reason; }
    const key = [s.mode, s.account, s.kill_switch, s.kill_reason, s.paused, s.paused_reason].join("|");
    if (key !== lastKey) { lastKey = key; renderControl(); }
  });
  return () => off();
}
