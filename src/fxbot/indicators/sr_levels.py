"""Support/resistance levels: clusters of swing prices (optionally plus Fibonacci levels)."""

from __future__ import annotations

from dataclasses import dataclass

from fxbot.indicators.swings import Swing


@dataclass(frozen=True)
class Level:
    price: float
    touches: int
    last_pos: int


def cluster_levels(swings: list[Swing], tolerance: float, extra_prices: list[float] | None = None) -> list[Level]:
    pts = [(s.price, s.pos) for s in swings] + [(p, -1) for p in (extra_prices or [])]
    pts.sort()
    clusters: list[list[tuple[float, int]]] = []
    for price, pos in pts:
        if clusters and price - clusters[-1][-1][0] <= tolerance:
            clusters[-1].append((price, pos))
        else:
            clusters.append([(price, pos)])
    return [
        Level(price=sum(p for p, _ in c) / len(c), touches=len(c), last_pos=max(pos for _, pos in c))
        for c in clusters
    ]


def nearest_above(levels: list[Level], price: float, min_touches: int = 1) -> Level | None:
    above = [lv for lv in levels if lv.price > price and lv.touches >= min_touches]
    return min(above, key=lambda lv: lv.price) if above else None


def nearest_below(levels: list[Level], price: float, min_touches: int = 1) -> Level | None:
    below = [lv for lv in levels if lv.price < price and lv.touches >= min_touches]
    return max(below, key=lambda lv: lv.price) if below else None
