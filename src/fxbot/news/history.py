"""Historical high-impact events for backtests.

There is no free archive of the full economic calendar, so backtests use:
  * real ForexFactory weekly exports saved under data/news_history/ (the live system keeps
    adding these from now on), plus
  * APPROXIMATE generated events for the two biggest USD releases before that:
      - US Non-Farm Payrolls: first Friday of the month, 08:30 New York (rule of thumb; holiday
        shifts and the 2025 shutdown delays are not modelled)
      - FOMC rate decisions: 14:00 New York on the scheduled dates below (from the Fed's published
        calendars; treat as approximate until checked against federalreserve.gov)
Reports say clearly that the news filter in backtests is approximate.
"""

from __future__ import annotations

import json
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path

from fxbot.news.calendar import NewsEvent, parse_forexfactory
from fxbot.timeutil import NEW_YORK

FOMC_DECISION_DATES = [
    "2023-02-01", "2023-03-22", "2023-05-03", "2023-06-14", "2023-07-26", "2023-09-20", "2023-11-01",
    "2023-12-13",
    "2024-01-31", "2024-03-20", "2024-05-01", "2024-06-12", "2024-07-31", "2024-09-18", "2024-11-07",
    "2024-12-18",
    "2025-01-29", "2025-03-19", "2025-05-07", "2025-06-18", "2025-07-30", "2025-09-17", "2025-10-29",
    "2025-12-10",
    "2026-01-28", "2026-03-18", "2026-04-29", "2026-06-17", "2026-07-29", "2026-09-16", "2026-10-28",
    "2026-12-09",
]


def _ny(d: date, t: time) -> datetime:
    return datetime.combine(d, t, tzinfo=NEW_YORK).astimezone(UTC)


def nfp_events(start: date, end: date) -> list[NewsEvent]:
    out = []
    y, m = start.year, start.month
    while date(y, m, 1) <= end:
        d = date(y, m, 1)
        d += timedelta(days=(4 - d.weekday()) % 7)  # first Friday
        if start <= d <= end:
            out.append(NewsEvent(_ny(d, time(8, 30)), "USD", "High", "Non-Farm Employment Change (approx)"))
        m += 1
        if m == 13:
            y, m = y + 1, 1
    return out


def fomc_events(start: date, end: date) -> list[NewsEvent]:
    out = []
    for s in FOMC_DECISION_DATES:
        d = date.fromisoformat(s)
        if start <= d <= end:
            out.append(NewsEvent(_ny(d, time(14, 0)), "USD", "High", "FOMC Federal Funds Rate (approx)"))
    return out


def saved_forexfactory(folder: Path) -> list[NewsEvent]:
    events: list[NewsEvent] = []
    if folder.exists():
        for f in sorted(folder.glob("*.json")):
            events += parse_forexfactory(json.loads(f.read_text(encoding="utf-8")))
    return events


def historical_events(start: date, end: date, ff_folder: Path | None = None) -> tuple[list[NewsEvent], str]:
    """Events for a backtest window and a short description of their source."""
    real = saved_forexfactory(ff_folder) if ff_folder else []
    real_start = min((e.time.date() for e in real), default=None)
    approx_end = (real_start - timedelta(days=1)) if real_start else end
    approx = nfp_events(start, min(end, approx_end)) + fomc_events(start, min(end, approx_end))
    src = "approximate (NFP first-Friday rule + FOMC dates)"
    if real:
        src += f", real ForexFactory calendar from {real_start}"
    return sorted(approx + real, key=lambda e: e.time), src
