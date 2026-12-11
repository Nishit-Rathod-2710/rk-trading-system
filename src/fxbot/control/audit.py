"""Audit log helper shared by every channel. One row per action, with the actor that caused it."""

from __future__ import annotations

from fxbot.core.events import json_safe
from fxbot.storage.db import Database
from fxbot.storage.models import AuditLog

# Actors: telegram:<chat_id>, dashboard:<user>, mt5_panel, system, watchdog, failsafe, risk


def channel_of(actor: str | None) -> str:
    """``telegram:123`` -> ``telegram``; ``mt5_panel`` -> ``mt5_panel``."""
    return (actor or "system").split(":", 1)[0]


def audit(db: Database | None, actor: str, action: str, detail: dict | None = None) -> None:
    if db is None:
        return
    with db.session() as s:
        s.add(AuditLog(actor=actor[:64], action=action[:64], detail=json_safe(detail or {})))
