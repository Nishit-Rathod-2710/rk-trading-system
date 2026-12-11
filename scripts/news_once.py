"""Phase 5 check: run one live news cycle (calendar, headlines, DeepSeek sentiment) and print the result.

Uses a separate database (data/news_check.db) so it never touches the trading database.
Run:  .venv\\Scripts\\python.exe scripts\\news_once.py
Costs one LLM call (about $0.0005).
"""

from __future__ import annotations

import asyncio
from collections import Counter
from datetime import UTC, datetime

from fxbot.ai.openrouter import OpenRouterClient
from fxbot.backtest.data import NEWS_DIR
from fxbot.config import PROJECT_ROOT, load_secrets, load_settings
from fxbot.news.sentiment import sentiment_filter
from fxbot.news.service import NewsService
from fxbot.storage.db import Database


async def main() -> int:
    settings, _ = load_settings()
    secrets = load_secrets()
    llm = OpenRouterClient(secrets.openrouter_api_key.get_secret_value(), settings.ai.base_url, timeout=90)
    svc = NewsService(settings, Database(PROJECT_ROOT / "data" / "news_check.db"), llm, NEWS_DIR)
    try:
        n = await svc.refresh_calendar(force=True)
        now = datetime.now(UTC)
        print(f"Calendar: {n} relevant events (high impact or always-avoid)")
        for sym in settings.symbols:
            nxt = svc.calendar.next_event(sym, now)
            blk = svc.calendar.blocking_event(sym, now)
            print(f"  {sym}: next {nxt.time:%a %d %b %H:%M} UTC {nxt.currency} {nxt.title}" if nxt else
                  f"  {sym}: no upcoming event", "| BLACKOUT NOW" if blk else "")
        new = await svc.refresh_headlines()
        heads = svc.recent_headlines(settings.news.sentiment.lookback_hours)
        tags = Counter(c for h in heads for c in h.currencies)
        print(f"\nHeadlines: {new} new, {len(heads)} in the last {settings.news.sentiment.lookback_hours} h, "
              f"currency tags {dict(tags)}, feed errors {len(svc.last_errors)}")
        for h in heads[-5:]:
            print(f"  [{h.published:%H:%M}] {h.source}: {h.title[:90]} {list(h.currencies)}")
        snap = await svc.refresh_sentiment()
        if snap:
            print(f"\nSentiment ({snap.model}, {snap.headline_count} headlines):")
            for c, (sc, conf) in sorted(snap.scores.items(), key=lambda kv: -kv[1][1]):
                print(f"  {c}: {sc:+.2f} conf {conf:.2f}  {snap.drivers.get(c, [])[:2]}")
            usable = svc.usable_sentiment()
            print(f"Usable (confidence-weighted): {usable}")
            for sym in settings.symbols:
                for d in ("buy", "sell"):
                    f = sentiment_filter(sym, d, usable, settings.news.sentiment)
                    print(f"  {sym} {d:4}: factor {f.factor} ({f.reason})")
    finally:
        await svc.aclose()
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
