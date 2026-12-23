"""Price-action setups for the multi-strategy bot (16 Dec 2026, Nishit: run several strategies at once).

Four setups from the client's list, on the entry TF (M15) with the trend TF (H1) as an optional filter:

A. ``smc``: smart money. A close beyond the last swing high / low (a structure break; ``mode="choch"`` only takes it
   when the structure was the other way, a change of character) arms a setup. Its zone is the last fair value gap
   (``zone="fvg"``: a 3-bar gap) or the order block (``zone="ob"``: the last opposite candle at the leg's origin).
   Entry at the first later bar that dips into the zone and closes back out of it, as a bar of the trade's colour.
B. ``zone``: support / resistance (supply / demand) zone bounce. A level is a swing price touched by at least
   ``touches`` swing highs or lows (within ``tol_atr`` ATR) and not closed through since. Entry when a bar dips into
   the zone and closes back above it (support, buy) or below it (resistance, sell) with a rejection close.
C. ``tline``: trendline breakout and retest. The line through the last two swing highs (falling) or lows (rising);
   a close through it arms a setup, entry at the first retest of the extended line within ``max_bars``.
D. ``emafib``: EMA bounce in the Fibonacci golden zone. With the trend TF, the last swing leg of at least
   ``min_leg_atr`` ATR; a pullback into its 0.5 to 0.618 retracement (0.786 unbroken) that touches the EMA
   (``ema="fast"``: EMA 9, ``"slow"``: EMA 36) and closes back beyond it.

``hours`` limits entries to a UTC window (e.g. 7 to 17: London and New York).

Stops: beyond the zone / line / swing plus ``sl_buf_atr`` ATR, at least ``min_sl_atr`` ATR from the entry. Target
``tp_r`` R. One pass over the bars, nothing looks ahead (a swing is known ``k`` bars after its pivot), and every
dependency reaches back at most ``lookback + max_bars + k`` bars, which is less than ``WINDOW``: the vectorised
prefilter over the whole history and the bar-by-bar evaluator on the last ``WINDOW`` bars give the same signals.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field

import numpy as np
import pandas as pd

from fxbot.config import SetupCfg, StrategyCfg
from fxbot.strategy.research_rules import _signal
from fxbot.strategy.rules import trend_direction
from fxbot.strategy.signal import RuleResult
from fxbot.timeutil import server_index_to_utc

WINDOW = 280  # bars the evaluator looks at (the backtester passes 300, the live pipeline 600)
KINDS = ("smc", "zone", "tline", "emafib")
NAMES = {"smc": "Smart money (CHoCH + FVG / order block)", "zone": "Support / resistance zone bounce",
         "tline": "Trendline breakout and retest", "emafib": "EMA bounce in the Fibonacci golden zone"}


@dataclass(frozen=True)
class SetupParams:
    kind: str = "smc"  # smc | zone | tline | emafib
    k: int = 3  # swing strength: bars on each side of a pivot
    lookback: int = 120  # swings older than this many bars are ignored
    max_bars: int = 16  # smc / tline: bars a setup waits for its retest
    tp_r: float = 2.0
    sl: str = "zone"  # smc: zone | swing; tline: retest | swing
    zone: str = "fvg"  # smc: fvg | ob
    mode: str = "choch"  # smc: choch (change of character only) | any (also continuation breaks)
    touches: int = 2  # zone: swing touches that make a level
    tol_atr: float = 0.3  # zone: level width / touch tolerance; tline: retest band
    ema: str = "fast"  # emafib: fast | slow
    min_leg_atr: float = 2.0  # emafib: smallest swing leg
    trend: str = "none"  # none | trend (only with the trend TF); emafib always uses the trend
    sl_buf_atr: float = 0.2
    min_sl_atr: float = 0.5
    hours: tuple[int, int] | None = None  # entries only in [start, end) UTC hours (None = any time)

    def label(self) -> str:
        return self._label() + (f" {self.hours[0]:02d}-{self.hours[1]:02d}UTC" if self.hours else "")

    def _label(self) -> str:
        return {"smc": f"smc k{self.k} {self.zone} {self.mode} sl={self.sl} {self.tp_r}R {self.trend}",
                "zone": f"zone k{self.k} L{self.lookback} t{self.touches} tol{self.tol_atr} {self.tp_r}R {self.trend}",
                "tline": f"tline k{self.k} wait{self.max_bars} sl={self.sl} {self.tp_r}R {self.trend}",
                "emafib": f"emafib k{self.k} ema={self.ema} leg{self.min_leg_atr} {self.tp_r}R"}[self.kind]


@dataclass
class SetupMasks:
    long: np.ndarray
    short: np.ndarray
    sl: np.ndarray  # stop price of the entry on that bar
    a: np.ndarray  # zone bottom / level / line value (for the reasons)
    b: np.ndarray  # zone top / level / leg extreme
    src: np.ndarray  # bar the setup came from (arming bar, level pivot, leg pivot), else -1
    # notes["armed"]: the smc / tline setup still waiting for its retest after the last bar (display only)
    notes: dict = field(default_factory=dict)


def _pivots(high: np.ndarray, low: np.ndarray, k: int) -> tuple[np.ndarray, np.ndarray]:
    """``ph[i]`` / ``pl[i]``: pivot position of a swing high / low confirmed at bar ``i`` (pivot at ``i - k``),
    else -1. Same rule as ``indicators.swings.find_swings``: ties allowed on the left, strict on the right."""
    n = len(high)
    ph, pl = np.full(n, -1), np.full(n, -1)
    for j in range(k, n - k):
        if high[j] >= high[j - k:j].max() and high[j] > high[j + 1:j + k + 1].max():
            ph[j + k] = j
        if low[j] <= low[j - k:j].min() and low[j] < low[j + 1:j + k + 1].min():
            pl[j + k] = j
    return ph, pl


def _arrays(e: pd.DataFrame):
    return tuple(e[c].to_numpy(dtype=float) for c in ("open", "high", "low", "close", "atr"))


def _stop(entry: float, sl: float, sign: int, atr: float, p: SetupParams) -> float:
    """Stop at least ``min_sl_atr`` ATR from the entry."""
    far = entry - sign * p.min_sl_atr * atr
    return min(sl, far) if sign > 0 else max(sl, far)


# A. Smart money ------------------------------------------------------------------------------------------------
def smc_masks(e: pd.DataFrame, p: SetupParams) -> SetupMasks:
    o, h, lo, c, atr = _arrays(e)
    n = len(c)
    ph, pl = _pivots(h, lo, p.k)
    m = SetupMasks(np.zeros(n, bool), np.zeros(n, bool), np.full(n, np.nan), np.full(n, np.nan),
                   np.full(n, np.nan), np.full(n, -1))
    highs: list[int] = []  # pivot positions, oldest first
    lows: list[int] = []
    side, s, zlo, zhi, origin = 0, -1, math.nan, math.nan, math.nan
    for i in range(n):
        if ph[i] >= 0:
            highs.append(int(ph[i]))
        if pl[i] >= 0:
            lows.append(int(pl[i]))
        while highs and highs[0] < i - p.lookback:
            highs.pop(0)
        while lows and lows[0] < i - p.lookback:
            lows.pop(0)
        a = atr[i]
        # 1. a structure break arms a new setup (and replaces the old one)
        raw = 0
        if i >= 1 and a > 0:
            if highs:
                jh = highs[-1]
                lvl = h[jh]
                if c[i] > lvl >= c[i - 1] and c[jh + 1:i].max(initial=-np.inf) <= lvl and \
                        (p.mode == "any" or (len(highs) >= 2 and lvl < h[highs[-2]])):
                    raw = 1
            if not raw and lows:
                jl = lows[-1]
                lvl = lo[jl]
                if c[i] < lvl <= c[i - 1] and c[jl + 1:i].min(initial=np.inf) >= lvl and \
                        (p.mode == "any" or (len(lows) >= 2 and lvl > lo[lows[-2]])):
                    raw = -1
        if raw:
            start = highs[-1] if raw > 0 else lows[-1]
            seg = lo[start:i + 1] if raw > 0 else h[start:i + 1]
            oi = start + int(np.argmin(seg) if raw > 0 else np.argmax(seg))
            zone = None
            if p.zone == "fvg":
                for j in range(i, max(oi + 2, 2) - 1, -1):
                    if raw > 0 and lo[j] > h[j - 2]:
                        zone = (h[j - 2], lo[j])
                        break
                    if raw < 0 and h[j] < lo[j - 2]:
                        zone = (h[j], lo[j - 2])
                        break
            else:
                for j in range(oi, max(oi - 6, -1), -1):
                    if (c[j] < o[j]) if raw > 0 else (c[j] > o[j]):
                        zone = (lo[j], h[j])
                        break
                if zone is None:
                    zone = (lo[oi], h[oi])
            if zone is not None and zone[1] > zone[0]:
                side, s, (zlo, zhi), origin = raw, i, zone, (lo[oi] if raw > 0 else h[oi])
            else:
                side = 0
            continue
        if side == 0:
            continue
        if i - s > p.max_bars or not a > 0:
            side = 0 if i - s > p.max_bars else side
            continue
        # 2. the retest of the zone
        if side > 0:
            if c[i] < zlo:
                side = 0
            elif lo[i] <= zhi and c[i] > zhi and c[i] > o[i]:
                ref = zlo if p.sl == "zone" else origin
                m.long[i], m.sl[i] = True, _stop(c[i], ref - p.sl_buf_atr * a, 1, a, p)
                m.a[i], m.b[i], m.src[i], side = zlo, zhi, s, 0
        else:
            if c[i] > zhi:
                side = 0
            elif h[i] >= zlo and c[i] < zlo and c[i] < o[i]:
                ref = zhi if p.sl == "zone" else origin
                m.short[i], m.sl[i] = True, _stop(c[i], ref + p.sl_buf_atr * a, -1, a, p)
                m.a[i], m.b[i], m.src[i], side = zlo, zhi, s, 0
    if side:
        m.notes["armed"] = {"side": side, "src": s, "level": zhi if side > 0 else zlo,
                            "ref": (zlo if side > 0 else zhi) if p.sl == "zone" else origin}
    return m


# B. Support / resistance zone bounce ---------------------------------------------------------------------------
def zone_masks(e: pd.DataFrame, p: SetupParams) -> SetupMasks:
    o, h, lo, c, atr = _arrays(e)
    n = len(c)
    ph, pl = _pivots(h, lo, p.k)
    m = SetupMasks(np.zeros(n, bool), np.zeros(n, bool), np.full(n, np.nan), np.full(n, np.nan),
                   np.full(n, np.nan), np.full(n, -1))
    piv: list[tuple[int, float]] = []  # (pivot position, price) of swing highs and lows, oldest first
    for i in range(n):
        if ph[i] >= 0:
            piv.append((int(ph[i]), h[ph[i]]))
        if pl[i] >= 0:
            piv.append((int(pl[i]), lo[pl[i]]))
        while piv and piv[0][0] < i - p.lookback:
            piv.pop(0)
        a = atr[i]
        if i < 1 or not a > 0 or len(piv) < p.touches:
            continue
        rng = h[i] - lo[i]
        if rng <= 0:
            continue
        band = p.tol_atr * a
        bull = c[i] > o[i] and c[i] - lo[i] >= 0.5 * rng
        bear = c[i] < o[i] and h[i] - c[i] >= 0.5 * rng
        if not (bull or bear):
            continue
        best = None  # (level, newest touch pivot, direction)
        for _pos, price in piv:
            if bull and lo[i] <= price + band and c[i] > price + band and c[i - 1] > price:
                d = 1
            elif bear and h[i] >= price - band and c[i] < price - band and c[i - 1] < price:
                d = -1
            else:
                continue
            near = [q for q, x in piv if abs(x - price) <= band]
            if len(near) < p.touches:
                continue
            newest = max(near)
            seg = c[newest + 1:i]
            if d > 0 and seg.min(initial=np.inf) < price - band:
                continue
            if d < 0 and seg.max(initial=-np.inf) > price + band:
                continue
            if best is None or (price > best[0] if d > 0 else price < best[0]):
                best = (price, newest, d)
        if best is None:
            continue
        price, newest, d = best
        if d > 0:
            m.long[i], m.sl[i] = True, _stop(c[i], min(lo[i], price - band) - p.sl_buf_atr * a, 1, a, p)
        else:
            m.short[i], m.sl[i] = True, _stop(c[i], max(h[i], price + band) + p.sl_buf_atr * a, -1, a, p)
        m.a[i], m.b[i], m.src[i] = price, band, newest
    return m


# C. Trendline breakout and retest -------------------------------------------------------------------------------
def tline_masks(e: pd.DataFrame, p: SetupParams) -> SetupMasks:
    o, h, lo, c, atr = _arrays(e)
    n = len(c)
    ph, pl = _pivots(h, lo, p.k)
    m = SetupMasks(np.zeros(n, bool), np.zeros(n, bool), np.full(n, np.nan), np.full(n, np.nan),
                   np.full(n, np.nan), np.full(n, -1))
    highs: list[int] = []
    lows: list[int] = []
    side, s, jb, pb, slope, origin = 0, -1, 0, 0.0, 0.0, math.nan

    def line_ok(j1: int, j2: int, px: np.ndarray, i: int, above: bool) -> tuple[float, float] | None:
        """(value at the pivot j2, slope) of the line through pivots j1 and j2, if no close crossed it before i."""
        sl_ = (px[j2] - px[j1]) / (j2 - j1)
        t = np.arange(j2 + 1, i)
        vals = px[j2] + sl_ * (t - j2)
        if len(t) and ((c[t] > vals).any() if above else (c[t] < vals).any()):
            return None
        return px[j2], sl_

    for i in range(n):
        if ph[i] >= 0:
            highs.append(int(ph[i]))
        if pl[i] >= 0:
            lows.append(int(pl[i]))
        while highs and highs[0] < i - p.lookback:
            highs.pop(0)
        while lows and lows[0] < i - p.lookback:
            lows.pop(0)
        a = atr[i]
        raw = 0
        if i >= 1 and a > 0:
            if len(highs) >= 2 and h[highs[-1]] < h[highs[-2]]:  # falling resistance line
                j1, j2 = highs[-2], highs[-1]
                ln = line_ok(j1, j2, h, i, above=True)
                if ln is not None:
                    v, v1 = ln[0] + ln[1] * (i - j2), ln[0] + ln[1] * (i - 1 - j2)
                    if c[i] > v and c[i - 1] <= v1:
                        raw, line = 1, (j2, ln[0], ln[1])
                        origin = lo[j1:i + 1].min()
            if not raw and len(lows) >= 2 and lo[lows[-1]] > lo[lows[-2]]:  # rising support line
                j1, j2 = lows[-2], lows[-1]
                ln = line_ok(j1, j2, lo, i, above=False)
                if ln is not None:
                    v, v1 = ln[0] + ln[1] * (i - j2), ln[0] + ln[1] * (i - 1 - j2)
                    if c[i] < v and c[i - 1] >= v1:
                        raw, line = -1, (j2, ln[0], ln[1])
                        origin = h[j1:i + 1].max()
        if raw:
            side, s, (jb, pb, slope) = raw, i, line
            continue
        if side == 0:
            continue
        if i - s > p.max_bars or not a > 0:
            side = 0 if i - s > p.max_bars else side
            continue
        lv = pb + slope * (i - jb)
        band = p.tol_atr * a
        if side > 0:
            if c[i] < lv - band:
                side = 0
            elif lo[i] <= lv + band and c[i] > lv and c[i] > o[i]:
                ref = min(lo[i], lv) if p.sl == "retest" else origin
                m.long[i], m.sl[i] = True, _stop(c[i], ref - p.sl_buf_atr * a, 1, a, p)
                m.a[i], m.b[i], m.src[i], side = lv, origin, s, 0
        else:
            if c[i] > lv + band:
                side = 0
            elif h[i] >= lv - band and c[i] < lv and c[i] < o[i]:
                ref = max(h[i], lv) if p.sl == "retest" else origin
                m.short[i], m.sl[i] = True, _stop(c[i], ref + p.sl_buf_atr * a, -1, a, p)
                m.a[i], m.b[i], m.src[i], side = lv, origin, s, 0
    if side:
        lv = pb + slope * (n - jb)  # the line at the next bar
        m.notes["armed"] = {"side": side, "src": s, "level": lv, "ref": lv if p.sl == "retest" else origin}
    return m


# D. EMA bounce in the Fibonacci golden zone --------------------------------------------------------------------
def emafib_masks(e: pd.DataFrame, p: SetupParams) -> SetupMasks:
    o, h, lo, c, atr = _arrays(e)
    ema = e["ema_fast" if p.ema == "fast" else "ema_slow"].to_numpy(dtype=float)
    n = len(c)
    ph, pl = _pivots(h, lo, p.k)
    m = SetupMasks(np.zeros(n, bool), np.zeros(n, bool), np.full(n, np.nan), np.full(n, np.nan),
                   np.full(n, np.nan), np.full(n, -1))
    highs: list[int] = []
    lows: list[int] = []
    for i in range(n):
        if ph[i] >= 0:
            highs.append(int(ph[i]))
        if pl[i] >= 0:
            lows.append(int(pl[i]))
        while highs and highs[0] < i - p.lookback:
            highs.pop(0)
        while lows and lows[0] < i - p.lookback:
            lows.pop(0)
        a, x = atr[i], ema[i]
        if not a > 0 or math.isnan(x):
            continue
        touch = 0.1 * a
        # long: the last swing high and the swing low before it
        if highs and c[i] > o[i] and lo[i] <= x + touch and c[i] > x:
            jh = highs[-1]
            before = [q for q in lows if q < jh]
            if before:
                jl = before[-1]
                top, bot = h[jh], lo[jl]
                leg = top - bot
                if leg >= p.min_leg_atr * a and h[jh + 1:i + 1].max(initial=-np.inf) <= top:
                    z_hi, z_lo, inval = top - 0.5 * leg, top - 0.618 * leg, top - 0.786 * leg
                    if lo[jh + 1:i + 1].min(initial=np.inf) > inval and lo[i] <= z_hi and c[i] >= z_lo:
                        m.long[i], m.sl[i] = True, _stop(c[i], inval - p.sl_buf_atr * a, 1, a, p)
                        m.a[i], m.b[i], m.src[i] = bot, top, jh
                        continue
        if lows and c[i] < o[i] and h[i] >= x - touch and c[i] < x:
            jl = lows[-1]
            before = [q for q in highs if q < jl]
            if before:
                jh = before[-1]
                top, bot = h[jh], lo[jl]
                leg = top - bot
                if leg >= p.min_leg_atr * a and lo[jl + 1:i + 1].min(initial=np.inf) >= bot:
                    z_lo, z_hi, inval = bot + 0.5 * leg, bot + 0.618 * leg, bot + 0.786 * leg
                    if h[jl + 1:i + 1].max(initial=-np.inf) < inval and h[i] >= z_lo and c[i] <= z_hi:
                        m.short[i], m.sl[i] = True, _stop(c[i], inval + p.sl_buf_atr * a, -1, a, p)
                        m.a[i], m.b[i], m.src[i] = top, bot, jl
    return m


def setup_params(kind: str, cfg: SetupCfg) -> SetupParams:
    """``SetupParams`` from a ``strategy.setups`` entry. Raises ValueError on an unknown setup or parameter."""
    if kind not in KINDS:
        raise ValueError(f"strategy.setups: unknown setup {kind!r} (known: {', '.join(KINDS)})")
    prm = dict(cfg.params)
    bad = set(prm) - set(SetupParams.__dataclass_fields__) - {"kind"} | ({"kind"} & set(prm))
    if bad:
        raise ValueError(f"strategy.setups.{kind}: unknown parameter(s) {', '.join(sorted(bad))}")
    if prm.get("hours") is not None:
        h = tuple(int(x) for x in prm["hours"])
        if len(h) != 2 or not 0 <= h[0] < h[1] <= 24:
            raise ValueError(f"strategy.setups.{kind}.hours must be [start, end] UTC hours, start < end")
        prm["hours"] = h
    out = SetupParams(kind=kind, **prm)
    allowed = {"sl": ("zone", "swing", "retest"), "zone": ("fvg", "ob"), "mode": ("choch", "any"),
               "ema": ("fast", "slow"), "trend": ("none", "trend")}
    for key, ok in allowed.items():
        if getattr(out, key) not in ok:
            raise ValueError(f"strategy.setups.{kind}.{key} must be one of {', '.join(ok)}")
    return out


MASKS = {"smc": smc_masks, "zone": zone_masks, "tline": tline_masks, "emafib": emafib_masks}


def setup_masks(e: pd.DataFrame, p: SetupParams) -> SetupMasks:
    """The setup's entries; with ``hours`` only those in the UTC entry window (a setup whose retest falls outside
    the window is used up, not carried over)."""
    m = MASKS[p.kind](e, p)
    if p.hours:
        h = server_index_to_utc(e.index).hour.to_numpy()
        ok = (h >= p.hours[0]) & (h < p.hours[1])
        m.long &= ok
        m.short &= ok
    return m


def uses_trend(p: SetupParams) -> bool:
    return p.trend == "trend" or p.kind == "emafib"


def setup_prefilter(e: pd.DataFrame, up: np.ndarray, down: np.ndarray, p: SetupParams) -> np.ndarray:
    """Backtest prefilter: exactly the bars where ``setup_evaluate`` can give a signal (before the trend check
    when the setup does not use the trend)."""
    m = setup_masks(e, p)
    if uses_trend(p):
        return (m.long & up) | (m.short & down)
    return m.long | m.short


def setup_leg(symbol: str, p: SetupParams, m: SetupMasks, w: pd.DataFrame, src: int, is_long: bool) -> str:
    """The id that allows one decision per setup."""
    if p.kind == "zone":
        key, day = f"{float(m.a[-1]):.1f}", server_index_to_utc(w.index[-1:])[0].strftime("%Y-%m-%d")
    else:
        key, day = str(pd.Timestamp(w.index[src]).strftime("%Y%m%d%H%M")), ""
    return f"{symbol}:{p.kind}:{key}:{day}:{'up' if is_long else 'down'}"


def _reasons(p: SetupParams, m: SetupMasks, w: pd.DataFrame, is_long: bool, entry: float, sl: float) -> list[str]:
    i = len(w) - 1
    a, b, src = float(m.a[i]), float(m.b[i]), int(m.src[i])
    t = pd.Timestamp(w.index[src]).strftime("%d %b %H:%M") if src >= 0 else "?"
    d = "buy" if is_long else "sell"
    if p.kind == "smc":
        what = "change of character" if p.mode == "choch" else "structure break"
        zone = "fair value gap" if p.zone == "fvg" else "order block"
        out = [f"{what.capitalize()} {'up' if is_long else 'down'} at {t} server time",
               f"Pulled back into the {zone} {a:.2f} to {b:.2f} and closed back {'above' if is_long else 'below'} it"]
    elif p.kind == "zone":
        out = [f"{'Support' if is_long else 'Resistance'} zone {a - b:.2f} to {a + b:.2f} ({p.touches}+ swing "
               f"touches, last {t})", f"Rejection {'up' if is_long else 'down'} from the zone"]
    elif p.kind == "tline":
        out = [f"Broke the {'falling resistance' if is_long else 'rising support'} trendline at {t} server time",
               f"Retest of the line at {a:.2f}, closed back {'above' if is_long else 'below'} it"]
    else:
        out = [f"Swing leg {min(a, b):.2f} to {max(a, b):.2f} (pivot {t}), pullback into the 0.5 to 0.618 zone",
               f"Bounced off EMA{'' if p.ema == 'fast' else ' slow'} with the trend TF ({d})"]
    out.append(f"SL {abs(entry - sl):.2f} away, TP {p.tp_r}R")
    return out


def setup_evaluate(symbol, trend_df, entry_df, cfg: StrategyCfg, entry_tf="M15",
                   params: SetupParams = SetupParams()) -> RuleResult:  # noqa: B008
    """The setup on the last closed entry bar. ``entry_df`` needs ``add_indicators`` columns."""
    p = params
    if len(entry_df) < WINDOW or (uses_trend(p) and len(trend_df) < cfg.ema.trend):
        return RuleResult(None, "not enough history")
    w = entry_df.iloc[-WINDOW:]
    m = setup_masks(w, p)
    if not (m.long[-1] or m.short[-1]):
        return RuleResult(None, f"{p.kind}: no setup on this bar")
    is_long = bool(m.long[-1])
    tdir = trend_direction(trend_df, cfg) if uses_trend(p) else None
    if uses_trend(p) and tdir != ("up" if is_long else "down"):
        return RuleResult(None, f"{p.kind}: against the trend TF")
    last = w.iloc[-1]
    sign = 1 if is_long else -1
    entry, sl, atr = float(last["close"]), float(m.sl[-1]), float(last["atr"])
    risk = (entry - sl) * sign
    if not risk > 0:
        return RuleResult(None, f"{p.kind}: stop on the wrong side")
    tp = entry + sign * p.tp_r * risk
    leg = setup_leg(symbol, p, m, w, int(m.src[-1]), is_long)
    reasons = [f"{NAMES[p.kind]}"] + _reasons(p, m, w, is_long, entry, sl)
    if tdir:
        reasons.append(f"trend TF {tdir}")
    return _signal(symbol, entry_tf, "buy" if is_long else "sell", w.index[-1], entry, sl, tp, atr, reasons, leg,
                   {"strategy": p.kind, "setup": p.label()})


__all__ = ["KINDS", "NAMES", "SetupMasks", "SetupParams", "WINDOW", "emafib_masks", "setup_evaluate",
           "setup_leg", "setup_masks", "setup_params", "setup_prefilter", "smc_masks", "tline_masks", "uses_trend",
           "zone_masks"]
