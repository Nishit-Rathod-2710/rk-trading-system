"""Position sizing from risk % and stop distance.

lots = risk_amount / (SL distance in ticks * tick value per lot)

The result is always rounded *down* to the volume step, so actual risk never exceeds the
budget. If even the minimum lot would risk more than the budget, size is 0 (skip the trade).

With several gold positions open, the budget is also capped by what is left of the total open-risk cap
(``max_risk_pct``): a full 1% trade may become a 0.5% trade, or be skipped when not even the minimum lot fits.
"""

from __future__ import annotations

import math
from dataclasses import dataclass

from fxbot.mt5.market_data import SymbolSpec


@dataclass(frozen=True)
class SizeResult:
    lots: float
    risk_amount: float  # actual money at risk with ``lots``
    budget: float
    reason: str


def tick_value_at(spec: SymbolSpec, price: float, account_ccy: str = "USD") -> float:
    """Tick value per 1 lot in account currency, computed from price (for backtests).

    Live trading uses ``spec.tick_value`` from MT5, which the broker keeps current.
    Handles quote = account (EURUSD) and base = account (USDJPY). Crosses need a conversion
    rate and fall back to the spec value.
    """
    if spec.currency_profit == account_ccy:
        return spec.tick_size * spec.contract_size
    if spec.currency_base == account_ccy and price > 0:
        return spec.tick_size * spec.contract_size / price
    return spec.tick_value


def _floor_step(x: float, step: float) -> float:
    steps = math.floor(x / step + 1e-9)
    return round(steps * step, 8)


def risk_budget(equity: float, risk_pct: float, factor: float = 1.0,
                max_risk_pct: float | None = None) -> tuple[float, bool]:
    """Money to risk on the trade, and whether the open-risk cap (``max_risk_pct``) made it smaller."""
    pct = risk_pct * factor
    capped = max_risk_pct is not None and max_risk_pct < pct
    if capped:
        pct = max(0.0, max_risk_pct)
    return equity * pct / 100, capped


def lot_ceiling(equity: float, max_lots_per_1000: float | None, max_lots: float | None = None) -> float | None:
    """Most lots allowed by a per-1,000-of-equity cap and an absolute cap, whichever is lower (None = no cap)."""
    caps = [c for c in (None if max_lots_per_1000 is None else max(0.0, equity) / 1000 * max_lots_per_1000,
                        max_lots) if c is not None]
    return min(caps) if caps else None


def size_from_loss_per_lot(equity: float, risk_pct: float, loss_per_lot: float, spec: SymbolSpec,
                           factor: float = 1.0, max_risk_pct: float | None = None,
                           max_lots: float | None = None, min_lot_multiple: float = 1.0) -> SizeResult:
    """Lots so that the loss at SL (``loss_per_lot`` for 1.0 lot, from the broker) is within budget.
    Always rounds down; 0 if the minimum lot is too risky. ``max_lots`` is a hard lot ceiling (see
    ``lot_ceiling``); a trade it pushes below the minimum lot is skipped. ``min_lot_multiple`` (above 1) lets the
    minimum lot through when it risks at most that many times the budget, unless the open-risk budget is what
    limits the trade (then the cap stays strict). It never lets through more risk than ``max_risk_pct``."""
    budget, capped = risk_budget(equity, risk_pct, factor, max_risk_pct)
    if loss_per_lot <= 0:
        return SizeResult(0.0, 0.0, budget, "invalid loss per lot")
    lots = min(_floor_step(budget / loss_per_lot, spec.volume_step), spec.volume_max)
    lot_capped = max_lots is not None and lots > max_lots
    if lot_capped:
        lots = _floor_step(max_lots, spec.volume_step)
        if lots < spec.volume_min:
            return SizeResult(0.0, 0.0, budget, f"lot cap {max_lots:.2f} is below the min lot {spec.volume_min}")
    min_risk = spec.volume_min * loss_per_lot
    fits_cap = max_risk_pct is None or min_risk <= equity * max_risk_pct / 100 + 1e-9
    if lots < spec.volume_min and not capped and fits_cap and min_lot_multiple > 1 and \
            min_risk <= budget * min_lot_multiple:
        lots = spec.volume_min
        return SizeResult(lots, round(lots * loss_per_lot, 2), budget,
                          f"ok (min lot {spec.volume_min} risks {lots * loss_per_lot:.2f}, budget {budget:.2f})")
    if lots < spec.volume_min:
        if capped:
            return SizeResult(0.0, 0.0, budget, f"open-risk budget: only {max(0.0, max_risk_pct):.2f}% of equity "
                                                 f"left under the open-risk cap; min lot {spec.volume_min} would "
                                                 f"risk {spec.volume_min * loss_per_lot:,.2f} > {budget:,.2f}")
        return SizeResult(0.0, 0.0, budget, f"min lot {spec.volume_min} would risk "
                                             f"{spec.volume_min * loss_per_lot:.2f} > budget {budget:.2f}")
    note = f"ok (capped to {max_risk_pct:.2f}% by the open-risk budget)" if capped else "ok"
    if lot_capped:
        note += f" (lot cap {max_lots:.2f})"
    return SizeResult(lots, round(lots * loss_per_lot, 2), budget, note)


def position_size(
    equity: float,
    risk_pct: float,
    sl_distance: float,
    spec: SymbolSpec,
    tick_value: float | None = None,
    size_factor: float = 1.0,
    max_risk_pct: float | None = None,
    max_lots: float | None = None,
) -> SizeResult:
    tv = spec.tick_value if tick_value is None else tick_value
    if sl_distance <= 0 or tv <= 0 or spec.tick_size <= 0:
        budget, _ = risk_budget(equity, risk_pct, size_factor, max_risk_pct)
        return SizeResult(0.0, 0.0, budget, "invalid SL distance or tick value")
    loss_per_lot = sl_distance / spec.tick_size * tv
    return size_from_loss_per_lot(equity, risk_pct, loss_per_lot, spec, size_factor, max_risk_pct, max_lots)
