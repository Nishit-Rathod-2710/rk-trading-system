"""Telegram bot logic without Telegram: texts and argument parsing. Unit-tested directly.

Settings changes, manual-trade levels and the read helpers moved to ``fxbot.control`` (shared with the MT5 panel
and the dashboard); they are re-exported here so existing imports keep working.
"""

from __future__ import annotations

import re
from datetime import datetime

import MetaTrader5 as mt5

from fxbot.control.manual import ManualPlan, manual_levels
from fxbot.control.reads import heartbeat_age, latest_signals, period_start, pnl_stats
from fxbot.control.settings import (
    OVERRIDES_FILE,
    SETTABLE,
    SettingChange,
    _get,
    _set,
    apply_setting,
    e,
    load_overrides,
    prepare_setting,
    settings_text,
)
from fxbot.storage.db import Database

__all__ = [
    "OVERRIDES_FILE", "SETTABLE", "ManualPlan", "SettingChange", "_get", "_set", "apply_setting", "e",
    "costs_text", "heartbeat_age", "load_overrides", "manual_levels", "monthly_report_text", "parse_manual_args",
    "parse_manual_trade_args", "parse_testsignal_args", "period_start", "pnl_text", "position_line",
    "prepare_setting", "settings_text", "signals_text",
]


# Reports -------------------------------------------------------------------------
def pnl_text(db: Database, period: str, now_utc: datetime | None = None) -> str:
    st = pnl_stats(db, period, now_utc)
    if not st["trades"]:
        return f"<b>P/L {e(period)}</b>: no closed trades. AI cost ${st['ai_cost']:.4f}"
    sym = ", ".join(f"{k} {v:+,.0f}" for k, v in sorted(st["by_symbol"].items()))
    costs = costs_text(st.get("swap"), st.get("commission"))
    return (f"<b>P/L {e(period)}</b>: {st['pnl']:+,.2f} from {st['trades']} trades, win rate {st['win_rate']:.0%}, "
            f"avg {st['avg_r']:+.2f}R\n{e(sym)}\n" + (f"Included: {costs}\n" if costs else "")
            + f"AI cost ${st['ai_cost']:.4f}")


def costs_text(swap: float | None, commission: float | None) -> str:
    """``swap -12.60, commission -7.00``, leaving out a part that is 0 (empty string when both are)."""
    return ", ".join(f"{name} {v:+,.2f}" for name, v in (("swap", swap), ("commission", commission)) if v)


def _pf(r: dict) -> str:
    if r["profit_factor_infinite"]:
        return "no losses"
    return f"{r['profit_factor']:.2f}" if r["profit_factor"] is not None else "n/a"


def monthly_report_text(r: dict) -> str:
    """Telegram HTML for ``control.reports.monthly_report``."""
    head = f"<b>Monthly report {e(r['month'])}</b>" + ("" if r["complete"] else " (month to date)")
    lines = [head]
    if r["trades"]:
        costs = costs_text(r["swap"], r["commission"])
        lines += [
            f"<b>Net P/L</b> {r['net_profit']:+,.2f}" + (f" ({r['return_pct']:+.2f}%)" if r["return_pct"] is not None
                                                        else "") + (f", incl. {costs}" if costs else ""),
            f"Trades {r['trades']} ({r['wins']} won, {r['losses']} lost), win rate {r['win_rate']:.0%}, "
            f"profit factor {_pf(r)}, expectancy "
            + (f"{r['expectancy_r']:+.2f}R" if r["expectancy_r"] is not None else "n/a"),
            f"Best {r['best_trade']['profit']:+,.2f} (#{r['best_trade']['ticket']}), "
            f"worst {r['worst_trade']['profit']:+,.2f} (#{r['worst_trade']['ticket']})",
        ]
    else:
        lines.append("No closed trades.")
    if r["max_drawdown_pct"] is not None:
        lines.append(f"Max drawdown {r['max_drawdown_pct']:.2f}% (equity snapshots)")
    sg = r["signals"]
    lines.append(f"\n<b>Signals</b> {sg['evaluated']} evaluated: {sg['traded']} traded, {sg['skipped']} skipped, "
                 f"{sg['paper']} paper, {sg['failed']} failed")
    lines += [f"- {e(x['reason'])}: {x['count']}" for x in sg["skip_reasons"]]
    j = r["jev"]
    lines.append(f"<b>Jev</b> {j['calls']} verdicts: {j['full']} take, {j['half']} half, {j['skip']} skip, "
                 f"{j['errors']} errors")
    ai = r["ai"]
    budget = (f" of ${ai['budget_usd']:.2f} budget ({ai['pct_of_budget']:.0f}%)" if ai["budget_usd"] else "")
    lines.append(f"<b>AI cost</b> ${ai['cost_usd']:.4f}{budget}, {ai['calls']} calls")
    evs = r["events"]
    if evs:
        labels = {"kill_switch": "kill switch ON", "kill_switch_reset": "kill switch reset",
                  "daily_limit": "daily loss limit"}
        lines.append("<b>Limit events</b>")
        lines += [f"- {e(x['time'][:16].replace('T', ' '))} UTC {labels.get(x['kind'], x['kind'])}"
                  + (f": {e(x['reason'])}" if x["reason"] else "") for x in evs[:10]]
    else:
        lines.append("No kill switch or daily limit events.")
    return "\n".join(lines)


def signals_text(db: Database, n: int = 8) -> str:
    rows = latest_signals(db, n)
    if not rows:
        return "No signals yet."
    out = ["<b>Latest signals</b>"]
    for r in rows:
        out.append(f"{r['created_at']:%d %b %H:%M} {e(r['symbol'])} {e(r['direction'])} score {r['rule_score']}: "
                   f"<b>{e(r['outcome'])}</b> ({e(r['reason'][:90])})")
    return "\n".join(out)


def position_line(p) -> str:
    side = "BUY" if p.type == mt5.POSITION_TYPE_BUY else "SELL"
    return (f"#{p.ticket} {e(p.symbol)} {side} {p.volume} @ {p.price_open:.5g} SL {p.sl:.5g} TP {p.tp:.5g} "
            f"P/L {p.profit:+,.2f}")


# Command arguments -------------------------------------------------------------------
def _is_number(x: str) -> bool:
    try:
        float(x)
    except ValueError:
        return False
    return True


_LOTS = re.compile(r"^(\d+(?:\.\d+)?|\.\d+)\s*lots?$", re.IGNORECASE)
_LOT_WORDS = ("lot", "lots")


def parse_manual_trade_args(args: list[str], default_symbol: str,
                            default_risk: float) -> tuple[str, float | None, float | None]:
    """/buy and /sell arguments -> ``(symbol, risk_pct, lots)``; exactly one of risk_pct / lots is set.

    Risk form ``[SYMBOL] [risk%]``: ``/buy``, ``/buy 0.5``, ``/buy XAUUSD 0.5`` (risk defaults to
    ``default_risk``). Lots form ``[SYMBOL] N lots``: ``/buy 0.05 lots``, ``/buy XAUUSD 0.05 lots``,
    ``/sell 0.1lot`` ("lot" or "lots", with or without a space). Symbol defaults to XAUUSD.
    Raises ValueError on anything else."""
    a = [x.strip() for x in args if x.strip()]
    if a and a[0].lower() in _LOT_WORDS:
        raise ValueError("lots needs a number before it")
    if a and not _is_number(a[0]) and not _LOTS.match(a[0]):
        symbol, rest = a[0].upper(), a[1:]
    else:
        symbol, rest = default_symbol, a
    if len(rest) == 2 and _is_number(rest[0]) and rest[1].lower() in _LOT_WORDS:
        rest = [rest[0] + "lots"]
    if len(rest) == 1 and _LOTS.match(rest[0]):
        lots = float(_LOTS.match(rest[0]).group(1))
        if lots <= 0:
            raise ValueError("lots must be above 0")
        return symbol, None, lots
    if len(rest) > 1 or (rest and not _is_number(rest[0])):
        raise ValueError("bad arguments")
    return symbol, float(rest[0]) if rest else default_risk, None


def parse_manual_args(args: list[str], default_symbol: str, default_risk: float) -> tuple[str, float]:
    """Risk form only (``[SYMBOL] [risk%]``), kept for older callers. Raises ValueError on anything else."""
    symbol, risk_pct, lots = parse_manual_trade_args(args, default_symbol, default_risk)
    if lots is not None:
        raise ValueError("a lot size is not a risk %")
    return symbol, risk_pct


def parse_testsignal_args(args: list[str], default_symbol: str) -> tuple[str, str, bool] | None:
    """/testsignal ``[SYMBOL] buy|sell [noai]``; None when the arguments do not fit."""
    a = [x.lower() for x in args]
    if a and a[0] in ("buy", "sell"):
        a = [default_symbol.lower(), *a]
    if len(a) not in (2, 3) or a[1] not in ("buy", "sell") or a[2:] not in ([], ["noai"]):
        return None
    return a[0].upper(), a[1], a[2:] == ["noai"]


async def send_monthly_if_due(db: Database, s, local_now: datetime, send) -> str | None:
    """Automatic monthly report, called at the daily report time. On the 1st (report timezone) it sends the
    month that just ended, at most once per month: the month is stored in StateKV (``reports.SENT_KEY``) before
    the message is queued, so a restart or a second call never sends it again. ``send``: async (html_text).
    Returns the month sent, or None."""
    from fxbot.control.reports import last_sent_month, mark_sent, monthly_due, monthly_report

    month = monthly_due(local_now, last_sent_month(db))
    if month is None:
        return None
    text = monthly_report_text(monthly_report(db, s, month))
    mark_sent(db, month)
    await send(text)
    return month
