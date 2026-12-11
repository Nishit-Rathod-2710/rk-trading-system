"""Phase 0 spike: verify Jev (Decisions API) and the news LLM (chat completions) through OpenRouter.

Checks:
  * Jev answers come from a real Jev model (served model and provider are printed)
  * gate decisions are sensible and consistent across repeats on 3 sample snapshots
  * the sentiment LLM returns valid typed JSON
  * latency and cost per call

Run:  .venv\\Scripts\\python.exe scripts\\spike_openrouter.py [--repeats 3]
Needs OPENROUTER_API_KEY in .env. Costs well under one cent.
"""

from __future__ import annotations

import argparse
import statistics
from collections import Counter

from fxbot.ai.jev import JevClient, JevError
from fxbot.ai.jev_gate import JevGate
from fxbot.ai.openrouter import AiCallError, OpenRouterClient
from fxbot.ai.schemas import SentimentReport
from fxbot.config import load_secrets, load_settings

SNAPSHOTS = {
    "strong_long": {
        "symbol": "EURUSD", "direction": "buy", "rule_score": 0.86,
        "checks": {"h1_trend": "up", "ema_stack_bullish": True, "fib_zone": "0.618", "ema21_rejection": True,
                   "supertrend_agrees": True, "macd_agrees": True, "volume_above_avg": True},
        "reward_risk": 2.1, "dist_to_opposing_sr_atr": 2.4, "volatility_regime": "normal", "spread_points": 8,
        "sentiment": {"EUR": 0.3, "USD": -0.2}, "minutes_to_next_high_impact_news": 600, "recent_streak": "W2",
    },
    "weak_counter_trend": {
        "symbol": "GBPUSD", "direction": "sell", "rule_score": 0.61,
        "checks": {"h1_trend": "up", "ema_stack_bullish": False, "fib_zone": "0.382", "ema21_rejection": True,
                   "supertrend_agrees": False, "macd_agrees": True, "volume_above_avg": False},
        "reward_risk": 1.6, "dist_to_opposing_sr_atr": 0.7, "volatility_regime": "high", "spread_points": 15,
        "sentiment": {"GBP": 0.5, "USD": -0.1}, "minutes_to_next_high_impact_news": 50, "recent_streak": "L3",
    },
    "news_heavy": {
        "symbol": "USDJPY", "direction": "buy", "rule_score": 0.74,
        "checks": {"h1_trend": "up", "ema_stack_bullish": True, "fib_zone": "0.5", "ema21_rejection": True,
                   "supertrend_agrees": True, "macd_agrees": False, "volume_above_avg": True},
        "reward_risk": 1.8, "dist_to_opposing_sr_atr": 1.5, "volatility_regime": "elevated", "spread_points": 12,
        "sentiment": {"USD": -0.7, "JPY": 0.6}, "minutes_to_next_high_impact_news": 35, "recent_streak": "W1",
    },
}

HEADLINES = [
    "Fed's Waller says further rate cuts may be appropriate as labour market cools",
    "ECB holds rates, Lagarde signals data-dependent path into 2027",
    "US core PCE rises 0.3% m/m, slightly above expectations",
    "Bank of Japan's Ueda hints at another hike if wage growth holds",
    "UK retail sales fall more than forecast in October",
    "Dollar slips as Treasury yields ease after soft jobless claims",
]

SENTIMENT_SYSTEM = (
    "You analyse forex news headlines. For each currency mentioned (USD, EUR, GBP, JPY, AUD, CAD, CHF, NZD), "
    "give a sentiment score from -1 (bearish for that currency) to +1 (bullish), a confidence, and up to 3 "
    "short drivers quoted or paraphrased from the headlines. Do not invent news."
)


def run_jev(gate: JevGate, repeats: int) -> None:
    print(f"=== Jev gate: {gate.client.model} (Decisions API) ===")
    for name, snap in SNAPSHOTS.items():
        actions, confs, lat, costs, served = Counter(), [], [], [], Counter()
        last = None
        for _ in range(repeats):
            try:
                v = gate.evaluate_sync(snap, session_id="spike")
            except JevError as e:
                print(f"  {name}: ERROR {e}")
                continue
            last = v
            actions[v.action] += 1
            confs.append(v.confidence10)
            lat.append(v.result.latency_ms)
            served[f"{v.result.served_model} ({v.result.provider})"] += 1
            if v.result.cost_usd is not None:
                costs.append(v.result.cost_usd)
        if last:
            print(f"  {name:19} actions={dict(actions)} conf10={confs} decision_probs={last.decision_probs} "
                  f"trend_p={last.trend_aligned_p} news={last.news_risk}")
            print(f"  {'':19} latency_med={statistics.median(lat)}ms cost_avg=${statistics.mean(costs):.7f} "
                  f"served_by={dict(served)}")


def run_sentiment(client: OpenRouterClient, model: str) -> None:
    print(f"\n=== News sentiment LLM: {model} ===")
    user = "Headlines (last 6 hours):\n" + "\n".join(f"- {h}" for h in HEADLINES)
    try:
        r = client.structured_sync(model, SENTIMENT_SYSTEM, user, SentimentReport)
    except AiCallError as e:
        print(f"  ERROR {e}")
        return
    for c in r.value.currencies:
        print(f"  {c.currency}: score={c.score:+.2f} conf={c.confidence:.2f} drivers={c.key_drivers}")
    print(f"  served_by={r.served_model} latency={r.latency_ms}ms cost={r.cost_usd} "
          f"tokens={r.prompt_tokens}/{r.completion_tokens}")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--repeats", type=int, default=3)
    args = ap.parse_args()

    settings, _ = load_settings()
    secrets = load_secrets()
    if not secrets.openrouter_api_key:
        print("OPENROUTER_API_KEY missing in .env")
        return 1
    key = secrets.openrouter_api_key.get_secret_value()
    jev = JevClient(key, settings.ai.jev_model, settings.ai.jev_base, timeout=60)
    run_jev(JevGate(jev, settings.ai.confidence), args.repeats)
    jev.close()
    run_sentiment(OpenRouterClient(key, settings.ai.base_url, timeout=60), settings.ai.llm_model)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
