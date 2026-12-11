"""Phase 0 spike: fetch the ForexFactory calendar and test candidate RSS feeds.

Run:  .venv\\Scripts\\python.exe scripts\\spike_news.py
The ForexFactory export is rate limited, so this fetches it once and caches it in data/.
"""

from __future__ import annotations

import json
import time
from collections import Counter
from datetime import UTC, datetime

import feedparser
import httpx

from fxbot.config import PROJECT_ROOT, load_settings

CANDIDATE_FEEDS = [
    "https://www.fxstreet.com/rss/news",
    "https://www.forexlive.com/feed/news",
    "https://investinglive.com/feed/news",
    "https://www.investing.com/rss/news_1.rss",
    "https://www.investing.com/rss/news_95.rss",
    "https://www.dailyfx.com/feeds/market-news",
    "https://feeds.content.dowjones.io/public/rss/mw_marketpulse",
    "https://www.ecb.europa.eu/rss/press.html",
    "https://www.federalreserve.gov/feeds/press_all.xml",
]
UA = {"User-Agent": "Mozilla/5.0 (fxbot news spike)"}


def check_calendar(url: str) -> None:
    cache = PROJECT_ROOT / "data" / "ff_calendar_thisweek.json"
    cache.parent.mkdir(exist_ok=True)
    if cache.exists() and time.time() - cache.stat().st_mtime < 3600:
        events = json.loads(cache.read_text(encoding="utf-8"))
        print(f"ForexFactory: using cache ({cache})")
    else:
        r = httpx.get(url, headers=UA, timeout=30, follow_redirects=True)
        print(f"ForexFactory: HTTP {r.status_code}, {len(r.content)} bytes")
        r.raise_for_status()
        events = r.json()
        cache.write_text(json.dumps(events), encoding="utf-8")
    impacts = Counter(e.get("impact") for e in events)
    print(f"  events={len(events)} impacts={dict(impacts)} keys={sorted(events[0].keys()) if events else []}")
    now = datetime.now(UTC)
    upcoming = [e for e in events if e.get("impact") == "High" and datetime.fromisoformat(e["date"]) > now]
    for e in upcoming[:8]:
        print(f"  HIGH {e['date']} {e['country']:3} {e['title']}")


def check_feeds() -> list[str]:
    good = []
    print("\nRSS feeds:")
    for url in CANDIDATE_FEEDS:
        try:
            r = httpx.get(url, headers=UA, timeout=20, follow_redirects=True)
            feed = feedparser.parse(r.content)
            n = len(feed.entries)
            newest = feed.entries[0].get("published", feed.entries[0].get("updated", "?")) if n else "-"
            status = "OK " if r.status_code == 200 and n > 0 else "BAD"
            print(f"  {status} HTTP {r.status_code} items={n:3} newest={newest}  {url}")
            if status == "OK ":
                good.append(url)
                print(f"        e.g. {feed.entries[0].get('title', '')[:100]}")
        except Exception as e:
            print(f"  BAD {type(e).__name__}: {e}  {url}")
    return good


def main() -> int:
    settings, _ = load_settings()
    check_calendar(settings.news.forexfactory_url)
    good = check_feeds()
    print("\nWorking feeds:", json.dumps(good, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
