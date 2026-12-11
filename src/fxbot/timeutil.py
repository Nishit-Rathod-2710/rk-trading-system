"""Broker server time <-> UTC.

MetaQuotes-Demo runs on "New York + 7h" (so the New York 17:00 close is server midnight):
UTC+2 in US winter, UTC+3 in US summer. Verified 2026-11-09: every weekly open in 2025-2026,
including the weeks when US and EU daylight saving disagree, is Monday 00:00 server time.

MT5 bar and tick times are server wall-clock times stored as if they were UTC epochs. Our
DataFrames therefore carry a "fake UTC" index; these helpers convert to and from real UTC.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

import pandas as pd

NEW_YORK = ZoneInfo("America/New_York")
SERVER_SHIFT = timedelta(hours=7)


def utc_to_server(dt: datetime) -> datetime:
    """Real UTC (aware) -> server wall time, returned as a 'fake UTC' aware datetime like MT5 bars."""
    if dt.tzinfo is None:
        raise ValueError("datetime must be timezone-aware")
    ny = dt.astimezone(NEW_YORK)
    return (ny.replace(tzinfo=None) + SERVER_SHIFT).replace(tzinfo=UTC)


def server_to_utc(dt: datetime) -> datetime:
    """'Fake UTC' server time (as on MT5 bars) -> real UTC."""
    naive_ny = dt.replace(tzinfo=None) - SERVER_SHIFT
    return naive_ny.replace(tzinfo=NEW_YORK).astimezone(UTC)


def server_offset(dt_utc: datetime) -> timedelta:
    return utc_to_server(dt_utc).replace(tzinfo=None) - dt_utc.astimezone(UTC).replace(tzinfo=None)


def server_index_to_utc(index: pd.DatetimeIndex) -> pd.DatetimeIndex:
    naive = index.tz_localize(None) - pd.Timedelta(SERVER_SHIFT)
    return naive.tz_localize(NEW_YORK, ambiguous="NaT", nonexistent="shift_forward").tz_convert(UTC)
