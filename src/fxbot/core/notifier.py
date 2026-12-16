"""Notification interface used by the pipeline, live manager and orchestrator.

``BusNotifier`` publishes every message once on the event bus (``core.events``); Telegram, the console log and
(Phase G4) the dashboard subscribe to it. The ``send`` / ``approval`` interface is unchanged, so callers stay as
they were. ``ConsoleNotifier`` is the in-memory stand-in used by tests.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from datetime import datetime
from typing import Protocol

from fxbot.core.events import Event, EventBus, json_safe
from fxbot.logging_setup import get_logger

log = get_logger(__name__)

# Kind for a plain ``send`` without an explicit one (keeps old call sites working).
KIND_BY_LEVEL = {"error": "error", "critical": "error", "warning": "warning"}


@dataclass
class ApprovalCard:
    id: str
    symbol: str
    direction: str
    entry: float
    sl: float
    tp: float
    lots_full: float
    risk_full: float
    reward_risk: float
    reasons: list[str]
    gate_summary: str  # Jev verdict, or "AI unavailable"
    expires_at: datetime  # UTC
    suggested_factor: float = 1.0
    notes: list[str] = field(default_factory=list)

    def to_dict(self) -> dict:
        return json_safe(asdict(self))

    @classmethod
    def from_dict(cls, d: dict) -> ApprovalCard:
        d = dict(d)
        if isinstance(d.get("expires_at"), str):
            d["expires_at"] = datetime.fromisoformat(d["expires_at"])
        return cls(**{k: d[k] for k in cls.__dataclass_fields__ if k in d})

    def plain_text(self) -> str:
        return (f"APPROVAL NEEDED {self.symbol} {self.direction.upper()}: entry ~{self.entry:.5g}, SL {self.sl:.5g}, "
                f"TP {self.tp:.5g}, R:R {self.reward_risk:.2f}, full size {self.lots_full} lots, "
                f"suggested x{self.suggested_factor}. {self.gate_summary}")


class Notifier(Protocol):
    async def send(self, text: str, level: str = "info", *, kind: str | None = None,
                   data: dict | None = None) -> None: ...

    async def approval(self, card: ApprovalCard) -> None: ...


class BusNotifier:
    """The live notifier: one publish per message, fanned out by the bus."""

    def __init__(self, bus: EventBus):
        self.bus = bus

    async def send(self, text: str, level: str = "info", *, kind: str | None = None, data: dict | None = None,
                   actor: str | None = None) -> None:
        self.bus.publish(Event(kind or KIND_BY_LEVEL.get(level, "info"), text, level, data or {}, actor))

    async def approval(self, card: ApprovalCard) -> None:
        self.bus.publish(Event("approval_created", card.plain_text(), "info", {"approval": card.to_dict()}))

    @property
    def messages(self) -> list[tuple[str, str]]:
        """(level, text) of the buffered events, like ``ConsoleNotifier.messages`` (used by smoke scripts)."""
        return [(e.level, e.text) for e in self.bus.history()]


class ConsoleNotifier:
    def __init__(self):
        self.messages: list[tuple[str, str]] = []
        self.events: list[tuple[str, str, dict]] = []  # (kind, text, data)
        self.cards: list[ApprovalCard] = []

    async def send(self, text: str, level: str = "info", *, kind: str | None = None, data: dict | None = None,
                   actor: str | None = None) -> None:
        self.messages.append((level, text))
        self.events.append((kind or KIND_BY_LEVEL.get(level, "info"), text, data or {}))
        log.info("notify", level=level, text=text)

    async def approval(self, card: ApprovalCard) -> None:
        self.cards.append(card)
        log.info("approval_requested", id=card.id, symbol=card.symbol, direction=card.direction,
                 expires=card.expires_at.isoformat())


def should_announce(ev: Event) -> bool:
    """Which bus events a chat channel (Telegram, a plain notifier) shows as a message: exactly the old notifier
    messages, plus control actions taken on the dashboard. A Telegram user already got a reply for their own
    action, and system actors (watchdog, risk, fail-safe) send their own explicit alert, so control echoes are
    skipped unless they are warnings or worse (Stop All). Approvals and skipped signals are handled separately."""
    if ev.kind in ("signal_skipped", "approval_created", "approval_resolved"):
        return False
    if ev.data.get("origin") == "control":
        return ev.level in ("warning", "error", "critical") or (ev.actor or "").startswith("dashboard")
    return True


# Event data marker for messages the dashboard and the log show but Telegram does not (Nishit, 16 Dec 2026): MT5 and
# system errors (loop errors, watchdog, dashboard and news startup problems) and the daily-minimum "no trade today"
# note. Trade problems (Order FAILED, could not close), jump alerts, the kill switch and loss pauses still go out.
NOT_FOR_TELEGRAM = "not_for_telegram"


def no_telegram(data: dict | None = None) -> dict:
    """``data`` for ``Notifier.send`` that keeps the message off Telegram."""
    return {**(data or {}), NOT_FOR_TELEGRAM: True}


def should_announce_on_telegram(ev: Event) -> bool:
    """``should_announce`` minus the messages marked with ``no_telegram``."""
    return should_announce(ev) and not ev.data.get(NOT_FOR_TELEGRAM)


async def log_event(ev: Event) -> None:
    """Console / file log subscriber (the old ConsoleNotifier output)."""
    if ev.kind == "approval_created":
        a = ev.data.get("approval", {})
        log.info("approval_requested", id=a.get("id"), symbol=a.get("symbol"), direction=a.get("direction"),
                 expires=a.get("expires_at"))
    else:
        log.info("notify", level=ev.level, kind=ev.kind, text=ev.text, actor=ev.actor)
