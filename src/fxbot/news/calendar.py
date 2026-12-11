"""Economic calendar events and news blackout windows.

Used live (events from the ForexFactory weekly JSON) and in backtests (historical events).
All event times are real UTC.
"""

from __future__ import annotations

import bisect
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from fxbot.config import NewsCfg

# Map of currency -> pairs it affects is derived from the symbol name (EURUSD -> EUR, USD). Metals have no
# calendar events of their own (ForexFactory lists none for XAU), so for them ``news.blackout_currencies`` decides.
METALS = {"XAU", "XAG", "XPT", "XPD"}


@dataclass(frozen=True)
class NewsEvent:
    time: datetime  # real UTC, aware
    currency: str
    impact: str  # High | Medium | Low | Holiday
    title: str
    forecast: str | None = None  # Forex Factory consensus, e.g. "0.3%" (the free feed has no "actual")
    previous: str | None = None


def symbol_currencies(symbol: str) -> tuple[str, str]:
    s = symbol.upper()[:6]
    return s[:3], s[3:6]


def news_currencies(symbol: str, cfg: NewsCfg) -> set[str]:
    """Currencies whose events block ``symbol``: both codes of a forex pair; for gold (XAUUSD) the metal plus
    ``blackout_currencies`` (USD by default, optionally CNY)."""
    base, quote = symbol_currencies(symbol)
    if base in METALS:
        return {base, *(c.upper() for c in cfg.blackout_currencies)}
    return {base, quote}


class BlackoutCalendar:
    def __init__(self, events: list[NewsEvent], cfg: NewsCfg):
        self.cfg = cfg
        keep = [e for e in events if self._relevant(e)]
        self.events = sorted(keep, key=lambda e: e.time)
        self._times = [e.time for e in self.events]

    def _relevant(self, e: NewsEvent) -> bool:
        if e.impact == "High":
            return True
        if e.impact == "Medium" and self.cfg.blackout.medium:
            return True
        return any(k.lower() in e.title.lower() for k in self.cfg.always_avoid) and e.impact != "Holiday"

    def blocking_event(self, symbol: str, now_utc: datetime) -> NewsEvent | None:
        before = timedelta(minutes=self.cfg.blackout.high_minutes_before)
        after = timedelta(minutes=self.cfg.blackout.high_minutes_after)
        ccys = news_currencies(symbol, self.cfg)
        lo = bisect.bisect_left(self._times, now_utc - after)
        hi = bisect.bisect_right(self._times, now_utc + before)
        for e in self.events[lo:hi]:
            if e.currency in ccys:
                return e
        return None

    def next_event(self, symbol: str, now_utc: datetime) -> NewsEvent | None:
        ccys = news_currencies(symbol, self.cfg)
        i = bisect.bisect_left(self._times, now_utc)
        for e in self.events[i:]:
            if e.currency in ccys:
                return e
        return None

    def next_high_impact(self, currency: str, now_utc: datetime) -> NewsEvent | None:
        """Next high-impact event of one currency (e.g. USD for the gold Jev snapshot)."""
        i = bisect.bisect_left(self._times, now_utc)
        for e in self.events[i:]:
            if e.currency == currency and e.impact == "High":
                return e
        return None

    def events_view(self, symbol: str, now_utc: datetime, ahead_hours: float = 24, back_hours: float = 3,
                    max_each: int = 4) -> dict:
        """Forex Factory events that matter for ``symbol`` (high impact or on the always-avoid list), for Jev:
        the next ones within ``ahead_hours`` and the ones released in the last ``back_hours``."""
        ccys = news_currencies(symbol, self.cfg)

        def row(e: NewsEvent) -> dict:
            mins = int((e.time - now_utc).total_seconds() // 60)
            d = {"event": e.title, "currency": e.currency, "impact": e.impact,
                 ("minutes_until" if mins >= 0 else "minutes_ago"): abs(mins)}
            if e.forecast:
                d["forecast"] = e.forecast
            if e.previous:
                d["previous"] = e.previous
            return d

        lo = bisect.bisect_left(self._times, now_utc - timedelta(hours=back_hours))
        hi = bisect.bisect_right(self._times, now_utc + timedelta(hours=ahead_hours))
        mine = [e for e in self.events[lo:hi] if e.currency in ccys]
        upcoming = [row(e) for e in mine if e.time >= now_utc][:max_each]
        released = [row(e) for e in reversed(mine) if e.time < now_utc][:max_each]
        return {"source": "Forex Factory calendar",
                "upcoming": upcoming or f"none in the next {ahead_hours:g} hours",
                "just_released": released or f"none in the last {back_hours:g} hours",
                "note": "the feed has forecast and previous only: judge the released figure from the news "
                        "sentiment and the price reaction"}

    def blocker_at(self, now_utc: datetime):
        """A ``NewsBlocker`` callable bound to a fixed time (for risk verification)."""

        def _check(symbol: str) -> tuple[bool, str | None]:
            e = self.blocking_event(symbol, now_utc)
            if e is None:
                return False, None
            mins = int((e.time - now_utc).total_seconds() // 60)
            when = f"in {mins} min" if mins >= 0 else f"{-mins} min ago"
            return True, f"{e.currency} {e.title} ({e.impact}) {when}"

        return _check


def parse_forexfactory(items: list[dict]) -> list[NewsEvent]:
    """Parse the ForexFactory weekly JSON export (dates carry their own UTC offset)."""
    out = []
    for it in items:
        try:
            t = datetime.fromisoformat(it["date"]).astimezone(UTC)
        except (KeyError, ValueError):
            continue
        out.append(NewsEvent(t, it.get("country", ""), it.get("impact", ""), it.get("title", ""),
                             it.get("forecast") or None, it.get("previous") or None))
    return out
