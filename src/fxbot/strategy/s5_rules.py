"""Four new gold rule sets on H1 (research round s5, pre-registered in reports/s5_preregistration.md, 18 Nov 2026).
Same contract as research_rules / custom_rules: ``s5_columns`` adds helper columns once on the full history,
``s5_masks`` gives the exact vectorised long / short signal masks, ``s5_prefilter`` adds the trend filter, and
``s5_evaluate`` mirrors it bar by bar for the backtester (and the live pipeline).

All hours are the bar's UTC open hour. Entry H1, trend H4 (``trend_direction``: close vs EMA200, EMA21 vs EMA50).

I. Trend vs range switch (``regime``): ADX(14) on H1 decides the market type.
   Trending (ADX >= ``adx_min``): with the H4 trend, a bar that dips to EMA21 and closes back above it (and above
   its open) is a buy; mirror for sells. Ranging (ADX < ``adx_min``): fade Bollinger(20, ``bb_k``): the first
   close back inside after a close outside the lower band is a buy; mirror for the upper band. No trend filter on
   the range leg.
J. EMA / SMA crossover (``cross``): EMA ``fast`` crosses the SMA ``slow`` (9 / 21 or 21 / 50): up = buy, down =
   sell; optional H4 trend filter.
K. News momentum (``news``): K0 = the H1 bar in which a high-impact USD event is released (historical: approximate
   NFP for all years, FOMC from 2023). At the close of the next bar (K0 + 1, 60 to 120 minutes after the release,
   outside the 30-minute blackout) the move from K0's open is measured. If it is at least ``min_move`` x ATR
   (ATR as of the bar before K0), trade with it (``mode=momentum``) or against it (``mode=fade``).
L. Bollinger squeeze breakout (``squeeze``): Bollinger(20, 2) width / middle at its lowest of the last ``n``
   bars at least once in the 5 bars before; then the first close beyond a band; optional H4 trend filter.

Stops are ``sl_atr`` x ATR(14) from the entry close, targets ``tp_r`` x the risk. One trade per direction per day
per rule set (``leg_id``).
"""

from __future__ import annotations

from dataclasses import dataclass

import numpy as np
import pandas as pd

from fxbot.config import StrategyCfg
from fxbot.indicators.core import ema, rma, sma, true_range
from fxbot.strategy.research_rules import _atr_ok, _signal
from fxbot.strategy.rules import trend_direction
from fxbot.strategy.signal import RuleResult
from fxbot.timeutil import server_index_to_utc

ADX_N, BB_N, SQUEEZE_RECENT = 14, 20, 5
CROSSES = {"9/21": (9, 21), "21/50": (21, 50)}


@dataclass(frozen=True)
class S5Params:
    kind: str = "regime"  # regime | cross | news | squeeze
    trend: str = "trend"  # none | trend (cross, squeeze); regime's trend leg always uses the trend TF
    sl_atr: float = 2.0
    tp_r: float = 1.5
    adx_min: float = 20.0  # regime
    bb_k: float = 2.0  # regime
    pair: str = "9/21"  # cross
    mode: str = "momentum"  # news: momentum | fade
    min_move: float = 1.0  # news
    n: int = 50  # squeeze lookback


def adx(df: pd.DataFrame, n: int = ADX_N) -> pd.Series:
    """Wilder's ADX."""
    up = df["high"].diff()
    dn = -df["low"].diff()
    plus = pd.Series(np.where((up > dn) & (up > 0), up, 0.0), index=df.index)
    minus = pd.Series(np.where((dn > up) & (dn > 0), dn, 0.0), index=df.index)
    tr = rma(true_range(df), n)
    pdi = 100 * rma(plus, n) / tr
    mdi = 100 * rma(minus, n) / tr
    dx = (100 * (pdi - mdi).abs() / (pdi + mdi)).replace([np.inf, -np.inf], np.nan)
    return rma(dx.fillna(0.0), n).where(tr.notna())


def s5_columns(entry: pd.DataFrame, event_times_utc=(), squeeze_n=(50, 100), bb_ks=(2.0, 2.5)) -> pd.DataFrame:
    """ADX, EMA / SMA pairs, Bollinger bands and squeeze flags, news-bar flags, UTC hour and day (H1 frame with
    ``add_indicators`` columns). ``event_times_utc``: release times (aware UTC) of the events for rule set K."""
    out = entry.copy()
    c = out["close"]
    out["adx"] = adx(out)
    for name, (f, s) in CROSSES.items():
        out[f"cx_f_{name}"] = ema(c, f)
        out[f"cx_s_{name}"] = sma(c, s)
    mid = sma(c, BB_N)
    std = c.rolling(BB_N, min_periods=BB_N).std(ddof=0)
    out["bb_mid"] = mid
    for k in bb_ks:
        out[f"bb_up_{k}"] = mid + k * std
        out[f"bb_lo_{k}"] = mid - k * std
    width = (4 * std) / mid  # Bollinger(20, 2) width over the middle
    for n in squeeze_n:
        tight = (width <= width.rolling(n, min_periods=n).min()).astype(float)
        out[f"sq_{n}"] = (tight.shift(1).rolling(SQUEEZE_RECENT, min_periods=1).max() == 1.0).to_numpy()
    utc = server_index_to_utc(out.index)
    out["utc_hour"] = utc.hour
    out["utc_day"] = utc.strftime("%Y-%m-%d")
    # News: K0 = the bar whose [open, open + 1 h) holds a release; the signal bar is K0 + 1.
    k0 = np.zeros(len(out), dtype=bool)
    if len(event_times_utc):
        o = utc.tz_convert("UTC").tz_localize(None).to_numpy().astype("datetime64[ns]")  # NaT at DST gaps
        ev = np.array(sorted(pd.Timestamp(t).tz_convert("UTC").tz_localize(None) for t in event_times_utc),
                      dtype="datetime64[ns]")
        o = np.where(np.isnat(o), np.datetime64("1970-01-01", "ns"), o)
        o = np.maximum.accumulate(o)  # keep it sorted for searchsorted
        idx = np.searchsorted(o, ev, side="right") - 1  # last bar opening at or before the release
        ok = (idx >= 0) & (ev - o[np.clip(idx, 0, None)] < np.timedelta64(1, "h"))
        k0[idx[ok]] = True
    sig = np.zeros(len(out), dtype=bool)
    sig[1:] = k0[:-1]
    out["news_sig"] = sig
    k0_open = pd.Series(np.where(k0, out["open"].to_numpy(), np.nan), index=out.index).shift(1)
    k0_atr = pd.Series(np.where(k0, out["atr"].shift(1).to_numpy(), np.nan), index=out.index).shift(1)
    out["news_move_atr"] = (c - k0_open) / k0_atr
    return out


def s5_masks(e: pd.DataFrame, p: S5Params) -> tuple[np.ndarray, np.ndarray]:
    """Long and short signal masks (before the trend filter for cross / squeeze; regime's trend leg needs the
    trend TF too, see ``s5_prefilter``). Returns (long, short); for regime also see ``regime_legs``."""
    c, pc = e["close"], e["close"].shift(1)
    if p.kind == "regime":
        tl, ts, rl, rs = regime_legs(e, p)
        return (tl | rl).to_numpy(dtype=bool), (ts | rs).to_numpy(dtype=bool)
    if p.kind == "cross":
        f, s = e[f"cx_f_{p.pair}"], e[f"cx_s_{p.pair}"]
        lg = (f > s) & (f.shift(1) <= s.shift(1))
        sh = (f < s) & (f.shift(1) >= s.shift(1))
    elif p.kind == "news":
        m = e["news_move_atr"]
        go = e["news_sig"].astype(bool) & (m.abs() >= p.min_move) & (m != 0)
        up = go & (m > 0)
        dn = go & (m < 0)
        lg, sh = (up, dn) if p.mode == "momentum" else (dn, up)
    elif p.kind == "squeeze":
        sq = e[f"sq_{p.n}"].astype(bool)
        upb, lob = e["bb_up_2.0"], e["bb_lo_2.0"]
        lg = sq & (c > upb) & (pc <= upb.shift(1))
        sh = sq & (c < lob) & (pc >= lob.shift(1))
    else:
        raise ValueError(p.kind)
    return lg.fillna(False).to_numpy(dtype=bool), sh.fillna(False).to_numpy(dtype=bool)


def regime_legs(e: pd.DataFrame, p: S5Params):
    """(trend long, trend short, range long, range short) before the trend-TF condition on the trend leg."""
    c, o, pc = e["close"], e["open"], e["close"].shift(1)
    trending = e["adx"] >= p.adx_min
    ranging = e["adx"] < p.adx_min
    f = e["ema_fast"]
    tl = trending & (e["low"] <= f) & (c > f) & (c > o)
    ts = trending & (e["high"] >= f) & (c < f) & (c < o)
    up, lo = e[f"bb_up_{p.bb_k}"], e[f"bb_lo_{p.bb_k}"]
    rl = ranging & (pc < lo.shift(1)) & (c > lo)
    rs = ranging & (pc > up.shift(1)) & (c < up)
    return tuple(x.fillna(False) for x in (tl, ts, rl, rs))


def s5_prefilter(entry, up, down, p: S5Params) -> np.ndarray:
    if p.kind == "regime":
        tl, ts, rl, rs = (x.to_numpy(dtype=bool) for x in regime_legs(entry, p))
        return (up & tl) | (down & ts) | rl | rs
    lg, sh = s5_masks(entry, p)
    if p.trend == "trend":
        return (up & lg) | (down & sh)
    return lg | sh


def s5_evaluate(symbol, trend_df, entry_df, cfg: StrategyCfg, entry_tf="H1",
                params: S5Params = S5Params()) -> RuleResult:  # noqa: B008
    p = params
    if len(entry_df) < 3 or len(trend_df) < cfg.ema.trend:
        return RuleResult(None, "not enough history")
    w = entry_df.iloc[-3:]
    last = w.iloc[-1]
    atr = _atr_ok(last)
    if atr is None:
        return RuleResult(None, "ATR not ready")
    tdir = trend_direction(trend_df, cfg)
    leg = ""
    if p.kind == "regime":
        tl, ts, rl, rs = (x.to_numpy(dtype=bool)[-1] for x in regime_legs(w, p))
        if tl and tdir == "up":
            is_long, leg = True, "trend pullback to EMA21"
        elif ts and tdir == "down":
            is_long, leg = False, "trend pullback to EMA21"
        elif rl:
            is_long, leg = True, f"range fade back inside Bollinger {p.bb_k}"
        elif rs:
            is_long, leg = False, f"range fade back inside Bollinger {p.bb_k}"
        else:
            return RuleResult(None, "no regime signal")
    else:
        lg, sh = s5_masks(w, p)
        if lg[-1]:
            is_long = True
        elif sh[-1]:
            is_long = False
        else:
            return RuleResult(None, f"no {p.kind} signal")
        if p.trend == "trend" and tdir != ("up" if is_long else "down"):
            return RuleResult(None, "against the trend TF")
        leg = {"cross": f"EMA/SMA {p.pair} cross", "news": f"news {p.mode} {float(last['news_move_atr']):+.2f} ATR",
               "squeeze": f"Bollinger squeeze ({p.n}) breakout"}[p.kind]
    sign = 1 if is_long else -1
    entry = float(last["close"])
    sl = entry - sign * p.sl_atr * atr
    tp = entry + sign * p.tp_r * p.sl_atr * atr
    d = "up" if is_long else "down"
    reasons = [leg, f"ADX {float(last['adx']):.1f}" if p.kind == "regime" else f"trend TF {tdir}",
               f"SL {p.sl_atr} ATR, TP {p.tp_r}R"]
    return _signal(symbol, entry_tf, "buy" if is_long else "sell", w.index[-1], entry, sl, tp, atr, reasons,
                   f"{symbol}:s5{p.kind}:{last['utc_day']}:{d}", {"s5": p.kind})


__all__ = ["S5Params", "adx", "s5_columns", "s5_evaluate", "s5_masks", "s5_prefilter"]
