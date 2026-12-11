"""Swap and commission per trade, the monthly report, the once-per-month auto send and /buy by lots."""

from __future__ import annotations

import asyncio
import csv
import io
import sqlite3
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import MetaTrader5 as mt5
import pytest
from test_dashboard_api import client_for
from test_dashboard_api import orch as orch  # noqa: F401  (fixture)
from test_jev import RECORDED
from test_live import NOW, FakeJev, make_pipeline, settings
from test_live import env as env  # noqa: F401  (fixture)

from fxbot.ai.jev import _parse
from fxbot.ai.jev_gate import apply_policy
from fxbot.config import load_settings
from fxbot.control.reports import (
    SENT_KEY,
    last_sent_month,
    month_bounds,
    monthly_due,
    monthly_report,
    previous_month,
    skip_reason_key,
)
from fxbot.mt5.market_data import MarketData
from fxbot.storage.db import ADDED_COLUMNS, Database, migrate
from fxbot.storage.models import AiVerdict, AuditLog, EquitySnapshot, Signal, StateKV, Trade
from fxbot.telegram.logic import (
    monthly_report_text,
    parse_manual_args,
    parse_manual_trade_args,
    pnl_text,
    send_monthly_if_due,
)
from fxbot.trading.live_manager import LiveManager, closed_text, deal_costs

IST = ZoneInfo("Asia/Kolkata")

# The trades table as it was before swap and commission were added.
OLD_TRADES = """CREATE TABLE trades (
    id INTEGER NOT NULL PRIMARY KEY, signal_id INTEGER, ticket INTEGER NOT NULL, symbol VARCHAR(16) NOT NULL,
    direction VARCHAR(4) NOT NULL, volume FLOAT NOT NULL, entry_price FLOAT NOT NULL, sl FLOAT NOT NULL,
    tp FLOAT NOT NULL, initial_risk FLOAT NOT NULL, opened_at DATETIME NOT NULL, closed_at DATETIME,
    exit_price FLOAT, profit FLOAT, r_multiple FLOAT, exit_reason VARCHAR(32), sl_history JSON NOT NULL,
    source VARCHAR(16) NOT NULL)"""


# Migration ----------------------------------------------------------------------------------------------
def test_migration_adds_columns_to_an_old_db_and_keeps_rows(tmp_path):
    path = tmp_path / "old.db"
    con = sqlite3.connect(path)
    con.execute(OLD_TRADES)
    con.execute("INSERT INTO trades (ticket, symbol, direction, volume, entry_price, sl, tp, initial_risk, opened_at, "
                "closed_at, exit_price, profit, r_multiple, exit_reason, sl_history, source) VALUES "
                "(59263400319, 'EURUSD', 'buy', 1.1, 1.16, 1.15, 1.18, 99.0, '2026-11-10 10:00:00', "
                "'2026-11-10 11:00:00', 1.161, 3.36, 0.034, 'manual', '[]', 'manual')")
    con.commit()
    con.close()

    db = Database(path)
    assert sorted(db.migrated) == ["trades.account_login", "trades.commission", "trades.strategy", "trades.swap"]
    with db.session() as s:
        t = s.query(Trade).one()
        assert (t.ticket, t.profit, t.r_multiple, t.exit_reason) == (59263400319, 3.36, 0.034, "manual")
        assert t.swap is None and t.commission is None
        t.swap = -1.5  # the new columns are usable
    # Idempotent: a restart adds nothing and keeps the value.
    db2 = Database(path)
    assert db2.migrated == [] and migrate(db2.engine) == []
    with db2.session() as s:
        assert s.query(Trade).one().swap == -1.5
        assert s.query(Trade).count() == 1


def test_fresh_db_needs_no_migration(tmp_path):
    db = Database(tmp_path / "new.db")
    assert db.migrated == []
    con = sqlite3.connect(tmp_path / "new.db")
    for table, column, _ in ADDED_COLUMNS:
        assert column in {r[1] for r in con.execute(f"PRAGMA table_info({table})")}, (table, column)


# Swap and commission from deals -------------------------------------------------------------------------
def test_deal_costs_and_closed_text():
    deals = [SimpleNamespace(profit=0.0, swap=0.0, commission=-3.5, fee=0.0),
             SimpleNamespace(profit=250.0, swap=-12.6, commission=-3.5, fee=-0.4)]
    assert deal_costs(deals) == {"profit": 230.0, "swap": -12.6, "commission": -7.4}
    t = SimpleNamespace(symbol="XAUUSD", direction="buy", exit_reason="tp", profit=229.6, r_multiple=2.05, swap=-12.6)
    assert closed_text(t, 1) == "CLOSED XAUUSD BUY #1: tp, P/L +229.60 (+2.05R), swap -12.60"
    t.swap = 0.0
    assert "swap" not in closed_text(t, 1)
    t.swap, t.r_multiple = None, None
    assert closed_text(t, 1) == "CLOSED XAUUSD BUY #1: tp, P/L +229.60"


async def test_sync_closed_records_swap_and_commission(env):  # noqa: F811
    gw, db, state = env
    p, notifier = make_pipeline(env, "auto", FakeJev())
    assert (await p.on_bar_close("EURUSD", NOW)).status == "opened"
    pos = gw.positions[0]
    gw.deals.append(SimpleNamespace(position_id=pos.ticket, entry=mt5.DEAL_ENTRY_IN, time=0, price=pos.price_open,
                                    profit=0.0, commission=-3.5, swap=0.0, fee=0.0, reason=mt5.DEAL_REASON_EXPERT))
    exit_price = pos.price_open + 0.0010
    gw.broker_close(pos.ticket, exit_price, mt5.DEAL_REASON_TP)  # exit deal: commission -3.5
    gw.deals[-1].swap = -12.6
    gw.deals[-1].time = int(datetime(2026, 1, 6, 14, 0, tzinfo=UTC).timestamp())  # server time 14:00 (UTC+2)
    price_pl = gw.deals[-1].profit
    mgr = LiveManager(settings(), db, MarketData(gw), p.ex, notifier, p.spec)
    (closed,) = await mgr.sync_closed(NOW + timedelta(hours=1))
    with db.session() as s:
        t = s.query(Trade).one()
        assert t.swap == -12.6 and t.commission == -7.0
        assert t.profit == round(price_pl - 12.6 - 7.0, 2)  # net, as before
        assert t.r_multiple == round(t.profit / t.initial_risk, 3)
        assert t.exit_reason == "tp"
        assert t.closed_at.replace(tzinfo=UTC) == datetime(2026, 1, 6, 12, 0, tzinfo=UTC)  # server time -> UTC
    msg = [m for _, m in notifier.messages if m.startswith("CLOSED")][-1]
    assert msg.endswith("swap -12.60")


# API and CSV -------------------------------------------------------------------------------------------
def test_trades_api_csv_and_stats_show_swap_and_commission(orch):  # noqa: F811
    o = orch
    now = datetime.now(UTC)
    with o.db.session() as s:
        s.add(Trade(ticket=91, symbol="EURUSD", direction="buy", volume=0.1, entry_price=1.1, sl=1.09, tp=1.12,
                    initial_risk=100.0, source="auto", sl_history=[], opened_at=now - timedelta(hours=30),
                    closed_at=now - timedelta(hours=2), exit_price=1.12, profit=180.4, swap=-12.6, commission=-7.0,
                    r_multiple=1.804, exit_reason="tp"))
        s.add(Trade(ticket=92, symbol="EURUSD", direction="sell", volume=0.1, entry_price=1.1, sl=1.11, tp=1.08,
                    initial_risk=100.0, source="auto", sl_history=[], opened_at=now - timedelta(hours=5),
                    closed_at=now - timedelta(hours=1), exit_price=1.11, profit=-100.0, r_multiple=-1.0,
                    exit_reason="sl"))  # closed before swap was recorded: null
    with client_for(o) as c:
        tr = {t["ticket"]: t for t in c.get("/api/trades").json()["trades"]}
        assert (tr[91]["swap"], tr[91]["commission"]) == (-12.6, -7.0)
        assert tr[92]["swap"] is None and tr[92]["commission"] is None
        body = c.get("/api/trades", params={"format": "csv"}).text
        rows = {r["ticket"]: r for r in csv.DictReader(io.StringIO(body))}
        assert (rows["91"]["swap"], rows["91"]["commission"]) == ("-12.6", "-7.0")
        assert rows["92"]["swap"] == "" and rows["92"]["commission"] == ""
        st = c.get("/api/stats", params={"period": "all"}).json()
        assert (st["swap"], st["commission"], st["net_profit"]) == (-12.6, -7.0, 80.4)
        assert all("swap" in r and "commission" in r for r in st["by_direction"])
    txt = pnl_text(o.db, "all")
    assert "swap -12.60, commission -7.00" in txt


def test_pnl_text_leaves_out_zero_costs(tmp_path):
    db = Database(tmp_path / "p.db")
    now = datetime.now(UTC)
    with db.session() as s:
        s.add(Trade(ticket=1, symbol="XAUUSD", direction="buy", volume=0.1, entry_price=1, sl=0.5, tp=2,
                    initial_risk=10, source="auto", sl_history=[], closed_at=now, profit=5.0, swap=0.0,
                    commission=0.0, r_multiple=0.5))
    assert "swap" not in pnl_text(db, "all") and "commission" not in pnl_text(db, "all")


# Monthly report ----------------------------------------------------------------------------------------
def _trade(ticket, closed, profit, r, swap=None, commission=None):
    return Trade(ticket=ticket, symbol="XAUUSD", direction="buy", volume=0.1, entry_price=4000.0, sl=3990.0,
                 tp=4020.0, initial_risk=100.0, source="auto", sl_history=[], opened_at=closed - timedelta(hours=3),
                 closed_at=closed, exit_price=4010.0, profit=profit, r_multiple=r, exit_reason="tp", swap=swap,
                 commission=commission)


def _sig(created, outcome, reason):
    return Signal(created_at=created, symbol="XAUUSD", timeframe="M15", direction="buy", entry=4000.0, sl=3990.0,
                  tp=4020.0, rule_score=1.0, reasons=[], snapshot={}, outcome=outcome, outcome_reason=reason)


@pytest.fixture
def report_db(tmp_path):
    db = Database(tmp_path / "r.db")
    d = datetime
    with db.session() as s:
        # October 2026 in server time (UTC+3 all month): 30 Sep 21:00Z to 31 Oct 21:00Z.
        s.add(_trade(1, d(2026, 9, 30, 22, 0, tzinfo=UTC), 50.0, 0.5))  # 1 Oct 01:00 server: October
        s.add(_trade(2, d(2026, 10, 5, 12, 0, tzinfo=UTC), 300.0, 1.5, swap=-10.0, commission=-2.0))
        s.add(_trade(3, d(2026, 10, 20, 12, 0, tzinfo=UTC), -100.0, -1.0))
        s.add(_trade(4, d(2026, 10, 31, 23, 0, tzinfo=UTC), 999.0, 9.9))  # 1 Nov 02:00 server: November
        s.add(_trade(5, d(2026, 9, 30, 20, 0, tzinfo=UTC), -999.0, -9.9))  # 30 Sep 23:00 server: September
        for at, eq in ((d(2026, 10, 1, tzinfo=UTC), 10000.0), (d(2026, 10, 6, tzinfo=UTC), 10300.0),
                       (d(2026, 10, 21, tzinfo=UTC), 10000.0), (d(2026, 10, 30, tzinfo=UTC), 10250.0),
                       (d(2026, 11, 5, tzinfo=UTC), 5000.0)):
            s.add(EquitySnapshot(created_at=at, balance=eq, equity=eq))
        oct10 = d(2026, 10, 10, tzinfo=UTC)
        s.add(_sig(oct10, "traded", "order filled #1"))
        s.add(_sig(oct10, "skipped", "limit: daily loss 1.23% hit the 3.0% limit"))
        s.add(_sig(oct10, "skipped", "limit: daily loss 2.50% hit the 3.0% limit"))
        s.add(_sig(oct10, "skipped", "spread 0.80 above 0.60; price not in the Fibonacci zone"))
        s.add(_sig(oct10, "skipped", "Jev skip: Jev decision: skip. Jev: skip (take 3%, take_half 10%, skip 87%)"))
        s.add(_sig(d(2026, 11, 2, tzinfo=UTC), "skipped", "November, not counted"))
        s.add(AiVerdict(created_at=oct10, kind="jev_gate", model="jev", response=RECORDED, ok=True, cost_usd=0.01))
        s.add(AiVerdict(created_at=oct10, kind="jev_gate", model="jev", response={}, ok=False, error="HTTP 503",
                        cost_usd=0.02))
        s.add(AiVerdict(created_at=oct10, kind="sentiment", model="llm", response={}, ok=True, cost_usd=0.5))
        s.add(AuditLog(created_at=d(2026, 10, 12, tzinfo=UTC), actor="system", action="kill_switch_on",
                       detail={"old": None, "new": {"on": True, "reason": "total drawdown 10% reached"}}))
        s.add(AuditLog(created_at=d(2026, 10, 9, tzinfo=UTC), actor="risk", action="pause",
                       detail={"new": {"on": True, "reason": "daily loss limit: daily loss 3.02% hit the 3.0% limit"}}))
        s.add(AuditLog(created_at=d(2026, 10, 9, tzinfo=UTC), actor="telegram:1", action="pause",
                       detail={"new": {"on": True, "reason": "Telegram /pause"}}))
    return db


def test_month_bounds_follow_server_time():
    # New York leaves summer time on 1 Nov, after the server midnight that starts November (31 Oct 21:00Z).
    assert month_bounds("2026-10") == (datetime(2026, 9, 30, 21, 0, tzinfo=UTC),
                                       datetime(2026, 10, 31, 21, 0, tzinfo=UTC))
    assert month_bounds("2026-12")[1] == datetime(2026, 12, 31, 22, 0, tzinfo=UTC)
    assert previous_month("2026-01") == "2025-12"
    with pytest.raises(ValueError):
        month_bounds("2026-13")


def test_skip_reason_grouping():
    assert skip_reason_key("limit: daily loss 1.23% hit the 3.0% limit") == ["limit: daily loss #% hit the #% limit"]
    assert skip_reason_key("a; b 2") == ["a", "b #"]
    assert skip_reason_key("Jev skip: Jev decision: skip. Jev: skip (take 3%)") == ["Jev skip: Jev decision: skip"]
    assert skip_reason_key(None) == ["unknown"]


def test_monthly_report_numbers(report_db):
    s, _ = load_settings()
    r = monthly_report(report_db, s, "2026-10", now_utc=datetime(2026, 11, 14, tzinfo=UTC))
    assert r["complete"] and r["from"] == "2026-09-30T21:00:00Z" and r["to"] == "2026-10-31T21:00:00Z"
    assert (r["trades"], r["wins"], r["losses"]) == (3, 2, 1)
    assert r["win_rate"] == round(2 / 3, 4) and r["net_profit"] == 250.0
    assert (r["gross_profit"], r["gross_loss"], r["profit_factor"]) == (350.0, -100.0, 3.5)
    assert r["expectancy_r"] == round((0.5 + 1.5 - 1.0) / 3, 3)
    assert (r["swap"], r["commission"]) == (-10.0, -2.0)
    assert r["best_trade"]["ticket"] == 2 and r["worst_trade"]["ticket"] == 3
    assert r["max_drawdown_pct"] == round(300 / 10300 * 100, 3)
    assert (r["start_equity"], r["end_equity"], r["return_pct"]) == (10000.0, 10250.0, 2.5)
    sg = r["signals"]
    assert (sg["evaluated"], sg["traded"], sg["skipped"]) == (5, 1, 4)
    assert sg["skip_reasons"][0] == {"reason": "limit: daily loss #% hit the #% limit", "count": 2}
    assert {x["reason"] for x in sg["skip_reasons"]} == {
        "limit: daily loss #% hit the #% limit", "spread # above #", "price not in the Fibonacci zone",
        "Jev skip: Jev decision: skip"}
    action = apply_policy(_parse(RECORDED, 0.0), s.ai.confidence).action
    assert r["jev"]["calls"] == 2 and r["jev"]["errors"] == 1 and r["jev"][action] == 1
    assert r["ai"]["cost_usd"] == 0.53 and r["ai"]["calls"] == 3
    assert r["ai"]["budget_usd"] == s.ai.monthly_budget_usd
    assert [(e["kind"], e["actor"]) for e in r["events"]] == [("daily_limit", "risk"), ("kill_switch", "system")]
    text = monthly_report_text(r)
    assert "Monthly report 2026-10" in text and "+250.00" in text and "swap -10.00, commission -2.00" in text
    assert "kill switch ON" in text and "daily loss limit" in text and "(month to date)" not in text


def test_monthly_report_empty_month_and_month_to_date(report_db):
    s, _ = load_settings()
    r = monthly_report(report_db, s, "2026-08", now_utc=datetime(2026, 11, 14, tzinfo=UTC))
    assert r["trades"] == 0 and r["win_rate"] is None and r["best_trade"] is None and r["max_drawdown_pct"] is None
    assert "No closed trades." in monthly_report_text(r)
    cur = monthly_report(report_db, s, "2026-11", now_utc=datetime(2026, 11, 14, tzinfo=UTC))
    assert cur["complete"] is False and cur["trades"] == 1 and cur["to"] == "2026-11-14T00:00:00Z"
    assert "(month to date)" in monthly_report_text(cur)


def test_monthly_report_endpoint(orch):  # noqa: F811
    o = orch
    with o.db.session() as s:
        s.add(_trade(7, datetime(2026, 10, 5, tzinfo=UTC), 120.0, 1.2, swap=-4.6, commission=0.0))
    with client_for(o) as c:
        r = c.get("/api/report/monthly", params={"month": "2026-10"})
        assert r.status_code == 200 and r.headers["cache-control"] == "no-store"
        d = r.json()
        assert d["month"] == "2026-10" and d["trades"] == 1 and d["swap"] == -4.6 and d["best_trade"]["ticket"] == 7
        assert {"signals", "jev", "ai", "events", "max_drawdown_pct", "expectancy_r"} <= set(d)
        assert c.get("/api/report/monthly").json()["complete"] is False  # current month by default
        bad = c.get("/api/report/monthly", params={"month": "2026-1"})
        assert bad.status_code == 422 and bad.json()["error"] == "validation_error"


# Once-per-month automatic send ---------------------------------------------------------------------------
def test_monthly_due_only_on_the_first_and_once():
    first = datetime(2026, 11, 1, 22, 0, tzinfo=IST)
    assert monthly_due(first, None) == "2026-10"
    assert monthly_due(first, "2026-09") == "2026-10"
    assert monthly_due(first, "2026-10") is None
    assert monthly_due(datetime(2026, 11, 2, 22, 0, tzinfo=IST), None) is None
    assert monthly_due(datetime(2027, 1, 1, 22, 0, tzinfo=IST), "2026-11") == "2026-12"


def test_send_monthly_if_due_survives_restarts(report_db, tmp_path):
    s, _ = load_settings()
    sent: list[str] = []

    async def send(text):
        sent.append(text)

    first = datetime(2026, 11, 1, 22, 0, tzinfo=IST)
    assert asyncio.run(send_monthly_if_due(report_db, s, first, send)) == "2026-10"
    assert len(sent) == 1 and "Monthly report 2026-10" in sent[0]
    assert last_sent_month(report_db) == "2026-10"
    assert asyncio.run(send_monthly_if_due(report_db, s, first + timedelta(minutes=1), send)) is None
    # A restart (new Database on the same file) still sees the marker.
    again = Database(tmp_path / "r.db")
    assert asyncio.run(send_monthly_if_due(again, s, first, send)) is None
    assert len(sent) == 1
    with again.session() as ses:
        assert ses.get(StateKV, SENT_KEY).value["month"] == "2026-10"
    # Next month it sends again, once.
    assert asyncio.run(send_monthly_if_due(again, s, datetime(2026, 12, 1, 22, 0, tzinfo=IST), send)) == "2026-11"
    assert len(sent) == 2


# /buy by lots --------------------------------------------------------------------------------------------
@pytest.mark.parametrize("args,expected", [
    ([], ("XAUUSD", 1.0, None)),
    (["0.5"], ("XAUUSD", 0.5, None)),
    (["XAUUSD", "0.5"], ("XAUUSD", 0.5, None)),
    (["0.05", "lots"], ("XAUUSD", None, 0.05)),
    (["XAUUSD", "0.05", "lots"], ("XAUUSD", None, 0.05)),
    (["0.1lot"], ("XAUUSD", None, 0.1)),
    (["0.1LOTS"], ("XAUUSD", None, 0.1)),
    (["eurusd", "0.2", "lot"], ("EURUSD", None, 0.2)),
    (["xauusd", "1lot"], ("XAUUSD", None, 1.0)),
])
def test_parse_manual_trade_args(args, expected):
    assert parse_manual_trade_args(args, "XAUUSD", 1.0) == expected


@pytest.mark.parametrize("args", [["lots"], ["0.05", "lots", "extra"], ["0.05", "oz"], ["0lots"], ["lot", "0.1"],
                                  ["XAUUSD", "x"], ["0.5", "0.5"]])
def test_parse_manual_trade_args_rejects(args):
    with pytest.raises(ValueError):
        parse_manual_trade_args(args, "XAUUSD", 1.0)


def test_old_parse_manual_args_still_risk_only():
    assert parse_manual_args(["0.5"], "XAUUSD", 1.0) == ("XAUUSD", 0.5)
    with pytest.raises(ValueError):
        parse_manual_args(["0.05", "lots"], "XAUUSD", 1.0)


def test_manual_lots_preview_and_over_budget_refusal(orch):  # noqa: F811
    o = orch

    async def go():
        ok = await o.control.request("manual_trade", "telegram:1", symbol="EURUSD", direction="buy", risk_pct=None,
                                     lots=0.05)
        too_big = await o.control.request("manual_trade", "telegram:1", symbol="EURUSD", direction="buy",
                                          risk_pct=None, lots=90.0)
        return ok, too_big

    ok, too_big = asyncio.run(go())
    assert ok.code == "confirm_required" and ok.data["details"]["lots"] == 0.05
    assert ok.data["details"]["risk_pct"] <= o.s.risk.risk_per_trade_pct
    assert not too_big.ok and too_big.code == "blocked"
    assert "above the" in too_big.message and "open-risk budget" in too_big.message
    assert o.gw.sent == []  # nothing was sent: a preview only
