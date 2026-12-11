// Welcome screen. Plays once per browser tab (sessionStorage "goldbot.welcomed"; the inline script in index.html
// decides before first paint) and doubles as the first-load screen: it waits for the first bot status, shows the
// live price, then opens the dashboard.
//
// Every run is different: a random scene (gold dust, candles, orbits, price waves, constellation, sunburst), each
// with its own random layout, one of several gold palettes, a random title effect and a random glow position.
// The scene shown last time is never repeated straight away.
//
// Safety: the screen covers STOP ALL, so it is short (MAX_MS at most, even with the bot offline), any click,
// tap or key skips it, and index.html removes it after 5 s even if this module fails to load.

const MIN_MS = 1700; // shortest run when the bot answers at once
const MAX_MS = 3000; // longest run, bot answering or not
const RM_MIN_MS = 450; // reduced motion: a quick fade, no animation
const RM_MAX_MS = 1500;
const EXIT_MS = 560;
const TAU = Math.PI * 2;

const PALETTES = [
  { dark: ["#F5C451", "#E8A93B", "#FFE7A3"], light: ["#B7791F", "#9A6B12", "#D4A23A"], accent: { dark: "#5B9CF6", light: "#1E5BD8" } },
  { dark: ["#F2B9A0", "#E79A7E", "#FFD9C7"], light: ["#B5654A", "#9C4F37", "#C9805F"], accent: { dark: "#B48CFF", light: "#6E4FE0" } },
  { dark: ["#F7E7CE", "#E9CF9F", "#FFF6E6"], light: ["#A07B3F", "#8A6631", "#B8925A"], accent: { dark: "#7FD1C1", light: "#04735D" } },
  { dark: ["#FFB547", "#FF8F3D", "#FFD58A"], light: ["#B45309", "#92400E", "#C2680E"], accent: { dark: "#6E8BFF", light: "#2F6AE0" } },
  { dark: ["#ECE6D6", "#D4C9A8", "#FFFFFF"], light: ["#6B6457", "#857C69", "#4A4438"], accent: { dark: "#F5C451", light: "#B7791F" } },
];
const TITLE_FX = ["fx-rise", "fx-blur", "fx-spread", "fx-wave"];

// ---------------------------------------------------------------- small helpers

function mulberry32(a) {
  return function () {
    a |= 0; a = (a + 0x6D2B79F5) | 0;
    let t = Math.imul(a ^ (a >>> 15), 1 | a);
    t = (t + Math.imul(t ^ (t >>> 7), 61 | t)) ^ t;
    return ((t ^ (t >>> 14)) >>> 0) / 4294967296;
  };
}

function seed() {
  try { return crypto.getRandomValues(new Uint32Array(1))[0]; } catch { return (Math.random() * 2 ** 32) >>> 0; }
}

const clamp = (v, a = 0, b = 1) => Math.min(b, Math.max(a, v));
const easeOut = (k) => 1 - Math.pow(1 - k, 3);
const easeInOut = (k) => (k < 0.5 ? 4 * k * k * k : 1 - Math.pow(-2 * k + 2, 3) / 2);

function rgba(hex, a) {
  const h = hex.replace("#", "");
  const n = parseInt(h.length === 3 ? h.split("").map((c) => c + c).join("") : h, 16);
  return `rgba(${(n >> 16) & 255}, ${(n >> 8) & 255}, ${n & 255}, ${a})`;
}

/** Pre-rendered soft glow dot (drawImage is far cheaper than shadowBlur per particle). */
function sprite(color, dark) {
  const s = 64;
  const c = document.createElement("canvas");
  c.width = c.height = s;
  const g = c.getContext("2d");
  const gr = g.createRadialGradient(s / 2, s / 2, 0, s / 2, s / 2, s / 2);
  gr.addColorStop(0, rgba(color, 1));
  gr.addColorStop(dark ? 0.18 : 0.3, rgba(color, dark ? 0.75 : 0.9));
  gr.addColorStop(dark ? 0.45 : 0.42, rgba(color, dark ? 0.22 : 0.12));
  gr.addColorStop(1, rgba(color, 0));
  g.fillStyle = gr;
  g.fillRect(0, 0, s, s);
  return c;
}

function greeting() {
  const h = new Date().getHours();
  if (h < 5) return "Working late";
  if (h < 12) return "Good morning";
  if (h < 17) return "Good afternoon";
  if (h < 22) return "Good evening";
  return "Good night";
}

// ---------------------------------------------------------------- scenes
// Each scene gets (ctx, W, H, rnd, P) and returns draw(t) for t in ms since start. P = {colors, accent, muted,
// sprites, accentSprite, dark}. The centre (brand and greeting) stays mostly clear.

function sceneDust(ctx, W, H, rnd, P) {
  const cx = W / 2, cy = H / 2, m = Math.min(W, H);
  const R = m * (0.27 + rnd() * 0.08);
  const n = Math.round((90 + rnd() * 130) * clamp(W / 1100, 0.55, 1.2));
  const fromEdges = rnd() < 0.5;
  const spin = (rnd() < 0.5 ? -1 : 1) * (0.12 + rnd() * 0.35);
  const squash = 0.75 + rnd() * 0.25;
  const ps = Array.from({ length: n }, () => {
    let sx, sy;
    if (fromEdges) { const a = rnd() * TAU, d = Math.hypot(W, H) * 0.62; sx = cx + Math.cos(a) * d; sy = cy + Math.sin(a) * d; }
    else { sx = rnd() * W; sy = rnd() * H; }
    return { a: rnd() * TAU, r: R * (0.82 + rnd() * 0.36), sx, sy, delay: rnd() * 450, dur: 900 + rnd() * 650,
      size: 3 + rnd() * 9, c: (rnd() * P.sprites.length) | 0, tw: rnd() * TAU };
  });
  return (t) => {
    for (const p of ps) {
      const k = easeInOut(clamp((t - p.delay) / p.dur));
      const ang = p.a + (spin * t) / 1000;
      const tx = cx + Math.cos(ang) * p.r, ty = cy + Math.sin(ang) * p.r * squash;
      const x = p.sx + (tx - p.sx) * k, y = p.sy + (ty - p.sy) * k;
      ctx.globalAlpha = clamp(k * 1.6) * (0.55 + 0.45 * Math.sin(t / 170 + p.tw));
      const s = p.size * (0.5 + 0.5 * k);
      ctx.drawImage(P.sprites[p.c], x - s, y - s, s * 2, s * 2);
    }
  };
}

function sceneCandles(ctx, W, H, rnd, P) {
  const n = W < 640 ? 16 + ((rnd() * 8) | 0) : 26 + ((rnd() * 18) | 0);
  const span = Math.min(W * 0.88, 1180), x0 = (W - span) / 2, step = span / n, bw = Math.max(3, step * (0.38 + rnd() * 0.18));
  const drift = 0.25 + rnd() * 0.45, vol = 0.8 + rnd() * 0.8;
  let price = 0;
  const bars = [];
  for (let i = 0; i < n; i++) {
    const open = price;
    const close = open + drift + (rnd() - 0.48) * 2.2 * vol;
    const high = Math.max(open, close) + rnd() * vol;
    const low = Math.min(open, close) - rnd() * vol;
    bars.push({ open, close, high, low });
    price = close;
  }
  const lo = Math.min(...bars.map((b) => b.low)), hi = Math.max(...bars.map((b) => b.high));
  const below = rnd() < 0.6; // band under the brand, or a faint band right through it
  const top = below ? H * 0.6 : H * 0.28, bottom = below ? H * 0.9 : H * 0.78;
  const y = (v) => bottom - ((v - lo) / (hi - lo || 1)) * (bottom - top);
  const per = 1050 / n;
  const alpha = below ? 0.9 : 0.42;
  return (t) => {
    let headX = null, headY = null;
    ctx.lineWidth = 1;
    for (let i = 0; i < n; i++) {
      const k = easeOut(clamp((t - 120 - i * per) / 380));
      if (k <= 0) break;
      const b = bars[i], cx = x0 + step * (i + 0.5), mid = y((b.open + b.close) / 2);
      const up = b.close >= b.open;
      const col = up ? P.colors[i % 2] : P.muted;
      ctx.globalAlpha = alpha * k;
      ctx.strokeStyle = col;
      ctx.beginPath();
      ctx.moveTo(cx, mid + (y(b.high) - mid) * k);
      ctx.lineTo(cx, mid + (y(b.low) - mid) * k);
      ctx.stroke();
      const yo = mid + (y(Math.max(b.open, b.close)) - mid) * k, yc = mid + (y(Math.min(b.open, b.close)) - mid) * k;
      ctx.fillStyle = col;
      ctx.fillRect(cx - bw / 2, yo, bw, Math.max(1.5, yc - yo));
      headX = cx; headY = y(b.close);
    }
    // close line, drawn as the candles appear
    const shown = clamp((t - 120) / (per * n + 380)) * n;
    if (shown > 1) {
      ctx.globalAlpha = below ? 0.85 : 0.5;
      ctx.strokeStyle = P.accent;
      ctx.lineWidth = 1.6;
      ctx.beginPath();
      for (let i = 0; i < Math.min(n, Math.ceil(shown)); i++) {
        const px = x0 + step * (i + 0.5), py = y(bars[i].close);
        if (i === 0) ctx.moveTo(px, py); else ctx.lineTo(px, py);
      }
      ctx.stroke();
    }
    if (headX !== null) {
      ctx.globalAlpha = 0.9;
      const s = 16 + 4 * Math.sin(t / 120);
      ctx.drawImage(P.accentSprite, headX - s, headY - s, s * 2, s * 2);
    }
  };
}

function sceneOrbits(ctx, W, H, rnd, P) {
  const cx = W / 2, cy = H / 2, m = Math.min(W, H);
  const k = 3 + ((rnd() * 3) | 0);
  const baseRot = rnd() * Math.PI;
  const rings = Array.from({ length: k }, (_, i) => {
    const rx = m * (0.24 + i * (0.09 + rnd() * 0.05));
    return { rx, ry: rx * (0.22 + rnd() * 0.32), rot: baseRot + (rnd() - 0.5) * 0.9, delay: i * 130,
      dots: Array.from({ length: 1 + ((rnd() * 3) | 0) }, () => ({ a: rnd() * TAU, v: (rnd() < 0.5 ? -1 : 1) * (0.6 + rnd() * 1.6), c: (rnd() * P.sprites.length) | 0, s: 7 + rnd() * 9 })) };
  });
  return (t) => {
    for (const r of rings) {
      const p = easeInOut(clamp((t - r.delay) / 1150));
      if (p <= 0) continue;
      ctx.save();
      ctx.translate(cx, cy);
      ctx.rotate(r.rot + t / 9000);
      ctx.globalAlpha = 0.45;
      ctx.strokeStyle = P.colors[0];
      ctx.lineWidth = 1;
      ctx.beginPath();
      ctx.ellipse(0, 0, r.rx, r.ry, 0, -Math.PI / 2, -Math.PI / 2 + TAU * p);
      ctx.stroke();
      for (const d of r.dots) {
        const a = d.a + (d.v * t) / 1000;
        ctx.globalAlpha = p;
        ctx.drawImage(P.sprites[d.c], Math.cos(a) * r.rx - d.s, Math.sin(a) * r.ry - d.s, d.s * 2, d.s * 2);
      }
      ctx.restore();
    }
  };
}

function sceneWaves(ctx, W, H, rnd, P) {
  const L = 4 + ((rnd() * 4) | 0);
  const gap = Math.min(H * 0.055, 34);
  const cy = H * (rnd() < 0.5 ? 0.5 : 0.62);
  const lines = Array.from({ length: L }, (_, i) => ({
    y0: cy + (i - (L - 1) / 2) * gap,
    comps: Array.from({ length: 3 }, () => ({ amp: 8 + rnd() * 34, f: ((0.6 + rnd() * 2.6) * TAU) / W, ph: rnd() * TAU, sp: (rnd() - 0.5) * 0.004 })),
    col: i % 3 === 1 ? P.accent : P.colors[i % P.colors.length],
    delay: i * 90 + rnd() * 120,
    alpha: 0.3 + rnd() * 0.5,
  }));
  return (t) => {
    for (const ln of lines) {
      const p = easeOut(clamp((t - ln.delay) / 1300));
      if (p <= 0) continue;
      const xEnd = W * p;
      const g = ctx.createLinearGradient(0, 0, W, 0);
      g.addColorStop(0, rgba(ln.col, 0));
      g.addColorStop(0.35, rgba(ln.col, ln.alpha));
      g.addColorStop(1, rgba(ln.col, ln.alpha));
      ctx.globalAlpha = 1;
      ctx.strokeStyle = g;
      ctx.lineWidth = 1.5;
      ctx.beginPath();
      let hy = ln.y0;
      for (let x = 0; x <= xEnd; x += 6) {
        let yv = ln.y0;
        for (const c of ln.comps) yv += c.amp * Math.sin(x * c.f + c.ph + c.sp * t);
        if (x === 0) ctx.moveTo(x, yv); else ctx.lineTo(x, yv);
        hy = yv;
      }
      ctx.stroke();
      if (p < 1) {
        const s = 14;
        ctx.globalAlpha = 0.9;
        ctx.drawImage(P.sprites[0], xEnd - s, hy - s, s * 2, s * 2);
      }
    }
  };
}

function sceneConstellation(ctx, W, H, rnd, P) {
  const cx = W / 2, cy = H / 2, m = Math.min(W, H);
  const N = 24 + ((rnd() * 22) | 0);
  const pts = [];
  while (pts.length < N) {
    const a = rnd() * TAU, r = m * (0.2 + rnd() * 0.42);
    pts.push({ x: cx + Math.cos(a) * r * (W > H ? 1.5 : 1), y: cy + Math.sin(a) * r * 0.85, c: (rnd() * P.sprites.length) | 0, s: 4 + rnd() * 7, tw: rnd() * TAU });
  }
  // nearest-neighbour tour from a random star, so the lines read as one path
  const order = [(rnd() * N) | 0];
  const left = new Set(pts.map((_, i) => i).filter((i) => i !== order[0]));
  while (left.size) {
    const a = pts[order[order.length - 1]];
    let best = null, bd = Infinity;
    for (const i of left) { const d = (pts[i].x - a.x) ** 2 + (pts[i].y - a.y) ** 2; if (d < bd) { bd = d; best = i; } }
    order.push(best); left.delete(best);
  }
  const per = 1200 / N;
  return (t) => {
    ctx.lineWidth = 1;
    ctx.strokeStyle = P.colors[0];
    for (let i = 1; i < order.length; i++) {
      const k = easeOut(clamp((t - i * per) / 260));
      if (k <= 0) break;
      const a = pts[order[i - 1]], b = pts[order[i]];
      ctx.globalAlpha = 0.35;
      ctx.beginPath();
      ctx.moveTo(a.x, a.y);
      ctx.lineTo(a.x + (b.x - a.x) * k, a.y + (b.y - a.y) * k);
      ctx.stroke();
    }
    for (let i = 0; i < order.length; i++) {
      const k = clamp((t - i * per) / 300);
      if (k <= 0) break;
      const p = pts[order[i]];
      ctx.globalAlpha = k * (0.6 + 0.4 * Math.sin(t / 150 + p.tw));
      const s = p.s * (0.6 + 0.4 * k);
      ctx.drawImage(P.sprites[p.c], p.x - s, p.y - s, s * 2, s * 2);
    }
  };
}

function sceneBurst(ctx, W, H, rnd, P) {
  const cx = W / 2, cy = H / 2, m = Math.min(W, H);
  const n = 48 + ((rnd() * 70) | 0);
  const r0 = m * (0.2 + rnd() * 0.05);
  const startA = rnd() * TAU, dir = rnd() < 0.5 ? -1 : 1, spin = (rnd() - 0.5) * 0.25;
  const rays = Array.from({ length: n }, (_, i) => ({
    a: startA + (i / n) * TAU + (rnd() - 0.5) * 0.04, len: m * (0.08 + rnd() * rnd() * 0.42),
    delay: (i / n) * 700 + rnd() * 120, c: i % P.colors.length,
  }));
  return (t) => {
    const rot = (spin * t) / 1000;
    ctx.lineWidth = 1.2;
    for (const r of rays) {
      const k = easeOut(clamp((t - r.delay) / 700));
      if (k <= 0) continue;
      const a = r.a * dir + rot;
      const x1 = cx + Math.cos(a) * r0, y1 = cy + Math.sin(a) * r0;
      const x2 = cx + Math.cos(a) * (r0 + r.len * k), y2 = cy + Math.sin(a) * (r0 + r.len * k);
      const g = ctx.createLinearGradient(x1, y1, x2, y2);
      g.addColorStop(0, rgba(P.colors[r.c], 0));
      g.addColorStop(1, rgba(P.colors[r.c], 0.75));
      ctx.globalAlpha = 1;
      ctx.strokeStyle = g;
      ctx.beginPath();
      ctx.moveTo(x1, y1);
      ctx.lineTo(x2, y2);
      ctx.stroke();
      if (r.len > m * 0.2) {
        ctx.globalAlpha = k;
        ctx.drawImage(P.sprites[r.c], x2 - 8, y2 - 8, 16, 16);
      }
    }
  };
}

const SCENES = [sceneDust, sceneCandles, sceneOrbits, sceneWaves, sceneConstellation, sceneBurst];

// ---------------------------------------------------------------- controller

const NOOP = { session() {}, status() {}, done: Promise.resolve() };

export function startWelcome() {
  const html = document.documentElement;
  const root = document.getElementById("welcome");
  if (!root) return NOOP;
  if (!html.classList.contains("welcome-on")) { root.remove(); return NOOP; }

  const reduced = window.matchMedia && window.matchMedia("(prefers-reduced-motion: reduce)").matches;
  const dark = getComputedStyle(html).getPropertyValue("color-scheme").trim() === "dark";
  const rnd = mulberry32(seed());

  // scene and palette, never the same as last time
  const sceneIdx = pickFresh("goldbot.welcome.scene", SCENES.length, rnd);
  const pal = PALETTES[pickFresh("goldbot.welcome.palette", PALETTES.length, rnd)];
  const colors = dark ? pal.dark : pal.light;
  const accent = dark ? pal.accent.dark : pal.accent.light;
  root.style.setProperty("--w-c1", colors[0]);
  root.style.setProperty("--w-c2", colors[1]);
  root.style.setProperty("--w-c3", colors[2]);
  root.style.setProperty("--w-mark-ink", dark ? "#141414" : "#FFFFFF");
  root.style.setProperty("--w-glow", rgba(colors[0], dark ? 0.2 : 0.16));
  root.style.setProperty("--w-glow2", rgba(accent, dark ? 0.16 : 0.08));
  root.style.setProperty("--w-x", `${Math.round(20 + rnd() * 60)}%`);
  root.style.setProperty("--w-y", `${Math.round(15 + rnd() * 50)}%`);
  root.style.setProperty("--w-x2", `${Math.round(10 + rnd() * 80)}%`);
  root.style.setProperty("--w-y2", `${Math.round(55 + rnd() * 40)}%`);
  root.classList.add(TITLE_FX[(rnd() * TITLE_FX.length) | 0]);
  if (reduced) root.classList.add("still");

  const $ = (sel) => root.querySelector(sel);
  const greetEl = $(".welcome-greet"), titleEl = $(".welcome-title"), priceEl = $(".welcome-price"),
    noteEl = $(".welcome-note"), barEl = $(".welcome-progress span");
  greetEl.textContent = greeting();
  setTitle(titleEl, "Gold Bot");

  // canvas
  const cv = $("canvas");
  const ctx = cv && cv.getContext ? cv.getContext("2d") : null;
  let W = 0, H = 0, draw = null;
  const P = { colors, accent, muted: dark ? "rgba(255,255,255,0.28)" : "rgba(15,15,15,0.22)", dark,
    sprites: colors.map((c) => sprite(c, dark)), accentSprite: sprite(accent, dark) };
  function setup() {
    if (!ctx) return;
    const dpr = Math.min(2, window.devicePixelRatio || 1);
    W = window.innerWidth; H = window.innerHeight;
    cv.width = Math.round(W * dpr); cv.height = Math.round(H * dpr);
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    draw = SCENES[sceneIdx](ctx, W, H, mulberry32(sceneSeed), P);
  }
  const sceneSeed = (rnd() * 2 ** 32) >>> 0; // same layout again after a resize
  if (!reduced) setup();

  const t0 = performance.now();
  const minMs = reduced ? RM_MIN_MS : MIN_MS, maxMs = reduced ? RM_MAX_MS : MAX_MS;
  let ready = false, exiting = false, raf = 0, progress = 0;
  let resolveDone;
  const done = new Promise((r) => { resolveDone = r; });

  function frame(now) {
    const t = now - t0;
    if (ctx && draw) {
      ctx.globalCompositeOperation = "source-over";
      ctx.globalAlpha = 1;
      ctx.clearRect(0, 0, W, H);
      if (dark) ctx.globalCompositeOperation = "lighter";
      try { draw(t); } catch (e) { console.error(e); draw = null; }
    }
    const target = ready ? 1 : Math.min(0.86, (t / maxMs) * 1.1);
    progress += (target - progress) * (ready ? 0.18 : 0.08);
    if (barEl) barEl.style.transform = `scaleX(${progress.toFixed(4)})`;
    if (!exiting && ((ready && t >= minMs) || t >= maxMs)) {
      if (!ready) noteEl.textContent = "The bot is not answering yet. Opening the dashboard.";
      exit();
    }
    if (!exiting || t < maxMs + EXIT_MS) raf = requestAnimationFrame(frame);
  }

  function onResize() { if (!reduced) setup(); }
  function skip() { if (!exiting) exit(); }
  function onKey(e) { if (!["Shift", "Control", "Alt", "Meta"].includes(e.key)) skip(); }

  function exit() {
    exiting = true;
    root.classList.add("welcome-out");
    html.classList.add("entering");
    window.removeEventListener("pointerdown", skip, true);
    window.removeEventListener("keydown", onKey, true);
    window.removeEventListener("resize", onResize);
    setTimeout(() => {
      cancelAnimationFrame(raf);
      html.classList.remove("welcome-on");
      root.remove();
      resolveDone();
    }, reduced ? 120 : EXIT_MS);
    setTimeout(() => html.classList.remove("entering"), 1500);
  }

  window.addEventListener("pointerdown", skip, true);
  window.addEventListener("keydown", onKey, true);
  window.addEventListener("resize", onResize);
  raf = requestAnimationFrame(frame);

  return {
    done,
    session(sess) {
      if (sess && sess.display_name) setTitle(titleEl, sess.display_name);
      if (sess && sess.remote && sess.user && sess.user !== "local") greetEl.textContent = `${greeting()}, ${sess.user}`;
    },
    status(s) {
      if (!s || ready) return;
      ready = true;
      if (s.display_name) setTitle(titleEl, s.display_name);
      const digits = Number.isInteger(s.digits) ? s.digits : 2;
      if (typeof s.bid === "number" && Number.isFinite(s.bid)) countUp(priceEl, s.symbol || "XAUUSD", s.bid, digits, reduced);
      const bits = [s.account === "LIVE" ? "LIVE account" : "Demo account", "mode " + String(s.mode || "-").replace("_", "-")];
      if (s.kill_switch) bits.push("kill switch ON");
      else if (s.paused) bits.push("entries paused");
      noteEl.textContent = bits.join(", ");
      root.classList.add("is-ready");
    },
  };
}

/** Random index in [0, n), never the one stored under key last time (best effort: storage can be blocked). */
function pickFresh(key, n, rnd) {
  let last = -1;
  try { last = Number(localStorage.getItem(key) ?? -1); } catch { /* storage blocked */ }
  let i = (rnd() * n) | 0;
  if (i === last) i = (i + 1 + ((rnd() * (n - 1)) | 0)) % n;
  try { localStorage.setItem(key, String(i)); } catch { /* storage blocked */ }
  return i;
}

/** Title as one span per letter so the CSS title effects can stagger them. */
function setTitle(node, text) {
  if (node.dataset.text === text) return;
  node.dataset.text = text;
  node.setAttribute("aria-label", text);
  node.textContent = "";
  [...text].forEach((ch, i) => {
    const s = document.createElement("span");
    s.textContent = ch === " " ? " " : ch;
    s.style.setProperty("--i", i);
    s.setAttribute("aria-hidden", "true");
    node.append(s);
  });
}

function countUp(node, symbol, value, digits, reduced) {
  const nf = new Intl.NumberFormat(undefined, { minimumFractionDigits: digits, maximumFractionDigits: digits });
  const sym = document.createElement("span");
  sym.className = "sym";
  sym.textContent = symbol;
  const num = document.createElement("span");
  num.className = "val";
  node.replaceChildren(sym, num);
  node.classList.add("on");
  if (reduced) { num.textContent = nf.format(value); return; }
  const from = value * 0.985, t0 = performance.now(), dur = 700;
  const step = (now) => {
    const k = easeOut(clamp((now - t0) / dur));
    num.textContent = nf.format(from + (value - from) * k);
    if (k < 1) requestAnimationFrame(step);
  };
  requestAnimationFrame(step);
}
