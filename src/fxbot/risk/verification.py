"""Risk verification of a single candidate signal (PLAN Phase 3, SoW 4.1 item 4).

Checks, all hard (any failure means skip):
  * spread within limit: a fraction of ATR (gold spreads scale with volatility) and an absolute price ceiling
    (plus the legacy fixed-points limit when it is set)
  * stop distance respects the broker's stops level and the optional minimum stop in price
  * reward:risk at least the minimum
  * room to the nearest strong opposing S/R level of at least ``min_room_r`` R
  * no opposing trend line in the path within ``min_room_r`` R, and the aligned line not broken
  * not inside a news blackout window
  * enough free margin after the trade (result computed by the executor and passed in)
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field

from fxbot.config import RiskCfg
from fxbot.mt5.market_data import SymbolSpec
from fxbot.strategy.signal import CandidateSignal

# Returns (blocked, description) for a symbol at the current time.
NewsBlocker = Callable[[str], tuple[bool, str | None]]


@dataclass
class Verification:
    passed: bool
    failures: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class MarginCheck:
    ok: bool
    reason: str
    required: float = 0.0  # margin the new trade needs, account currency
    free_after_pct: float = 100.0  # free margin left after the trade, % of equity


def check_free_margin(equity: float, margin_free: float, required: float, min_free_pct: float) -> MarginCheck:
    """Refuse a trade that would leave less than ``min_free_pct`` % of equity as free margin."""
    after = margin_free - required
    pct = after / equity * 100 if equity > 0 else 0.0
    if pct < min_free_pct:
        return MarginCheck(False, f"free margin after the trade {after:,.0f} ({pct:.1f}% of equity) below "
                                  f"{min_free_pct:g}% (needs {required:,.0f} margin)", required, pct)
    return MarginCheck(True, f"margin {required:,.0f}, free after {pct:.1f}%", required, pct)


def spread_failure(spread_price: float, atr: float, cfg: RiskCfg, point: float | None = None) -> str | None:
    """Reason the spread is too wide, or None. ``spread_price`` is ask - bid in price units."""
    if cfg.max_spread_atr is not None and atr > 0 and spread_price > cfg.max_spread_atr * atr:
        return f"spread {spread_price:.5g} is {spread_price / atr:.2f} ATR, above {cfg.max_spread_atr} ATR"
    if cfg.max_spread_price is not None and spread_price > cfg.max_spread_price:
        return f"spread {spread_price:.5g} above the {cfg.max_spread_price} price ceiling"
    if cfg.max_spread_points is not None and point:
        pts = spread_price / point
        if pts > cfg.max_spread_points + 1e-9:
            return f"spread {pts:.0f} pts above {cfg.max_spread_points}"
    return None


def verify(
    sig: CandidateSignal,
    spec: SymbolSpec,
    cfg: RiskCfg,
    spread_points: float,
    news_blocker: NewsBlocker | None = None,
    min_room_r: float = 1.0,
    min_sl_price: float | None = None,
    margin: MarginCheck | None = None,
) -> Verification:
    v = Verification(passed=True)
    s = sig.sign
    risk = sig.risk_distance

    bad_spread = spread_failure(spread_points * spec.point, sig.atr, cfg, spec.point)
    if bad_spread:
        v.failures.append(bad_spread)

    min_stop = spec.stops_level * spec.point
    if risk <= 0 or risk < min_stop or sig.reward_distance < min_stop:
        v.failures.append(f"SL/TP closer than the broker stops level ({spec.stops_level} pts)")
    if min_sl_price and 0 < risk < min_sl_price:
        v.failures.append(f"stop distance {risk:.5g} below the {min_sl_price} minimum in price")

    if sig.reward_risk < cfg.min_reward_risk - 1e-6:  # a target of exactly the minimum (1.5R) passes despite rounding
        v.failures.append(f"reward:risk {sig.reward_risk:.2f} below {cfg.min_reward_risk}")

    sr = sig.context.get("opposing_sr")
    if sr is not None and risk > 0:
        room = (sr - sig.entry) * s / risk
        if 0 <= room < min_room_r:
            v.failures.append(f"opposing S/R {sr:.5f} only {room:.2f}R away")
        else:
            v.notes.append(f"room to opposing S/R {room:.2f}R")

    opp_line = sig.context.get("resistance_line" if s == 1 else "support_line")
    if opp_line is not None and risk > 0:
        room = (opp_line - sig.entry) * s / risk
        if 0 <= room < min_room_r:
            v.failures.append(f"opposing trend line {opp_line:.5f} only {room:.2f}R away")
    own_line = sig.context.get("support_line" if s == 1 else "resistance_line")
    if own_line is not None:
        if (sig.entry - own_line) * s < 0:
            v.failures.append(f"price is through the {'support' if s == 1 else 'resistance'} trend line")
        else:
            v.notes.append("trend line supports the trade")

    if news_blocker is not None:
        blocked, desc = news_blocker(sig.symbol)
        if blocked:
            v.failures.append(f"news blackout: {desc}")

    if margin is not None:
        if margin.ok:
            v.notes.append(margin.reason)
        else:
            v.failures.append(f"margin: {margin.reason}")

    v.passed = not v.failures
    return v
