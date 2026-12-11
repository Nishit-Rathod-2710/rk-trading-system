"""Trade memory for Jev: how this account's past trades went, so it can learn the pattern before the next one.

Jev has no feedback channel (OpenRouter's Decisions API takes no outcomes), so "learning" means showing it its own
record with every decision. Only closed trades of the current MT5 account are used (``Trade.account_login``):
trades of earlier accounts are left out on purpose. Results are in R (profit / money risked at entry), so they
compare across lot sizes. Everything is pre-computed: Jev's documented weak spots include arithmetic.
"""

from __future__ import annotations

from collections import defaultdict
from datetime import UTC, datetime

from sqlalchemy import select

from fxbot.ai.snapshot import trading_session
from fxbot.config import MemoryCfg
from fxbot.storage.db import Database
from fxbot.storage.models import Signal, Trade


def _aware(dt: datetime) -> datetime:
    return dt if dt.tzinfo else dt.replace(tzinfo=UTC)


def _r(t: Trade) -> float:
    if t.r_multiple is not None:
        return float(t.r_multiple)
    return float(t.profit or 0.0) / t.initial_risk if t.initial_risk else 0.0


def group_stats(rs: list[float]) -> dict:
    """Count, win rate and average R of a list of trade results in R."""
    if not rs:
        return {"trades": 0}
    wins = [r for r in rs if r > 0]
    losses = [r for r in rs if r <= 0]
    gross_loss = -sum(losses)
    return {
        "trades": len(rs),
        "win_rate_pct": round(100 * len(wins) / len(rs)),
        "average_R": round(sum(rs) / len(rs), 2),
        "total_R": round(sum(rs), 2),
        "profit_factor": round(sum(wins) / gross_loss, 2) if gross_loss > 0 else None,
    }


def evidence(n: int) -> str:
    if n == 0:
        return "none: no closed trades on this account yet"
    if n < 10:
        return f"weak: only {n} closed trades, treat as a hint"
    if n < 30:
        return f"moderate: {n} closed trades"
    return f"good: {n} closed trades"


def streak(rs_newest_first: list[float]) -> str:
    if not rs_newest_first:
        return "none"
    win = rs_newest_first[0] > 0
    n = 0
    for r in rs_newest_first:
        if (r > 0) != win:
            break
        n += 1
    return f"{'W' if win else 'L'}{n}"


def summarize(rows: list[dict], direction: str | None = None, session: str | None = None, last_n: int = 8) -> dict:
    """``rows`` newest first, each {direction, session, r, exit, hours, jev, kind}. ``direction`` / ``session``
    describe the trade being decided, for the "same setup" group."""
    rs = [x["r"] for x in rows]
    out: dict = {"closed_trades": len(rows), "evidence": evidence(len(rows))}
    if not rows:
        return out
    out["overall"] = group_stats(rs)
    out["current_streak"] = streak(rs)
    by_dir: dict[str, list[float]] = defaultdict(list)
    by_sess: dict[str, list[float]] = defaultdict(list)
    by_exit: dict[str, list[float]] = defaultdict(list)
    by_jev: dict[str, list[float]] = defaultdict(list)
    by_strategy: dict[str, list[float]] = defaultdict(list)
    for x in rows:
        by_dir[x["direction"]].append(x["r"])
        by_sess[x["session"]].append(x["r"])
        by_exit[x["exit"] or "other"].append(x["r"])
        if x.get("jev"):
            by_jev[x["jev"]].append(x["r"])
        if x.get("kind"):
            by_strategy[x["kind"]].append(x["r"])
    out["by_direction"] = {k: group_stats(v) for k, v in by_dir.items()}
    out["by_session"] = {k: group_stats(v) for k, v in by_sess.items()}
    out["by_exit_reason"] = {k: {"trades": len(v), "average_R": round(sum(v) / len(v), 2)} for k, v in by_exit.items()}
    if by_jev:
        out["by_jev_decision"] = {k: group_stats(v) for k, v in by_jev.items()}
    if len(by_strategy) > 1:  # e.g. london vs the crossover experiment
        out["by_strategy"] = {k: group_stats(v) for k, v in by_strategy.items()}
    if direction is not None:
        same = [x["r"] for x in rows if x["direction"] == direction and (session is None or x["session"] == session)]
        label = f"{direction} trades" + (f" in the {session} session" if session else "")
        out["same_setup_as_now"] = {"what": label, **group_stats(same)}
    out["last_trades_newest_first"] = [
        {"direction": x["direction"], "session": x["session"], "result_R": round(x["r"], 2), "exit": x["exit"],
         "hours_held": x["hours"], **({"jev": x["jev"]} if x.get("jev") else {}),
         **({"kind": x["kind"]} if x.get("kind") else {})}
        for x in rows[:last_n]
    ]
    return out


def load_rows(db: Database, login: int | None, symbol: str, limit: int = 200) -> list[dict]:
    """This account's closed trades on ``symbol``, newest first, as plain rows for ``summarize``."""
    if login is None:
        return []
    with db.session() as s:
        trades = s.scalars(select(Trade).where(Trade.account_login == login, Trade.symbol == symbol,
                                               Trade.closed_at.is_not(None))
                           .order_by(Trade.closed_at.desc()).limit(limit)).all()
        sig_ids = [t.signal_id for t in trades if t.signal_id]
        snaps = {sid: snap or {} for sid, snap in
                 s.execute(select(Signal.id, Signal.snapshot).where(Signal.id.in_(sig_ids))).all()} if sig_ids else {}
        rows = []
        for t in trades:
            opened, closed = _aware(t.opened_at), _aware(t.closed_at)
            ctx = (snaps.get(t.signal_id) or {}).get("entry_context") or {}
            rows.append({
                "direction": t.direction,
                "session": ctx.get("session") or trading_session(opened),
                "r": _r(t),
                "exit": t.exit_reason,
                "hours": round((closed - opened).total_seconds() / 3600, 1),
                "jev": ctx.get("jev_decision"),
                "kind": t.strategy or ctx.get("kind") or (t.source if t.source != "auto" else None),
            })
    return rows


def trade_memory(db: Database, login: int | None, symbol: str, cfg: MemoryCfg, direction: str | None = None,
                 session: str | None = None) -> dict:
    """The ``past_trades`` block of Jev's state."""
    if not cfg.enabled:
        return {"closed_trades": 0, "evidence": "trade memory switched off"}
    return summarize(load_rows(db, login, symbol, cfg.lookback_trades), direction, session, cfg.last_n)
