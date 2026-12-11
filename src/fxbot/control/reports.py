"""Monthly report (PLAN G9): built once here, shown by Telegram (``/report month``, auto-sent on the 1st) and the
dashboard (``GET /api/report/monthly``).

A month is a calendar month in broker server time, the same convention as ``/pnl`` (``reads.period_start``):
``2026-11`` runs from server 2026-11-01 00:00 to server 2026-12-01 00:00, converted to UTC. The result is plain
JSON (times as ISO 8601 UTC with ``Z``), so the web API returns it as is and Telegram formats it.

Money: ``net_profit`` is the sum of ``Trade.profit``, which is net of swap and commission; ``swap`` and
``commission`` are the cost parts already inside it (trades closed before they were recorded count 0 there).
"""

from __future__ import annotations

import re
from collections import Counter
from datetime import UTC, datetime

import pandas as pd
from sqlalchemy import select

from fxbot.ai.jev import _parse as parse_jev
from fxbot.ai.jev_gate import apply_policy
from fxbot.backtest.metrics import drawdown_stats  # same formula as the backtest reports and /api/stats
from fxbot.config import Settings
from fxbot.storage.db import Database
from fxbot.storage.models import AiVerdict, AuditLog, EquitySnapshot, Signal, StateKV, Trade
from fxbot.timeutil import server_to_utc, utc_to_server

MONTH_RE = re.compile(r"^(\d{4})-(0[1-9]|1[0-2])$")
SENT_KEY = "monthly_report_sent"  # StateKV: {"month": "YYYY-MM", "at": ISO} of the last automatic send
TOP_SKIP_REASONS = 5
OUTCOMES = ("traded", "skipped", "paper", "pending", "failed")
_NUMBER = re.compile(r"[-+]?\d[\d,]*(?:\.\d+)?")


# Months -----------------------------------------------------------------------------------------------
def parse_month(month: str) -> tuple[int, int]:
    """``"2026-11"`` -> (2026, 11). Raises ValueError on anything else."""
    m = MONTH_RE.match((month or "").strip())
    if not m:
        raise ValueError(f"month must look like YYYY-MM, got {month!r}")
    return int(m.group(1)), int(m.group(2))


def month_of(now_utc: datetime) -> str:
    """The server-time calendar month that ``now_utc`` falls in."""
    return f"{utc_to_server(now_utc):%Y-%m}"


def previous_month(month: str) -> str:
    y, m = parse_month(month)
    return f"{y - 1}-12" if m == 1 else f"{y}-{m - 1:02d}"


def next_month(month: str) -> str:
    y, m = parse_month(month)
    return f"{y + 1}-01" if m == 12 else f"{y}-{m + 1:02d}"


def month_bounds(month: str) -> tuple[datetime, datetime]:
    """[start, end) of a server-time calendar month, in real UTC."""
    y, m = parse_month(month)
    ny, nm = parse_month(next_month(month))
    return (server_to_utc(datetime(y, m, 1, tzinfo=UTC)), server_to_utc(datetime(ny, nm, 1, tzinfo=UTC)))


# Automatic send: at most once per month ---------------------------------------------------------------
def monthly_due(local_now: datetime, last_sent: str | None) -> str | None:
    """Month to auto-send at the daily report time, or None. Only on the 1st (in the report timezone), for the
    month that just ended, and only if that month was not sent already (``last_sent`` from ``SENT_KEY``)."""
    if local_now.day != 1:
        return None
    # Report time (22:00 IST by default) on the 1st is well after server midnight, so the previous server
    # month is complete. The month is named from the local date, which matches the server month at that time.
    month = previous_month(f"{local_now:%Y-%m}")
    return None if last_sent == month else month


def last_sent_month(db: Database) -> str | None:
    with db.session() as s:
        row = s.get(StateKV, SENT_KEY)
        return (row.value or {}).get("month") if row else None


def mark_sent(db: Database, month: str, now_utc: datetime | None = None) -> None:
    value = {"month": month, "at": (now_utc or datetime.now(UTC)).isoformat()}
    with db.session() as s:
        row = s.get(StateKV, SENT_KEY)
        if row is None:
            s.add(StateKV(key=SENT_KEY, value=value))
        else:
            row.value = value


# Report -----------------------------------------------------------------------------------------------
def _iso(dt: datetime | None) -> str | None:
    if dt is None:
        return None
    dt = dt if dt.tzinfo else dt.replace(tzinfo=UTC)  # SQLite drops tzinfo: stored values are UTC
    return dt.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def skip_reason_key(reason: str | None) -> list[str]:
    """Group skip reasons: numbers become ``#`` and a list of verification failures counts once per failure.
    ``"Jev skip: Jev decision: skip. Jev: skip (take 3%, ...)"`` -> ``"Jev skip: Jev decision: skip"``."""
    text = (reason or "").strip() or "unknown"
    if text.startswith("Jev skip:"):
        text = text.split(". ", 1)[0]
    elif text.startswith("AI unavailable"):
        text = "AI unavailable"
    parts = [p.strip() for p in text.split("; ") if p.strip()] or ["unknown"]
    return [_NUMBER.sub("#", p)[:120] for p in parts]


def _trade_row(t: Trade) -> dict:
    return {"ticket": t.ticket, "symbol": t.symbol, "side": t.direction, "volume": t.volume,
            "profit": round(t.profit or 0.0, 2), "r_multiple": t.r_multiple, "closed_at": _iso(t.closed_at),
            "exit_reason": t.exit_reason}


def _jev_action(row: AiVerdict, s: Settings) -> str:
    if not row.ok:
        return "error"
    try:
        return apply_policy(parse_jev(row.response or {}, 0.0), s.ai.confidence).action
    except Exception:  # an odd or older stored response
        return "unknown"


def _events(rows: list[AuditLog]) -> list[dict]:
    """Kill switch on / off and daily-loss-limit pauses, oldest first."""
    out = []
    for r in rows:
        new = (r.detail or {}).get("new") or {}
        reason = new.get("reason")
        if r.action == "kill_switch_on":
            kind = "kill_switch"
        elif r.action == "kill_switch_off":
            kind = "kill_switch_reset"
        elif r.action == "pause" and str(reason or "").startswith("daily loss"):
            kind = "daily_limit"
        else:
            continue
        out.append({"time": _iso(r.created_at), "kind": kind, "actor": r.actor, "reason": reason})
    return out


def monthly_report(db: Database, s: Settings, month: str, now_utc: datetime | None = None) -> dict:
    """Everything the monthly report shows, for one server-time calendar month (``YYYY-MM``)."""
    now_utc = now_utc or datetime.now(UTC)
    start, end = month_bounds(month)
    to = min(end, now_utc)
    with db.session() as ses:
        trades = ses.scalars(select(Trade).where(Trade.closed_at.is_not(None), Trade.closed_at >= start,
                                                 Trade.closed_at < end).order_by(Trade.closed_at)).all()
        equity = ses.scalars(select(EquitySnapshot).where(EquitySnapshot.created_at >= start,
                                                          EquitySnapshot.created_at < end)
                             .order_by(EquitySnapshot.created_at)).all()
        signals = ses.execute(select(Signal.outcome, Signal.outcome_reason)
                              .where(Signal.created_at >= start, Signal.created_at < end)).all()
        verdicts = ses.scalars(select(AiVerdict).where(AiVerdict.created_at >= start,
                                                       AiVerdict.created_at < end)).all()
        audit_rows = ses.scalars(select(AuditLog).where(
            AuditLog.created_at >= start, AuditLog.created_at < end,
            AuditLog.action.in_(("kill_switch_on", "kill_switch_off", "pause"))).order_by(AuditLog.created_at)).all()

        rows = [_trade_row(t) for t in trades]
        swap = sum(t.swap or 0.0 for t in trades)
        commission = sum(t.commission or 0.0 for t in trades)
        eq = [float(e.equity) for e in equity]
        jev = Counter(_jev_action(v, s) for v in verdicts if v.kind == "jev_gate")
        ai_cost = sum(v.cost_usd or 0.0 for v in verdicts)
        ai_calls = len(verdicts)
        events = _events(audit_rows)

    profits = [r["profit"] for r in rows]
    wins = [p for p in profits if p > 0]
    losses = [p for p in profits if p <= 0]
    gp, gl = sum(wins), sum(losses)
    rs = [r["r_multiple"] for r in rows if r["r_multiple"] is not None]
    net = round(gp + gl, 2)
    start_eq = eq[0] if eq else None

    outcomes = Counter(o for o, _ in signals)
    skip_reasons = Counter(k for o, why in signals if o == "skipped" for k in skip_reason_key(why))
    budget = s.ai.monthly_budget_usd or None
    return {
        "month": month, "from": _iso(start), "to": _iso(to), "complete": end <= now_utc,
        "generated_at": _iso(now_utc),
        "trades": len(rows), "wins": len(wins), "losses": len(losses),
        "win_rate": round(len(wins) / len(rows), 4) if rows else None,
        "net_profit": net, "gross_profit": round(gp, 2), "gross_loss": round(gl, 2),
        "swap": round(swap, 2), "commission": round(commission, 2),
        "profit_factor": round(gp / -gl, 3) if gl < 0 else None,
        "profit_factor_infinite": bool(rows and gl == 0 and gp > 0),
        "expectancy_r": round(sum(rs) / len(rs), 3) if rs else None,
        "best_trade": max(rows, key=lambda r: r["profit"]) if rows else None,
        "worst_trade": min(rows, key=lambda r: r["profit"]) if rows else None,
        "max_drawdown_pct": round(float(drawdown_stats(pd.Series(eq, dtype=float))["max_drawdown_pct"]), 3)
        if eq else None,
        "start_equity": start_eq, "end_equity": eq[-1] if eq else None,
        "return_pct": round(net / start_eq * 100, 3) if rows and start_eq else None,
        "signals": {
            "evaluated": len(signals), **{o: outcomes.get(o, 0) for o in OUTCOMES},
            "skip_reasons": [{"reason": k, "count": n} for k, n in skip_reasons.most_common(TOP_SKIP_REASONS)],
        },
        "jev": {"calls": sum(jev.values()), "full": jev.get("full", 0), "half": jev.get("half", 0),
                "skip": jev.get("skip", 0), "errors": jev.get("error", 0)},
        "ai": {"cost_usd": round(ai_cost, 4), "calls": ai_calls, "budget_usd": budget,
               "pct_of_budget": round(ai_cost / budget * 100, 2) if budget else None},
        "events": events,
    }
