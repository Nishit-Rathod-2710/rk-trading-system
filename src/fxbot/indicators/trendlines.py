"""Trend lines drawn through swing points.

Support line: through the last two *higher* swing lows (ascending).
Resistance line: through the last two *lower* swing highs (descending).
Touches are swing points within ``tolerance`` of the line; a break is a close beyond the
line by more than ``tolerance``.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

from fxbot.indicators.swings import Swing


@dataclass(frozen=True)
class TrendLine:
    kind: Literal["support", "resistance"]
    p1: Swing
    p2: Swing
    touches: int

    @property
    def slope(self) -> float:
        return (self.p2.price - self.p1.price) / (self.p2.pos - self.p1.pos)

    def value_at(self, pos: int) -> float:
        return self.p1.price + self.slope * (pos - self.p1.pos)


def _build(points: list[Swing], kind: str, tolerance: float) -> TrendLine | None:
    if len(points) < 2:
        return None
    # The newest swing point is the second anchor; walk back for the first anchor.
    j = len(points) - 1
    p2 = points[j]
    for i in range(j - 1, -1, -1):
        p1 = points[i]
        right_slope = p2.price > p1.price if kind == "support" else p2.price < p1.price
        if not right_slope:
            continue
        line = TrendLine(kind, p1, p2, 0)  # type: ignore[arg-type]
        # A swing point that pierced the line between the anchors invalidates it.
        pierced = any(
            (p.price < line.value_at(p.pos) - tolerance)
            if kind == "support"
            else (p.price > line.value_at(p.pos) + tolerance)
            for p in points[i + 1 : j]
        )
        if not pierced:
            # Count every swing point on the line, including older ones on its backward extension.
            touches = sum(1 for p in points if abs(p.price - line.value_at(p.pos)) <= tolerance)
            return TrendLine(kind, p1, p2, touches)  # type: ignore[arg-type]
    return None


def support_line(swings: list[Swing], tolerance: float) -> TrendLine | None:
    return _build([s for s in swings if s.kind == "low"], "support", tolerance)


def resistance_line(swings: list[Swing], tolerance: float) -> TrendLine | None:
    return _build([s for s in swings if s.kind == "high"], "resistance", tolerance)


def is_broken(line: TrendLine, pos: int, close: float, tolerance: float) -> bool:
    v = line.value_at(pos)
    return close < v - tolerance if line.kind == "support" else close > v + tolerance
