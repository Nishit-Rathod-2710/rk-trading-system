"""Persisted run state: mode, kill switch and pause flags.

The kill switch is stored in the database and mirrored to a flag file, so it survives
restarts and can be checked cheaply before every order send.
"""

from __future__ import annotations

import threading
from datetime import UTC, datetime
from pathlib import Path

from fxbot.storage.db import Database
from fxbot.storage.models import AuditLog, StateKV

_KEYS_DEFAULTS = {
    "kill_switch": {"on": False, "reason": None, "at": None},
    "paused": {"on": False, "reason": None, "at": None},
    "paused_symbols": {"symbols": {}},  # symbol -> ISO time until which it is paused
    "mode": {"value": None},
}


class RunState:
    def __init__(self, db: Database, flag_file: Path):
        self.db = db
        self.flag_file = flag_file
        self._lock = threading.Lock()
        self._cache: dict[str, dict] = {}
        self._load()

    def _load(self) -> None:
        with self.db.session() as s:
            for key, default in _KEYS_DEFAULTS.items():
                row = s.get(StateKV, key)
                if row is None:
                    row = StateKV(key=key, value=default)
                    s.add(row)
                self._cache[key] = dict(row.value)
        # A flag file left on disk means the kill switch was engaged (e.g. by the MT5 panel).
        if self.flag_file.exists() and not self._cache["kill_switch"]["on"]:
            self.engage_kill_switch("kill flag file present at startup", actor="system")

    def _set(self, key: str, value: dict, actor: str, action: str) -> None:
        with self._lock:
            with self.db.session() as s:
                row = s.get(StateKV, key)
                old = dict(row.value) if row else None
                if row is None:
                    s.add(StateKV(key=key, value=value))
                else:
                    row.value = value
                s.add(AuditLog(actor=actor, action=action, detail={"old": old, "new": value}))
            self._cache[key] = dict(value)

    @staticmethod
    def _now() -> str:
        return datetime.now(UTC).isoformat()

    # Kill switch -------------------------------------------------------------
    @property
    def kill_switch_on(self) -> bool:
        return bool(self._cache["kill_switch"]["on"]) or self.flag_file.exists()

    def engage_kill_switch(self, reason: str, actor: str) -> None:
        self.flag_file.parent.mkdir(parents=True, exist_ok=True)
        self.flag_file.write_text(f"{self._now()} {actor}: {reason}\n", encoding="utf-8")
        self._set("kill_switch", {"on": True, "reason": reason, "at": self._now()}, actor, "kill_switch_on")

    def reset_kill_switch(self, actor: str) -> None:
        self.flag_file.unlink(missing_ok=True)
        self._set("kill_switch", {"on": False, "reason": None, "at": self._now()}, actor, "kill_switch_off")

    # Pause -----------------------------------------------------------------
    @property
    def paused(self) -> bool:
        """Paused right now. A timed pause (``until``) ends by itself once that time has passed."""
        if not self._cache["paused"]["on"]:
            return False
        until = self.paused_until
        return until is None or datetime.now(UTC) < until

    @property
    def paused_until(self) -> datetime | None:
        """Auto-resume time of a timed pause (UTC), None for a pause until resumed."""
        until = self._cache["paused"].get("until")
        return datetime.fromisoformat(until) if until and self._cache["paused"]["on"] else None

    def pause_expired(self, now: datetime | None = None) -> bool:
        """A timed pause whose time has passed but that is still stored as on (the orchestrator resumes it)."""
        until = self.paused_until
        return until is not None and (now or datetime.now(UTC)) >= until

    def pause(self, reason: str, actor: str, until: datetime | None = None) -> None:
        value = {"on": True, "reason": reason, "at": self._now()}
        if until is not None:
            value["until"] = until.astimezone(UTC).isoformat()
        self._set("paused", value, actor, "pause")

    def resume(self, actor: str) -> None:
        self._set("paused", {"on": False, "reason": None, "at": self._now()}, actor, "resume")

    def pause_symbol(self, symbol: str, until: datetime, actor: str) -> None:
        syms = dict(self._cache["paused_symbols"]["symbols"])
        syms[symbol] = until.isoformat()
        self._set("paused_symbols", {"symbols": syms}, actor, "pause_symbol")

    # Read-only views for the status snapshot ----------------------------------
    @property
    def kill_reason(self) -> str | None:
        return self._cache["kill_switch"].get("reason") if self.kill_switch_on else None

    @property
    def paused_reason(self) -> str | None:
        return self._cache["paused"].get("reason") if self.paused else None

    def paused_symbols(self, now: datetime | None = None) -> dict[str, str]:
        """Symbols paused right now -> ISO time (UTC) until which they stay paused."""
        now = now or datetime.now(UTC)
        return {s: u for s, u in self._cache["paused_symbols"]["symbols"].items() if now < datetime.fromisoformat(u)}

    def symbol_paused(self, symbol: str, now: datetime | None = None) -> bool:
        until = self._cache["paused_symbols"]["symbols"].get(symbol)
        if not until:
            return False
        return (now or datetime.now(UTC)) < datetime.fromisoformat(until)

    # Entry gate --------------------------------------------------------------
    def can_open_new_trades(self, symbol: str | None = None) -> tuple[bool, str]:
        if self.kill_switch_on:
            return False, "kill switch engaged"
        if self.paused:
            return False, "paused"
        if symbol and self.symbol_paused(symbol):
            return False, f"{symbol} paused"
        return True, "ok"
