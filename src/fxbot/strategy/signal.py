"""Candidate trade signal produced by the rule engine."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Literal

import pandas as pd

Direction = Literal["buy", "sell"]


@dataclass
class CandidateSignal:
    symbol: str
    timeframe: str
    direction: Direction
    bar_time: pd.Timestamp
    entry: float
    sl: float
    tp: float
    atr: float
    rule_score: float
    reasons: list[str] = field(default_factory=list)
    checks: dict = field(default_factory=dict)
    context: dict = field(default_factory=dict)  # extra numbers for verification and the Jev snapshot

    @property
    def sign(self) -> int:
        return 1 if self.direction == "buy" else -1

    @property
    def risk_distance(self) -> float:
        return abs(self.entry - self.sl)

    @property
    def reward_distance(self) -> float:
        return abs(self.tp - self.entry)

    @property
    def reward_risk(self) -> float:
        return self.reward_distance / self.risk_distance if self.risk_distance > 0 else 0.0


@dataclass
class RuleResult:
    """Either a signal, or the first reason no signal was produced (for logging / Telegram /signals)."""

    signal: CandidateSignal | None
    reject_reason: str | None = None
    diagnostics: dict = field(default_factory=dict)
