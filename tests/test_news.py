from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta

import httpx
import pytest

from fxbot.ai.schemas import CurrencySentiment, SentimentReport
from fxbot.config import SentimentCfg, load_settings
from fxbot.news.rss import headline_hash, parse_feed, tag_currencies
from fxbot.news.sentiment import SentimentSnapshot, build_prompt, sentiment_filter, to_snapshot, usable_scores
from fxbot.news.service import NewsService
from fxbot.storage.db import Database

RSS = b"""<?xml version="1.0"?><rss version="2.0"><channel><title>t</title>
<item><title>Fed's Waller says more tightening needed</title><link>https://x/1</link>
<pubDate>Tue, 10 Nov 2026 09:30:00 GMT</pubDate></item>
<item><title>EUR/USD holds gains ahead of US CPI</title><link>https://x/2</link>
<pubDate>Tue, 10 Nov 2026 09:20:00 GMT</pubDate></item>
<item><title>Join us for the weekly webinar</title><pubDate>Tue, 10 Nov 2026 09:10:00 GMT</pubDate></item>
</channel></rss>"""

NOW = datetime(2026, 11, 10, 10, 0, tzinfo=UTC)


# Tagging ----------------------------------------------------------------------
@pytest.mark.parametrize("title,expected", [
    ("Fed's Waller says more tightening needed", ("USD",)),
    ("EUR/USD holds gains ahead of US CPI", ("EUR", "USD")),
    ("Join us for the weekly webinar", ()),
    ("BoE's Lombardelli would not rule out a hike; UK gilts slide", ("GBP",)),
    ("Gold slides below $4,100 as yen firms", ("JPY", "XAU")),
    ("France election worries weigh", ("EUR",)),
    ("USDJPY jumps", ("JPY", "USD")),
])
def test_tag_currencies(title, expected):
    assert tag_currencies(title) == expected


def test_hash_ignores_case_and_punctuation():
    assert headline_hash("Fed holds rates!") == headline_hash("fed  holds rates")


def test_parse_feed():
    items = parse_feed(RSS, "x", now=NOW)
    assert len(items) == 3
    assert items[0].published == datetime(2026, 11, 10, 9, 30, tzinfo=UTC)
    assert items[1].currencies == ("EUR", "USD")


# Sentiment ------------------------------------------------------------------------
CFG = SentimentCfg(min_confidence=0.4, max_age_minutes=120, strong=0.6, moderate=0.3)


def snap(scores, at=NOW):
    return SentimentSnapshot(at, scores, {}, 10, "m")


def test_usable_scores_drop_low_confidence_and_stale():
    s = snap({"USD": (0.5, 0.8), "AUD": (0.9, 0.1)})
    assert usable_scores(s, CFG, NOW) == {"USD": 0.4}
    assert usable_scores(s, CFG, NOW + timedelta(minutes=121)) == {}
    assert usable_scores(None, CFG, NOW) == {}


def test_sentiment_filter_thresholds():
    # EURUSD buy with EUR -0.4 and USD +0.3 -> pair -0.7 against: skip
    assert sentiment_filter("EURUSD", "buy", {"EUR": -0.4, "USD": 0.3}, CFG).factor == 0.0
    # Same sentiment helps a sell
    assert sentiment_filter("EURUSD", "sell", {"EUR": -0.4, "USD": 0.3}, CFG).factor == 1.0
    # Moderate against: half
    assert sentiment_filter("USDJPY", "buy", {"USD": -0.2, "JPY": 0.2}, CFG).factor == 0.5
    # Nothing usable: unchanged
    d = sentiment_filter("AUDUSD", "buy", {}, CFG)
    assert d.factor == 1.0 and d.pair_score is None
    # Gold uses XAU
    assert sentiment_filter("XAUUSD", "buy", {"XAU": -0.7}, CFG).factor == 0.0


def test_to_snapshot_and_prompt_window():
    rep = SentimentReport(currencies=[CurrencySentiment(currency="usd", score=0.2, confidence=0.7,
                                                        key_drivers=["a", "b", "c", "d"])])
    s = to_snapshot(rep, NOW, 5, "m")
    assert s.scores == {"USD": (0.2, 0.7)} and len(s.drivers["USD"]) == 3
    items = parse_feed(RSS, "x", now=NOW)
    old = parse_feed(RSS.replace(b"10 Nov 2026 09", b"09 Nov 2026 01"), "x", now=NOW)
    prompt = build_prompt(old + items, NOW, SentimentCfg(lookback_hours=6, max_headlines=2))
    assert prompt.count("\n- ") == 2 and "webinar" not in prompt  # only the 2 newest within 6 h


# Service with a fake HTTP transport --------------------------------------------
# Dates relative to today: the service only keeps events from 2 days ago to 8 days ahead.
CPI_UTC = (datetime.now(UTC) + timedelta(days=1)).replace(hour=13, minute=30, second=0, microsecond=0)
FF = [
    {"title": "CPI m/m", "country": "USD", "date": CPI_UTC.isoformat(), "impact": "High"},
    {"title": "Retail Sales", "country": "AUD", "date": (CPI_UTC + timedelta(days=1)).isoformat(), "impact": "Low"},
]


def fake_http() -> httpx.AsyncClient:
    def handler(request: httpx.Request) -> httpx.Response:
        if "faireconomy" in request.url.host:
            return httpx.Response(200, json=FF)
        if "bad" in request.url.host:
            return httpx.Response(500)
        return httpx.Response(200, content=RSS)

    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


async def test_service_calendar_and_headlines(tmp_path):
    s, _ = load_settings()
    s = s.model_copy(deep=True)
    s.news.rss_feeds = ["https://good.example/rss", "https://good2.example/rss", "https://bad.example/rss"]
    svc = NewsService(s, Database(tmp_path / "n.db"), None, tmp_path / "hist", http=fake_http())
    n = await svc.refresh_calendar(force=True)
    assert n == 2  # the high-impact CPI, and Retail Sales from the always-avoid list (AUD: does not block gold)
    assert list((tmp_path / "hist").glob("ff_week_*.json"))
    cpi = CPI_UTC
    assert svc.calendar.blocking_event("EURUSD", cpi - timedelta(minutes=10)) is not None
    # Same items from two feeds are stored once; the failing feed is reported, not fatal.
    new = await svc.refresh_headlines()
    assert new == 3 and len(svc.last_errors) == 1
    assert await svc.refresh_headlines() == 0
    assert await svc.refresh_sentiment() is None  # no LLM configured
    await svc.aclose()


def test_saved_week_feeds_backtest_history(tmp_path):
    from fxbot.news.history import saved_forexfactory

    (tmp_path / "ff_week_2026-11-09.json").write_text(json.dumps(FF), encoding="utf-8")
    events = saved_forexfactory(tmp_path)
    assert len(events) == 2 and events[0].time == CPI_UTC


async def test_old_items_are_not_reinserted(tmp_path):
    """Regression: a feed re-serving an item older than a few days must not hit the unique constraint."""
    s, _ = load_settings()
    s = s.model_copy(deep=True)
    old = RSS.replace(b"10 Nov 2026", b"18 Sep 2026")
    s.news.rss_feeds = ["https://good.example/rss"]
    http = httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(200, content=old)))
    svc = NewsService(s, Database(tmp_path / "n.db"), None, tmp_path / "hist", http=http)
    assert await svc.refresh_headlines() == 3
    assert await svc.refresh_headlines() == 0
    await svc.aclose()


def test_to_snapshot_normalises_llm_currency_labels():
    """Seen live: DeepSeek labels gold "XAU (GOLD)", which the gold filter (keyed on "XAU") never found."""
    rep = SentimentReport(currencies=[
        CurrencySentiment(currency="XAU (GOLD)", score=-0.85, confidence=0.8, key_drivers=["a"]),
        CurrencySentiment(currency=" usd ", score=0.9, confidence=0.7, key_drivers=["b"]),
        CurrencySentiment(currency="Gold", score=0.1, confidence=0.2, key_drivers=[]),
    ])
    snap = to_snapshot(rep, datetime.now(UTC), 10, "m")
    assert set(snap.scores) == {"XAU", "USD"}
    assert snap.scores["USD"] == (0.9, 0.7)
    assert snap.scores["XAU"] == (-0.85, 0.8)  # the low-confidence "Gold" duplicate does not overwrite it


async def test_calendar_429_falls_back_to_stored_events(tmp_path):
    """Regression (2026-11-16): a 429 at startup left the blackout with no events, so trades could go through right
    before CPI. A failed download must fall back to the events stored by earlier downloads."""
    s, _ = load_settings()
    s = s.model_copy(deep=True)
    db = Database(tmp_path / "n.db")
    first = NewsService(s, db, None, tmp_path / "hist", http=fake_http())
    await first.refresh_calendar(force=True)
    await first.aclose()
    limited = httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(429)))
    svc = NewsService(s, db, None, tmp_path / "hist", http=limited)  # a restart: fresh, empty calendar
    with pytest.raises(httpx.HTTPStatusError):
        await svc.refresh_calendar(force=True)
    assert svc.calendar_error and svc.calendar_fetched_at is None
    assert svc.calendar.blocking_event("EURUSD", CPI_UTC - timedelta(minutes=10)) is not None
    await svc.aclose()
