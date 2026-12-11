// Dashboard entry point: welcome screen, hash router, SSE client with reconnect, offline banner, polling
// fallback, header status bar, theme menu (system / light / dark) and the always-visible STOP ALL button.

import { stopAll } from "./actions.js";
import { api, toLogin } from "./api.js";
import { store } from "./store.js";
import { busyWhile, clear, cssVar, el, errorBox, fmtDuration, isNum, loading, progress, reducedMotion, toast, fill } from "./ui.js";
import { startWelcome } from "./welcome.js";

const ROUTES = {
  overview: { title: "Overview", load: () => import("./pages/overview.js") },
  chart: { title: "Chart", load: () => import("./pages/chart.js") },
  signals: { title: "Signals", load: () => import("./pages/signals.js") },
  trades: { title: "Trades and performance", load: () => import("./pages/trades.js") },
  news: { title: "News", load: () => import("./pages/news.js") },
  settings: { title: "Settings and control", load: () => import("./pages/settings.js") },
  system: { title: "System", load: () => import("./pages/system.js") },
};

const OFFLINE_AFTER_MS = 10000;
const POLL_MS = 5000;
const BACKOFF_S = [1, 2, 5, 10, 15];

const view = document.getElementById("view");
let unmount = null;
let routeToken = 0;
let welcome = { session() {}, status() {}, done: Promise.resolve() };

// ---------------------------------------------------------------- router

function currentRoute() {
  const m = /^#\/([a-z-]+)/.exec(location.hash || "");
  const name = m ? m[1] : "overview";
  return ROUTES[name] ? name : "overview";
}

async function route() {
  const name = currentRoute();
  if (!location.hash.startsWith("#/" + name)) history.replaceState(null, "", "#/" + name);
  const token = ++routeToken;
  if (unmount) { try { unmount(); } catch (e) { console.error(e); } unmount = null; }
  for (const a of document.querySelectorAll("#nav a")) {
    if (a.getAttribute("href") === "#/" + name) a.setAttribute("aria-current", "page");
    else a.removeAttribute("aria-current");
  }
  placeNavIndicator();
  const r = ROUTES[name];
  document.title = `${r.title} | ${(store.status && store.status.display_name) || "Gold Bot"}`;
  fill(view, loading("Loading " + r.title));
  progress.start();
  try {
    const mod = await r.load();
    if (token !== routeToken) return;
    clear(view);
    const ctx = { store, api, title: r.title };
    unmount = (await mod.mount(view, ctx)) || null;
    if (token !== routeToken && unmount) { unmount(); unmount = null; }
    if (token === routeToken) enterView();
  } catch (e) {
    console.error(e);
    if (token === routeToken) fill(view, errorBox(e));
  } finally {
    progress.done();
  }
}

/** Fade the new page in (restarts the CSS animation on every route change). */
function enterView() {
  view.classList.remove("view-enter");
  void view.offsetWidth;
  view.classList.add("view-enter");
}

// ---------------------------------------------------------------- header

// Status bar: one glass bar in three groups (account | trading state | system health) plus the heartbeat.
// Rebuilt only when something in it changes; the heartbeat updates in place and pulses on every new beat.

const SVG_NS = "http://www.w3.org/2000/svg";
const ICONS = {
  bolt: ["M9 1.5 3.5 9H8l-1 5.5L12.5 7H8z"],
  approve: ["M8 14.25A6.25 6.25 0 1 0 8 1.75a6.25 6.25 0 0 0 0 12.5z", "M5.4 8.1 7.2 9.9 10.6 6.3"],
  paper: ["M4 1.75h5.5l3 3v9.5H4z", "M9.25 1.75v3.25h3.25", "M6 8.5h4.5M6 11h4.5"],
  shield: ["M8 1.6 13 3.5v4c0 3.2-2.1 5.6-5 6.9-2.9-1.3-5-3.7-5-6.9v-4z", "M5.8 8 7.3 9.5 10.3 6.5"],
  shieldX: ["M8 1.6 13 3.5v4c0 3.2-2.1 5.6-5 6.9-2.9-1.3-5-3.7-5-6.9v-4z", "M6.2 6.2l3.6 3.6M9.8 6.2 6.2 9.8"],
  pause: ["M6 4v8M10 4v8"],
  heart: ["M8 13.6S2 10.1 2 6a3 3 0 0 1 6-1.1A3 3 0 0 1 14 6c0 4.1-6 7.6-6 7.6z"],
};
const MODES = {
  auto: ["Auto", "bolt", "The bot sends orders on its own"],
  semi_auto: ["Semi-auto", "approve", "Every trade needs your approval"],
  paper: ["Paper", "paper", "No orders: signals are logged only"],
};

function icon(name, cls = "") {
  const svg = document.createElementNS(SVG_NS, "svg");
  svg.setAttribute("viewBox", "0 0 16 16");
  svg.setAttribute("aria-hidden", "true");
  svg.setAttribute("focusable", "false");
  svg.setAttribute("class", "sb-ico " + cls);
  for (const d of ICONS[name]) {
    const p = document.createElementNS(SVG_NS, "path");
    p.setAttribute("d", d);
    svg.append(p);
  }
  return svg;
}

let headerSig = null;
let heartEl = null;
let lastBeatAge = null;

function renderHeader(s) {
  const box = document.getElementById("header-status");
  if (!s) {
    headerSig = null;
    fill(box, el("div", { class: "statusbar connecting" }, el("span", { class: "sb-item" }, el("span", { class: "sb-dot" }), "Connecting to the bot")));
    return;
  }
  document.getElementById("brand-name").textContent = s.display_name || "Gold Bot";
  const sig = JSON.stringify([s.account, s.mode, s.kill_switch, s.kill_reason, s.paused, s.paused_reason,
    s.mt5_connected, s.ai_ok, s.ai_detail, s.news_ok, s.news_detail]);
  if (sig !== headerSig) {
    headerSig = sig;
    fill(box, statusBar(s));
  }
  updateHeartbeat(s.heartbeat_age_s);
  const kb = document.getElementById("kill-banner");
  if (s.kill_switch) {
    kb.textContent = `Kill switch is ON${s.kill_reason ? ": " + s.kill_reason : ""}. No new trades until it is reset (Settings page).`;
    kb.hidden = false;
  } else if (s.paused) {
    kb.textContent = `New entries paused${s.paused_reason ? ": " + s.paused_reason : ""}. Open trades are still managed.`;
    kb.hidden = false;
  } else {
    kb.hidden = true;
  }
  const fi = document.getElementById("footer-info");
  fi.textContent = `${s.display_name || "Gold Bot"} ${s.version || ""} | ${s.symbol || "XAUUSD"} | ${s.server || ""}`.trim();
}

function statusBar(s) {
  const live = s.account === "LIVE";
  const [modeName, modeIcon, modeHelp] = MODES[s.mode] || [String(s.mode || "-").replace("_", "-"), "bolt", ""];
  const tradingState = s.kill_switch ? "bad" : s.paused ? "warn" : "";
  const health = [
    ["MT5", s.mt5_connected, "bad", s.mt5_connected ? "MT5 connected" : "MT5 not connected"],
    ["AI", s.ai_ok, "bad", s.ai_ok ? "AI ok" : s.ai_detail || "AI problem"],
    ["News", s.news_ok, "warn", s.news_ok ? "News feed ok" : s.news_detail || "News problem"],
  ];
  const healthState = health.some(([, ok, k]) => !ok && k === "bad") ? "bad" : health.some(([, ok]) => !ok) ? "warn" : "";
  heartEl = el("span", { class: "sb-item sb-heart", title: "Time since the bot's main loop last ran" },
    icon("heart"), el("span", { class: "sb-heart-label" }, "Heartbeat"), el("span", { class: "sb-heart-age num" }, "-"));
  lastBeatAge = null;
  return el("div", { class: "statusbar" + (live ? " is-live" : "") },
    el("div", { class: "sb-group sb-account" },
      el("span", { class: "acct " + (live ? "live" : "demo"), title: live ? "Real money account" : "Demo account (paper money)" },
        live ? "LIVE" : "DEMO")),
    el("span", { class: "sb-sep", "aria-hidden": "true" }),
    el("div", { class: "sb-group " + tradingState },
      el("span", { class: "sb-item sb-mode mode-" + (s.mode || "x"), title: modeHelp },
        icon(modeIcon), el("span", { class: "sb-muted" }, "Mode"), el("b", null, modeName)),
      s.kill_switch
        ? el("span", { class: "sb-item bad", title: s.kill_reason || "Kill switch is on" }, icon("shieldX"), el("b", null, "Kill switch ON"))
        : el("span", { class: "sb-item", title: "Engaged by STOP ALL or the risk limits" }, icon("shield", "ok"), "Kill switch off"),
      s.paused ? el("span", { class: "sb-item warn", title: s.paused_reason || "New entries paused" }, icon("pause"), el("b", null, "Paused")) : null),
    el("span", { class: "sb-sep", "aria-hidden": "true" }),
    el("div", { class: "sb-group sb-health " + healthState },
      health.map(([name, ok, kind, title]) => el("span", { class: "sb-item sb-svc " + (ok ? "ok" : kind), title },
        el("span", { class: "sb-dot" }), ok ? name : name + " down"))),
    el("span", { class: "sb-sep", "aria-hidden": "true" }),
    el("div", { class: "sb-group" }, heartEl));
}

function updateHeartbeat(age) {
  if (!heartEl) return;
  const ageEl = heartEl.querySelector(".sb-heart-age");
  if (!isNum(age)) { ageEl.textContent = "-"; heartEl.className = "sb-item sb-heart"; return; }
  ageEl.textContent = fmtDuration(age);
  heartEl.className = "sb-item sb-heart " + (age > 60 ? "bad" : age > 15 ? "warn" : "ok");
  // the main loop just ran (age went down): one pulse
  if (lastBeatAge !== null && age < lastBeatAge) {
    heartEl.classList.remove("beat");
    void heartEl.offsetWidth;
    heartEl.classList.add("beat");
  }
  lastBeatAge = age;
}

function setOfflineBanner(offline) {
  document.getElementById("offline-banner").hidden = !offline;
}

// ---------------------------------------------------------------- live data: SSE + polling fallback

let es = null;
let attempt = 0;
let reconnectTimer = null;
let lastStreamStatusAt = 0;

function connectStream() {
  clearTimeout(reconnectTimer);
  if (es) es.close();
  es = new EventSource("/api/stream");
  es.addEventListener("open", () => { attempt = 0; });
  es.addEventListener("hello", (e) => {
    const d = safeParse(e.data);
    if (d && typeof d.last_event_id === "number" && d.last_event_id < store.lastEventId) {
      // server restarted: event ids start again
      store.lastEventId = 0;
    }
  });
  es.addEventListener("status", (e) => {
    const s = safeParse(e.data);
    if (!s) return;
    lastStreamStatusAt = Date.now();
    onStatus(s);
  });
  es.addEventListener("position", (e) => {
    const d = safeParse(e.data);
    if (d && d.position) store.upsertPosition(d.action, d.position);
  });
  es.addEventListener("approval", (e) => {
    const d = safeParse(e.data);
    if (!d || !d.approval) return;
    store.applyApproval(d);
    if (d.action === "added") toast(`New approval: ${d.approval.side.toUpperCase()} ${d.approval.symbol}`, "warn", "Approval needed");
    if (d.action === "resolved" && d.resolved_by && !String(d.resolved_by).startsWith("dashboard")) {
      toast(`Approval ${d.approval.id} answered from ${d.resolved_by}: ${d.result}`, "info");
    }
  });
  es.addEventListener("event", (e) => {
    const d = safeParse(e.data);
    if (d) store.addEvents([d]);
  });
  es.addEventListener("error", () => {
    es.close();
    es = null;
    const wait = BACKOFF_S[Math.min(attempt, BACKOFF_S.length - 1)];
    attempt++;
    reconnectTimer = setTimeout(async () => {
      // EventSource cannot see a 401, so ask the session endpoint before reconnecting.
      try {
        const s = await api.session();
        if (s && s.remote && !s.authenticated) { toLogin(); return; }
      } catch { /* offline: just retry */ }
      connectStream();
    }, wait * 1000);
  });
}

function safeParse(t) {
  try { return JSON.parse(t); } catch { return null; }
}

let lastPositionsCount = null;
function onStatus(s) {
  welcome.status(s);
  store.setStatus(s);
  store.setOnline(true);
  renderHeader(s);
  // keep positions and approvals in sync if an SSE message was missed
  if (isNum(s.positions) && s.positions !== store.positions.size && s.positions !== lastPositionsCount) {
    refreshPositions();
  }
  lastPositionsCount = s.positions;
  if (isNum(s.approvals) && s.approvals !== store.approvals.size) refreshApprovals();
}

async function refreshPositions() {
  try { store.setPositions((await api.get("/api/positions", null, { quiet: true })).positions || []); } catch { /* next tick */ }
}

async function refreshApprovals() {
  try { store.setApprovals((await api.get("/api/approvals", null, { quiet: true })).approvals || []); } catch { /* next tick */ }
}

async function refreshEvents() {
  try {
    const r = await api.get("/api/events", { limit: 100, after_id: store.lastEventId || null }, { quiet: true });
    store.addEvents(r.events || []);
  } catch { /* next tick */ }
}

async function poll() {
  try {
    const s = await api.get("/api/status", null, { quiet: true });
    onStatus(s);
    await Promise.all([refreshPositions(), refreshApprovals(), refreshEvents()]);
  } catch { /* offline banner handles it */ }
}

function startWatchdogs() {
  // Offline banner: nothing from stream or poll for 10 s.
  setInterval(() => {
    const quiet = Date.now() - store.lastStatusAt > OFFLINE_AFTER_MS;
    setOfflineBanner(quiet);
    if (quiet) store.setOnline(false);
  }, 1000);
  // Polling fallback every 5 s while the stream is not delivering status.
  setInterval(() => {
    if (Date.now() - lastStreamStatusAt > POLL_MS + 1000) poll();
  }, POLL_MS);
}

// ---------------------------------------------------------------- theme
// Three choices: "system" (default, follows the device and switches live with it), "light" and "dark".
// The choice is saved in the browser (key goldbot.theme); the inline script in <head> applies it before
// first paint. Charts listen for the goldbot:theme event and recolour.

const THEME_KEY = "goldbot.theme";
const THEME_LABEL = { system: "System", light: "Light", dark: "Dark" };
const darkQuery = window.matchMedia ? window.matchMedia("(prefers-color-scheme: dark)") : null;

function storedTheme() {
  let t = null;
  try { t = localStorage.getItem(THEME_KEY); } catch { /* storage blocked */ }
  return t === "light" || t === "dark" ? t : "system";
}

function deviceTheme() {
  return darkQuery && darkQuery.matches ? "dark" : "light";
}

function effectiveTheme() {
  const t = document.documentElement.getAttribute("data-theme");
  return t === "light" || t === "dark" ? t : deviceTheme();
}

function syncThemeColor(choice) {
  // Mobile browser bars: in "system" the two media-keyed metas from index.html apply; a forced theme sets both.
  const canvas = cssVar("--canvas") || (effectiveTheme() === "dark" ? "#000000" : "#FFFFFF");
  document.querySelectorAll('meta[name="theme-color"]').forEach((m) => {
    if (choice === "system") m.setAttribute("content", (m.media || "").includes("dark") ? "#000000" : "#FFFFFF");
    else m.setAttribute("content", canvas);
  });
}

function setupTheme() {
  const btn = document.getElementById("theme-toggle");
  const menu = document.getElementById("theme-menu");
  const text = btn.querySelector(".theme-label");
  const items = [...menu.querySelectorAll("[data-theme-choice]")];
  let choice = storedTheme();

  const label = () => {
    const eff = effectiveTheme();
    btn.dataset.choice = choice;
    btn.dataset.current = eff;
    if (text) text.textContent = THEME_LABEL[choice];
    btn.setAttribute("aria-label", `Theme: ${THEME_LABEL[choice]}${choice === "system" ? ` (${eff} now)` : ""}. Change theme`);
    btn.title = choice === "system" ? `Theme follows this device (${eff} now)` : `Theme: ${THEME_LABEL[choice]}`;
    for (const it of items) it.setAttribute("aria-checked", String(it.dataset.themeChoice === choice));
  };

  const apply = (next) => {
    const before = effectiveTheme();
    const run = () => {
      choice = next;
      if (next === "system") document.documentElement.removeAttribute("data-theme");
      else document.documentElement.setAttribute("data-theme", next);
      try {
        if (next === "system") localStorage.removeItem(THEME_KEY); else localStorage.setItem(THEME_KEY, next);
      } catch { /* storage blocked: the theme lasts this visit */ }
      label();
      syncThemeColor(next);
      window.dispatchEvent(new CustomEvent("goldbot:theme", { detail: effectiveTheme() }));
    };
    // Circular reveal from the theme button where the browser supports view transitions.
    const after = next === "system" ? deviceTheme() : next;
    if (after === before || !document.startViewTransition || reducedMotion()) { run(); return; }
    const r = btn.getBoundingClientRect();
    const x = r.left + r.width / 2, y = r.top + r.height / 2;
    const radius = Math.hypot(Math.max(x, innerWidth - x), Math.max(y, innerHeight - y));
    const vt = document.startViewTransition(run);
    vt.ready.then(() => {
      document.documentElement.animate(
        { clipPath: [`circle(0px at ${x}px ${y}px)`, `circle(${radius}px at ${x}px ${y}px)`] },
        { duration: 520, easing: "cubic-bezier(.2,.7,.2,1)", pseudoElement: "::view-transition-new(root)" });
    }).catch(() => { /* transition skipped: the theme is applied anyway */ });
  };

  const open = (on, focusItem = false) => {
    menu.hidden = !on;
    btn.setAttribute("aria-expanded", String(on));
    if (on && focusItem) (items.find((i) => i.dataset.themeChoice === choice) || items[0]).focus();
  };

  btn.addEventListener("click", () => open(menu.hidden, true));
  btn.addEventListener("keydown", (e) => {
    if (e.key === "ArrowDown" || e.key === "ArrowUp") { e.preventDefault(); open(true, true); }
  });
  for (const it of items) {
    it.addEventListener("click", () => { open(false); btn.focus(); apply(it.dataset.themeChoice); });
  }
  menu.addEventListener("keydown", (e) => {
    const i = items.indexOf(document.activeElement);
    if (e.key === "ArrowDown") { e.preventDefault(); items[(i + 1) % items.length].focus(); }
    else if (e.key === "ArrowUp") { e.preventDefault(); items[(i - 1 + items.length) % items.length].focus(); }
    else if (e.key === "Home") { e.preventDefault(); items[0].focus(); }
    else if (e.key === "End") { e.preventDefault(); items[items.length - 1].focus(); }
    else if (e.key === "Escape") { e.preventDefault(); e.stopPropagation(); open(false); btn.focus(); }
    else if (e.key === "Tab") open(false);
  });
  document.addEventListener("click", (e) => { if (!menu.hidden && !e.target.closest(".theme-wrap")) open(false); });
  window.addEventListener("hashchange", () => open(false));

  label();
  syncThemeColor(choice);
  if (darkQuery) {
    darkQuery.addEventListener("change", () => {
      label();
      if (choice === "system") window.dispatchEvent(new CustomEvent("goldbot:theme", { detail: effectiveTheme() }));
    });
  }
  // Another tab changed the theme: follow it.
  window.addEventListener("storage", (e) => {
    if (e.key === THEME_KEY) { const next = storedTheme(); if (next !== choice) apply(next); }
  });
}

// ---------------------------------------------------------------- actions in the header

/**
 * Desktop: one underline that slides to the active page (the names are spread evenly by CSS). Measured from
 * the link's text box, so it is exactly as wide as the word. Hidden below 1024 px, where the menu takes over.
 */
function placeNavIndicator() {
  const nav = document.getElementById("nav");
  const bar = document.getElementById("nav-indicator");
  const a = nav && nav.querySelector("a[aria-current='page']");
  if (!bar) return;
  if (!a || getComputedStyle(bar).display === "none") { bar.style.opacity = "0"; return; }
  const range = document.createRange();
  range.selectNodeContents(a);
  const t = range.getBoundingClientRect(), n = nav.getBoundingClientRect();
  bar.style.width = `${t.width}px`;
  bar.style.transform = `translateX(${t.left - n.left}px)`;
  bar.style.opacity = "1";
  if (!bar.classList.contains("ready")) requestAnimationFrame(() => bar.classList.add("ready"));
}

function setupNav() {
  // Below 1024px the page links collapse behind a menu button (DESIGN.md, responsive behavior).
  const header = document.querySelector(".app-header");
  const btn = document.getElementById("nav-toggle");
  const nav = document.getElementById("nav");
  window.addEventListener("hashchange", () => requestAnimationFrame(placeNavIndicator));
  if (window.ResizeObserver) new ResizeObserver(() => placeNavIndicator()).observe(nav);
  else window.addEventListener("resize", placeNavIndicator);
  if (document.fonts && document.fonts.ready) document.fonts.ready.then(placeNavIndicator);
  const setOpen = (open) => {
    header.classList.toggle("nav-open", open);
    btn.setAttribute("aria-expanded", String(open));
    btn.setAttribute("aria-label", open ? "Close menu" : "Menu");
  };
  btn.addEventListener("click", () => {
    const open = btn.getAttribute("aria-expanded") !== "true";
    setOpen(open);
    if (open) { const a = nav.querySelector("a[aria-current]") || nav.querySelector("a"); if (a) a.focus(); }
  });
  nav.addEventListener("click", (e) => { if (e.target.closest("a")) setOpen(false); });
  document.addEventListener("keydown", (e) => {
    if (e.key === "Escape" && header.classList.contains("nav-open")) { setOpen(false); btn.focus(); }
  });
  document.addEventListener("click", (e) => { if (!header.contains(e.target)) setOpen(false); });
  window.addEventListener("hashchange", () => setOpen(false));
  // The header is transparent at the top of the page and gets a solid, blurred background once content scrolls under it.
  const onScroll = () => header.classList.toggle("scrolled", window.scrollY > 4);
  window.addEventListener("scroll", onScroll, { passive: true });
  onScroll();
}

function setupHeaderActions() {
  setupNav();
  const stop = document.getElementById("stop-all-btn");
  stop.addEventListener("click", busyWhile(stop, stopAll));
  const lo = document.getElementById("logout-btn");
  lo.addEventListener("click", async () => {
    try { await api.logout(); } catch { /* go to login anyway */ }
    location.href = "/login.html";
  });
}

// ---------------------------------------------------------------- boot

async function boot() {
  welcome = startWelcome();
  setupTheme();
  setupHeaderActions();
  renderHeader(null);
  try {
    const sess = await api.session();
    store.session = sess;
    welcome.session(sess);
    if (sess.remote && !sess.authenticated) { toLogin("expired"); return; }
    document.getElementById("logout-btn").hidden = !sess.remote;
  } catch {
    /* bot offline: keep going, the banner shows it */
  }
  window.addEventListener("hashchange", route);
  route();
  poll();
  connectStream();
  startWatchdogs();
}

window.addEventListener("error", (e) => console.error("Unhandled error:", e.message));
window.addEventListener("unhandledrejection", (e) => console.error("Unhandled rejection:", e.reason));
boot();
