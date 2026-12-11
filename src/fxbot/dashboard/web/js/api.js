// Fetch wrapper for the dashboard API (see API_CONTRACT.md).
// - Sends X-CSRF-Token on every POST (token from GET /api/csrf, refetched once on 403 csrf_failed).
// - 401 sends the browser to the login page.
// - Errors become ApiError and (unless quiet) a toast with the server's detail text.
// - runAction() implements the two-step confirm flow.

import { confirmDialog, el, kv, progress, toast } from "./ui.js";

export class ApiError extends Error {
  constructor(status, code, detail) {
    const msg = typeof detail === "string" ? detail : (detail && detail.message) || code || ("HTTP " + status);
    super(msg);
    this.status = status;
    this.code = code;
    this.detail = detail;
  }
}

let csrfToken = null;
let redirecting = false;

async function getCsrf(force = false) {
  if (csrfToken && !force) return csrfToken;
  const r = await fetch("/api/csrf", { credentials: "same-origin", cache: "no-store" });
  if (r.status === 401) { toLogin(); throw new ApiError(401, "unauthorized", "Please sign in."); }
  if (!r.ok) throw new ApiError(r.status, "csrf_failed", "Could not get a CSRF token.");
  csrfToken = (await r.json()).csrf_token;
  return csrfToken;
}

export function toLogin(reason = "expired") {
  if (redirecting) return;
  redirecting = true;
  const next = encodeURIComponent(location.hash || "#/overview");
  location.href = `/login.html?error=${reason}&next=${next}`;
}

function qs(params) {
  if (!params) return "";
  const p = new URLSearchParams();
  for (const [k, v] of Object.entries(params)) if (v !== null && v !== undefined && v !== "") p.set(k, String(v));
  const s = p.toString();
  return s ? "?" + s : "";
}

async function parse(r) {
  const type = r.headers.get("content-type") || "";
  if (type.includes("application/json")) return r.json();
  return r.text();
}

// Requests you start (not the quiet background polling) show the thin progress bar at the top of the page.
async function request(method, path, opts = {}) {
  if (opts.quiet) return send(method, path, opts);
  progress.start();
  try { return await send(method, path, opts); } finally { progress.done(); }
}

async function send(method, path, { params, body, quiet = false, retry = true } = {}) {
  const headers = { Accept: "application/json" };
  const init = { method, headers, credentials: "same-origin", cache: "no-store" };
  if (method !== "GET") {
    headers["Content-Type"] = "application/json";
    headers["X-CSRF-Token"] = await getCsrf();
    init.body = JSON.stringify(body ?? {});
  }
  let r;
  try {
    r = await fetch(path + qs(params), init);
  } catch (e) {
    const err = new ApiError(0, "network", "Cannot reach the bot (network error).");
    if (!quiet) toast(err.message, "error", "Connection");
    throw err;
  }
  if (r.ok) return parse(r);
  let data = null;
  try { data = await parse(r); } catch { data = null; }
  const code = data && typeof data === "object" ? data.error : null;
  const detail = data && typeof data === "object" ? data.detail : data;
  if (r.status === 401) { toLogin(); throw new ApiError(401, code || "unauthorized", detail || "Please sign in."); }
  if (r.status === 403 && code === "csrf_failed" && retry) {
    await getCsrf(true);
    return send(method, path, { params, body, quiet, retry: false });
  }
  const err = new ApiError(r.status, code || "http_" + r.status, detail || r.statusText);
  if (!quiet) toast(err.message, "error", errorTitle(r.status, code));
  throw err;
}

function errorTitle(status, code) {
  if (status === 409) return "Not done: state changed";
  if (status === 422) return code === "hard_limit" ? "Above the hard limit" : "Invalid value";
  if (status === 403) return "Not allowed";
  if (status === 404) return "Not found";
  if (status >= 500) return "Server error";
  return "Request failed";
}

export const api = {
  get: (path, params, opts = {}) => request("GET", path, { params, ...opts }),
  post: (path, body, opts = {}) => request("POST", path, { body, ...opts }),
  session: () => request("GET", "/api/session", { quiet: true }),
  logout: () => request("POST", "/logout", { body: {} }),
};

function defaultDetails(details) {
  if (!details || typeof details !== "object") return null;
  const pairs = Object.entries(details).map(([k, v]) => [k.replace(/_/g, " "),
    v === null ? "-" : typeof v === "object" ? JSON.stringify(v) : String(v)]);
  return pairs.length ? kv(pairs) : null;
}

/**
 * Two-step confirm (API_CONTRACT.md section 3).
 * Step 1 posts without a token. If the server answers confirm_required, show the dialog, then repeat the
 * POST with the token. Returns the final response, or null if the user cancelled or it failed.
 * opts: {title, danger, confirmLabel, renderDetails(details) -> Node, quietSuccess,
 *        skipConfirm(step1) -> bool: true applies straight away without the dialog (never for a double confirm)}
 */
export async function runAction(path, body = {}, opts = {}) {
  let first;
  try {
    first = await api.post(path, body);
  } catch {
    return null;
  }
  let res = first;
  if (first && first.confirm_required) {
    const skip = !first.double_confirm && !first.typed_confirm && opts.skipConfirm && opts.skipConfirm(first);
    const details = (opts.renderDetails || defaultDetails)(first.details || {});
    const ok = skip || await confirmDialog({
      title: opts.title || "Please confirm",
      summary: first.summary,
      details,
      typed: first.double_confirm ? null : first.typed_confirm,
      danger: !!opts.danger,
      confirmLabel: opts.confirmLabel || "Confirm",
      expiresIn: first.expires_in,
      extra: (first.warnings || []).length
        ? el("ul", { class: "small", style: "color:var(--warning-text)" }, first.warnings.map((w) => el("li", null, w))) : null,
    });
    if (!ok) return null;
    const second = { ...body, confirm_token: first.confirm_token };
    if (first.double_confirm) {
      const ok2 = await confirmDialog({
        title: "Second confirm: LIVE account",
        summary: "This is a LIVE account with real money. The bot will place orders on its own.",
        typed: first.typed_confirm || "LIVE",
        danger: true,
        confirmLabel: "Yes, go live",
        expiresIn: first.expires_in,
      });
      if (!ok2) return null;
      second.typed = first.typed_confirm || "LIVE";
    }
    try {
      res = await api.post(opts.applyPath || path, opts.applyPath ? { confirm_token: first.confirm_token } : second);
    } catch {
      return null;
    }
  }
  if (res && !opts.quietSuccess) {
    toast(res.message || "Done.", res.ok === false ? "warn" : "ok", res.ok === false ? "Partly done" : "Done");
  }
  return res;
}
