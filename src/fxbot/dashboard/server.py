"""Dashboard backend (PLAN Phase G4): FastAPI app served by uvicorn inside the bot's own asyncio loop.

The API is ``web/API_CONTRACT.md``, implemented literally. The web layer never calls MT5 for actions: reads come
from the shared status snapshot (``orch.snapshots``), the database and the event bus, and every POST goes through
the ControlService (``orch.control``) with actor ``dashboard:<user>``, so validation, hard limits, locks and the
audit log are exactly those of Telegram and the MT5 panel. Chart bars are the one read that asks MT5 for data,
through the same single-thread gateway as everything else.

Security (see ``auth.py``): CSRF header on every POST in both modes, login plus signed session cookie in remote
mode, Host header check against DNS rebinding in local mode, binds only ``dashboard.host``.
"""

from __future__ import annotations

import asyncio
import contextlib
import hmac
import io
import itertools
import json
import re
import time
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from urllib.parse import quote

import MetaTrader5 as mt5
import uvicorn
from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
from sqlalchemy import func, or_, select
from starlette.exceptions import HTTPException as StarletteHTTPException

from fxbot import __version__
from fxbot.config import PROJECT_ROOT, Secrets, Settings, load_settings
from fxbot.control.actions import MODES, ActionResult
from fxbot.control.audit import audit, channel_of
from fxbot.control.reads import ai_cost_since, period_start
from fxbot.control.reports import month_of, monthly_report, parse_month
from fxbot.control.settings import SETTABLE, raises_risk
from fxbot.core.events import Event, json_safe
from fxbot.core.pending import PendingView
from fxbot.logging_setup import get_logger
from fxbot.mt5.gateway import MT5Error
from fxbot.news.calendar import METALS, news_currencies
from fxbot.storage.models import AiVerdict, AuditLog, EquitySnapshot, Headline, Signal, StateKV, Trade
from fxbot.storage.models import NewsEvent as NewsEventRow
from fxbot.timeutil import server_to_utc

from . import exports, overlays, views
from .auth import (
    COOKIE,
    AuthConfigError,
    LoginLimiter,
    Session,
    SessionManager,
    host_is_local,
    is_loopback_ip,
    parse_hash,
    verify_password,
)

log = get_logger(__name__)

WEB_DIR = Path(__file__).resolve().parent / "web"
REPORTS_DIR = PROJECT_ROOT / "reports"
REPORT_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,200}$")
REPORT_TYPES = {".html": "text/html; charset=utf-8", ".csv": "text/csv; charset=utf-8",
                ".txt": "text/plain; charset=utf-8", ".md": "text/plain; charset=utf-8", ".json": "application/json",
                ".png": "image/png", ".svg": "image/svg+xml"}
BAR_TFS = ("M5", "M15", "M30", "H1", "H4", "D1")
EMA_WARMUP = 250  # extra bars fetched so EMA200 is warmed up at the first shown candle
STATUS_EVERY_S = 2.0
PING_EVERY_S = 15.0
PENDING_FRESH_S = 15.0  # waiting setups only change at a bar close: MT5 is asked for bars at most this often
REPLAY_FRESH = 50  # feed events replayed to a new stream (the frontend de-duplicates by id)
REPLAY_MAX = 200  # after a reconnect with Last-Event-ID
APPROVAL_RESULT = {"approve": "approve", "half": "half", "reject": "reject"}


class ApiError(Exception):
    def __init__(self, status: int, code: str, detail, headers: dict | None = None):
        super().__init__(code)
        self.status, self.code, self.detail, self.headers = status, code, detail, headers or {}


def err_json(status: int, code: str, detail, headers: dict | None = None) -> JSONResponse:
    return JSONResponse({"error": code, "detail": detail}, status_code=status, headers=headers)


def int_param(q, name: str, default: int, lo: int, hi: int) -> int:
    raw = q.get(name)
    if raw in (None, ""):
        return default
    try:
        v = int(raw)
    except ValueError as e:
        raise ApiError(422, "validation_error", f"{name} must be an integer") from e
    if not lo <= v <= hi:
        raise ApiError(422, "validation_error", f"{name} must be between {lo} and {hi}")
    return v


def time_param(q, name: str, end: bool = False) -> datetime | None:
    try:
        return views.parse_time(q.get(name), end=end)
    except ValueError as e:
        raise ApiError(422, "validation_error", f"{name} must be an ISO time or YYYY-MM-DD") from e


def sse(event: str, data, eid: int | None = None) -> str:
    return (f"id: {eid}\n" if eid is not None else "") + f"event: {event}\ndata: {json.dumps(json_safe(data))}\n\n"


# ASGI guard: Host check, no-store on the API, security headers ------------------------------------------
class GuardMiddleware:
    def __init__(self, app, check_host: bool):
        self.app = app
        self.check_host = check_host

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        if self.check_host:
            host = dict(scope.get("headers") or []).get(b"host", b"").decode("latin-1")
            if not host_is_local(host):
                resp = err_json(400, "bad_request", "Invalid Host header: the dashboard only answers on "
                                                    "127.0.0.1 or localhost.")
                return await resp(scope, receive, send)
        is_api = scope.get("path", "").startswith("/api/")

        async def send_wrapper(message):
            if message["type"] == "http.response.start":
                headers = [(k, v) for k, v in message.get("headers", []) if k.lower() != b"cache-control" or
                           not is_api]
                if is_api:
                    headers.append((b"cache-control", b"no-store"))
                headers += [(b"x-content-type-options", b"nosniff"), (b"x-frame-options", b"SAMEORIGIN"),
                            (b"referrer-policy", b"no-referrer")]
                message = {**message, "headers": headers}
            await send(message)

        await self.app(scope, receive, send_wrapper)


# The dashboard hub: shared state of the web layer ---------------------------------------------------------
class Dashboard:
    def __init__(self, orch, settings: Settings, secrets: Secrets):
        self.orch = orch
        self.s = settings
        cfg = settings.dashboard
        self.remote = cfg.remote
        self.user = (secrets.dashboard_user or "").strip() or None
        self.pw_hash = secrets.dashboard_password_hash.get_secret_value() if secrets.dashboard_password_hash \
            else None
        if self.remote:
            if not self.user or not self.pw_hash:
                raise AuthConfigError("dashboard.remote is true but DASHBOARD_USER or DASHBOARD_PASSWORD_HASH is "
                                      "missing in .env. Create the hash with scripts/make_dashboard_password.py, "
                                      "or set dashboard.remote: false.")
            parse_hash(self.pw_hash)  # malformed hash: refuse to start with a clear message
        elif not is_loopback_ip(cfg.host) and cfg.host != "localhost":
            raise AuthConfigError(f"dashboard.host is {cfg.host} but dashboard.remote is false: without a login the "
                                  f"dashboard may only listen on 127.0.0.1. Set remote: true (with a password) or "
                                  f"host: 127.0.0.1.")
        self.sessions = SessionManager(cfg.session_hours)
        self.limiter = LoginLimiter()
        self.cards: dict[str, dict] = {}  # approval id -> card dict (kept after it is answered, for SSE)
        self.closing = False
        self.stale = False  # set by every POST: the next status read rebuilds the snapshot (no stale "paused")
        self._stream_ids = itertools.count(1)
        self._pending: tuple[float, dict] | None = None  # (monotonic time, last pending view)
        self._pending_lock = asyncio.Lock()
        self.started_at = getattr(orch, "started_at", datetime.now(UTC))

    # Shortcuts
    @property
    def ctl(self):
        return self.orch.control

    @property
    def bus(self):
        return self.orch.bus

    @property
    def db(self):
        return self.orch.db

    @property
    def symbol(self) -> str:
        return self.s.symbols[0] if self.s.symbols else "XAUUSD"

    # Sessions --------------------------------------------------------------------------------------------
    def session(self, request: Request) -> Session | None:
        sess = self.sessions.read(request.cookies.get(COOKIE))
        if sess is None:
            return None
        if self.remote and sess.user != self.user:  # an anonymous local-mode cookie is no login
            return None
        return sess

    def require(self, request: Request) -> Session | None:
        sess = self.session(request)
        if self.remote and sess is None:
            raise ApiError(401, "unauthorized", "Please sign in.")
        return sess

    def actor(self, sess: Session | None) -> str:
        return "dashboard:" + (sess.user if sess and self.remote else "local")

    def secure_cookie(self, request: Request) -> bool:
        """Secure unless plain HTTP from 127.0.0.1 (local use or an SSH tunnel)."""
        proto = request.headers.get("x-forwarded-proto", request.url.scheme).split(",")[0].strip().lower()
        client = request.client.host if request.client else None
        return not (proto == "http" and is_loopback_ip(client))

    def set_cookie(self, request: Request, resp: Response, value: str) -> None:
        resp.set_cookie(COOKIE, value, max_age=self.sessions.max_age, path="/", httponly=True, samesite="strict",
                        secure=self.secure_cookie(request))

    def client_ip(self, request: Request) -> str:
        ip = request.client.host if request.client else "unknown"
        fwd = request.headers.get("x-forwarded-for")
        if fwd and is_loopback_ip(ip):  # behind the local reverse proxy: the real client
            ip = fwd.split(",")[0].strip() or ip
        return ip

    async def post_guard(self, request: Request) -> tuple[Session, str]:
        sess = self.require(request)
        if not self.sessions.check_csrf(sess, request.headers.get("x-csrf-token")):
            raise ApiError(403, "csrf_failed", "Missing or wrong X-CSRF-Token header.")
        self.stale = True
        return sess, self.actor(sess)

    # Approvals cache ----------------------------------------------------------------------------------------
    def card(self, aid: str) -> dict:
        if aid in self.cards:
            return self.cards[aid]
        for ev in reversed(self.bus.history(kinds={"approval_created"})):
            a = ev.data.get("approval") or {}
            if a.get("id") == aid:
                self.cards[aid] = a
                return a
        return {"id": aid}

    def remember_card(self, card: dict) -> None:
        self.cards[card["id"]] = card
        while len(self.cards) > 300:
            self.cards.pop(next(iter(self.cards)))

    def approval(self, card: dict) -> dict:
        return views.approval_json(card, self.s.telegram.approval_timeout_minutes)

    # Pending trades --------------------------------------------------------------------------------------------
    async def pending(self, snap) -> dict:
        async with self._pending_lock:  # several open tabs share one build
            if self._pending is None or time.monotonic() - self._pending[0] > PENDING_FRESH_S:
                room = min(snap.open_risk_cap_pct, snap.daily_loss_limit_pct - snap.daily_loss_pct)
                data = await PendingView(self.orch.pipeline).build(
                    snap.equity, max(0.0, room - snap.open_risk_pct), snap.trades_today)
                self._pending = (time.monotonic(), data)
            return self._pending[1]

    # Account kind ---------------------------------------------------------------------------------------------
    async def account(self) -> str:
        a = await self.ctl.gw.call("account_info")
        if a is None:
            raise ApiError(503, "unavailable", "MT5 account info is not available.")
        return "DEMO" if a.trade_mode == mt5.ACCOUNT_TRADE_MODE_DEMO else "LIVE"


# Action result -> HTTP ----------------------------------------------------------------------------------
FAIL_HTTP = {"in_progress": (409, "busy"), "not_found": (404, "not_found"), "invalid": (422, "validation_error"),
             "blocked": (409, "conflict"), "conflict": (409, "conflict"), "expired": (409, "confirm_expired"),
             "mismatch": (409, "confirm_mismatch"), "already_handled": (409, "already_handled"),
             "failed": (409, "conflict")}


def raise_for(r: ActionResult, **override) -> None:
    status, code = override.get(r.code) or FAIL_HTTP.get(r.code, (409, "conflict"))
    raise ApiError(status, code, r.message)


def done(r: ActionResult, result: dict, ok: bool | None = None) -> dict:
    return {"ok": r.ok if ok is None else ok, "message": r.message, "result": json_safe(result)}


def step1(r: ActionResult, details: dict, typed: str | None = None, double: bool = False,
          warnings: list[str] | None = None) -> dict:
    d = r.data
    return {"confirm_required": True, "confirm_token": d["confirm_token"], "summary": d.get("summary", r.message),
            "expires_in": d.get("expires_in", 60), "details": json_safe(details), "double_confirm": double,
            "typed_confirm": "LIVE" if double else typed, "warnings": warnings or []}


async def read_json(request: Request) -> dict:
    raw = await request.body()
    if not raw.strip():
        return {}
    try:
        data = json.loads(raw)
    except (json.JSONDecodeError, UnicodeDecodeError) as e:
        raise ApiError(400, "bad_request", f"invalid JSON: {e}") from e
    if not isinstance(data, dict):
        raise ApiError(400, "bad_request", "body must be a JSON object")
    return data


def _num_field(body: dict, name: str) -> float | None:
    v = body.get(name)
    if v is None or v == "":
        return None
    if isinstance(v, bool):
        raise ApiError(422, "validation_error", f"{name} must be a number")
    try:
        f = float(v)
    except (TypeError, ValueError) as e:
        raise ApiError(422, "validation_error", f"{name} must be a number") from e
    if f != f or f in (float("inf"), float("-inf")):
        raise ApiError(422, "validation_error", f"{name} must be a finite number")
    return f


def create_app(orch, settings: Settings | None = None, secrets: Secrets | None = None) -> FastAPI:
    """The dashboard app for a running orchestrator (``orch.control``, ``orch.snapshots``, ``orch.bus``, ...).
    Raises ``AuthConfigError`` when the configuration is unsafe (remote mode without a password hash)."""
    settings = settings or orch.settings
    secrets = secrets or orch.secrets
    hub = Dashboard(orch, settings, secrets)
    app = FastAPI(title="Gold Bot dashboard", version=__version__, docs_url=None, redoc_url=None,
                  openapi_url=None)
    app.state.hub = hub
    app.add_middleware(GuardMiddleware, check_host=not hub.remote)

    # Errors ------------------------------------------------------------------------------------------------
    @app.exception_handler(ApiError)
    async def _api_error(request: Request, e: ApiError):
        return err_json(e.status, e.code, e.detail, e.headers)

    @app.exception_handler(StarletteHTTPException)
    async def _http_error(request: Request, e: StarletteHTTPException):
        code = {404: "not_found", 405: "bad_request", 401: "unauthorized"}.get(e.status_code, "bad_request")
        return err_json(e.status_code, code, str(e.detail) if e.status_code != 404 else
                        f"no such path {request.url.path}")

    @app.exception_handler(RequestValidationError)
    async def _validation_error(request: Request, e: RequestValidationError):
        msg = "; ".join(f"{'.'.join(str(x) for x in err.get('loc', ()))}: {err.get('msg')}" for err in e.errors())
        return err_json(422, "validation_error", msg[:300])

    @app.exception_handler(MT5Error)
    async def _mt5_error(request: Request, e: MT5Error):
        return err_json(503, "unavailable", f"MT5 not available: {str(e)[:200]}")

    @app.exception_handler(Exception)
    async def _internal(request: Request, e: Exception):
        log.exception("dashboard_error", path=request.url.path, error=str(e)[:300])
        return err_json(500, "internal_error", f"{type(e).__name__}: {str(e)[:160]}")

    # Static pages ------------------------------------------------------------------------------------------
    def page(name: str) -> FileResponse:
        return FileResponse(WEB_DIR / name, media_type="text/html; charset=utf-8",
                            headers={"Cache-Control": "no-cache"})

    @app.get("/", include_in_schema=False)
    @app.get("/index.html", include_in_schema=False)
    async def index(request: Request):
        if hub.remote and hub.session(request) is None:
            return RedirectResponse("/login.html", status_code=303)
        return page("index.html")

    @app.get("/login.html", include_in_schema=False)
    async def login_page():
        return page("login.html")

    app.mount("/css", StaticFiles(directory=WEB_DIR / "css"), name="css")
    app.mount("/js", StaticFiles(directory=WEB_DIR / "js"), name="js")

    @app.get("/reports/{name:path}", include_in_schema=False)
    async def report_file(name: str, request: Request):
        if hub.remote and hub.session(request) is None:
            return RedirectResponse("/login.html", status_code=303)
        target = (REPORTS_DIR / name) if REPORT_NAME.match(name) and ".." not in name else None
        if target is not None:
            try:
                target = target.resolve(strict=True)
            except (OSError, RuntimeError):
                target = None
        if (target is None or target.parent != REPORTS_DIR.resolve() or not target.is_file()
                or target.suffix.lower() not in REPORT_TYPES):
            raise ApiError(404, "not_found", f"no report {name!r}")
        return FileResponse(target, media_type=REPORT_TYPES[target.suffix.lower()],
                            headers={"Cache-Control": "no-cache"})

    # Auth ----------------------------------------------------------------------------------------------------
    @app.post("/login", include_in_schema=False)
    async def login(request: Request):
        form = await request.form()
        nxt = str(form.get("next") or "")
        nxt = nxt if re.fullmatch(r"#/[a-z-]*", nxt) else ""
        if not hub.remote:
            return RedirectResponse("/" + nxt, status_code=303)
        ip = hub.client_ip(request)
        wait = hub.limiter.retry_after(ip)
        username = str(form.get("username") or "")[:64]
        if wait:
            audit(hub.db, f"dashboard:{username or '?'}", "login_rate_limited", {"ip": ip})
            if "application/json" in request.headers.get("accept", ""):
                raise ApiError(429, "rate_limited", {"message": "Too many failed logins. Try again later.",
                                                     "retry_after_s": wait}, {"Retry-After": str(wait)})
            return RedirectResponse("/login.html?error=rate_limited", status_code=303,
                                    headers={"Retry-After": str(wait)})
        password = str(form.get("password") or "")
        pw_ok = await asyncio.to_thread(verify_password, password, hub.pw_hash)  # always run: equal timing
        user_ok = hmac.compare_digest(username.encode(), (hub.user or "").encode())
        if not (pw_ok and user_ok):
            hub.limiter.failed(ip)
            audit(hub.db, f"dashboard:{username or '?'}", "login_failed", {"ip": ip})
            return RedirectResponse("/login.html?error=invalid", status_code=303)
        hub.limiter.succeeded(ip)
        cookie, _ = hub.sessions.issue(hub.user)
        audit(hub.db, f"dashboard:{hub.user}", "login", {"ip": ip})
        resp = RedirectResponse("/" + nxt, status_code=303)
        hub.set_cookie(request, resp, cookie)
        return resp

    @app.post("/logout", include_in_schema=False)
    async def logout(request: Request):
        sess, actor = await hub.post_guard(request)
        if sess is not None:
            hub.sessions.revoke(sess)
        if hub.remote:
            audit(hub.db, actor, "logout", {})
        resp = JSONResponse({"ok": True})
        resp.delete_cookie(COOKIE, path="/", httponly=True, samesite="strict", secure=hub.secure_cookie(request))
        return resp

    @app.get("/api/session")
    async def api_session(request: Request):
        sess = hub.session(request)
        if not hub.remote:
            return {"remote": False, "authenticated": True, "user": "local", "expires_at": None,
                    "display_name": settings.display_name}
        return {"remote": True, "authenticated": sess is not None, "user": sess.user if sess else None,
                "expires_at": views.iso(datetime.fromtimestamp(sess.expires_at, UTC)) if sess else None,
                "display_name": settings.display_name}

    @app.get("/api/csrf")
    async def api_csrf(request: Request):
        sess = hub.require(request)
        if sess is None:  # local mode: an anonymous signed session carries the token
            cookie, sess = hub.sessions.issue("local")
            resp = JSONResponse({"csrf_token": hub.sessions.csrf_token(sess)})
            hub.set_cookie(request, resp, cookie)
            return resp
        return {"csrf_token": hub.sessions.csrf_token(sess)}

    # Read endpoints ------------------------------------------------------------------------------------------
    async def snapshot():
        if hub.stale:
            hub.stale = False
            return await orch.snapshots.refresh()
        return await orch.snapshots.fresh(max_age_s=3.0)

    @app.get("/api/status")
    async def api_status(request: Request):
        hub.require(request)
        return views.status_json(await snapshot(), settings)

    @app.get("/api/positions")
    async def api_positions(request: Request):
        hub.require(request)
        snap = await snapshot()
        ps = [views.position_json(p) for p in snap.to_dict()["positions"]]
        ps.sort(key=lambda p: p["opened_at"] or "")
        return {"positions": ps, "updated_at": views.iso(snap.updated_at)}

    @app.get("/api/approvals")
    async def api_approvals(request: Request):
        hub.require(request)
        out = []
        for card in hub.ctl.pending_approvals():
            hub.remember_card(card)
            out.append(hub.approval(card))
        out.sort(key=lambda a: a["created_at"] or "")
        return {"approvals": out}

    @app.get("/api/pending")
    async def api_pending(request: Request):
        hub.require(request)
        return views.pending_json(await hub.pending(await snapshot()))

    @app.get("/api/events")
    async def api_events(request: Request):
        hub.require(request)
        q = request.query_params
        limit = int_param(q, "limit", 50, 1, 500)
        after = int_param(q, "after_id", 0, 0, 10**15)
        return {"events": [views.event_json(ev) for ev in hub.bus.history(after_id=after, limit=limit)]}

    def closed_trades(frm: datetime, to: datetime, limit: int) -> list[dict]:
        with hub.db.session() as s:
            rows = s.scalars(select(Trade).where(Trade.closed_at.is_not(None), Trade.closed_at >= frm,
                                                 Trade.closed_at <= to)
                             .order_by(Trade.closed_at.desc()).limit(limit)).all()
            return [views.trade_json(t) for t in rows]

    @app.get("/api/trades")
    async def api_trades(request: Request):
        hub.require(request)
        q = request.query_params
        now = datetime.now(UTC)
        frm = time_param(q, "from") or now - timedelta(days=30)
        to = time_param(q, "to", end=True) or now
        limit = int_param(q, "limit", 500, 1, 5000)
        rows = closed_trades(frm, to, limit)
        fmt = q.get("format")
        if fmt in exports.MEDIA_TYPES:
            snap = orch.snapshots.get()
            # In a thread: a long PDF or Word file must not hold up the bot, which shares this event loop.
            try:
                data = await asyncio.to_thread(
                    exports.build, fmt, rows, views.TRADE_FIELDS, period_stats("custom", frm, to), frm, to,
                    (snap.currency if snap else None) or "USD", (snap.digits if snap else None) or 2)
            except exports.ExportUnavailable as e:
                raise ApiError(503, "unavailable", str(e)) from e
            name = f"goldbot-trades-{frm:%Y-%m-%d}-{to:%Y-%m-%d}.{fmt}"
            return Response(data, media_type=exports.MEDIA_TYPES[fmt],
                            headers={"Content-Disposition": f'attachment; filename="{name}"'})
        if fmt not in (None, "", "json"):
            raise ApiError(400, "bad_request", "format must be json, csv, xlsx, docx or pdf")
        return {"from": views.iso(frm), "to": views.iso(to), "count": len(rows), "trades": rows}

    def initial_equity() -> float | None:
        with hub.db.session() as s:
            row = s.get(StateKV, "initial_equity")
            return float(row.value["value"]) if row and "value" in row.value else None

    def equity_rows(frm: datetime, to: datetime) -> list[dict]:
        with hub.db.session() as s:
            rows = s.scalars(select(EquitySnapshot).where(EquitySnapshot.created_at >= frm,
                                                          EquitySnapshot.created_at <= to)
                             .order_by(EquitySnapshot.created_at)).all()
            return [{"time": views.iso(r.created_at), "balance": r.balance, "equity": r.equity,
                     "kind": r.kind or "periodic"} for r in rows]

    def period_stats(period: str, frm: datetime, to: datetime) -> dict:
        trades = closed_trades(frm, to, 100_000)
        eq = equity_rows(frm, to)
        start_eq = eq[0]["equity"] if eq else initial_equity()
        with hub.db.session() as s:
            cost = float(s.scalar(select(func.coalesce(func.sum(AiVerdict.cost_usd), 0.0))
                                  .where(AiVerdict.created_at >= frm, AiVerdict.created_at <= to)) or 0.0)
        return views.stats_json(trades, [p["equity"] for p in eq], start_eq, period, frm, to, cost)

    @app.get("/api/stats")
    async def api_stats(request: Request):
        hub.require(request)
        q = request.query_params
        period = q.get("period") or "month"
        now = datetime.now(UTC)
        if period in ("today", "week", "month", "all"):
            frm, to = period_start(period, now), now
        elif period == "custom":
            frm, to = time_param(q, "from"), time_param(q, "to", end=True)
            if frm is None or to is None:
                raise ApiError(422, "validation_error", "period=custom needs from and to")
        else:
            raise ApiError(422, "validation_error", "period must be today, week, month, all or custom")
        return period_stats(period, frm, to)

    @app.get("/api/report/monthly")
    async def api_report_monthly(request: Request):
        hub.require(request)
        month = (request.query_params.get("month") or "").strip() or month_of(datetime.now(UTC))
        try:
            parse_month(month)
        except ValueError as err:
            raise ApiError(422, "validation_error", str(err)) from None
        return monthly_report(hub.db, settings, month)

    @app.get("/api/equity")
    async def api_equity(request: Request):
        hub.require(request)
        q = request.query_params
        now = datetime.now(UTC)
        frm = time_param(q, "from") or now - timedelta(days=30)
        to = time_param(q, "to", end=True) or now
        mp = int_param(q, "max_points", 1000, 2, 20000)
        pts = equity_rows(frm, to)
        snap = orch.snapshots.get()
        return {"from": views.iso(frm), "to": views.iso(to),
                "currency": (snap.currency if snap and snap.currency else "USD"),
                "initial_balance": initial_equity(), "points": views.downsample(pts, mp)}

    @app.get("/api/signals")
    async def api_signals(request: Request):
        hub.require(request)
        q = request.query_params
        limit = int_param(q, "limit", 100, 1, 1000)
        outcome, direction = q.get("outcome") or None, q.get("direction") or None
        if outcome and outcome not in ("traded", "skipped", "pending", "paper", "failed"):
            raise ApiError(422, "validation_error", "outcome must be traded, skipped, pending, paper or failed")
        if direction and direction not in ("buy", "sell"):
            raise ApiError(422, "validation_error", "direction must be buy or sell")
        frm, to = time_param(q, "from"), time_param(q, "to", end=True)
        return {"signals": signals_list(limit, outcome, direction, frm, to)}

    def signals_list(limit, outcome, direction, frm, to) -> list[dict]:
        stmt = select(Signal)
        if outcome:
            stmt = stmt.where(Signal.outcome == outcome)
        if direction:
            stmt = stmt.where(Signal.direction == direction)
        if frm:
            stmt = stmt.where(Signal.created_at >= frm)
        if to:
            stmt = stmt.where(Signal.created_at <= to)
        pending = {pa.signal_id: aid for aid, pa in orch.pipeline.approvals.items()}
        with hub.db.session() as s:
            rows = s.scalars(stmt.order_by(Signal.created_at.desc(), Signal.id.desc()).limit(limit)).all()
            if not rows:
                return []
            ids = [r.id for r in rows]
            tickets = dict(s.execute(select(Trade.signal_id, Trade.ticket).where(Trade.signal_id.in_(ids))).all())
            vids = [r.snapshot.get("jev_verdict_id") for r in rows if (r.snapshot or {}).get("jev_verdict_id")]
            verdicts = {v.id: v for v in s.scalars(select(AiVerdict).where(AiVerdict.id.in_(vids))).all()} \
                if vids else {}
            # Older rows (before the verdict id was stored): the Jev call right before the signal row.
            need = [r for r in rows if not (r.snapshot or {}).get("jev_verdict_id")
                    and isinstance((r.snapshot or {}).get("jev"), str)
                    and not any(w in r.snapshot["jev"] for w in ("bypassed", "not configured"))]
            near: list = []
            if need:
                lo = min(views.aware(r.created_at) for r in need) - timedelta(seconds=120)
                hi = max(views.aware(r.created_at) for r in need)
                near = s.scalars(select(AiVerdict).where(AiVerdict.kind == "jev_gate", AiVerdict.created_at >= lo,
                                                         AiVerdict.created_at <= hi)
                                 .order_by(AiVerdict.created_at)).all()
            cfg = settings.ai.confidence
            out = []
            for r in rows:
                snap = r.snapshot or {}
                v = verdicts.get(snap.get("jev_verdict_id"))
                if v is None and r in need:
                    at = views.aware(r.created_at)
                    cands = [x for x in near if timedelta(0) <= at - views.aware(x.created_at)
                             <= timedelta(seconds=120)]
                    v = cands[-1] if cands else None
                bar_time = None
                if snap.get("bar_time"):
                    with contextlib.suppress(ValueError):
                        bar_time = server_to_utc(datetime.fromisoformat(snap["bar_time"]))
                out.append(views.signal_json(r, v, tickets.get(r.id) if r.outcome == "traded" else None,
                                             pending.get(r.id) if r.outcome == "pending" else None, cfg, bar_time))
            return out

    @app.get("/api/bars")
    async def api_bars(request: Request):
        hub.require(request)
        q = request.query_params
        tf = q.get("tf") or settings.timeframes.entry
        if tf not in BAR_TFS:
            raise ApiError(422, "validation_error", "tf must be one of " + ", ".join(BAR_TFS))
        n = int_param(q, "n", 300, 10, 1500)
        sym = q.get("symbol") or hub.symbol
        if sym.upper() != hub.symbol:
            raise ApiError(422, "validation_error", f"only {hub.symbol} is traded")
        md, sym = orch.md, hub.symbol
        full = await md.bars(sym, tf, n + EMA_WARMUP - 1, include_forming=True)
        if full.empty:
            raise ApiError(503, "unavailable", f"no {tf} bars for {sym} from MT5")
        etf, ttf = settings.timeframes.entry, settings.timeframes.trend
        entry = full.iloc[:-1] if tf == etf and len(full) > 600 else await md.bars(sym, etf, 600)
        try:
            trend = await md.bars(sym, ttf, 600)
        except MT5Error:
            trend = None

        def compute():
            candles, emas = overlays.candles_and_ema(full, n)
            fib = overlays.fib_leg(entry, trend, settings, sym)
            sr, lines = overlays.levels_and_lines(full, n, settings)
            return candles, emas, fib, sr, lines

        candles, emas, fib, sr, lines = await asyncio.to_thread(compute)
        times = overlays.to_utc_times(candles)
        first = times[0]
        tf_s = int((times[-1] - times[-2]).total_seconds()) if len(times) > 1 else 60
        last_end = times[-1] + timedelta(seconds=tf_s)
        markers = []
        with hub.db.session() as s:
            trades = s.scalars(select(Trade).where(Trade.symbol == sym, or_(Trade.opened_at >= first,
                                                                            Trade.closed_at >= first))).all()
            for t in trades:
                opened, closed = views.aware(t.opened_at), views.aware(t.closed_at)
                if opened and first <= opened < last_end:
                    markers.append({"time": views.iso(overlays.bar_open(opened, times)), "ticket": t.ticket,
                                    "kind": "entry", "side": t.direction, "price": t.entry_price,
                                    "text": f"{t.direction.upper()} {t.volume:g}"})
                if closed and first <= closed < last_end:
                    markers.append({"time": views.iso(overlays.bar_open(closed, times)), "ticket": t.ticket,
                                    "kind": "exit", "side": t.direction, "price": t.exit_price,
                                    "text": f"{views.exit_reason(t.exit_reason).upper()} {(t.profit or 0):+.2f}"})
            news = s.scalars(select(NewsEventRow).where(NewsEventRow.currency == "USD", NewsEventRow.impact == "High",
                                                        NewsEventRow.event_time >= first,
                                                        NewsEventRow.event_time <= times[-1] + timedelta(hours=48))
                             .order_by(NewsEventRow.event_time)).all()
            news = [{"time": views.iso(e.event_time), "currency": e.currency, "impact": "high", "title": e.title}
                    for e in news]
        markers.sort(key=lambda m: m["time"])
        spec = orch.pipeline.specs.get(sym)
        return {"symbol": sym, "tf": tf, "digits": spec.digits if spec else None,
                "timeframes": {"entry": etf, "trend": ttf}, "candles": candles, "ema": emas, "fib": fib,
                "sr_levels": sr, "trendlines": lines, "markers": markers, "news": news}

    def news_event_json(e, now: datetime) -> dict:
        t = views.aware(e.event_time)
        blocks = views.blocks_trading(e.currency, e.impact, e.title, settings, hub.symbol)
        start, end = views.blackout_window(t, settings) if blocks else (None, None)
        return {"time": views.iso(t), "currency": e.currency, "impact": (e.impact or "").lower(), "title": e.title,
                "forecast": e.forecast, "previous": e.previous, "actual": e.actual,
                "blackout_start": views.iso(start), "blackout_end": views.iso(end), "blocks_trading": blocks}

    @app.get("/api/news")
    async def api_news(request: Request):
        hub.require(request)
        now = datetime.now(UTC)
        news = orch.news
        with hub.db.session() as s:
            rows = s.scalars(select(NewsEventRow).where(NewsEventRow.event_time >= now - timedelta(hours=24),
                                                        NewsEventRow.event_time <= now + timedelta(days=7))
                             .order_by(NewsEventRow.event_time)).all()
            events = [news_event_json(e, now) for e in rows]
            heads = s.scalars(select(Headline).order_by(Headline.published_at.desc()).limit(50)).all()
            headlines = [{"published_at": views.iso(h.published_at), "source": h.source, "title": h.title,
                          "link": h.link, "currencies": list(h.currencies or [])} for h in heads]
        blocker = news.calendar.blocking_event(hub.symbol, now) if news else None
        blk_event = None
        if blocker is not None:
            blk_event = next((e for e in events if e["title"] == blocker.title and e["currency"] == blocker.currency
                              and e["time"] == views.iso(blocker.time)), None)
            if blk_event is None:
                start, end = views.blackout_window(blocker.time, settings)
                blk_event = {"time": views.iso(blocker.time), "currency": blocker.currency,
                             "impact": blocker.impact.lower(), "title": blocker.title, "forecast": None,
                             "previous": None, "actual": None, "blackout_start": views.iso(start),
                             "blackout_end": views.iso(end), "blocks_trading": True}
        snap = news.sentiment if news else None
        cfg = settings.news.sentiment
        sentiment: dict = {}
        codes = ["XAU", "USD"] if hub.symbol.startswith("XAU") else list(dict.fromkeys(
            [hub.symbol[:3], hub.symbol[3:6]]))
        for code in dict.fromkeys(codes + (list(snap.scores) if snap else [])):
            if snap is None or code not in snap.scores:
                sentiment[code] = None
                continue
            score, conf = snap.scores[code]
            sentiment[code] = {"score": round(score, 3), "confidence": round(conf, 3),
                               "drivers": list(snap.drivers.get(code, [])), "updated_at": views.iso(snap.at),
                               "stale": now - snap.at > timedelta(minutes=cfg.max_age_minutes)}
        b = settings.news.blackout
        return {
            "now": views.iso(now),
            "blackout": {"active": blocker is not None, "until": blk_event["blackout_end"] if blk_event else None,
                         "event": blk_event},
            "blackout_rules": {"currencies": sorted(news_currencies(hub.symbol, settings.news) - METALS),
                               "high_minutes_before": b.high_minutes_before,
                               "high_minutes_after": b.high_minutes_after,
                               "always_avoid": list(settings.news.always_avoid)},
            "events": events, "sentiment": sentiment, "headlines": headlines,
        }

    @app.get("/api/settings")
    async def api_settings(request: Request):
        hub.require(request)
        limits = hub.ctl.limits_loader()
        try:
            yaml_settings = load_settings()[0]
        except Exception:  # the file was edited into an invalid state: show the running values as defaults
            yaml_settings = settings
        path = hub.ctl.overrides_path
        try:
            overridden = set(json.loads(path.read_text(encoding="utf-8"))) if path.exists() else set()
        except (OSError, ValueError):
            overridden = set()
        account = await hub.account()
        spec = await orch.pipeline.spec(hub.symbol)
        r = settings.risk
        return {"mode": settings.mode, "modes": ["auto", "semi_auto", "paper"], "account": account,
                "kill_switch": orch.state.kill_switch_on, "kill_reason": orch.state.kill_reason,
                "items": views.settings_items(settings, yaml_settings, limits, overridden),
                "manual": {"default_risk_pct": r.risk_per_trade_pct, "max_risk_pct": r.risk_per_trade_pct,
                           "min_lots": spec.volume_min, "max_lots": spec.volume_max, "lot_step": spec.volume_step},
                "test_signal_allowed": account == "DEMO"}

    @app.get("/api/audit")
    async def api_audit(request: Request):
        hub.require(request)
        q = request.query_params
        limit = int_param(q, "limit", 100, 1, 500)
        before = int_param(q, "before_id", 0, 0, 10**15)
        ch, act = q.get("channel") or None, q.get("action") or None
        if ch and ch not in ("dashboard", "telegram", "mt5_panel", "system"):
            raise ApiError(422, "validation_error", "channel must be dashboard, telegram, mt5_panel or system")
        stmt = select(AuditLog)
        if before:
            stmt = stmt.where(AuditLog.id < before)
        if act:
            stmt = stmt.where(AuditLog.action == act)
        named = or_(AuditLog.actor.like("dashboard:%"), AuditLog.actor.like("telegram:%"),
                    AuditLog.actor == "mt5_panel")
        if ch == "dashboard":
            stmt = stmt.where(AuditLog.actor.like("dashboard:%"))
        elif ch == "telegram":
            stmt = stmt.where(AuditLog.actor.like("telegram:%"))
        elif ch == "mt5_panel":
            stmt = stmt.where(AuditLog.actor == "mt5_panel")
        elif ch == "system":
            stmt = stmt.where(~named)
        with hub.db.session() as s:
            rows = s.scalars(stmt.order_by(AuditLog.id.desc()).limit(limit + 1)).all()
            entries = [{"id": a.id, "created_at": views.iso(a.created_at), "actor": a.actor,
                        "channel": audit_channel(a.actor), "action": a.action, "detail": a.detail or {}}
                       for a in rows[:limit]]
        return {"entries": entries, "has_more": len(rows) > limit}

    @app.get("/api/health")
    async def api_health(request: Request):
        hub.require(request)
        return await health()

    async def health() -> dict:
        now = datetime.now(UTC)
        snap = orch.snapshots.get()
        checks = []

        def check(name: str, ok: bool, detail: str):
            checks.append({"name": name, "ok": bool(ok), "detail": detail, "checked_at": views.iso(now)})

        if snap is not None:
            age = (now - snap.updated_at).total_seconds()
            check("mt5", snap.mt5_connected, ("connected" if snap.mt5_connected else "NOT connected")
                  + f", snapshot {age:.0f} s old")
        else:
            check("mt5", False, "no status snapshot yet")
        db_file = settings.storage.db_file()
        try:
            size = db_file.stat().st_size / 1e6
            check("database", True, f"{db_file.name} {size:.1f} MB")
        except OSError as e:
            check("database", False, str(e)[:120])
        with hub.db.session() as s:
            jev = s.scalars(select(AiVerdict).where(AiVerdict.kind == "jev_gate")
                            .order_by(AiVerdict.created_at.desc()).limit(1)).first()
            if getattr(orch, "jev", None) is None:
                check("jev", False, "not configured (no OpenRouter key)")
            elif jev is None:
                check("jev", True, "no call yet")
            else:
                lat = f", {jev.latency_ms / 1000:.1f} s" if jev.latency_ms else ""
                check("jev", bool(jev.ok), f"last call {views.aware(jev.created_at):%d %b %H:%M} UTC{lat}"
                      + ("" if jev.ok else f": {(jev.error or '')[:80]}"))
        news = orch.news
        if news is not None:
            fetched = news.calendar_fetched_at
            ok_cal = fetched is not None and now - fetched < timedelta(minutes=max(settings.news.refresh_minutes,
                                                                                   30) * 3)
            check("news_calendar", ok_cal, f"{len(news.calendar.events)} relevant events, refreshed "
                  f"{fetched:%H:%M} UTC" if fetched else "calendar not loaded yet")
            feeds = len(settings.news.rss_feeds or [])
            bad = len(news.last_errors)
            check("rss", feeds == 0 or bad < feeds, f"{feeds - bad} of {feeds} feeds ok")
        tg = any(sub.name == "telegram" for sub in hub.bus.subscribers)
        check("telegram", tg, "subscribed to the event bus" if tg else "not running (no token or chat ids)")
        panel = getattr(orch, "panel", None)
        try:
            age = time.time() - panel.status.stat().st_mtime if panel is not None else None
        except OSError:
            age = None
        check("panel_file", age is not None and age < 30,
              f"written {age:.0f} s ago" if age is not None else "not written yet")
        loops = []
        recent = []
        for name, st in (getattr(orch, "loop_stats", {}) or {}).items():
            errs = [t for t in st.get("errors", []) if now - t < timedelta(hours=24)]
            loops.append({"name": name, "ok": bool(st.get("ok", True)), "interval_s": st.get("interval_s"),
                          "last_run_at": views.iso(st.get("last_run_at")), "errors_24h": len(errs),
                          "last_error": st.get("last_error"), "last_error_at": views.iso(st.get("last_error_at"))})
            if st.get("last_error"):
                recent.append({"time": views.iso(st.get("last_error_at")), "source": name,
                               "message": st["last_error"]})
        if not any(lp["name"] == "web" for lp in loops):
            loops.append({"name": "web", "ok": True, "interval_s": None, "last_run_at": views.iso(now),
                          "errors_24h": 0, "last_error": None, "last_error_at": None})
        for ev in hub.bus.history(limit=300):
            if ev.level in ("error", "critical"):
                recent.append({"time": views.iso(ev.time), "source": ev.kind, "message": views.plain_text(ev.text)})
        recent.sort(key=lambda r: r["time"] or "", reverse=True)
        return {"ok": all(c["ok"] for c in checks if c["name"] in ("mt5", "database")), "version": __version__,
                "started_at": views.iso(hub.started_at), "uptime_s": round((now - hub.started_at).total_seconds(), 0),
                "checks": checks, "loops": loops, "recent_errors": recent[:20]}

    @app.get("/api/ai-cost")
    async def api_ai_cost(request: Request):
        hub.require(request)
        now = datetime.now(UTC)
        start = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
        with hub.db.session() as s:
            rows = s.execute(select(AiVerdict.kind, AiVerdict.ok, AiVerdict.cost_usd, AiVerdict.created_at)
                             .where(AiVerdict.created_at >= start)).all()
        by_kind: dict[str, dict] = {}
        by_day: dict[str, dict] = {}
        for kind, ok, cost, at in rows:
            k = by_kind.setdefault(kind, {"kind": kind, "calls": 0, "errors": 0, "cost_usd": 0.0})
            k["calls"] += 1
            k["errors"] += 0 if ok else 1
            k["cost_usd"] += cost or 0.0
            d = by_day.setdefault(f"{views.aware(at):%Y-%m-%d}", {"calls": 0, "cost_usd": 0.0})
            d["calls"] += 1
            d["cost_usd"] += cost or 0.0
        total = ai_cost_since(hub.db, start)
        budget = settings.ai.monthly_budget_usd or None
        return {"month": f"{now:%Y-%m}", "total_usd": round(total, 4), "budget_usd": budget,
                "pct_of_budget": round(total / budget * 100, 2) if budget else None,
                "calls": len(rows), "errors": sum(k["errors"] for k in by_kind.values()),
                "by_kind": [{**k, "cost_usd": round(k["cost_usd"], 4)} for k in by_kind.values()],
                "by_day": [{"date": d, "calls": v["calls"], "cost_usd": round(v["cost_usd"], 4)}
                           for d, v in sorted(by_day.items())]}

    @app.get("/api/logs")
    async def api_logs(request: Request):
        hub.require(request)
        n = int_param(request.query_params, "n", 200, 1, 2000)
        path = settings.storage.log_path() / "fxbot.jsonl"
        lines = await asyncio.to_thread(tail, path, n)
        try:
            shown = path.relative_to(PROJECT_ROOT).as_posix()
        except ValueError:
            shown = path.name
        return {"file": shown, "lines": lines}

    @app.get("/api/reports")
    async def api_reports(request: Request):
        hub.require(request)
        out = []
        if REPORTS_DIR.is_dir():
            files = [p for p in REPORTS_DIR.iterdir() if p.is_file() and p.suffix.lower() == ".html"
                     and REPORT_NAME.match(p.name)]
            for p in sorted(files, key=lambda p: p.stat().st_mtime, reverse=True):
                st = p.stat()
                out.append({"name": p.name, "url": "/reports/" + quote(p.name),
                            "modified_at": views.iso(datetime.fromtimestamp(st.st_mtime, UTC)),
                            "size_bytes": st.st_size})
        return {"reports": out}

    # Live stream --------------------------------------------------------------------------------------------
    @app.get("/api/stream")
    async def api_stream(request: Request):
        sess = hub.require(request)
        try:
            last_id = int(request.headers.get("last-event-id") or 0)
        except ValueError:
            last_id = 0
        user = sess.user if sess and hub.remote else "local"
        return StreamingResponse(stream(request, last_id, user), media_type="text/event-stream",
                                 headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"})

    def approval_messages(ev: Event) -> list[str]:
        if ev.kind == "approval_created":
            card = dict(ev.data.get("approval") or {})
            if not card.get("id"):
                return []
            hub.remember_card(card)
            return [sse("approval", {"action": "added", "approval": hub.approval(card), "resolved_by": None,
                                     "result": None})]
        if ev.kind == "approval_resolved":
            aid = ev.data.get("approval_id")
            if not aid:
                return []
            result = ev.data.get("result")
            card = hub.card(aid)
            if "symbol" not in card:  # unknown card (bot restarted): just its id, the frontend removes it
                appr = {"id": aid}
            else:
                appr = hub.approval(card)
            if result == "expired":
                return [sse("approval", {"action": "expired", "approval": appr, "resolved_by": None, "result": None})]
            return [sse("approval", {"action": "resolved", "approval": appr,
                                     "resolved_by": ev.data.get("resolved_by") or ev.actor,
                                     "result": result if result in ("approved", "half", "rejected") else None})]
        return []

    async def stream(request: Request, last_id: int, user: str) -> AsyncIterator[str]:
        sub = hub.bus.subscribe(f"web-{next(hub._stream_ids)}", maxsize=500)
        try:
            history = hub.bus.history(after_id=last_id)
            replay = history[-REPLAY_MAX:] if last_id else history[-REPLAY_FRESH:]
            seen = replay[-1].id if replay else hub.bus.last_id
            yield "retry: 3000\n\n"
            yield sse("hello", {"server_time": views.iso(datetime.now(UTC)), "version": __version__,
                                "remote": hub.remote, "user": user, "last_event_id": hub.bus.last_id})
            for ev in replay:
                yield sse("event", views.event_json(ev), ev.id)
            positions: dict[int, dict] = {}
            next_status = 0.0
            next_ping = time.monotonic() + PING_EVERY_S
            while not hub.closing:
                now = time.monotonic()
                if now >= next_status:
                    next_status = now + STATUS_EVERY_S
                    try:
                        snap = await snapshot()
                    except Exception as e:  # MT5 down: no status this round; the frontend shows offline
                        log.debug("stream_status_failed", error=str(e)[:200])
                        snap = None
                    if snap is not None:
                        yield sse("status", views.status_json(snap, settings))
                        current = {p["ticket"]: views.position_json(p) for p in snap.to_dict()["positions"]}
                        for t, p in current.items():
                            yield sse("position", {"action": "opened" if positions and t not in positions
                                                   else "updated", "position": p})
                        for t, p in positions.items():
                            if t not in current:
                                yield sse("position", {"action": "closed", "position": p})
                        positions = current
                if now >= next_ping:
                    next_ping = now + PING_EVERY_S
                    yield ": ping\n\n"
                try:
                    timeout = max(0.05, min(next_status, next_ping, time.monotonic() + 0.5) - time.monotonic())
                    ev = await asyncio.wait_for(sub.get(), timeout=timeout)
                except TimeoutError:
                    continue
                sub.done()
                if ev.id <= seen:
                    continue
                for msg in approval_messages(ev):
                    yield msg
                yield sse("event", views.event_json(ev), ev.id)
        finally:
            sub.close()

    # Control endpoints ----------------------------------------------------------------------------------------
    def bind(sess: Session) -> dict:
        return {"_session": sess.sid}

    async def confirmable(sess: Session, actor: str, action: str, args: dict, body: dict):
        """Step 1 (no token): ``("step1", ActionResult)``; failures come back as ``("fail", ActionResult)``.
        Step 2: ``("done", ActionResult)`` after running the action the token was issued for."""
        token = body.get("confirm_token")
        if not token:
            r = await hub.ctl.request(action, actor, bind=bind(sess), **args)
            return ("step1" if r.code == "confirm_required" else "fail"), r
        if not isinstance(token, str):
            raise ApiError(400, "bad_request", "confirm_token must be a string")
        r = await hub.ctl.confirm(token, actor, action, {**args, **bind(sess)})
        return "done", r

    def raise_confirm(r: ActionResult) -> None:
        if r.code in ("expired", "mismatch"):
            raise_for(r)

    @app.post("/api/control/stop-all")
    async def stop_all(request: Request):
        sess, actor = await hub.post_guard(request)
        body = await read_json(request)
        reason = body.get("reason")
        reason = str(reason)[:200] if reason else None
        stage, r = await confirmable(sess, actor, "stop_all", {"reason": reason}, body)
        if stage == "step1":
            d = dict(r.data["details"])
            d.pop("typed_confirm", None)
            return step1(r, d, typed="STOP")
        if stage == "fail" or r.code in ("expired", "mismatch", "in_progress"):
            raise_for(r)
        return done(r, {"closed": r.data.get("closed", []), "failed": r.data.get("failed", []),
                        "kill_switch": r.data.get("kill_switch", True)})

    @app.post("/api/control/reset-kill")
    async def reset_kill(request: Request):
        sess, actor = await hub.post_guard(request)
        body = await read_json(request)
        if not orch.state.kill_switch_on:
            raise ApiError(409, "not_engaged", "The kill switch is not on.")
        stage, r = await confirmable(sess, actor, "reset_kill_switch", {}, body)
        if stage == "step1":
            return step1(r, {"kill_reason": r.data["details"].get("kill_reason")})
        if stage == "fail" or not r.ok:
            raise_for(r)
        return done(r, {"kill_switch": False})

    @app.post("/api/control/pause")
    async def pause(request: Request):
        sess, actor = await hub.post_guard(request)
        body = await read_json(request)
        minutes = body.get("minutes")
        if minutes is not None and (isinstance(minutes, bool) or not isinstance(minutes, int | float)
                                    or minutes != int(minutes) or not 1 <= minutes <= 10080):
            raise ApiError(422, "validation_error", "minutes must be a whole number from 1 to 10080, or null")
        reason = body.get("reason")
        reason = f"dashboard: {str(reason)[:200]}" if reason else "dashboard"
        r = await hub.ctl.pause(actor, reason, int(minutes) if minutes else None)
        return done(r, {"paused": True, "paused_reason": r.data.get("paused_reason"),
                        "paused_until": views.iso(r.data.get("paused_until"))})

    @app.post("/api/control/resume")
    async def resume(request: Request):
        sess, actor = await hub.post_guard(request)
        await read_json(request)
        r = await hub.ctl.resume(actor)
        msg = "Resumed: new entries allowed."
        if orch.state.kill_switch_on:
            msg = "Resumed, but the kill switch is still ON, so new trades stay blocked until it is reset."
        return {"ok": True, "message": msg, "result": {"paused": False, "kill_switch": r.data.get("kill_switch")}}

    @app.post("/api/control/mode")
    async def set_mode(request: Request):
        sess, actor = await hub.post_guard(request)
        body = await read_json(request)
        mode = body.get("mode")
        if mode not in MODES:
            raise ApiError(422, "validation_error", "mode must be auto, semi_auto or paper")
        if mode == settings.mode:
            raise ApiError(409, "conflict", f"Mode is already {mode}.")
        account = await hub.account()
        double = mode == "auto" and account == "LIVE"
        if body.get("confirm_token") and double and body.get("typed") != "LIVE":
            raise ApiError(422, "validation_error", 'Type "LIVE" to switch a live account to auto.')
        stage, r = await confirmable(sess, actor, "set_mode", {"mode": mode}, body)
        if stage == "step1":
            d = r.data["details"]
            return step1(r, {"old": d.get("old"), "new": d.get("new"), "account": d.get("account")}, double=double)
        if stage == "fail" or not r.ok:
            raise_for(r)
        return done(r, {"mode": r.data.get("mode", mode)})

    @app.post("/api/settings/preview")
    async def settings_preview(request: Request):
        sess, actor = await hub.post_guard(request)
        body = await read_json(request)
        key, value = body.get("key"), body.get("value")
        if not isinstance(key, str) or key not in SETTABLE:
            raise ApiError(422, "validation_error", {"key": key, "message": f"{key} cannot be changed here. "
                                                     "Allowed: " + ", ".join(SETTABLE), "ceiling": None})
        typ = SETTABLE[key]
        if value is None or isinstance(value, bool | dict | list):
            raise ApiError(422, "validation_error", {"key": key, "message": f"{key} needs a {typ.__name__}",
                                                     "ceiling": None})
        if typ is int and isinstance(value, float) and value.is_integer():
            value = int(value)
        if typ is int and isinstance(value, str):
            with contextlib.suppress(ValueError):
                if float(value).is_integer():
                    value = int(float(value))
        ceiling, floor = views.hard_limit(hub.ctl.limits_loader(), key)
        r = await hub.ctl.request("apply_setting", actor, bind=bind(sess), key=key, value=value)
        if r.code != "confirm_required":
            hard = "hard limit" in r.message
            raise ApiError(422, "hard_limit" if hard else "validation_error",
                           {"key": key, "message": r.message, "ceiling": ceiling})
        d = r.data["details"]
        label, _, _, unit, _ = views.SETTING_META.get(key, (key, "", None, None, ""))
        if d["old"] == d["new"]:
            hub.ctl.cancel(r.data["confirm_token"], actor)
            raise ApiError(409, "conflict", f"{label} is already {d['new']}.")
        u = f" {unit}" if unit else ""
        warnings = []
        if key == "risk.risk_per_trade_pct" and d["new"] > 1.5:
            warnings.append(f"Above 1.5 % per trade: losses add up fast with {settings.risk.max_open_positions} "
                            f"positions.")
        if key in ("risk.max_daily_loss_pct", "risk.max_total_drawdown_pct") and d["new"] > d["old"]:
            warnings.append("A wider loss limit lets the bot lose more before it stops.")
        return {"confirm_required": True, "confirm_token": r.data["confirm_token"],
                "expires_in": r.data.get("expires_in", 60), "summary": f"{label}: {d['old']}{u} to {d['new']}{u}",
                "details": {"key": key, "label": label, "old": d["old"], "new": d["new"], "ceiling": ceiling,
                            "floor": floor, "unit": unit},
                "double_confirm": False, "typed_confirm": None, "warnings": warnings,
                "risk_up": raises_risk(key, d["old"], d["new"])}

    @app.post("/api/settings/apply")
    async def settings_apply(request: Request):
        sess, actor = await hub.post_guard(request)
        body = await read_json(request)
        token = body.get("confirm_token")
        if not isinstance(token, str) or not token:
            raise ApiError(409, "confirm_expired", "The preview expired or was already used. Preview again.")
        pc = hub.ctl.confirms.peek(token)
        if pc is not None and (pc.action != "apply_setting" or pc.args.get("_session") != sess.sid):
            raise ApiError(409, "confirm_mismatch", "This confirmation was issued for a different action.")
        r = await hub.ctl.confirm(token, actor, "apply_setting", pc.args if pc else None)
        if not r.ok:
            raise_for(r, invalid=(422, "validation_error"))
        return done(r, {"key": r.data["key"], "old": r.data["old"], "new": r.data["new"]})

    @app.post("/api/positions/close-all")
    async def close_all(request: Request):
        sess, actor = await hub.post_guard(request)
        body = await read_json(request)
        stage, r = await confirmable(sess, actor, "close_all", {}, body)
        if stage == "step1":
            d = r.data["details"]
            return step1(r, {"positions": d.get("positions"), "floating_pnl": d.get("floating_pnl")})
        if stage == "fail":
            raise_for(r, not_found=(409, "conflict"))
        if r.code in ("expired", "mismatch"):
            raise_for(r)
        return done(r, {"closed": r.data.get("closed", []), "failed": r.data.get("failed", [])})

    @app.post("/api/positions/{ticket}/close")
    async def close_position(ticket: str, request: Request):
        sess, actor = await hub.post_guard(request)
        try:
            t = int(ticket)
        except ValueError as e:
            raise ApiError(404, "not_found", f"No open position #{ticket}.") from e
        body = await read_json(request)
        before = next((p for p in await hub.ctl.ex.our_positions() if p.ticket == t), None)
        if before is None and not body.get("confirm_token"):
            raise ApiError(404, "not_found", f"No open position #{t}.")
        stage, r = await confirmable(sess, actor, "close_position", {"ticket": t}, body)
        if stage == "step1":
            item = (r.data["details"].get("items") or [{}])[0]
            return step1(r, {"ticket": t, "side": item.get("side"), "volume": item.get("volume"),
                             "profit": views.num(item.get("profit"), 2)})
        if stage == "fail" or r.code in ("expired", "mismatch"):
            raise_for(r)
        if t in r.data.get("closed", []):
            price = getattr(before, "price_current", None) if before is not None else None
            if price is None and before is not None:
                tick = await hub.ctl.gw.call("symbol_info_tick", before.symbol)
                buy = before.type == mt5.POSITION_TYPE_BUY
                price = (tick.bid if buy else tick.ask) if tick is not None else None
            profit = (float(before.profit) + float(getattr(before, "swap", 0.0) or 0.0)) if before else None
            return done(r, {"ticket": t, "closed": True, "close_price": views.num(price),
                            "profit": views.num(profit, 2)})
        if r.data.get("already_closed"):
            raise ApiError(404, "not_found", f"Position #{t} was already closed.")
        return done(r, {"ticket": t, "closed": False, "close_price": None, "profit": None}, ok=False)

    @app.post("/api/approvals/{aid}")
    async def answer_approval(aid: str, request: Request):
        sess, actor = await hub.post_guard(request)
        body = await read_json(request)
        action = body.get("action")
        if action not in APPROVAL_RESULT:
            raise ApiError(422, "validation_error", "action must be approve, half or reject")
        if aid in orch.pipeline.approvals:
            pa = orch.pipeline.approvals[aid]
            hub.remember_card({**pa.card.to_dict(), "signal_id": pa.signal_id})
        r = await hub.ctl.resolve_approval(actor, aid, action)
        if r.code == "already_handled":
            raise ApiError(409, "already_handled", {"message": r.message, "resolved_by": r.data.get("resolved_by"),
                                                    "result": r.data.get("result")})
        if r.code == "not_found":
            raise ApiError(404, "not_found", f"No pending approval {aid} (unknown or expired).")
        if not r.ok:
            raise_for(r)
        d = r.data
        return done(r, {"status": d.get("status"), "reason": d.get("reason"), "ticket": d.get("ticket"),
                        "signal_id": d.get("signal_id")})

    @app.post("/api/manual-trade")
    async def manual_trade(request: Request):
        sess, actor = await hub.post_guard(request)
        body = await read_json(request)
        side = body.get("side")
        if side not in ("buy", "sell"):
            raise ApiError(422, "validation_error", "side must be buy or sell")
        risk_pct, lots = _num_field(body, "risk_pct"), _num_field(body, "lots")
        if (risk_pct is None) == (lots is None):
            raise ApiError(422, "validation_error", "give exactly one of risk_pct or lots")
        if risk_pct is not None:
            if risk_pct <= 0:
                raise ApiError(422, "validation_error", "risk_pct must be above 0")
            ceiling = hub.ctl.limits_loader().risk_per_trade_pct_max
            if ceiling is not None and risk_pct > ceiling:
                raise ApiError(422, "hard_limit", {"key": "risk_pct", "message": f"{risk_pct} % is above the hard "
                                                   f"limit of {ceiling} %", "ceiling": ceiling})
        if lots is not None and lots <= 0:
            raise ApiError(422, "validation_error", "lots must be above 0")
        args = {"symbol": hub.symbol, "direction": side, "risk_pct": risk_pct, "lots": lots}
        token = body.get("confirm_token")

        def plan_details(plan: dict) -> dict:
            return {"side": plan["direction"], "entry": plan["entry"], "sl": plan["sl"], "tp": plan["tp"],
                    "lots": plan["lots"], "risk_amount": views.num(plan["risk_amount"], 2),
                    "risk_pct": views.num(plan["risk_pct"], 3), "reward_risk": plan["reward_risk"],
                    "mode": plan["mode"]}

        if settings.mode == "paper":
            # Paper mode never sends orders: the confirm only shows the plan; step 2 records it and sends nothing.
            if not token:
                r = await hub.ctl.preview_manual_trade(actor, hub.symbol, side, risk_pct, lots)
                if not r.ok:
                    raise_for(r)
                plan = r.data["plan"]
                pc = hub.ctl.confirms.create("manual_trade_paper", {**args, **bind(sess)}, actor, r.message,
                                             plan_details(plan), {"plan": plan})
                expires_in = pc.expires_in(hub.ctl.confirms.clock())
                ok = ActionResult(True, r.message, {"confirm_token": pc.token, "expires_in": expires_in,
                                                    "summary": r.message}, "confirm_required")
                return step1(ok, plan_details(plan))
            from fxbot.control.confirm import ConfirmError

            try:
                pc = hub.ctl.confirms.take(token, actor, "manual_trade_paper", {**args, **bind(sess)})
            except ConfirmError as e:
                raise_for(ActionResult(False, str(e), {}, e.code))
            plan = pc.payload["plan"]
            audit(hub.db, actor, "manual_trade", {"symbol": plan["symbol"], "direction": side, "lots": plan["lots"],
                                                  "paper": True})
            return {"ok": True, "message": "PAPER mode: no order was sent.",
                    "result": {"ticket": None, "lots": plan["lots"], "entry": plan["entry"]}}
        stage, r = await confirmable(sess, actor, "manual_trade", args, body)
        if stage == "step1":
            return step1(r, plan_details(r.data["details"]))
        if stage == "fail" or r.code in ("expired", "mismatch"):
            raise_for(r)
        if not r.ok:
            return {"ok": False, "message": r.message, "result": {"ticket": None, "lots": None, "entry": None}}
        return done(r, {"ticket": r.data.get("ticket"), "lots": r.data.get("lots"), "entry": r.data.get("entry")})

    @app.post("/api/test-signal")
    async def test_signal(request: Request):
        sess, actor = await hub.post_guard(request)
        body = await read_json(request)
        if await hub.account() != "DEMO":
            raise ApiError(403, "demo_only", "Test signals are only allowed on a DEMO account.")
        side = body.get("side")
        if side not in ("buy", "sell"):
            raise ApiError(422, "validation_error", "side must be buy or sell")
        noai = bool(body.get("noai"))
        stage, r = await confirmable(sess, actor, "test_signal",
                                     {"symbol": hub.symbol, "direction": side, "noai": noai}, body)
        if stage == "step1":
            d = r.data["details"]
            then = "a real DEMO order" if d.get("mode") == "auto" else d.get("then")
            return step1(r, {"side": side, "noai": noai, "mode": d.get("mode"), "then": then})
        if stage == "fail" or r.code in ("expired", "mismatch"):
            raise_for(r)
        d = r.data
        return done(r, {"status": d.get("status"), "reason": d.get("reason"), "signal_id": d.get("signal_id"),
                        "ticket": d.get("ticket"), "approval_id": d.get("approval_id")})

    @app.api_route("/api/{rest:path}", methods=["GET", "POST", "PUT", "DELETE", "PATCH"], include_in_schema=False)
    async def api_unknown(rest: str, request: Request):
        hub.require(request)
        raise ApiError(404, "not_found", f"no endpoint /api/{rest}")

    return app


def audit_channel(actor: str | None) -> str:
    ch = channel_of(actor)
    return ch if ch in ("dashboard", "telegram", "mt5_panel") else "system"


def tail(path: Path, n: int) -> list[str]:
    """Last ``n`` lines of a text file, read from the end."""
    if not path.exists():
        return []
    with path.open("rb") as f:
        f.seek(0, io.SEEK_END)
        size = f.tell()
        block, data = 64 * 1024, b""
        pos = size
        while pos > 0 and data.count(b"\n") <= n:
            step = min(block, pos)
            pos -= step
            f.seek(pos)
            data = f.read(step) + data
    lines = data.decode("utf-8", errors="replace").splitlines()
    return lines[-n:]


# Running inside the bot's event loop -----------------------------------------------------------------------
class _Server(uvicorn.Server):
    """uvicorn without its own signal handlers: Ctrl+C keeps reaching the bot's shutdown."""

    @contextlib.contextmanager
    def capture_signals(self):
        yield

    def install_signal_handlers(self) -> None:  # older uvicorn versions
        return None


class WebServer:
    """The dashboard as one more task of the orchestrator (``serve`` until ``stop``)."""

    def __init__(self, orch):
        self.orch = orch
        self.app = create_app(orch, orch.settings, orch.secrets)
        d = orch.settings.dashboard
        tls = ({"ssl_certfile": str(PROJECT_ROOT / d.tls_cert), "ssl_keyfile": str(PROJECT_ROOT / d.tls_key)}
               if d.tls else {})
        config = uvicorn.Config(self.app, host=d.host, port=d.port, log_config=None, access_log=False,
                                lifespan="off", timeout_graceful_shutdown=3, proxy_headers=False,
                                server_header=False, **tls)
        self.server = _Server(config)

    async def serve(self) -> None:
        try:
            await self.server.serve()
        except SystemExit as e:  # uvicorn calls sys.exit on a bind failure; never let it end the bot
            raise RuntimeError(f"cannot listen on {self.server.config.host}:{self.server.config.port} "
                               f"(port in use?)") from e

    def stop(self) -> None:
        self.app.state.hub.closing = True  # SSE streams end within half a second
        self.server.should_exit = True


async def run_server(orch) -> None:
    """Run the dashboard for ``orch`` on the running asyncio loop until ``orch`` stops it (``orch.web.stop()``)."""
    web = WebServer(orch)
    orch.web = web
    await web.serve()


__all__ = ["create_app", "run_server", "WebServer", "ApiError"]
