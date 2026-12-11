"""Typed events and an in-process pub/sub bus (PLAN section 2.3, item 3).

Every notifier message (trade opened / closed / modified, skipped signal, approval, jump, error, status change) is
published once and fanned out to Telegram, the log and (Phase G4) the dashboard's live feed.

Why each subscriber gets its own bounded queue: ``publish`` is synchronous and never waits, so trading never
blocks on a slow channel (Telegram rate limits, a stalled browser). A full queue drops its *oldest* event and
counts it, so a slow subscriber only loses its own backlog and the others are unaffected.
A ring buffer keeps the last events for late joiners (the dashboard shows history after a reconnect).
"""

from __future__ import annotations

import asyncio
import itertools
from collections import deque
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from typing import Literal

from fxbot.logging_setup import get_logger

log = get_logger(__name__)

EventKind = Literal[
    "trade_opened", "trade_closed", "trade_modified", "signal_skipped", "approval_created", "approval_resolved",
    "jump", "error", "warning", "info", "status_changed",
]
Level = Literal["info", "warning", "error", "critical"]
EVENT_KINDS: frozenset[str] = frozenset(EventKind.__args__)  # type: ignore[attr-defined]


def _now() -> datetime:
    return datetime.now(UTC)


def json_safe(x):
    """Plain JSON types only (datetimes as ISO strings), so events and snapshots go straight to SSE / JSON."""
    if isinstance(x, datetime):
        return x.isoformat()
    if isinstance(x, dict):
        return {str(k): json_safe(v) for k, v in x.items()}
    if isinstance(x, list | tuple | set | frozenset):
        return [json_safe(v) for v in x]
    if x is None or isinstance(x, bool | int | float | str):
        return x
    return str(x)


@dataclass(frozen=True)
class Event:
    """One message for every channel. ``text`` is the same plain text Telegram sends; ``data`` is structured."""

    kind: str
    text: str
    level: str = "info"
    data: dict = field(default_factory=dict)
    actor: str | None = None  # who caused it (telegram:<id>, dashboard:<user>, mt5_panel, system, watchdog, ...)
    time: datetime = field(default_factory=_now)
    id: int = 0  # assigned by the bus, monotonic

    def to_dict(self) -> dict:
        return {"id": self.id, "time": self.time.isoformat(), "kind": self.kind, "level": self.level,
                "text": self.text, "actor": self.actor, "data": json_safe(self.data)}


class Subscription:
    """A subscriber's private queue. Iterate it (``async for ev in sub``) or call ``get``; call ``done`` after
    handling each event so ``join`` (used to flush on shutdown) works."""

    def __init__(self, bus: EventBus, name: str, maxsize: int):
        self.bus = bus
        self.name = name
        self.queue: asyncio.Queue[Event] = asyncio.Queue(maxsize)
        self.dropped = 0
        self.closed = False

    def _offer(self, ev: Event) -> None:
        while True:
            try:
                self.queue.put_nowait(ev)
                return
            except asyncio.QueueFull:
                try:
                    self.queue.get_nowait()
                    self.queue.task_done()
                except asyncio.QueueEmpty:  # pragma: no cover - only if another task drained it meanwhile
                    pass
                self.dropped += 1
                if self.dropped == 1 or self.dropped % 100 == 0:
                    log.warning("event_subscriber_slow", subscriber=self.name, dropped=self.dropped)

    async def get(self) -> Event:
        return await self.queue.get()

    def done(self) -> None:
        self.queue.task_done()

    async def join(self) -> None:
        await self.queue.join()

    def __aiter__(self):
        return self

    async def __anext__(self) -> Event:
        return await self.queue.get()

    def close(self) -> None:
        self.bus.unsubscribe(self)


class EventBus:
    def __init__(self, history: int = 500, queue_size: int = 1000):
        self.queue_size = queue_size
        self._history: deque[Event] = deque(maxlen=history)
        self._subs: list[Subscription] = []
        self._ids = itertools.count(1)

    def subscribe(self, name: str, maxsize: int | None = None, replay: bool = False) -> Subscription:
        """``replay``: start the queue with the buffered history (a late joiner that wants the backlog)."""
        sub = Subscription(self, name, maxsize or self.queue_size)
        if replay:
            for ev in self._history:
                sub._offer(ev)
        self._subs.append(sub)
        return sub

    def unsubscribe(self, sub: Subscription) -> None:
        sub.closed = True
        if sub in self._subs:
            self._subs.remove(sub)

    @property
    def subscribers(self) -> list[Subscription]:
        return list(self._subs)

    def publish(self, ev: Event) -> Event:
        """Stamp the event with the next id, keep it in the history and offer it to every subscriber. Never
        blocks and never raises because of a subscriber."""
        ev = replace(ev, id=next(self._ids))
        self._history.append(ev)
        for sub in list(self._subs):
            sub._offer(ev)
        return ev

    def emit(self, kind: str, text: str, level: str = "info", actor: str | None = None, **data) -> Event:
        return self.publish(Event(kind, text, level, data, actor))

    def history(self, after_id: int = 0, limit: int | None = None, kinds: set[str] | None = None) -> list[Event]:
        out = [e for e in self._history if e.id > after_id and (kinds is None or e.kind in kinds)]
        return out[-limit:] if limit else out

    @property
    def last_id(self) -> int:
        return self._history[-1].id if self._history else 0


async def run_subscriber(sub: Subscription, handler: Callable[[Event], Awaitable[None]]) -> None:
    """Feed every event to ``handler`` until cancelled. A failing handler is logged and skipped, so one bad
    message never stops the channel."""
    async for ev in sub:
        try:
            await handler(ev)
        except asyncio.CancelledError:
            raise
        except Exception as err:
            log.warning("event_handler_failed", subscriber=sub.name, kind=ev.kind, error=str(err)[:200])
        finally:
            sub.done()
