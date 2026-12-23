"""Phase G4: dashboard API (web/API_CONTRACT.md) on the fake MT5 orchestrator, through FastAPI's TestClient."""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime, timedelta

import pytest
from conftest import pin_test_strategy
from fake_mt5 import FakeGateway, symbol_ns
from fastapi.testclient import TestClient
from test_live import FakeJev
from test_live import env as env  # noqa: F401  (fixture)

from fxbot.config import Secrets, load_settings
from fxbot.control.confirm import ConfirmStore
from fxbot.dashboard.auth import AuthConfigError, LoginLimiter, hash_password, host_is_local, verify_password
from fxbot.dashboard.server import create_app
from fxbot.storage.models import AuditLog, EquitySnapshot, Signal, Trade

BASE = "http://127.0.0.1:8080"
PASSWORD = "correct horse battery staple"


def make_orch(env, tmp_path, monkeypatch, remote=False, demo=True, mode="auto"):  # noqa: F811
    import fxbot.core.orchestrator as orch_mod

    gw = env[0]
    gw.demo = demo
    monkeypatch.setattr(orch_mod, "MT5Gateway", lambda secrets: gw)
    monkeypatch.setattr(orch_mod, "with_alias", lambda g, alias: g)
    monkeypatch.setattr(orch_mod, "KILL_FLAG", tmp_path / "kill.flag")
    s, _ = load_settings()
    s = s.model_copy(deep=True)
    s.symbols = ["EURUSD"]
    s.mode = mode
    s.strategy.min_sl_price = None
    pin_test_strategy(s)
    s.storage.db_path = str(tmp_path / "dash.db")
    s.storage.log_dir = str(tmp_path / "logs")
    s.dashboard.remote = remote
    secrets = Secrets(_env_file=None, openrouter_api_key=None, dashboard_user="admin" if remote else None,
                      dashboard_password_hash=hash_password(PASSWORD, n=2**10) if remote else None)
    o = orch_mod.Orchestrator(s, secrets, None)
    o.control.overrides_path = tmp_path / "overrides.json"
    return o


def client_for(o, base=BASE) -> TestClient:
    return TestClient(create_app(o), base_url=base, client=("127.0.0.1", 50000), follow_redirects=False)


@pytest.fixture
def orch(env, tmp_path, monkeypatch):  # noqa: F811
    o = make_orch(env, tmp_path, monkeypatch)
    yield o
    asyncio.run(o.news.aclose())


def csrf(c: TestClient) -> dict:
    return {"X-CSRF-Token": c.get("/api/csrf").json()["csrf_token"]}


def open_positions(o, n: int) -> list[int]:
    from fxbot.mt5.market_data import SymbolSpec

    spec = SymbolSpec.from_info(o.gw.symbols["EURUSD"])

    async def go():
        for _ in range(n):
            assert (await o.ex.open_market("EURUSD", "buy", 0.1, 1.0, 1.5, spec, "t")).ok

    asyncio.run(go())
    return [p.ticket for p in o.gw.positions]


def two_step(c: TestClient, path: str, body: dict, headers: dict):
    r1 = c.post(path, json=body, headers=headers)
    assert r1.status_code == 200, r1.text
    d1 = r1.json()
    assert d1["confirm_required"] is True and d1["confirm_token"] and d1["expires_in"] == 60
    r2 = c.post(path, json={**body, "confirm_token": d1["confirm_token"]}, headers=headers)
    return d1, r2


# Read endpoints ---------------------------------------------------------------------------------------
STATUS_KEYS = {"display_name", "symbol", "digits", "mode", "account", "account_login", "server", "kill_switch",
               "kill_reason", "paused", "paused_reason", "paused_until", "mt5_connected", "ai_ok", "ai_detail",
               "news_ok", "news_detail", "market_open", "heartbeat_age_s", "balance", "equity", "margin_free",
               "currency", "today_pnl", "today_pnl_pct", "daily_loss_pct", "daily_loss_limit_pct",
               "total_drawdown_pct", "total_drawdown_limit_pct", "open_risk_pct", "open_risk_cap_pct", "positions",
               "max_positions", "trades_today", "max_trades_per_day", "bid", "ask", "spread", "timeframes",
               "next_news", "blackout_active", "sentiment", "sentiment_updated_at", "approvals", "ai_cost_month",
               "ai_budget_month", "version", "updated_at"}
POSITION_KEYS = {"ticket", "symbol", "side", "volume", "open_price", "current_price", "sl", "tp", "profit", "swap",
                 "r_multiple", "opened_at", "age_s", "risk_pct", "initial_risk", "breakeven", "source", "signal_id"}


def test_read_endpoints_return_contract_shapes(orch):
    o = orch
    (ticket,) = open_positions(o, 1)
    now = datetime.now(UTC)
    with o.db.session() as s:
        s.add(Trade(ticket=ticket, symbol="EURUSD", direction="buy", volume=0.1, entry_price=1.1, sl=1.0, tp=1.5,
                    initial_risk=500.0, source="auto", sl_history=[]))
        s.add(Trade(ticket=77, symbol="EURUSD", direction="sell", volume=0.2, entry_price=1.2, sl=1.21, tp=1.18,
                    initial_risk=200.0, source="manual", sl_history=[], opened_at=now - timedelta(hours=5),
                    closed_at=now - timedelta(hours=1), exit_price=1.18, profit=400.0, r_multiple=2.0,
                    exit_reason="tp"))
        s.add(Trade(ticket=78, symbol="EURUSD", direction="buy", volume=0.2, entry_price=1.2, sl=1.19, tp=1.22,
                    initial_risk=200.0, source="auto", sl_history=[], opened_at=now - timedelta(hours=3),
                    closed_at=now - timedelta(hours=2), exit_price=1.19, profit=-200.0, r_multiple=-1.0,
                    exit_reason="time"))
        s.add(EquitySnapshot(balance=100_000, equity=100_000, created_at=now - timedelta(hours=4)))
        s.add(EquitySnapshot(balance=100_000, equity=99_000, created_at=now - timedelta(hours=2)))
        s.add(EquitySnapshot(balance=100_200, equity=100_200, created_at=now - timedelta(minutes=5)))
        s.add(Signal(symbol="EURUSD", timeframe="M15", direction="buy", entry=1.1, sl=1.0, tp=1.3, rule_score=0.8,
                     reasons=["r1"], snapshot={"checks": {"trend": "up"}, "leg_id": "L1",
                                               "bar_time": "2026-01-06T12:00:00+00:00",
                                               "verification": {"passed": True, "failures": []},
                                               "sentiment_detail": {"text": "neutral", "factor": 1.0},
                                               "jev": "Jev not configured", "lots": 0.1, "risk": 500.0},
                     outcome="traded", outcome_reason="ok"))
    with client_for(o) as c:
        st = c.get("/api/status")
        assert st.status_code == 200 and st.headers["cache-control"] == "no-store"
        d = st.json()
        assert set(d) == STATUS_KEYS
        assert d["positions"] == 1 and d["account"] == "DEMO" and d["updated_at"].endswith("Z")
        pos = c.get("/api/positions").json()
        assert set(pos["positions"][0]) == POSITION_KEYS and pos["positions"][0]["ticket"] == ticket
        assert pos["positions"][0]["opened_at"].endswith("Z") and pos["updated_at"].endswith("Z")
        assert c.get("/api/approvals").json() == {"approvals": []}
        tr = c.get("/api/trades").json()
        assert tr["count"] == 2 and tr["trades"][0]["ticket"] == 77  # newest first
        assert tr["trades"][1]["exit_reason"] == "time_exit" and tr["trades"][0]["session"] in (
            "asia", "london", "new_york")
        csv_resp = c.get("/api/trades", params={"format": "csv"})
        assert csv_resp.headers["content-type"].startswith("text/csv")
        assert 'filename="goldbot-trades-' in csv_resp.headers["content-disposition"]
        assert csv_resp.text.splitlines()[0] == ("id,ticket,symbol,side,volume,open_price,close_price,sl,tp,opened_at,"
                                                 "closed_at,duration_s,profit,swap,commission,r_multiple,initial_risk,"
                                                 "exit_reason,source,session,signal_id")
        for fmt, magic in (("pdf", b"%PDF-"), ("docx", b"PK"), ("xlsx", b"PK")):
            f = c.get("/api/trades", params={"format": fmt})
            assert f.status_code == 200 and f.content.startswith(magic), fmt
            assert f.headers["content-disposition"].endswith(f'.{fmt}"')
        assert c.get("/api/trades", params={"format": "doc"}).status_code == 400
        pend = c.get("/api/pending").json()
        assert pend["items"] == [] and pend["errors"] == [] and pend["updated_at"].endswith("Z")
        stats = c.get("/api/stats", params={"period": "all"}).json()
        assert (stats["trades"], stats["wins"], stats["losses"], stats["net_profit"]) == (2, 1, 1, 200.0)
        assert stats["profit_factor"] == 2.0 and stats["win_rate"] == 0.5 and stats["max_drawdown_pct"] == 1.0
        assert {r["key"] for r in stats["by_direction"]} == {"buy", "sell"}
        empty = c.get("/api/stats", params={"period": "custom", "from": "2020-01-01", "to": "2020-01-02"}).json()
        assert empty["trades"] == 0 and empty["win_rate"] is None and empty["profit_factor"] is None
        assert c.get("/api/stats", params={"period": "custom"}).status_code == 422
        eq = c.get("/api/equity").json()
        assert len(eq["points"]) == 3 and eq["points"][0]["kind"] == "periodic"
        sig = c.get("/api/signals").json()["signals"][0]
        assert sig["checks"] == {"trend": "up"} and sig["verification"]["passed"] and sig["jev"] is None
        assert sig["bar_time"].endswith("Z") and sig["risk_amount"] == 500.0
        assert c.get("/api/signals", params={"outcome": "nope"}).status_code == 422
        bars = c.get("/api/bars", params={"tf": "M15", "n": 120}).json()
        assert len(bars["candles"]) == 120 and set(bars["ema"]) == {"9", "36", "200"}
        assert len(bars["ema"]["9"]) == 120 and bars["candles"][-1]["time"].endswith("Z")
        assert {"sr_levels", "trendlines", "markers", "news", "fib"} <= set(bars)
        bad = c.get("/api/bars", params={"tf": "M7"})
        assert bad.status_code == 422 and bad.json()["error"] == "validation_error"
        news = c.get("/api/news").json()
        assert news["blackout"]["active"] is False and news["blackout_rules"]["currencies"] == ["EUR", "USD"]
        settings = c.get("/api/settings").json()
        items = {i["key"]: i for i in settings["items"]}
        assert len(items) == 23 and items["risk.risk_per_trade_pct"]["ceiling"] == 10.0
        assert items["risk.max_lots"]["ceiling"] is None  # the test loader switches the lot ceiling off
        assert items["ai.on_outage"]["choices"] == ["approval", "skip"] and settings["test_signal_allowed"] is True
        assert items["risk.min_reward_risk"]["floor"] is not None
        health = c.get("/api/health").json()
        assert {ch["name"] for ch in health["checks"]} >= {"mt5", "database", "jev", "telegram", "panel_file"}
        assert any(lp["name"] == "web" for lp in health["loops"])
        cost = c.get("/api/ai-cost").json()
        assert cost["total_usd"] == 0 and cost["budget_usd"] == o.s.ai.monthly_budget_usd
        assert c.get("/api/logs").json()["lines"] == []
        assert isinstance(c.get("/api/reports").json()["reports"], list)
        assert c.get("/api/audit").json() == {"entries": [], "has_more": False}
        o.state.pause("watchdog: test", actor="watchdog")
        o.state.resume(actor="telegram:1")
        aud = c.get("/api/audit", params={"limit": 1}).json()
        assert aud["has_more"] and aud["entries"][0]["channel"] == "telegram"
        assert c.get("/api/audit", params={"channel": "system"}).json()["entries"][0]["actor"] == "watchdog"
        ses = c.get("/api/session").json()
        assert ses == {"remote": False, "authenticated": True, "user": "local", "expires_at": None,
                       "display_name": o.s.display_name}
        nf = c.get("/api/nothing-here")
        assert nf.status_code == 404 and nf.json()["error"] == "not_found"
        assert c.get("/").status_code == 200 and "text/html" in c.get("/").headers["content-type"]
        assert c.get("/js/api.js").status_code == 200 and c.get("/login.html").status_code == 200


def test_events_endpoint_maps_bus_kinds(orch):
    o = orch
    o.bus.emit("approval_created", "APPROVAL <b>NEEDED</b> &amp; more", approval={"id": "ab12cd34"})
    o.bus.emit("status_changed", "Paused", origin="control")
    o.bus.emit("trade_closed", "CLOSED", "info", ticket=5)
    with client_for(o) as c:
        evs = c.get("/api/events", params={"after_id": 0}).json()["events"]
        assert [e["kind"] for e in evs] == ["approval", "control", "trade_closed"]
        assert evs[0]["text"] == "APPROVAL NEEDED & more" and evs[2]["ticket"] == 5
        assert [e["id"] for e in c.get("/api/events", params={"after_id": evs[0]["id"]}).json()["events"]] == \
            [evs[1]["id"], evs[2]["id"]]


# CSRF, Host check, remote login ------------------------------------------------------------------------
def test_post_needs_csrf_and_host_check(orch):
    with client_for(orch) as c:
        r = c.post("/api/control/pause", json={})
        assert r.status_code == 403 and r.json()["error"] == "csrf_failed"
        assert c.post("/api/control/pause", json={}, headers={"X-CSRF-Token": "wrong"}).status_code == 403
        assert c.post("/logout", json={}).status_code == 403
        assert c.get("/api/status", headers={"Host": "evil.example.com"}).status_code == 400
        assert c.get("/api/status", headers={"Host": "localhost:8080"}).status_code == 200
    assert host_is_local("127.0.0.1:8080") and host_is_local("[::1]:8080") and not host_is_local("127.0.0.1.evil")


def test_pause_resume_with_minutes_and_audit(orch):
    o = orch
    with client_for(o) as c:
        h = csrf(c)
        bad = c.post("/api/control/pause", json={"minutes": 0}, headers=h)
        assert bad.status_code == 422
        r = c.post("/api/control/pause", json={"reason": "lunch", "minutes": 60}, headers=h).json()
        assert r["ok"] and r["result"]["paused"] and r["result"]["paused_reason"] == "dashboard: lunch"
        until = datetime.fromisoformat(r["result"]["paused_until"].replace("Z", "+00:00"))
        assert timedelta(minutes=59) < until - datetime.now(UTC) <= timedelta(minutes=60)
        st = c.get("/api/status").json()  # right after the POST: not the cached snapshot
        assert st["paused"] and st["paused_until"] == r["result"]["paused_until"]
        res = c.post("/api/control/resume", json={}, headers=h).json()
        assert res["ok"] and res["result"]["paused"] is False
        assert c.get("/api/status").json()["paused"] is False
    with o.db.session() as s:
        rows = {(a.actor, a.action) for a in s.query(AuditLog).all()}
    assert {("dashboard:local", "pause"), ("dashboard:local", "resume")} <= rows
    # A timed pause ends by itself; the sync loop then records the resume.
    o.state.pause("x", actor="dashboard:local", until=datetime.now(UTC) - timedelta(seconds=1))
    assert not o.state.paused and o.state.pause_expired()


def test_remote_mode_login_logout_and_rate_limit(env, tmp_path, monkeypatch):  # noqa: F811
    o = make_orch(env, tmp_path, monkeypatch, remote=True)
    try:
        with client_for(o, base="https://gold.example.com") as c:
            assert c.get("/api/status").status_code == 401
            assert c.get("/api/status").json()["error"] == "unauthorized"
            assert c.get("/").status_code == 303 and c.get("/").headers["location"] == "/login.html"
            assert c.get("/login.html").status_code == 200 and c.get("/js/app.js").status_code == 200
            assert c.get("/api/session").json()["authenticated"] is False
            assert c.post("/api/control/pause", json={}).status_code == 401
            bad = c.post("/login", data={"username": "admin", "password": "nope"})
            assert bad.status_code == 303 and bad.headers["location"] == "/login.html?error=invalid"
            ok = c.post("/login", data={"username": "admin", "password": PASSWORD, "next": "#/trades"})
            assert ok.status_code == 303 and ok.headers["location"] == "/#/trades"
            cookie = ok.headers["set-cookie"].lower()
            assert "httponly" in cookie and "samesite=strict" in cookie and "secure" in cookie
            assert "max-age=43200" in cookie
            sess = c.get("/api/session").json()
            assert sess["authenticated"] and sess["user"] == "admin" and sess["expires_at"].endswith("Z")
            assert c.get("/api/status").status_code == 200
            h = csrf(c)
            assert c.post("/api/control/pause", json={}, headers=h).json()["ok"]
            assert c.post("/logout", json={}, headers=h).json() == {"ok": True}
            assert c.get("/api/status").status_code == 401
        with o.db.session() as s:
            rows = {(a.actor, a.action) for a in s.query(AuditLog).all()}
        assert {("dashboard:admin", "login"), ("dashboard:admin", "login_failed"), ("dashboard:admin", "pause"),
                ("dashboard:admin", "logout")} <= rows
        # Rate limit: 5 failures per 15 min per IP, then refused even with the right password.
        with client_for(o, base="https://gold.example.com") as c:
            for _ in range(5):
                c.post("/login", data={"username": "admin", "password": "wrong"})
            limited = c.post("/login", data={"username": "admin", "password": PASSWORD})
            assert limited.headers["location"] == "/login.html?error=rate_limited"
            j = c.post("/login", data={"username": "admin", "password": PASSWORD},
                       headers={"Accept": "application/json"})
            assert j.status_code == 429 and j.json()["error"] == "rate_limited" and int(j.headers["retry-after"]) > 0
            assert j.json()["detail"]["retry_after_s"] > 0
    finally:
        asyncio.run(o.news.aclose())


def test_remote_mode_refuses_to_start_without_hash(env, tmp_path, monkeypatch):  # noqa: F811
    o = make_orch(env, tmp_path, monkeypatch, remote=True)
    try:
        o.secrets = Secrets(_env_file=None, dashboard_user="admin", dashboard_password_hash=None)
        with pytest.raises(AuthConfigError, match="DASHBOARD_PASSWORD_HASH"):
            create_app(o)
        o.s.dashboard.remote = False
        o.s.dashboard.host = "0.0.0.0"
        with pytest.raises(AuthConfigError, match="127.0.0.1"):
            create_app(o)
    finally:
        asyncio.run(o.news.aclose())


def test_password_hash_and_limiter():
    h = hash_password("s3cret pass", n=2**10)
    assert h.startswith("scrypt$1024$8$1$") and verify_password("s3cret pass", h)
    assert not verify_password("other", h)
    now = [0.0]
    lim = LoginLimiter(clock=lambda: now[0])
    for _ in range(5):
        assert lim.retry_after("1.2.3.4") == 0
        lim.failed("1.2.3.4")
    assert lim.retry_after("1.2.3.4") > 0 and lim.retry_after("5.6.7.8") == 0
    now[0] = 15 * 60 + 1
    assert lim.retry_after("1.2.3.4") == 0


# Confirm flow --------------------------------------------------------------------------------------------
def test_stop_all_two_step_closes_positions_and_engages_kill_switch(orch):
    o = orch
    open_positions(o, 2)
    with client_for(o) as c:
        h = csrf(c)
        d1, r2 = two_step(c, "/api/control/stop-all", {"reason": "test"}, h)
        assert d1["typed_confirm"] == "STOP" and d1["details"] == {"positions": 2, "floating_pnl": 0.0}
        assert d1["double_confirm"] is False
        body = r2.json()
        assert r2.status_code == 200 and body["ok"] and len(body["result"]["closed"]) == 2
        assert body["result"]["kill_switch"] is True
        assert o.gw.positions == [] and o.state.kill_switch_on
        # The token is single use.
        again = c.post("/api/control/stop-all", json={"reason": "test", "confirm_token": d1["confirm_token"]},
                       headers=h)
        assert again.status_code == 409 and again.json()["error"] == "confirm_expired"
        assert c.get("/api/status").json()["kill_switch"] is True
        # Reset the kill switch (two-step), then a second reset is "not engaged".
        d1, r2 = two_step(c, "/api/control/reset-kill", {}, h)
        assert r2.json()["result"] == {"kill_switch": False} and not o.state.kill_switch_on
        nope = c.post("/api/control/reset-kill", json={}, headers=h)
        assert nope.status_code == 409 and nope.json()["error"] == "not_engaged"
    with o.db.session() as s:
        assert s.query(AuditLog).filter_by(actor="dashboard:local", action="stop_all").count() == 1


def test_confirm_token_wrong_action_and_expired(orch):
    o = orch
    (ticket,) = open_positions(o, 1)
    with client_for(o) as c:
        h = csrf(c)
        t = c.post("/api/control/stop-all", json={}, headers=h).json()["confirm_token"]
        wrong = c.post(f"/api/positions/{ticket}/close", json={"confirm_token": t}, headers=h)
        assert wrong.status_code == 409 and wrong.json()["error"] == "confirm_mismatch"
        other = c.post("/api/control/stop-all", json={"reason": "other reason", "confirm_token": t}, headers=h)
        assert other.status_code == 409 and other.json()["error"] == "confirm_mismatch"
        # Another browser session cannot use this session's token.
        with client_for(o) as c2:
            stolen = c2.post("/api/control/stop-all", json={"confirm_token": t}, headers=csrf(c2))
            assert stolen.status_code == 409 and stolen.json()["error"] == "confirm_mismatch"
        # Expired token.
        now = [0.0]
        o.control.confirms = ConfirmStore(clock=lambda: now[0])
        t2 = c.post(f"/api/positions/{ticket}/close", json={}, headers=h).json()["confirm_token"]
        now[0] = 61
        late = c.post(f"/api/positions/{ticket}/close", json={"confirm_token": t2}, headers=h)
        assert late.status_code == 409 and late.json()["error"] == "confirm_expired"
        assert len(o.gw.positions) == 1
        assert c.post("/api/positions/999999/close", json={}, headers=h).status_code == 404
        # Close the one position for real (fake MT5).
        now[0] = 0
        d1, r2 = two_step(c, f"/api/positions/{ticket}/close", {}, h)
        assert d1["details"]["ticket"] == ticket and d1["details"]["side"] == "buy"
        assert r2.json()["result"]["closed"] is True and o.gw.positions == []
        none = c.post("/api/positions/close-all", json={}, headers=h)
        assert none.status_code == 409 and none.json()["error"] == "conflict"


def test_mode_switch_and_same_mode(orch):
    o = orch
    with client_for(o) as c:
        h = csrf(c)
        same = c.post("/api/control/mode", json={"mode": "auto"}, headers=h)
        assert same.status_code == 409 and same.json()["error"] == "conflict"
        assert c.post("/api/control/mode", json={"mode": "turbo"}, headers=h).status_code == 422
        d1, r2 = two_step(c, "/api/control/mode", {"mode": "semi_auto"}, h)
        assert d1["details"] == {"old": "auto", "new": "semi_auto", "account": "DEMO"}
        assert d1["double_confirm"] is False and d1["typed_confirm"] is None
        assert r2.json()["result"] == {"mode": "semi_auto"} and o.s.mode == "semi_auto"


def test_settings_preview_apply_and_hard_limit(orch):
    o = orch
    with client_for(o) as c:
        h = csrf(c)
        over = c.post("/api/settings/preview", json={"key": "risk.risk_per_trade_pct", "value": 12}, headers=h)
        assert over.status_code == 422 and over.json()["error"] == "hard_limit"
        assert over.json()["detail"]["ceiling"] == 10.0 and over.json()["detail"]["key"] == "risk.risk_per_trade_pct"
        assert c.post("/api/settings/preview", json={"key": "mode", "value": "auto"}, headers=h).status_code == 422
        bad = c.post("/api/settings/preview", json={"key": "risk.max_trades_per_day", "value": "abc"}, headers=h)
        assert bad.status_code == 422 and bad.json()["error"] == "validation_error"
        p = c.post("/api/settings/preview", json={"key": "risk.risk_per_trade_pct", "value": 0.75}, headers=h).json()
        assert p["confirm_required"] and p["details"]["old"] == 1.0 and p["details"]["new"] == 0.75
        assert p["summary"] == "Risk per trade: 1.0 % to 0.75 %"
        ok = c.post("/api/settings/apply", json={"confirm_token": p["confirm_token"]}, headers=h).json()
        assert ok["result"] == {"key": "risk.risk_per_trade_pct", "old": 1.0, "new": 0.75}
        assert o.s.risk.risk_per_trade_pct == 0.75
        assert json.loads(o.control.overrides_path.read_text())["risk.risk_per_trade_pct"] == 0.75
        used = c.post("/api/settings/apply", json={"confirm_token": p["confirm_token"]}, headers=h)
        assert used.status_code == 409 and used.json()["error"] == "confirm_expired"
        # Changed from another channel after the preview: conflict.
        p2 = c.post("/api/settings/preview", json={"key": "risk.max_trades_per_day", "value": 4.0}, headers=h).json()
        o.s.risk.max_trades_per_day = 3
        conflict = c.post("/api/settings/apply", json={"confirm_token": p2["confirm_token"]}, headers=h)
        assert conflict.status_code == 409 and conflict.json()["error"] == "conflict"
        items = {i["key"]: i for i in c.get("/api/settings").json()["items"]}
        assert items["risk.risk_per_trade_pct"]["overridden"] is True and items["risk.risk_per_trade_pct"][
            "value"] == 0.75


# Approvals, manual trade, test signal -------------------------------------------------------------------
def make_approval(o) -> str:
    o.s.mode = "semi_auto"
    o.pipeline.jev = FakeJev()
    out = asyncio.run(o.pipeline.on_bar_close("EURUSD", datetime(2026, 1, 6, 10, 0, tzinfo=UTC)))
    assert out.status == "approval"
    aid = out.details["approval_id"]
    o.pipeline.approvals[aid].card.expires_at = datetime.now(UTC) + timedelta(minutes=5)
    return aid


def test_approvals_first_answer_wins_between_api_and_telegram(orch):
    o = orch
    aid = make_approval(o)
    with client_for(o) as c:
        h = csrf(c)
        appr = c.get("/api/approvals").json()["approvals"]
        assert appr[0]["id"] == aid and appr[0]["side"] in ("buy", "sell") and appr[0]["created_at"].endswith("Z")
        assert c.post(f"/api/approvals/{aid}", json={"action": "maybe"}, headers=h).status_code == 422
        r = c.post(f"/api/approvals/{aid}", json={"action": "reject"}, headers=h).json()
        assert r["ok"] and r["result"]["status"] == "skipped"
        tg = c.portal.call(o.control.resolve_approval, "telegram:111", aid, "full")
        assert tg.code == "already_handled" and "dashboard:local" in tg.message
        again = c.post(f"/api/approvals/{aid}", json={"action": "approve"}, headers=h)
        assert again.status_code == 409 and again.json()["error"] == "already_handled"
        assert again.json()["detail"]["resolved_by"] == "dashboard:local"
        assert again.json()["detail"]["result"] == "rejected"
        assert c.post("/api/approvals/deadbeef", json={"action": "approve"}, headers=h).status_code == 404
    # The other way round: Telegram answers first, the dashboard gets 409 with who answered.
    with o.db.session() as s:
        s.query(Signal).delete()  # the same setup may be decided only once
    aid2 = make_approval(o)
    asyncio.run(o.control.resolve_approval("telegram:111", aid2, "reject"))
    with client_for(o) as c:
        late = c.post(f"/api/approvals/{aid2}", json={"action": "approve"}, headers=csrf(c))
        assert late.status_code == 409 and late.json()["detail"]["resolved_by"] == "telegram:111"


def test_manual_trade_two_step_and_limits(orch):
    o = orch
    with client_for(o) as c:
        h = csrf(c)
        assert c.post("/api/manual-trade", json={"side": "buy"}, headers=h).status_code == 422
        both = c.post("/api/manual-trade", json={"side": "buy", "risk_pct": 0.5, "lots": 0.1}, headers=h)
        assert both.status_code == 422
        over = c.post("/api/manual-trade", json={"side": "buy", "risk_pct": 12}, headers=h)
        assert over.status_code == 422 and over.json()["error"] == "hard_limit"
        d1, r2 = two_step(c, "/api/manual-trade", {"side": "buy", "risk_pct": 0.5}, h)
        det = d1["details"]
        assert det["side"] == "buy" and det["reward_risk"] == 2.0 and det["mode"] == "auto"
        assert det["sl"] < det["entry"] < det["tp"]
        res = r2.json()
        assert res["ok"] and res["result"]["ticket"] == o.gw.positions[0].ticket
        # Kill switch on: blocked.
        o.state.engage_kill_switch("test", actor="test")
        blocked = c.post("/api/manual-trade", json={"side": "sell", "risk_pct": 0.5}, headers=h)
        assert blocked.status_code == 409 and "kill switch" in blocked.json()["detail"]
        o.state.reset_kill_switch(actor="test")
        # Paper mode: still a confirm, and no order is sent.
        o.s.mode = "paper"
        o.gw.positions.clear()  # no open buy in the way of a sell (same_direction_only)
        sent = len(o.gw.sent)
        d1, r2 = two_step(c, "/api/manual-trade", {"side": "sell", "risk_pct": 0.5}, h)
        assert d1["details"]["mode"] == "paper"
        assert r2.json()["result"]["ticket"] is None and "no order" in r2.json()["message"].lower()
        assert len(o.gw.sent) == sent


def test_test_signal_demo_only(env, tmp_path, monkeypatch):  # noqa: F811
    live = make_orch(env, tmp_path, monkeypatch, demo=False)
    try:
        with client_for(live) as c:
            r = c.post("/api/test-signal", json={"side": "buy"}, headers=csrf(c))
            assert r.status_code == 403 and r.json()["error"] == "demo_only"
            assert c.get("/api/settings").json()["test_signal_allowed"] is False
    finally:
        asyncio.run(live.news.aclose())
    env[0].demo = True
    o = make_orch(env, tmp_path, monkeypatch, mode="paper")
    try:
        with client_for(o) as c:
            h = csrf(c)
            d1, r2 = two_step(c, "/api/test-signal", {"side": "buy", "noai": True}, h)
            assert d1["details"] == {"side": "buy", "noai": True, "mode": "paper",
                                     "then": "only a PAPER message, no order"}
            res = r2.json()["result"]
            assert set(res) == {"status", "reason", "signal_id", "ticket", "approval_id"}
            assert res["ticket"] is None
    finally:
        asyncio.run(o.news.aclose())


# Reports and SSE ----------------------------------------------------------------------------------------
def test_reports_path_traversal_refused(orch, tmp_path, monkeypatch):
    import fxbot.dashboard.server as srv

    reports = tmp_path / "reports"
    reports.mkdir()
    (reports / "ok_report.html").write_text("<h1>ok</h1>", encoding="utf-8")
    (tmp_path / "secret.html").write_text("TOPSECRET", encoding="utf-8")
    (reports / "notes.exe").write_text("x", encoding="utf-8")
    monkeypatch.setattr(srv, "REPORTS_DIR", reports)
    with client_for(orch) as c:
        assert c.get("/api/reports").json()["reports"][0]["url"] == "/reports/ok_report.html"
        ok = c.get("/reports/ok_report.html")
        assert ok.status_code == 200 and "ok" in ok.text
        for bad in ("/reports/../secret.html", "/reports/%2e%2e/secret.html", "/reports/..%2fsecret.html",
                    "/reports/%2e%2e%5csecret.html", "/reports/notes.exe", "/reports/.hidden", "/reports/nope.html"):
            r = c.get(bad)
            assert r.status_code == 404 and "TOPSECRET" not in r.text, bad


def test_sse_stream_sends_hello_status_and_events(orch):
    o = orch
    open_positions(o, 1)
    o.bus.emit("info", "old event")
    with client_for(o) as c:
        events: list[tuple[str, str]] = []
        with c.stream("GET", "/api/stream") as r:
            assert r.headers["content-type"].startswith("text/event-stream")
            assert r.headers["cache-control"] == "no-store" and r.headers["x-accel-buffering"] == "no"
            name = None
            for line in r.iter_lines():
                if line.startswith("event: "):
                    name = line[7:]
                elif line.startswith("data: ") and name:
                    events.append((name, line[6:]))
                    if name == "position":
                        break
        names = [n for n, _ in events]
        assert names[0] == "hello" and "status" in names and "event" in names and "position" in names
        hello = json.loads(events[0][1])
        assert hello["user"] == "local" and hello["remote"] is False and hello["last_event_id"] >= 1
        status = json.loads(next(d for n, d in events if n == "status"))
        assert set(status) == STATUS_KEYS
    assert not [s for s in o.bus.subscribers if s.name.startswith("web-")]  # unsubscribed on disconnect


def test_web_server_isolated_from_trading(env, tmp_path, monkeypatch):  # noqa: F811
    """A dashboard that cannot start (remote mode without a hash) is reported; the orchestrator keeps going."""
    o = make_orch(env, tmp_path, monkeypatch, remote=True)
    o.secrets = Secrets(_env_file=None, dashboard_user=None, dashboard_password_hash=None)
    o.s.dashboard.restart_seconds = 0  # no retry: _run_web returns after the first failure
    sent = []

    async def capture(text, level="info", **kw):
        sent.append((level, text))

    o.notifier.send = capture

    async def go():
        await o._run_web()
        await o.news.aclose()

    asyncio.run(go())
    assert sent and sent[0][0] == "error" and "Dashboard web server stopped" in sent[0][1]
    assert o.loop_stats["web"]["ok"] is False


def test_web_server_restarts_after_port_is_freed(env, tmp_path, monkeypatch):  # noqa: F811
    """Port busy at start: one alert, retries, then one recovery alert once the port is free (E5, 2026-11-16)."""
    import socket

    o = make_orch(env, tmp_path, monkeypatch)
    blocker = socket.socket()
    blocker.bind(("127.0.0.1", 0))
    blocker.listen()
    o.s.dashboard.port = blocker.getsockname()[1]
    o.s.dashboard.restart_seconds = 0.3
    sent = []

    async def capture(text, level="info", **kw):
        sent.append((level, text))

    o.notifier.send = capture

    async def go():
        task = asyncio.create_task(o._run_web())
        for _ in range(100):  # first failure reported
            if sent:
                break
            await asyncio.sleep(0.05)
        await asyncio.sleep(1.0)  # a few failed retries: no extra alerts
        assert len(sent) == 1 and sent[0][0] == "error" and "Retrying every 0.3 s" in sent[0][1]
        blocker.close()
        for _ in range(200):
            if len(sent) == 2:
                break
            await asyncio.sleep(0.05)
        assert sent[1][0] == "info" and "is back" in sent[1][1] and o.loop_stats["web"]["ok"] is True
        o._stop.set()
        o.web.stop()
        await asyncio.wait_for(task, timeout=10)
        await o.news.aclose()

    try:
        asyncio.run(go())
    finally:
        blocker.close()


def test_gold_symbol_spec_digits_for_bars(env, tmp_path, monkeypatch):  # noqa: F811
    """Unknown chart symbols are refused; the contract symbol param defaults to the traded one."""
    gw: FakeGateway = env[0]
    gw.symbols["EURUSD"] = symbol_ns()
    o = make_orch(env, tmp_path, monkeypatch)
    try:
        with client_for(o) as c:
            assert c.get("/api/bars", params={"symbol": "GBPUSD"}).status_code == 422
            assert c.get("/api/bars", params={"n": 5}).status_code == 422
    finally:
        asyncio.run(o.news.aclose())


def test_settings_preview_flags_risk_up(orch):
    """Autosave on the dashboard skips the dialog only when the server says risk_up is false."""
    with client_for(orch) as c:
        h = csrf(c)

        def up(key, value):
            r = c.post("/api/settings/preview", json={"key": key, "value": value}, headers=h)
            assert r.status_code == 200, r.text
            return r.json()["risk_up"]

        assert up("risk.risk_per_trade_pct", 0.5) is False
        assert up("risk.risk_per_trade_pct", 1.5) is True
        assert up("risk.min_entry_spacing_atr", 0) is True
        assert up("risk.min_entry_spacing_atr", 2.0) is False
        assert up("trade_management.breakeven_at_r", 0.1) is False
        assert up("risk.max_trades_per_day", 15) is True
        assert up("telegram.approval_timeout_minutes", 7) is False
