"""Gold and currency sentiment from headlines (LLM) and the sentiment trade filter.

The LLM scores XAU (gold) directly from gold drivers, and USD as a second input. For gold the filter uses
``XAU - usd_weight * USD`` (a bearish dollar is bullish gold); forex pairs keep base minus quote.
The filter can only block or shrink a trade, never open or enlarge one. Low-confidence and stale
sentiment is ignored, so currencies without news can never block trades.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from fxbot.ai.openrouter import AiResult, OpenRouterClient
from fxbot.ai.schemas import SentimentReport
from fxbot.config import SentimentCfg
from fxbot.news.calendar import METALS, symbol_currencies
from fxbot.news.rss import HeadlineItem

SYSTEM = (
    "You analyse market news headlines for a gold (XAUUSD) trader. Score only XAU (gold) and USD, nothing else. "
    "For XAU judge the gold drivers: the expected Fed "
    "rate path, real yields (falling real yields are bullish gold), the US dollar (a weaker dollar is bullish "
    "gold), risk-off moves and geopolitical stress (safe-haven demand is bullish gold), central bank gold "
    "buying, and gold ETF flows. For USD judge the dollar itself. Give each a score from -1 (bearish for it) to "
    "+1 (bullish), a confidence from 0 to 1, and up to 3 short drivers paraphrased from the headlines. Use low "
    "confidence (below 0.2) when the headlines say little or nothing about it. Judge only from the headlines "
    "given; do not invent news."
)


@dataclass(frozen=True)
class SentimentSnapshot:
    at: datetime  # UTC
    scores: dict[str, tuple[float, float]]  # currency -> (score, confidence)
    drivers: dict[str, list[str]]
    headline_count: int
    model: str


def build_prompt(headlines: list[HeadlineItem], now: datetime, cfg: SentimentCfg) -> str:
    recent = sorted((h for h in headlines if now - h.published <= timedelta(hours=cfg.lookback_hours)),
                    key=lambda h: h.published)
    recent = recent[-cfg.max_headlines :]  # keep the newest
    lines = [f"- [{h.published:%H:%M} UTC] {h.title}" for h in recent]
    return f"Headlines from the last {cfg.lookback_hours} hours (now {now:%Y-%m-%d %H:%M} UTC):\n" + "\n".join(lines)


async def score_headlines(client: OpenRouterClient, model: str, headlines: list[HeadlineItem], cfg: SentimentCfg,
                          now: datetime | None = None) -> tuple[SentimentSnapshot, AiResult]:
    now = now or datetime.now(UTC)
    res = await client.structured(model, SYSTEM, build_prompt(headlines, now, cfg), SentimentReport)
    return to_snapshot(res.value, now, len(headlines), res.served_model), res


def normalise_code(raw: str) -> str:
    """The LLM sometimes labels codes like "XAU (GOLD)" or "Gold". Reduce to the 3-letter code the filter uses."""
    s = raw.upper().strip()
    if s.startswith("GOLD"):
        return "XAU"
    head = re.match(r"[A-Z]{3}(?![A-Z])", s)
    return head.group(0) if head else s


def to_snapshot(report: SentimentReport, at: datetime, n: int, model: str) -> SentimentSnapshot:
    scores, drivers = {}, {}
    for c in report.currencies:
        code = normalise_code(c.currency)
        if code in scores and scores[code][1] >= float(c.confidence):
            continue  # duplicate label for the same code: keep the more confident entry
        scores[code] = (float(c.score), float(c.confidence))
        drivers[code] = list(c.key_drivers)[:3]
    return SentimentSnapshot(at, scores, drivers, n, model)


def usable_scores(snap: SentimentSnapshot | None, cfg: SentimentCfg, now: datetime) -> dict[str, float]:
    """Confidence-weighted scores that are fresh and confident enough to use."""
    if snap is None or now - snap.at > timedelta(minutes=cfg.max_age_minutes):
        return {}
    return {c: round(s * conf, 3) for c, (s, conf) in snap.scores.items() if conf >= cfg.min_confidence}


@dataclass(frozen=True)
class SentimentDecision:
    factor: float  # 1.0 keep, 0.5 half, 0.0 skip
    pair_score: float | None  # signed for the trade direction: negative = sentiment against the trade
    reason: str


def symbol_score(symbol: str, scores: dict[str, float], cfg: SentimentCfg) -> float | None:
    """Confidence-weighted sentiment for the symbol, positive = bullish. None when nothing is usable.
    Gold: the XAU score plus the inverted USD score at ``usd_weight``. Forex: base minus quote."""
    base, quote = symbol_currencies(symbol)
    if base not in scores and quote not in scores:
        return None
    weight = cfg.usd_weight if base in METALS else 1.0
    return scores.get(base, 0.0) - weight * scores.get(quote, 0.0)


def sentiment_filter(symbol: str, direction: str, scores: dict[str, float], cfg: SentimentCfg) -> SentimentDecision:
    pair = symbol_score(symbol, scores, cfg)
    if pair is None:
        return SentimentDecision(1.0, None, "no usable sentiment")
    signed = pair if direction == "buy" else -pair
    if signed <= -cfg.strong:
        return SentimentDecision(0.0, signed, f"strong sentiment against the trade ({signed:+.2f})")
    if signed <= -cfg.moderate:
        return SentimentDecision(0.5, signed, f"moderate sentiment against the trade ({signed:+.2f})")
    return SentimentDecision(1.0, signed, f"sentiment {signed:+.2f} does not oppose the trade")
