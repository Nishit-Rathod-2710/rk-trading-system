// Shared UI helpers: element builder, formatting, tables, gauges, modals, confirm dialog, drawer, toasts.
// All text goes in through textContent, never innerHTML, so server strings cannot inject markup.

const ARROW_UP = "▲";
const ARROW_DOWN = "▼";

/** el("div", {class: "x", onclick: fn}, child1, "text", [child2]) */
export function el(tag, attrs, ...children) {
  const node = document.createElement(tag);
  if (attrs) {
    for (const [k, v] of Object.entries(attrs)) {
      if (v === null || v === undefined || v === false) continue;
      if (k === "class") node.className = v;
      else if (k === "text") node.textContent = v;
      else if (k === "dataset") Object.assign(node.dataset, v);
      else if (k === "onclick" && tag === "button" && typeof v === "function") node.addEventListener("click", busyWhile(node, v));
      else if (k.startsWith("on") && typeof v === "function") node.addEventListener(k.slice(2), v);
      else if (v === true) node.setAttribute(k, "");
      else node.setAttribute(k, String(v));
    }
  }
  appendAll(node, children);
  return node;
}

/**
 * Click handler that marks the button busy while the promise it returns is pending: a spinner shows after a
 * short delay and further clicks are ignored, so an action can never be sent twice by a double click.
 * aria-disabled (not disabled) keeps the button focusable, so focus can return to it after a dialog.
 */
export function busyWhile(button, fn) {
  return (e) => {
    if (button.classList.contains("is-busy")) { e.preventDefault(); e.stopImmediatePropagation(); return undefined; }
    const r = fn(e);
    if (r && typeof r.then === "function") {
      setBusy(button, true);
      const off = () => setBusy(button, false);
      Promise.resolve(r).then(off, off);
    }
    return r;
  };
}

export function setBusy(button, on) {
  button.classList.toggle("is-busy", on);
  if (on) { button.setAttribute("aria-busy", "true"); button.setAttribute("aria-disabled", "true"); }
  else { button.removeAttribute("aria-busy"); button.removeAttribute("aria-disabled"); }
}

function appendAll(node, children) {
  for (const c of children) {
    if (c === null || c === undefined || c === false) continue;
    if (Array.isArray(c)) appendAll(node, c);
    else node.append(c instanceof Node ? c : document.createTextNode(String(c)));
  }
}

export function clear(node) {
  while (node.firstChild) node.removeChild(node.firstChild);
  return node;
}

/** Replace a node's children; null, undefined and false children are skipped (DOM append would print "null"). */
export function fill(node, ...children) {
  clear(node);
  appendAll(node, children);
  return node;
}

// ---------------------------------------------------------------- formatting

const nfCache = new Map();
function nf(min, max) {
  const k = min + ":" + max;
  if (!nfCache.has(k)) nfCache.set(k, new Intl.NumberFormat(undefined, { minimumFractionDigits: min, maximumFractionDigits: max }));
  return nfCache.get(k);
}

export function isNum(v) {
  return typeof v === "number" && Number.isFinite(v);
}

export function fmtNum(v, digits = 2) {
  return isNum(v) ? nf(digits, digits).format(v) : "-";
}

export function fmtMoney(v, currency = "", digits = 2) {
  if (!isNum(v)) return "-";
  return nf(digits, digits).format(v) + (currency ? " " + currency : "");
}

export function fmtSigned(v, digits = 2, suffix = "") {
  if (!isNum(v)) return "-";
  const s = v > 0 ? "+" : v < 0 ? "-" : "";
  return s + nf(digits, digits).format(Math.abs(v)) + suffix;
}

export function fmtPrice(v, digits = 2) {
  return isNum(v) ? nf(digits, digits).format(v) : "-";
}

export function fmtPct(v, digits = 2) {
  return isNum(v) ? nf(digits, digits).format(v) + " %" : "-";
}

export function fmtFrac(v, digits = 0) {
  return isNum(v) ? nf(digits, digits).format(v * 100) + " %" : "-";
}

export function fmtR(v) {
  return isNum(v) ? fmtSigned(v, 2, "R") : "-";
}

/** Profit / loss span: sign, arrow and colour, so it never relies on colour alone. */
export function pnl(v, opts = {}) {
  const digits = opts.digits ?? 2;
  const suffix = opts.suffix ?? "";
  if (!isNum(v)) return el("span", { class: "num flat" }, "-");
  const cls = v > 0 ? "pos" : v < 0 ? "neg" : "flat";
  const arrow = v > 0 ? ARROW_UP + " " : v < 0 ? ARROW_DOWN + " " : "";
  const label = v > 0 ? "profit " : v < 0 ? "loss " : "";
  return el("span", { class: "num " + cls, "aria-label": label + fmtSigned(v, digits, suffix) },
    arrow + fmtSigned(v, digits, suffix));
}

export function rSpan(v) {
  return pnl(v, { suffix: "R" });
}

export function sideBadge(side) {
  const s = String(side || "").toLowerCase();
  return el("span", { class: "badge plain " + (s === "buy" ? "side-buy" : "side-sell") },
    s === "buy" ? ARROW_UP + " BUY" : s === "sell" ? ARROW_DOWN + " SELL" : s.toUpperCase());
}

const dtLocal = new Intl.DateTimeFormat(undefined, { day: "2-digit", month: "short", hour: "2-digit", minute: "2-digit" });
const dtLocalFull = new Intl.DateTimeFormat(undefined, { year: "numeric", day: "2-digit", month: "short", hour: "2-digit", minute: "2-digit", second: "2-digit" });
const dtTime = new Intl.DateTimeFormat(undefined, { hour: "2-digit", minute: "2-digit", second: "2-digit" });

export function parseTime(iso) {
  if (!iso) return null;
  const d = new Date(iso);
  return Number.isNaN(d.getTime()) ? null : d;
}

export function utcText(d) {
  return d.toISOString().replace("T", " ").replace(/\.\d{3}Z$/, " UTC");
}

/** <time> in the viewer's local time with the UTC time on hover. style: "short" | "full" | "time" */
export function timeEl(iso, style = "short") {
  const d = parseTime(iso);
  if (!d) return el("span", { class: "muted" }, "-");
  const f = style === "full" ? dtLocalFull : style === "time" ? dtTime : dtLocal;
  return el("time", { datetime: d.toISOString(), title: utcText(d), class: "num" }, f.format(d));
}

export function fmtDuration(seconds) {
  if (!isNum(seconds)) return "-";
  const s = Math.max(0, Math.round(seconds));
  const d = Math.floor(s / 86400), h = Math.floor((s % 86400) / 3600), m = Math.floor((s % 3600) / 60);
  if (d) return `${d}d ${h}h`;
  if (h) return `${h}h ${m}m`;
  if (m) return `${m}m ${s % 60}s`;
  return `${s}s`;
}

/** "in 2h 5m" or "5m ago" */
export function fmtRelative(iso, now = Date.now()) {
  const d = parseTime(iso);
  if (!d) return "-";
  const diff = (d.getTime() - now) / 1000;
  return diff >= 0 ? "in " + fmtDuration(diff) : fmtDuration(-diff) + " ago";
}

// ---------------------------------------------------------------- building blocks

/** Page header: display title, optional lead paragraph, actions on the right. */
export function pageHead(title, lead, ...actions) {
  const acts = actions.flat().filter(Boolean);
  return el("div", { class: "page-head" },
    el("div", { class: "page-title" }, el("h1", null, title), lead ? el("p", { class: "lead" }, lead) : null),
    acts.length ? el("div", { class: "page-actions" }, acts) : null);
}

let menuCount = 0;

/**
 * Button that opens a small menu. items: [{label, hint, onSelect}]. Returns {root, button, destroy}.
 * Keyboard: Enter / Space / arrows open it, arrows, Home and End move, Escape closes.
 */
export function menuButton(text, items, opts = {}) {
  const id = "menu-" + (++menuCount);
  const menu = el("div", { class: "menu", id, role: "menu", "aria-label": opts.label || text, hidden: true });
  const button = el("button", { class: "btn has-caret", type: "button", "aria-haspopup": "menu", "aria-expanded": "false",
    "aria-controls": id, title: opts.label || null }, text);
  const root = el("div", { class: "menu-wrap" }, button, menu);
  const open = (on) => {
    menu.hidden = !on;
    button.setAttribute("aria-expanded", String(on));
    if (on) menu.firstChild.focus();
  };
  menu.append(...items.map((it) => el("button", { type: "button", role: "menuitem", tabindex: "-1",
    onclick: () => { open(false); button.focus(); it.onSelect(); } },
  el("span", null, it.label, it.hint ? el("span", { class: "menu-sub" }, it.hint) : null))));
  button.addEventListener("click", () => open(menu.hidden));
  button.addEventListener("keydown", (e) => {
    if (e.key === "ArrowDown" || e.key === "ArrowUp") { e.preventDefault(); open(true); }
  });
  menu.addEventListener("keydown", (e) => {
    const list = [...menu.children], i = list.indexOf(document.activeElement);
    const to = { ArrowDown: i + 1, ArrowUp: i - 1 + list.length, Home: 0, End: list.length - 1 }[e.key];
    if (to !== undefined) { e.preventDefault(); list[to % list.length].focus(); }
    else if (e.key === "Escape") { e.preventDefault(); e.stopPropagation(); open(false); button.focus(); }
    else if (e.key === "Tab") open(false);
  });
  const outside = (e) => { if (!menu.hidden && !root.contains(e.target)) open(false); };
  document.addEventListener("click", outside);
  return { root, button, destroy: () => document.removeEventListener("click", outside) };
}

export function badge(text, kind = "", opts = {}) {
  return el("span", { class: "badge " + kind + (opts.plain ? " plain" : ""), title: opts.title || null }, text);
}

export function card(title, body, opts = {}) {
  const head = title === null ? null : el("div", { class: "card-head" },
    el("h2", { id: opts.id ? opts.id + "-title" : null }, title),
    el("span", { class: "spacer" }),
    opts.actions || null);
  return el("section", { class: "card " + (opts.class || ""), id: opts.id || null,
    "aria-labelledby": opts.id && title !== null ? opts.id + "-title" : null },
  head, el("div", { class: "card-body" + (opts.flush ? " flush" : "") }, body));
}

export function tile(label, value, sub) {
  return el("div", { class: "card tile" },
    el("div", { class: "tile-label" }, label),
    el("div", { class: "tile-value" }, value),
    sub ? el("div", { class: "tile-sub" }, sub) : null);
}

/** Usage gauge: used vs limit. Same state also as text ("ok", "near limit", "AT LIMIT"). */
export function gauge(label, used, limit, fmt = (v) => fmtPct(v)) {
  const frac = isNum(used) && isNum(limit) && limit > 0 ? Math.min(1, Math.max(0, used / limit)) : 0;
  const state = frac >= 1 ? "bad" : frac >= 0.8 ? "warn" : "";
  const word = frac >= 1 ? "AT LIMIT" : frac >= 0.8 ? "near limit" : "ok";
  return el("div", { class: "gauge " + state },
    el("div", { class: "gauge-top" },
      el("span", { class: "gauge-label" }, label),
      el("span", { class: "num" }, `${fmt(used)} of ${fmt(limit)}`)),
    el("div", { class: "gauge-bar", role: "meter", "aria-label": label, "aria-valuemin": "0",
      "aria-valuemax": String(isNum(limit) ? limit : 0), "aria-valuenow": String(isNum(used) ? used : 0),
      "aria-valuetext": `${fmt(used)} of ${fmt(limit)}, ${word}` },
    el("div", { class: "gauge-fill", style: `width:${(frac * 100).toFixed(1)}%` })),
    el("div", { class: "gauge-state" }, `${Math.round(frac * 100)} % used, ${word}`));
}

/**
 * Data table inside its own horizontal scroll container.
 * columns: [{key, label, align: "r", hide: true, render: (row) => Node|string}]
 * hide: an optional column that is hidden first on narrow screens (below 768px).
 * opts.stackOnMobile: below 768px every row becomes a small card (label on the left, value on the right)
 * instead of a table that scrolls sideways.
 */
function colClass(c) {
  return [c.align === "r" ? "r" : "", c.hide ? "col-opt" : ""].filter(Boolean).join(" ") || null;
}

export function table(columns, rows, opts = {}) {
  if (!rows || rows.length === 0) return el("div", { class: "empty" }, opts.empty || "Nothing to show.");
  const thead = el("thead", null, el("tr", null, columns.map((c) =>
    el("th", { class: colClass(c), scope: "col" }, c.label))));
  const tbody = el("tbody", null, rows.map((row) => {
    const tr = el("tr", { class: opts.onRowClick ? "clickable" : null });
    if (opts.onRowClick) {
      tr.tabIndex = 0;
      tr.addEventListener("click", (e) => { if (!e.target.closest("button,a")) opts.onRowClick(row); });
      tr.addEventListener("keydown", (e) => { if (e.key === "Enter" && e.target === tr) opts.onRowClick(row); });
    }
    for (const c of columns) {
      const v = c.render ? c.render(row) : row[c.key];
      tr.append(el("td", { class: colClass(c), "data-label": c.label || "" }, v === null || v === undefined ? "-" : v));
    }
    return tr;
  }));
  return el("div", { class: "table-wrap", style: opts.maxHeight ? `max-height:${opts.maxHeight}px` : null },
    el("table", { class: "data" + (opts.stackOnMobile ? " stack-sm" : "") }, opts.caption ? el("caption", { class: "sr-only" }, opts.caption) : null, thead, tbody));
}

// Pending orders (GET /api/pending), shown on the Overview and Trades pages
const PENDING_KINDS = { waiting: ["Waiting for price", "info"], scheduled: ["Scheduled", ""],
  approval: ["Needs approval", "warn"], broker: ["MT5 order", "info"] };
export const PENDING_EVERY_MS = 30000;

export function pendingBadge(item) {
  const [text, kind] = PENDING_KINDS[item.kind] || [item.kind, ""];
  return badge(text, kind);
}

export function pendingNotes(d) {
  const note = (label, text) => el("p", { class: "pending-note" }, badge(label, "warn"), " ", text);
  return [d.blocked ? note("New trades on hold", d.blocked) : null,
    d.errors.length ? note("Incomplete", `Could not check: ${d.errors.join(", ")}.`) : null].filter(Boolean);
}

export function kv(pairs) {
  return el("dl", { class: "kv" }, pairs.filter(Boolean).map(([k, v]) => [el("dt", null, k), el("dd", null, v ?? "-")]));
}

// ---------------------------------------------------------------- toasts

// action: optional {label, onClick} shown as a small button (for example Undo); clicking it also dismisses the toast.
export function toast(message, kind = "info", title = null, ms = 6000, action = null) {
  const root = document.getElementById("toasts");
  if (!root) return;
  const close = el("button", { type: "button", "aria-label": "Dismiss" }, "×");
  const act = action ? el("button", { type: "button", class: "btn small toast-action",
    onclick: () => { remove(); action.onClick(); } }, action.label) : null;
  const t = el("div", { class: "toast " + kind, role: kind === "error" ? "alert" : null },
    el("div", null, title ? el("div", { class: "toast-title" }, title) : null, el("div", null, message), act), close);
  const remove = () => {
    if (t.classList.contains("leaving")) return;
    t.classList.add("leaving");
    setTimeout(() => t.remove(), reducedMotion() ? 0 : 200);
  };
  close.addEventListener("click", remove);
  root.append(t);
  while (root.children.length > 5) root.firstChild.remove();
  if (ms) setTimeout(remove, kind === "error" ? ms * 2 : ms);
}

// ---------------------------------------------------------------- modals

let openCount = 0;

function trapFocus(container, e) {
  if (e.key !== "Tab") return;
  const f = [...container.querySelectorAll("button,[href],input,select,textarea,[tabindex]:not([tabindex='-1'])")]
    .filter((n) => !n.disabled && n.offsetParent !== null);
  if (!f.length) return;
  const first = f[0], last = f[f.length - 1];
  if (e.shiftKey && document.activeElement === first) { last.focus(); e.preventDefault(); }
  else if (!e.shiftKey && document.activeElement === last) { first.focus(); e.preventDefault(); }
}

/** Opens a modal. Returns {close, root}. onClose called once with the given value. */
export function openModal({ title, body, actions = [], danger = false, onClose = null, drawer = false }) {
  const prevFocus = document.activeElement;
  const titleId = "m-title-" + (++openCount);
  let closed = false;
  const overlay = el("div", { class: "overlay" + (drawer ? " drawer-wrap" : "") });
  const box = drawer
    ? el("aside", { class: "drawer", role: "dialog", "aria-modal": "true", "aria-labelledby": titleId },
      el("div", { class: "drawer-head" }, el("h2", { id: titleId }, title), el("span", { style: "flex:1" }),
        el("button", { class: "btn small ghost", type: "button", "aria-label": "Close", onclick: () => close(null) }, "× Close")),
      el("div", { class: "drawer-body" }, body))
    : el("div", { class: "modal" + (danger ? " danger" : ""), role: "dialog", "aria-modal": "true", "aria-labelledby": titleId },
      el("div", { class: "modal-head" }, el("h2", { id: titleId }, title)),
      el("div", { class: "modal-body" }, body),
      actions.length ? el("div", { class: "modal-foot" }, actions) : null);
  overlay.append(box);
  function close(value) {
    if (closed) return;
    closed = true;
    overlay.classList.add("closing");
    setTimeout(() => overlay.remove(), reducedMotion() ? 0 : 180);
    document.removeEventListener("keydown", onKey, true);
    if (prevFocus && prevFocus.focus) prevFocus.focus();
    if (onClose) onClose(value);
  }
  function onKey(e) {
    if (e.key === "Escape") { e.stopPropagation(); close(null); }
    else trapFocus(box, e);
  }
  overlay.addEventListener("mousedown", (e) => { if (e.target === overlay) close(null); });
  document.addEventListener("keydown", onKey, true);
  document.getElementById("modal-root").append(overlay);
  const focusTarget = box.querySelector("input,select,textarea") || box.querySelector(".modal-foot .btn:last-child") ||
    box.querySelector("button");
  if (focusTarget) setTimeout(() => focusTarget.focus(), 0);
  return { close, root: box };
}

export function openDrawer(title, body) {
  return openModal({ title, body, drawer: true });
}

/**
 * Confirm dialog. Resolves true or false.
 * typed: a word the user must type before the confirm button works (for example "STOP").
 * expiresIn: seconds the server token stays valid; the dialog closes itself when it runs out.
 */
export function confirmDialog({ title, summary, details = null, typed = null, danger = false,
  confirmLabel = "Confirm", expiresIn = null, extra = null }) {
  return new Promise((resolve) => {
    let input = null;
    const ok = el("button", { class: "btn " + (danger ? "danger" : "primary"), type: "button" }, confirmLabel);
    const cancel = el("button", { class: "btn", type: "button" }, "Cancel");
    const note = el("div", { class: "countdown-note", "aria-live": "off" });
    const parts = [el("p", null, summary)];
    if (details) parts.push(details);
    if (extra) parts.push(extra);
    if (typed) {
      const id = "typed-" + Math.random().toString(36).slice(2, 8);
      input = el("input", { id, type: "text", autocomplete: "off", spellcheck: "false", "aria-describedby": id + "-h" });
      parts.push(el("div", { class: "field", style: "margin-top:10px" },
        el("label", { for: id }, `Type ${typed} to confirm`),
        input,
        el("span", { class: "hint", id: id + "-h" }, "Upper case, exactly as shown.")));
      ok.disabled = true;
      input.addEventListener("input", () => { ok.disabled = input.value.trim() !== typed; });
      input.addEventListener("keydown", (e) => { if (e.key === "Enter" && !ok.disabled) ok.click(); });
    }
    parts.push(note);
    let timer = null;
    const m = openModal({ title, body: parts, actions: [cancel, ok], danger, onClose: (v) => { clearInterval(timer); resolve(v === true); } });
    ok.addEventListener("click", () => m.close(true));
    cancel.addEventListener("click", () => m.close(false));
    if (expiresIn) {
      const end = Date.now() + expiresIn * 1000;
      const tick = () => {
        const left = Math.round((end - Date.now()) / 1000);
        if (left <= 0) { m.close(false); toast("The confirm window ran out. Nothing was done.", "warn"); return; }
        note.textContent = `This confirm expires in ${left} s.`;
      };
      tick();
      timer = setInterval(tick, 1000);
    }
  });
}

/** Simple form dialog: resolves to the values object or null. fields: [{name, label, type, value, min, max, step, options, hint}] */
export function formDialog({ title, fields, submitLabel = "Continue", intro = null }) {
  return new Promise((resolve) => {
    const inputs = {};
    const body = [intro ? el("p", null, intro) : null];
    for (const f of fields) {
      const id = "f-" + f.name + "-" + Math.random().toString(36).slice(2, 6);
      let input;
      if (f.type === "select") {
        input = el("select", { id }, f.options.map((o) => el("option", { value: o.value, selected: o.value === f.value }, o.label)));
      } else {
        input = el("input", { id, type: f.type || "text", value: f.value ?? "", min: f.min, max: f.max, step: f.step, placeholder: f.placeholder });
      }
      inputs[f.name] = input;
      body.push(el("div", { class: "field", style: "margin-bottom:10px" },
        el("label", { for: id }, f.label), input, f.hint ? el("span", { class: "hint" }, f.hint) : null));
    }
    const ok = el("button", { class: "btn primary", type: "button" }, submitLabel);
    const cancel = el("button", { class: "btn", type: "button" }, "Cancel");
    const m = openModal({ title, body, actions: [cancel, ok], onClose: (v) => resolve(v || null) });
    ok.addEventListener("click", () => {
      const out = {};
      for (const [k, i] of Object.entries(inputs)) out[k] = i.value;
      m.close(out);
    });
    cancel.addEventListener("click", () => m.close(null));
  });
}

/** Shimmering placeholder lines while something loads (the text is for screen readers). */
export function loading(text = "Loading", lines = 3) {
  return el("div", { class: "skeleton", role: "status", "aria-label": text },
    Array.from({ length: lines }, () => el("span", { class: "sk-line" })));
}

export function reducedMotion() {
  return !!(window.matchMedia && window.matchMedia("(prefers-reduced-motion: reduce)").matches);
}

// ---------------------------------------------------------------- top progress bar

let busyCount = 0;
let doneTimer = null;

/** Thin bar at the top of the page while a page loads or a request you started is running. */
export const progress = {
  start() {
    const bar = document.getElementById("topbar");
    busyCount++;
    if (!bar) return;
    clearTimeout(doneTimer);
    bar.classList.remove("done");
    if (!bar.classList.contains("on")) { void bar.offsetWidth; bar.classList.add("on"); }
  },
  done() {
    const bar = document.getElementById("topbar");
    busyCount = Math.max(0, busyCount - 1);
    if (!bar || busyCount) return;
    bar.classList.add("done");
    doneTimer = setTimeout(() => bar.classList.remove("on", "done"), 420);
  },
};

export function errorBox(err) {
  return el("div", { class: "error-box", role: "alert" }, "Could not load: " + (err && err.message ? err.message : String(err)));
}

/** Read a CSS custom property from :root (used for chart colours). */
export function cssVar(name) {
  return getComputedStyle(document.documentElement).getPropertyValue(name).trim();
}
