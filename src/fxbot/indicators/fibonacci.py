"""Fibonacci retracements and extensions from the latest valid swing leg."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

from fxbot.indicators.swings import Swing, alternating


@dataclass(frozen=True)
class FibLeg:
    direction: Literal["up", "down"]  # up = low to high (look for longs on pullback)
    start: Swing
    end: Swing

    @property
    def size(self) -> float:
        return abs(self.end.price - self.start.price)

    def retracement(self, ratio: float) -> float:
        """Price at ``ratio`` retracement of the leg (0 = leg end, 1 = leg start)."""
        sign = 1 if self.direction == "up" else -1
        return self.end.price - sign * self.size * ratio

    def extension(self, ratio: float) -> float:
        """Price at ``ratio`` of the leg measured from the leg start (1.0 = leg end)."""
        sign = 1 if self.direction == "up" else -1
        return self.start.price + sign * self.size * ratio

    def levels(self, ratios: list[float]) -> dict[float, float]:
        return {r: self.retracement(r) for r in ratios}

    def extensions(self, ratios: list[float]) -> dict[float, float]:
        return {r: self.extension(r) for r in ratios}

    def retracement_of(self, price: float) -> float:
        """How deep ``price`` sits in the leg, as a ratio (0 = at leg end, 1 = at leg start)."""
        if self.size == 0:
            return 0.0
        sign = 1 if self.direction == "up" else -1
        return (self.end.price - price) * sign / self.size


def latest_leg(swings: list[Swing], direction: Literal["up", "down"], min_size: float = 0.0) -> FibLeg | None:
    """Most recent completed leg in ``direction``.

    up:   the last swing high and the swing low right before it.
    down: the last swing low and the swing high right before it.
    """
    seq = alternating(swings)
    end_kind, start_kind = ("high", "low") if direction == "up" else ("low", "high")
    for i in range(len(seq) - 1, 0, -1):
        if seq[i].kind == end_kind and seq[i - 1].kind == start_kind:
            leg = FibLeg(direction, seq[i - 1], seq[i])
            valid = leg.end.price > leg.start.price if direction == "up" else leg.end.price < leg.start.price
            if valid and leg.size >= min_size:
                return leg
            return None
    return None


def in_zone(leg: FibLeg, price: float, lo_ratio: float, hi_ratio: float) -> bool:
    r = leg.retracement_of(price)
    return lo_ratio <= r <= hi_ratio


def nearest_level(leg: FibLeg, price: float, ratios: list[float]) -> tuple[float, float]:
    """(ratio, level price) of the retracement level closest to ``price``."""
    lv = leg.levels(ratios)
    r = min(lv, key=lambda k: abs(lv[k] - price))
    return r, lv[r]
