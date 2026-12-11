"""Jev final trade gate (PLAN.md Phase 5).

The gate only sees candidates that already passed the indicator rules and the hard risk checks.
It can block or shrink a trade, and for a strong setup raise the risk from ``risk.risk_per_trade_pct`` up to
``ai.max_risk_pct`` (never above the hard ceiling, the open-risk budget or the lot cap). It never bypasses a limit.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

from fxbot.ai.jev import JevClient, JevResult, choice, noul, score
from fxbot.config import ConfidenceCfg

Action = Literal["full", "half", "skip"]

# Jev answers like an experienced discretionary gold trader would think before pressing buy or sell: higher
# timeframe first, then where price is, the session, the news, and how this kind of trade went before on this
# account (``past_trades`` in the state). All numbers in the state are pre-computed.
TRADER = ("You are an experienced, disciplined gold (XAUUSD) trader. A setup on your chart already passed your "
          "written rules and the hard risk limits. Before you trade, think it through like a human trader: "
          "1) the higher-timeframe trend, 2) where price is (room to the next level, already extended or not), "
          "3) the session and volatility, 4) upcoming and just-released US data from Forex Factory and the gold "
          "and US dollar news sentiment (a weaker dollar supports gold), 5) your own record in past_trades: how "
          "similar trades (same direction, same session) worked out on this account, and your current streak. "
          "With little history, rely on the chart and the news. ")

QUESTIONS = {
    "decision": choice(
        TRADER + "Do you take this trade, and how big?",
        {
            "take_strong": "A+ setup: trend, location, session and news all line up and similar past trades on "
            "this account worked. Larger size.",
            "take": "Good setup: the main factors agree and news risk is low. Normal size.",
            "take_half": "Tradeable but with doubts: some conflicting signals, an extended move, elevated "
            "volatility, news within a few hours, or similar past trades mostly lost. Half size.",
            "skip": "Weak or conflicting setup, counter-trend, chasing, or high news risk. Do not trade.",
        },
    ),
    "confidence": score(
        "How confident are you that this trade will reach its take-profit before its stop-loss?",
        ["Very low", "Low", "Moderate", "High", "Very high"],
    ),
    "trend_aligned": noul(
        "Is the trade direction aligned with the higher-timeframe (trend) direction?",
        true="The direction matches the higher-timeframe trend.",
        false="The direction is against the higher-timeframe trend or the trend is unclear.",
    ),
    "news_risk": choice(
        "How much risk do upcoming or just-released US news events (Forex Factory: FOMC, CPI, PPI, PCE, payrolls, "
        "jobless claims, retail sales) and current gold and US dollar sentiment add to this gold trade?",
        {
            "low": "No high-impact event soon and sentiment does not oppose the trade.",
            "medium": "An event is a few hours away, one was just released, or sentiment mildly opposes the trade.",
            "high": "A high-impact event is close or sentiment strongly opposes the trade.",
        },
    ),
    "chasing": noul(
        "Would a careful trader call this entry chasing: price already far extended in the trade direction "
        "(see move_since_daily_open_in_ATR and room_to_opposing_sr_in_R), so the easy part of the move is gone?",
        true="Yes, the entry chases an extended move.",
        false="No, the entry is at a reasonable place.",
    ),
}
CHASING_HALF = 0.7  # chasing probability at or above this: half size at most


@dataclass
class GateVerdict:
    action: Action
    decision: str
    decision_probs: dict[str, float]
    decision_confidence: float | None
    confidence10: float  # 0..10 from the score question
    trend_aligned_p: float | None
    news_risk: str | None
    reason: str
    result: JevResult
    strength: float = 0.0  # 0..1 for a strong setup Jev may size up (see ``risk_factor``), 0 otherwise
    chasing_p: float | None = None


def apply_policy(result: JevResult, cfg: ConfidenceCfg, strong_min: float = 7.0) -> GateVerdict:
    """Map Jev's answers to full / half / skip. ``strength`` > 0 marks a strong setup ("take_strong" with
    confidence above ``strong_min``, low news risk and no chasing), scaled 0..1 over the confidence left to 10."""
    a = result.answers
    dec = a["decision"]
    conf = a["confidence"].score_fraction
    confidence10 = round((conf or 0.0) * 10, 1)
    news = a["news_risk"].choice if "news_risk" in a else None
    chasing = a["chasing"].noul if "chasing" in a else None
    strength = 0.0

    if dec.choice == "skip":
        action, reason = "skip", "Jev decision: skip"
    elif confidence10 < cfg.skip_below:
        action, reason = "skip", f"confidence {confidence10} below {cfg.skip_below}"
    elif news == "high":
        action, reason = "skip", "Jev rates news risk high"
    elif dec.choice == "take_half" or confidence10 < cfg.half_size_below or news == "medium":
        action, reason = "half", f"Jev: {dec.choice}, confidence {confidence10}, news risk {news}"
    elif chasing is not None and chasing >= CHASING_HALF:
        action, reason = "half", f"Jev: {dec.choice}, but the entry looks like chasing ({chasing:.0%})"
    else:
        action, reason = "full", f"Jev: {dec.choice}, confidence {confidence10}, news risk {news}"
        if dec.choice == "take_strong" and news == "low" and confidence10 > strong_min:
            strength = round(min(1.0, (confidence10 - strong_min) / max(10.0 - strong_min, 1e-9)), 3)
            reason = f"Jev: strong setup, confidence {confidence10}, news risk low"

    return GateVerdict(
        action=action,  # type: ignore[arg-type]
        decision=dec.choice or "",
        decision_probs=dec.probabilities,
        decision_confidence=dec.confidence,
        confidence10=confidence10,
        trend_aligned_p=a["trend_aligned"].noul if "trend_aligned" in a else None,
        news_risk=news,
        reason=reason,
        result=result,
        strength=strength,
        chasing_p=chasing,
    )


def risk_factor(v: GateVerdict, base_pct: float, max_pct: float | None) -> float:
    """Size factor on ``risk.risk_per_trade_pct`` for a verdict: 0.5 for half, 1 for full, and for a strong setup
    up to ``max_pct / base_pct`` (e.g. 5% base, 10% max: factor 1 to 2 with the strength)."""
    if v.action == "skip":
        return 0.0
    if v.action == "half":
        return 0.5
    if not max_pct or base_pct <= 0 or max_pct <= base_pct or v.strength <= 0:
        return 1.0
    return round(1.0 + (max_pct / base_pct - 1.0) * v.strength, 3)


class JevGate:
    def __init__(self, client: JevClient, cfg: ConfidenceCfg, strong_min: float = 7.0):
        self.client = client
        self.cfg = cfg
        self.strong_min = strong_min

    async def evaluate(self, snapshot: dict, session_id: str | None = None) -> GateVerdict:
        return apply_policy(await self.client.decide(snapshot, QUESTIONS, session_id), self.cfg, self.strong_min)

    def evaluate_sync(self, snapshot: dict, session_id: str | None = None) -> GateVerdict:
        return apply_policy(self.client.decide_sync(snapshot, QUESTIONS, session_id), self.cfg, self.strong_min)
