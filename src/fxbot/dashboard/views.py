"""JSON shapes of the dashboard API (``web/API_CONTRACT.md`` section 4 and 5), built from the shared layer.

Pure functions over the status snapshot, bus events and database rows, so they are easy to test and the web
handlers in ``server.py`` stay thin. Times go out as ISO 8601 UTC with a ``Z`` and seconds precision.
"""

from __future__ import annotations

import html
import math
import re
from datetime import UTC, datetime, timedelta

import pandas as pd

from fxbot.ai.jev import _parse as parse_jev
from fxbot.ai.jev_gate import apply_policy
from fxbot.backtest.metrics import drawdown_stats  # same formula as the backtest reports
from fxbot.config import ConfidenceCfg, HardLimits, Settings
from fxbot.control.settings import SETTABLE, get_value
from fxbot.core.events import Event
from fxbot.news.calendar import news_currencies

# Settable values: label, group, step, unit, description (contract 5.11).
SETTING_META: dict[str, tuple[str, str, float | None, str | None, str]] = {
    "risk.risk_per_trade_pct": ("Risk per trade", "Risk", 0.05, "%", "Money risked per full-size trade, % of equity."),
    "risk.max_daily_loss_pct": ("Daily loss limit", "Risk", 0.1, "%",
                                "Pause until tomorrow when today's loss reaches this."),
    "risk.max_total_drawdown_pct": ("Total drawdown limit", "Risk", 0.5, "%",
                                    "Kill switch when the drawdown from the peak reaches this."),
    "risk.max_trades_per_day": ("Trades per day", "Risk", 1, None, "New trades allowed per day."),
    "risk.max_open_positions": ("Open positions (N)", "Risk", 1, None, "Gold positions open at once."),
    "risk.max_positions_per_symbol": ("Positions per symbol", "Risk", 1, None, "Positions on XAUUSD at once."),
    "risk.max_total_open_risk_pct": ("Total open risk cap", "Risk", 0.1, "%",
                                     "Sum of open risk across all positions, % of equity."),
    "risk.min_entry_spacing_atr": ("Entry spacing", "Risk", 0.1, "ATR",
                                   "A new entry must be at least this far from the last one."),
    "risk.max_spread_atr": ("Max spread", "Risk", 0.01, "ATR",
                            "Skip entries when the spread is wider than this fraction of ATR."),
    "risk.min_reward_risk": ("Min reward : risk", "Risk", 0.1, None, "Skip setups with a smaller target."),
    "risk.max_lots": ("Max lots per bot trade", "Risk", 0.01, "lots",
                      "No automatic trade is ever larger than this. Manual trades have their own limit."),
    "risk.max_bot_positions": ("Bot trades open at once", "Risk", 1, None,
                               "Adds to a winning trade up to this many. Trades placed by hand are not counted."),
    "risk.max_total_bot_lots": ("Total lots, bot trades", "Risk", 0.01, "lots",
                                "All open bot trades together never exceed this. Manual trades are not counted."),
    "strategy.min_rule_score": ("Min rule score", "Strategy", 0.05, None,
                                "Rule engine score needed for a candidate."),
    "ai.on_outage": ("When the AI is down", "AI", None, None,
                     "approval: send an approval card. skip: drop the signal."),
    "ai.max_risk_pct": ("Jev: max risk on strong setups", "AI", 0.5, "%",
                        "Jev may raise a strong setup's risk from the risk per trade up to this."),
    "ai.confidence.skip_below": ("Jev: skip below", "AI", 0.5, "/10", "Skip when Jev's confidence is below this."),
    "ai.confidence.half_size_below": ("Jev: half size below", "AI", 1, "/10",
                                      "Half size when Jev's confidence is below this."),
    "news.blackout.high_minutes_before": ("Blackout before news", "News", 5, "min",
                                          "No entries this long before a high-impact USD event."),
    "news.blackout.high_minutes_after": ("Blackout after news", "News", 5, "min", "No entries this long after it."),
    "news.sentiment.strong": ("Strong sentiment", "News", 0.05, None, "Score that blocks a trade against it."),
    "news.sentiment.moderate": ("Moderate sentiment", "News", 0.05, None, "Score that halves a trade against it."),
    "trade_management.breakeven_at_r": ("Breakeven at", "Trade management", 0.1, "R",
                                        "Move SL to entry at this profit."),
    "trade_management.max_trade_duration_hours": ("Max trade duration", "Trade management", 1, "h",
                                                  "Close trades older than this."),
    "trade_management.live_trail.start_profit": ("Trailing stop starts at", "Trade management", 1, "USD",
                                                 "Gold price move in profit that switches the live trailing stop on."),
    "trade_management.live_trail.gap_start": ("Trailing gap at the start", "Trade management", 0.5, "USD",
                                              "Distance behind price when the trailing stop starts."),
    "trade_management.live_trail.gap_end": ("Tightest trailing gap", "Trade management", 0.5, "USD",
                                            "The gap narrows to this as profit grows."),
    "trade_management.live_trail.gap_end_profit": ("Tightest gap reached at", "Trade management", 1, "USD",
                                                   "Profit at which the tightest gap is reached."),
    "trade_management.live_trail.target_r": ("Target while trailing", "Trade management", 0.1, "R",
                                             "The target of a bot trade moves out to this when trailing starts."),
    "trade_management.consolidation.bars": ("Flat price: bars", "Trade management", 1, "bars",
                                            "M15 bars price must stay flat before part of the profit is booked."),
    "trade_management.consolidation.max_range_atr": ("Flat price: range", "Trade management", 0.1, "ATR",
                                                     "The bars count as flat when their whole range is at most this."),
    "telegram.approval_timeout_minutes": ("Approval timeout", "Approvals", 1, "min",
                                          "Approval cards expire after this."),
}
# Settable key -> (hard_limits.yaml field, "ceiling" | "floor")
HARD_LIMIT_FIELDS: dict[str, tuple[str, str]] = {
    "risk.risk_per_trade_pct": ("risk_per_trade_pct_max", "ceiling"),
    "risk.max_daily_loss_pct": ("max_daily_loss_pct_max", "ceiling"),
    "risk.max_total_drawdown_pct": ("max_total_drawdown_pct_max", "ceiling"),
    "risk.max_trades_per_day": ("max_trades_per_day_max", "ceiling"),
    "risk.max_open_positions": ("max_open_positions_max", "ceiling"),
    "risk.max_positions_per_symbol": ("max_positions_per_symbol_max", "ceiling"),
    "risk.max_total_open_risk_pct": ("max_total_open_risk_pct_max", "ceiling"),
    "risk.max_spread_atr": ("max_spread_atr_max", "ceiling"),
    "risk.max_lots": ("max_lots_max", "ceiling"),
    "risk.max_total_bot_lots": ("max_total_bot_lots_max", "ceiling"),
    "ai.max_risk_pct": ("risk_per_trade_pct_max", "ceiling"),
    "risk.min_reward_risk": ("min_reward_risk_min", "floor"),
}
EXIT_REASONS = {"sl", "tp", "manual", "system", "stop_out", "breakeven", "trailing", "time_exit", "supertrend",
                "jev_close", "consolidation",
                "stop_all", "other"}
EXIT_ALIASES = {"time": "time_exit", "supertrend_flip": "supertrend", "flip": "supertrend"}
TRADE_FIELDS = ["id", "ticket", "symbol", "side", "volume", "open_price", "close_price", "sl", "tp", "opened_at",
                "closed_at", "duration_s", "profit", "swap", "commission", "r_multiple", "initial_risk", "exit_reason",
                "source", "session", "signal_id"]
_TG_TAG = re.compile(r"</?(?:b|strong|i|em|u|ins|s|strike|del|code|pre|a|span|tg-spoiler|blockquote)(?:\s[^>]*)?>",
                     re.IGNORECASE)


# Time helpers ----------------------------------------------------------------------------------------
def aware(dt: datetime | None) -> datetime | None:
    """SQLite drops tzinfo: stored values are UTC."""
    return None if dt is None else (dt if dt.tzinfo else dt.replace(tzinfo=UTC))


def iso(x) -> str | None:
    """``2026-11-13T09:15:00Z`` from a datetime (naive = UTC) or an ISO string; None stays None."""
    if x is None or x == "":
        return None
    if isinstance(x, str):
        try:
            x = datetime.fromisoformat(x.replace("Z", "+00:00"))
        except ValueError:
            return x
    if hasattr(x, "to_pydatetime"):
        x = x.to_pydatetime()
    return aware(x).astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_time(s: str | None, end: bool = False) -> datetime | None:
    """Full ISO time or a plain ``YYYY-MM-DD`` (00:00 UTC; with ``end`` the whole day, up to 23:59:59).
    Raises ValueError on a malformed value."""
    if s is None or not s.strip():
        return None
    s = s.strip()
    if len(s) == 10:
        d = datetime.strptime(s, "%Y-%m-%d").replace(tzinfo=UTC)
        return d + timedelta(days=1, seconds=-1) if end else d
    return aware(datetime.fromisoformat(s.replace("Z", "+00:00"))).astimezone(UTC)


def num(x, nd: int | None = None):
    """Finite float (rounded) or None."""
    if x is None:
        return None
    try:
        f = float(x)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(f):
        return None
    return round(f, nd) if nd is not None else f


def session_of(dt: datetime | None) -> str | None:
    if dt is None:
        return None
    h = aware(dt).astimezone(UTC).hour
    return "london" if 7 <= h < 13 else "new_york" if 13 <= h < 22 else "asia"


# Status, positions, approvals ------------------------------------------------------------------------
def blackout_window(ev_time: datetime, s: Settings) -> tuple[datetime, datetime]:
    b = s.news.blackout
    return ev_time - timedelta(minutes=b.high_minutes_before), ev_time + timedelta(minutes=b.high_minutes_after)


def status_json(snap, s: Settings) -> dict:
    """Contract 4.1 from ``StatusSnapshot.to_status()`` (times in Z format, next news with its blackout)."""
    d = snap.to_status()
    for k in ("updated_at", "sentiment_updated_at", "paused_until"):
        d[k] = iso(d.get(k))
    nxt = snap.next_news
    if nxt is not None:
        start, end = blackout_window(nxt.time, s)
        d["next_news"] = {"time": iso(nxt.time), "currency": nxt.currency, "impact": (nxt.impact or "").lower(),
                          "title": nxt.title, "minutes_to": nxt.minutes_to, "blackout_start": iso(start),
                          "blackout_end": iso(end)}
    for k in ("balance", "equity", "margin_free", "today_pnl"):
        d[k] = num(d.get(k), 2)
    d["today_pnl_pct"] = num(d.get("today_pnl_pct"), 3)
    d["heartbeat_age_s"] = num(d.get("heartbeat_age_s"), 1)
    d["currency"] = d.get("currency") or "USD"
    return d


def position_json(p: dict) -> dict:
    """Contract 4.2 from a ``PositionView`` dict (``snap.to_dict()["positions"]``)."""
    return {
        "ticket": p["ticket"], "symbol": p["symbol"], "side": p["side"], "volume": p["volume"],
        "open_price": p["open_price"], "current_price": p.get("current_price"), "sl": p.get("sl"),
        "tp": p.get("tp"), "profit": num(p.get("profit"), 2) or 0.0, "swap": num(p.get("swap"), 2) or 0.0,
        "r_multiple": num(p.get("r_multiple"), 3), "opened_at": iso(p.get("opened_at")),
        "age_s": num(p.get("age_s"), 0), "risk_pct": num(p.get("risk_pct"), 3) or 0.0,
        "initial_risk": num(p.get("initial_risk"), 2), "breakeven": bool(p.get("breakeven")),
        "source": p.get("source") or "auto", "signal_id": p.get("signal_id"),
    }


def approval_json(card: dict, timeout_minutes: float) -> dict:
    """Contract 4.3 from ``ApprovalCard.to_dict()`` plus ``signal_id``."""
    expires = card.get("expires_at")
    exp_dt = datetime.fromisoformat(expires) if isinstance(expires, str) else expires
    created = exp_dt - timedelta(minutes=timeout_minutes) if exp_dt else None
    return {
        "id": card["id"], "symbol": card.get("symbol"), "side": card.get("direction") or card.get("side"),
        "entry": num(card.get("entry")), "sl": num(card.get("sl")), "tp": num(card.get("tp")),
        "lots_full": num(card.get("lots_full")), "risk_full": num(card.get("risk_full"), 2),
        "reward_risk": num(card.get("reward_risk"), 2), "suggested_factor": num(card.get("suggested_factor")),
        "reasons": list(card.get("reasons") or []), "gate_summary": card.get("gate_summary") or "",
        "notes": [n for n in (card.get("notes") or []) if n], "signal_id": card.get("signal_id"),
        "created_at": iso(created), "expires_at": iso(exp_dt),
    }


def pending_json(d: dict) -> dict:
    """Contract 5.18 from ``core.pending.PendingView.build``."""
    return {"items": [{**i, "since": iso(i["since"]), "expires_at": iso(i["expires_at"])} for i in d["items"]],
            "blocked": d["blocked"], "errors": d["errors"], "updated_at": iso(d["updated_at"])}


# Events ------------------------------------------------------------------------------------------------
def plain_text(text: str) -> str:
    """Telegram HTML to plain text: known tags removed, entities unescaped."""
    return html.unescape(_TG_TAG.sub("", text or ""))


def contract_kind(ev: Event) -> str:
    k = ev.kind
    if k in ("trade_opened", "trade_closed", "trade_modified", "signal_skipped", "jump", "error"):
        return k
    if k.startswith("approval_"):
        return "approval"
    if k == "status_changed" or ev.data.get("origin") == "control":
        return "control"
    if ev.data.get("paper") or ev.data.get("signal_id") is not None:
        return "signal"
    if "news" in (ev.text or "").lower()[:40] or "calendar" in (ev.text or "").lower()[:40]:
        return "news"
    return "system"


def contract_level(level: str) -> str:
    return {"error": "critical", "critical": "critical", "warning": "warning"}.get(level, "info")


def event_json(ev: Event) -> dict:
    """Contract 4.4."""
    ticket = ev.data.get("ticket")
    sid = ev.data.get("signal_id")
    return {"id": ev.id, "time": iso(ev.time), "level": contract_level(ev.level), "kind": contract_kind(ev),
            "text": plain_text(ev.text), "ticket": ticket if isinstance(ticket, int) else None,
            "signal_id": sid if isinstance(sid, int) else None}


# Trades and stats --------------------------------------------------------------------------------------
def exit_reason(raw: str | None) -> str:
    r = (raw or "").lower()
    r = EXIT_ALIASES.get(r, r)
    return r if r in EXIT_REASONS else "other"


def trade_json(t) -> dict:
    """Contract 4.5 from a ``Trade`` row. ``profit`` is net (swap and commission already inside it); ``swap`` and
    ``commission`` are null for trades closed before they were recorded."""
    opened, closed = aware(t.opened_at), aware(t.closed_at)
    return {
        "id": t.id, "ticket": t.ticket, "symbol": t.symbol, "side": t.direction, "volume": t.volume,
        "open_price": t.entry_price, "close_price": t.exit_price, "sl": t.sl, "tp": t.tp,
        "opened_at": iso(opened), "closed_at": iso(closed),
        "duration_s": num((closed - opened).total_seconds(), 0) if opened and closed else None,
        "profit": num(t.profit, 2), "swap": num(getattr(t, "swap", None), 2),
        "commission": num(getattr(t, "commission", None), 2), "r_multiple": num(t.r_multiple, 3),
        "initial_risk": num(t.initial_risk, 2), "exit_reason": exit_reason(t.exit_reason),
        "source": t.source or "auto", "session": session_of(opened), "signal_id": t.signal_id,
    }


def _block(rows: list[dict]) -> dict:
    n = len(rows)
    wins = [r for r in rows if (r["profit"] or 0) > 0]
    losses = [r for r in rows if (r["profit"] or 0) <= 0]
    gp = sum(r["profit"] or 0 for r in wins)
    gl = sum(r["profit"] or 0 for r in losses)
    rs = [r["r_multiple"] for r in rows if r["r_multiple"] is not None]
    wr = [r["r_multiple"] for r in wins if r["r_multiple"] is not None]
    lr = [r["r_multiple"] for r in losses if r["r_multiple"] is not None]
    swap = sum(r.get("swap") or 0 for r in rows)
    commission = sum(r.get("commission") or 0 for r in rows)
    return {
        "trades": n, "wins": len(wins), "losses": len(losses), "win_rate": round(len(wins) / n, 4) if n else None,
        "net_profit": round(gp + gl, 2), "gross_profit": round(gp, 2), "gross_loss": round(gl, 2),
        "profit_factor": round(gp / -gl, 3) if gl < 0 else None,
        "profit_factor_infinite": bool(n and gl == 0 and gp > 0),
        "expectancy_r": round(sum(rs) / len(rs), 3) if rs else None,
        "avg_win_r": round(sum(wr) / len(wr), 3) if wr else None,
        "avg_loss_r": round(sum(lr) / len(lr), 3) if lr else None,
        "swap": round(swap, 2), "commission": round(commission, 2),
    }


def stats_json(trades: list[dict], equity: list[float], start_equity: float | None, period: str, frm: datetime,
               to: datetime, ai_cost: float) -> dict:
    """Contract 5.6. ``trades``: ``trade_json`` rows of the period; ``equity``: snapshot equities in order."""
    out = {"period": period, "from": iso(frm), "to": iso(to), **_block(trades)}
    run = best = 0
    for r in sorted(trades, key=lambda x: x["closed_at"] or ""):
        run = run + 1 if (r["profit"] or 0) <= 0 else 0
        best = max(best, run)
    mdd = None
    if len(equity) >= 1:
        mdd = round(float(drawdown_stats(pd.Series(equity, dtype=float))["max_drawdown_pct"]), 3)
    durs = [r["duration_s"] for r in trades if r["duration_s"] is not None]
    out.update(
        best_trade=max((r["profit"] for r in trades if r["profit"] is not None), default=None),
        worst_trade=min((r["profit"] for r in trades if r["profit"] is not None), default=None),
        avg_duration_s=round(sum(durs) / len(durs), 0) if durs else None,
        max_consecutive_losses=best if trades else None,
        max_drawdown_pct=mdd,
        return_pct=round(out["net_profit"] / start_equity * 100, 3) if trades and start_equity else None,
        ai_cost=round(ai_cost, 4),
    )
    for name, key in (("by_session", "session"), ("by_direction", "side"), ("by_exit_reason", "exit_reason")):
        groups: dict[str, list] = {}
        for r in trades:
            groups.setdefault(r[key] or "other", []).append(r)
        out[name] = [{"key": k, **_block(v)} for k, v in sorted(groups.items(), key=lambda kv: -len(kv[1]))]
    return out


def downsample(points: list[dict], max_points: int) -> list[dict]:
    """Even downsampling that keeps the first, the last and every ``day_start`` row."""
    if len(points) <= max_points:
        return points
    step = len(points) / max_points
    keep = {int(k * step) for k in range(max_points)} | {0, len(points) - 1}
    return [p for i, p in enumerate(points) if i in keep or p["kind"] == "day_start"]


# Signals -------------------------------------------------------------------------------------------------
def jev_json(row, cfg: ConfidenceCfg) -> dict | None:
    """Contract 5.8 ``jev`` from an ``AiVerdict`` row (kind ``jev_gate``)."""
    if row is None:
        return None
    base = {"decision": None, "action": None, "probs": {}, "confidence": None, "confidence10": None,
            "news_risk": None, "trend_aligned_p": None, "reason": None, "text": None, "ok": bool(row.ok),
            "error": row.error, "model": row.model, "latency_ms": row.latency_ms, "cost_usd": num(row.cost_usd, 5)}
    if not row.ok:
        base["text"] = f"AI unavailable ({(row.error or '')[:80]})"
        base["reason"] = "AI unavailable"
        return base
    try:
        v = apply_policy(parse_jev(row.response, 0.0), cfg)
    except Exception:  # an older or odd response: show what is stored
        return base
    from fxbot.core.pipeline import jev_text

    base.update(decision=v.decision, action=v.action, probs={k: round(p, 4) for k, p in v.decision_probs.items()},
                confidence=round(v.confidence10 / 10, 3), confidence10=v.confidence10, news_risk=v.news_risk,
                trend_aligned_p=num(v.trend_aligned_p, 4), reason=v.reason, text=jev_text(v))
    return base


def signal_json(row, verdict, ticket: int | None, approval_id: str | None, cfg: ConfidenceCfg,
                bar_time_utc: datetime | None) -> dict:
    snap = dict(row.snapshot or {})
    reward_risk = None
    if row.entry is not None and row.sl is not None and row.entry != row.sl:
        reward_risk = round(abs(row.tp - row.entry) / abs(row.entry - row.sl), 2)
    ver = snap.get("verification")
    if ver is None:  # rows from before the stage details were stored
        ver = {"passed": "jev" in snap or row.outcome in ("traded", "paper", "pending"), "failures": []}
    sent = snap.get("sentiment_detail")
    if sent is None and snap.get("sentiment"):
        sent = {"text": snap["sentiment"], "factor": snap.get("factor")}
    jev = jev_json(verdict, cfg)
    if jev is None and isinstance(snap.get("jev"), str) and "bypassed" in snap["jev"]:
        jev = None
    return {
        "id": row.id, "created_at": iso(row.created_at), "bar_time": iso(bar_time_utc), "symbol": row.symbol,
        "timeframe": row.timeframe, "direction": row.direction, "entry": row.entry, "sl": row.sl, "tp": row.tp,
        "reward_risk": reward_risk, "rule_score": row.rule_score, "reasons": list(row.reasons or []),
        "checks": snap.get("checks") or {}, "verification": ver, "sentiment": sent, "jev": jev,
        "outcome": row.outcome, "outcome_reason": row.outcome_reason, "factor": num(snap.get("factor")),
        "lots": num(snap.get("lots")), "risk_amount": num(snap.get("risk"), 2), "ticket": ticket,
        "approval_id": approval_id, "leg_id": snap.get("leg_id"),
    }


# Settings ------------------------------------------------------------------------------------------------
def _field_bounds(s: Settings, key: str) -> tuple[float | None, float | None]:
    """pydantic ``ge``/``gt`` and ``le``/``lt`` of a settable field."""
    *path, last = key.split(".")
    obj = s
    for part in path:
        obj = getattr(obj, part)
    info = type(obj).model_fields.get(last)
    lo = hi = None
    for m in getattr(info, "metadata", []) if info else []:
        for attr in ("ge", "gt"):
            if getattr(m, attr, None) is not None:
                lo = getattr(m, attr)
        for attr in ("le", "lt"):
            if getattr(m, attr, None) is not None:
                hi = getattr(m, attr)
    return lo, hi


def hard_limit(limits: HardLimits, key: str) -> tuple[float | None, float | None]:
    """(ceiling, floor) from ``hard_limits.yaml`` for a settable key."""
    f = HARD_LIMIT_FIELDS.get(key)
    if f is None:
        return None, None
    value = getattr(limits, f[0], None)
    return (value, None) if f[1] == "ceiling" else (None, value)


def settings_items(s: Settings, yaml_settings: Settings, limits: HardLimits, overridden: set[str]) -> list[dict]:
    out = []
    for key, typ in SETTABLE.items():
        label, group, step, unit, desc = SETTING_META.get(key, (key, "Other", None, None, ""))
        lo, hi = _field_bounds(s, key)
        ceiling, floor = hard_limit(limits, key)
        choices = None
        kind = {int: "int", float: "float"}.get(typ, "choice")
        if kind == "choice":
            *path, last = key.split(".")
            obj = get_value(s, ".".join(path)) if path else s
            ann = type(obj).model_fields[last].annotation
            choices = list(getattr(ann, "__args__", ())) or None
        out.append({"key": key, "label": label, "group": group, "type": kind, "value": get_value(s, key),
                    "default": get_value(yaml_settings, key), "min": lo, "max": hi, "ceiling": ceiling,
                    "floor": floor, "step": step, "unit": unit, "choices": choices, "overridden": key in overridden,
                    "description": desc})
    return out


def blocks_trading(ev_currency: str, ev_impact: str, ev_title: str, s: Settings, symbol: str) -> bool:
    """Does a calendar event create a blackout for the traded symbol (same rule as ``BlackoutCalendar``)?"""
    if ev_currency not in news_currencies(symbol, s.news):
        return False
    imp = (ev_impact or "").lower()
    if imp == "high":
        return True
    if imp == "medium" and s.news.blackout.medium:
        return True
    return imp != "holiday" and any(k.lower() in (ev_title or "").lower() for k in s.news.always_avoid)
