"""Live news service: ForexFactory calendar, RSS headlines and LLM currency sentiment.

The orchestrator schedules ``refresh_calendar`` (hourly), ``refresh_headlines`` and ``refresh_sentiment``
(every ``sentiment_refresh_minutes``). Everything is persisted in the database, and each calendar download is
also saved under data/news_history/ so future backtests use the real calendar.
"""

from __future__ import annotations

import json
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
from sqlalchemy import select

from fxbot.ai.openrouter import AiCallError, OpenRouterClient
from fxbot.config import Settings
from fxbot.logging_setup import get_logger
from fxbot.news.calendar import BlackoutCalendar, NewsEvent, news_currencies, parse_forexfactory
from fxbot.news.rss import UA, HeadlineItem, fetch_feeds
from fxbot.news.sentiment import SentimentSnapshot, score_headlines, usable_scores
from fxbot.storage.db import Database
from fxbot.storage.models import AiVerdict, Headline
from fxbot.storage.models import NewsEvent as NewsEventRow

log = get_logger(__name__)


class NewsService:
    def __init__(self, settings: Settings, db: Database, llm: OpenRouterClient | None, history_dir: Path,
                 http: httpx.AsyncClient | None = None):
        self.s = settings
        self.db = db
        self.llm = llm
        self.history_dir = history_dir
        self.http = http or httpx.AsyncClient()
        self.calendar = BlackoutCalendar([], settings.news)
        self.calendar_fetched_at: datetime | None = None
        self.calendar_error: str | None = None  # last download error; the blackout then uses stored events
        self.sentiment: SentimentSnapshot | None = None
        self.last_errors: list[str] = []

    # Calendar -----------------------------------------------------------------
    async def refresh_calendar(self, force: bool = False) -> int:
        now = datetime.now(UTC)
        min_gap = timedelta(minutes=max(self.s.news.refresh_minutes, 30))  # the export is rate limited
        if not force and self.calendar_fetched_at and now - self.calendar_fetched_at < min_gap:
            return len(self.calendar.events)
        try:
            r = await self.http.get(self.s.news.forexfactory_url, headers=UA, timeout=30, follow_redirects=True)
            r.raise_for_status()
            items = r.json()
        except Exception as e:
            # The export is rate limited (429) and can be down. Never leave the blackout without events: fall back
            # to the events stored by earlier downloads, then report the failure.
            self.calendar_error = str(e)[:200]
            if not self.calendar.events:
                self.calendar = BlackoutCalendar(self._load_events(now - timedelta(days=2), now + timedelta(days=8)),
                                                 self.s.news)
                log.warning("calendar_from_db", relevant=len(self.calendar.events), error=self.calendar_error)
            raise
        self.calendar_error = None
        events = parse_forexfactory(items)
        self._store_events(events)
        self._save_week(items, events)
        self.calendar = BlackoutCalendar(self._load_events(now - timedelta(days=2), now + timedelta(days=8)),
                                         self.s.news)
        self.calendar_fetched_at = now
        log.info("calendar_refreshed", events=len(events), relevant=len(self.calendar.events))
        return len(self.calendar.events)

    def _store_events(self, events: list[NewsEvent]) -> None:
        with self.db.session() as s:
            for e in events:
                key = f"{e.time.isoformat()}|{e.currency}|{e.title}"[:64]
                row = s.scalar(select(NewsEventRow).where(NewsEventRow.key == key))
                if row is None:
                    s.add(NewsEventRow(event_time=e.time, currency=e.currency, impact=e.impact, title=e.title,
                                       key=key, forecast=e.forecast, previous=e.previous))
                else:
                    row.impact = e.impact
                    row.forecast, row.previous = e.forecast or row.forecast, e.previous or row.previous

    def _load_events(self, start: datetime, end: datetime) -> list[NewsEvent]:
        with self.db.session() as s:
            rows = s.scalars(select(NewsEventRow).where(NewsEventRow.event_time >= start,
                                                        NewsEventRow.event_time <= end)).all()
            return [NewsEvent(_aware(r.event_time), r.currency, r.impact, r.title, r.forecast, r.previous)
                    for r in rows]

    def _save_week(self, items: list, events: list[NewsEvent]) -> None:
        if not events:
            return
        monday = min(e.time for e in events).date()
        self.history_dir.mkdir(parents=True, exist_ok=True)
        (self.history_dir / f"ff_week_{monday:%Y-%m-%d}.json").write_text(json.dumps(items), encoding="utf-8")

    # Headlines ------------------------------------------------------------------
    async def refresh_headlines(self) -> int:
        items, errors = await fetch_feeds(self.s.news.rss_feeds, self.http)
        self.last_errors = errors
        for err in errors:
            log.warning("rss_feed_error", error=err)
        new = 0
        with self.db.session() as s:
            # Check the fetched hashes against the whole table: feeds can re-serve old items.
            hashes = [it.hash for it in items]
            known: set[str] = set()
            for i in range(0, len(hashes), 500):
                known |= set(s.scalars(select(Headline.hash).where(Headline.hash.in_(hashes[i:i + 500]))).all())
            for it in items:
                if it.hash in known:
                    continue
                s.add(Headline(published_at=it.published, source=it.source, title=it.title, link=it.link,
                               hash=it.hash, currencies=list(it.currencies)))
                known.add(it.hash)
                new += 1
        log.info("headlines_refreshed", fetched=len(items), new=new, feed_errors=len(errors))
        return new

    def recent_headlines(self, hours: int) -> list[HeadlineItem]:
        since = datetime.now(UTC) - timedelta(hours=hours)
        with self.db.session() as s:
            rows = s.scalars(select(Headline).where(Headline.published_at >= since)
                             .order_by(Headline.published_at)).all()
            return [HeadlineItem(_aware(r.published_at), r.source, r.title, r.link, r.hash, tuple(r.currencies))
                    for r in rows]

    # Sentiment ------------------------------------------------------------------
    async def refresh_sentiment(self) -> SentimentSnapshot | None:
        if self.llm is None:
            return None
        cfg = self.s.news.sentiment
        heads = self.recent_headlines(cfg.lookback_hours)
        if not heads:
            log.info("sentiment_skipped", reason="no recent headlines")
            return self.sentiment
        started = time.perf_counter()
        try:
            snap, res = await score_headlines(self.llm, self.s.ai.llm_model, heads, cfg)
        except AiCallError as e:
            self._log_ai(ok=False, error=str(e)[:500], latency=int((time.perf_counter() - started) * 1000))
            log.warning("sentiment_failed", error=str(e)[:200])
            return self.sentiment
        self.sentiment = snap
        self._log_ai(ok=True, response=res.value.model_dump(), served=res.served_model, latency=res.latency_ms,
                     cost=res.cost_usd, n=len(heads))
        log.info("sentiment_refreshed", headlines=len(heads), cost=res.cost_usd,
                 usable=usable_scores(snap, cfg, datetime.now(UTC)))
        return snap

    def _log_ai(self, ok: bool, response: dict | None = None, served: str | None = None, latency: int | None = None,
                cost: float | None = None, error: str | None = None, n: int = 0) -> None:
        with self.db.session() as s:
            s.add(AiVerdict(kind="sentiment", model=served or self.s.ai.llm_model, request={"headlines": n},
                            response=response or {}, ok=ok, error=error, latency_ms=latency, cost_usd=cost))

    def relevant_currencies(self) -> set[str]:
        """Currencies that matter for the traded symbols: for gold XAU and USD (``news.blackout_currencies``)."""
        return set().union(*(news_currencies(sym, self.s.news) for sym in self.s.symbols))

    def usable_sentiment(self) -> dict[str, float]:
        keep = self.relevant_currencies()
        return {c: v for c, v in usable_scores(self.sentiment, self.s.news.sentiment, datetime.now(UTC)).items()
                if c in keep}

    async def aclose(self) -> None:
        await self.http.aclose()


def _aware(dt: datetime) -> datetime:
    """SQLite drops tzinfo: values are stored in UTC."""
    return dt if dt.tzinfo else dt.replace(tzinfo=UTC)
