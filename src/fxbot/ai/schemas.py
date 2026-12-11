"""Typed LLM output schemas (OpenRouter chat completions with JSON-schema outputs).

Jev's trade-gate questions live in ``fxbot.ai.jev_gate`` (Decisions API, not chat completions).
"""

from __future__ import annotations

from pydantic import BaseModel, Field


class CurrencySentiment(BaseModel):
    currency: str = Field(description="ISO currency code, e.g. USD")
    score: float = Field(ge=-1, le=1, description="-1 very bearish, 0 neutral, +1 very bullish for this currency")
    confidence: float = Field(ge=0, le=1)
    key_drivers: list[str] = Field(description="Up to 3 short drivers taken from the headlines")


class SentimentReport(BaseModel):
    currencies: list[CurrencySentiment]
