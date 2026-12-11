"""Backtest performance metrics."""

from __future__ import annotations

import math

import numpy as np
import pandas as pd


def summarize(trades: pd.DataFrame, equity: pd.Series | None, initial: float) -> dict:
    """Core metrics for a set of trades (and the equity curve, if given)."""
    n = len(trades)
    out: dict = {"trades": n}
    if n == 0:
        return out | {"win_rate": None, "profit_factor": None, "expectancy_r": None, "net_profit": 0.0}
    wins = trades[trades["pnl"] > 0]
    losses = trades[trades["pnl"] <= 0]
    gross_win, gross_loss = wins["pnl"].sum(), -losses["pnl"].sum()
    out.update(
        win_rate=len(wins) / n,
        profit_factor=(gross_win / gross_loss) if gross_loss > 0 else math.inf,
        expectancy_r=trades["r"].mean(),
        avg_win_r=wins["r"].mean() if len(wins) else 0.0,
        avg_loss_r=losses["r"].mean() if len(losses) else 0.0,
        net_profit=trades["pnl"].sum(),
        return_pct=trades["pnl"].sum() / initial * 100,
        avg_hours=((trades["exit_time"] - trades["entry_time"]).dt.total_seconds() / 3600).mean(),
        max_consecutive_losses=_max_run(trades["pnl"].to_numpy() <= 0),
    )
    if "swap" in trades:  # swap is already inside pnl; reported separately
        out.update(total_swap=float(trades["swap"].sum()), swap_per_trade=float(trades["swap"].mean()),
                   swap_r_per_trade=float((trades["swap"] / trades["risk_amount"].where(trades["risk_amount"] > 0))
                                          .mean()))
    span_days = max((trades["exit_time"].max() - trades["entry_time"].min()).days, 1)
    out["trades_per_week"] = n / span_days * 7
    if equity is not None and len(equity):
        out.update(drawdown_stats(equity))
        daily = equity.resample("1D").last().dropna()
        rets = daily.pct_change().dropna()
        rets = rets[rets != 0] if (rets != 0).any() else rets
        out["sharpe"] = (rets.mean() / rets.std() * math.sqrt(252)) if len(rets) > 2 and rets.std() > 0 else None
    return out


def drawdown_stats(equity: pd.Series) -> dict:
    peak = equity.cummax()
    dd = (equity - peak) / peak * 100
    trough = dd.idxmin()
    return {"max_drawdown_pct": -dd.min(), "max_drawdown_at": trough}


def _max_run(mask: np.ndarray) -> int:
    best = cur = 0
    for m in mask:
        cur = cur + 1 if m else 0
        best = max(best, cur)
    return best


def breakdown(trades: pd.DataFrame, by: str | pd.Series) -> pd.DataFrame:
    if trades.empty:
        return pd.DataFrame()
    g = trades.groupby(by)
    df = pd.DataFrame({
        "trades": g.size(),
        "win_rate": g.apply(lambda x: (x["pnl"] > 0).mean(), include_groups=False),
        "expectancy_r": g["r"].mean(),
        "net_profit": g["pnl"].sum(),
        "profit_factor": g.apply(_pf, include_groups=False),
    })
    return df


def _pf(x: pd.DataFrame) -> float:
    loss = -x.loc[x["pnl"] <= 0, "pnl"].sum()
    return x.loc[x["pnl"] > 0, "pnl"].sum() / loss if loss > 0 else math.inf


def split_in_out(trades: pd.DataFrame, equity: pd.Series, fraction: float, initial: float):
    """Walk-forward style split by time: first ``fraction`` of the test window vs the rest."""
    if equity.empty:
        return {}, {}, None
    t0, t1 = equity.index[0], equity.index[-1]
    cut = t0 + (t1 - t0) * fraction
    ins = trades[trades["entry_time"] < cut]
    outs = trades[trades["entry_time"] >= cut]
    eq_in, eq_out = equity[equity.index < cut], equity[equity.index >= cut]
    return summarize(ins, eq_in, initial), summarize(outs, eq_out / eq_out.iloc[0] * initial if len(eq_out) else eq_out,
                                                     initial), cut
