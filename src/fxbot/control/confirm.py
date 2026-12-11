"""Generic two-step confirm for risky actions (Telegram's 60 s Confirm button, the dashboard's confirm dialog).

Step 1 ``create`` stores the action and returns a short-lived token plus a human summary; nothing runs.
Step 2 ``take`` hands the stored action back exactly once. A token is single use, expires (60 s by default) and is
bound to the action, its request arguments and the actor, so a token from one chat or browser session cannot run
another action, other arguments, or be used by someone else.
"""

from __future__ import annotations

import json
import secrets
import time
from collections.abc import Callable
from dataclasses import dataclass, field


class ConfirmError(Exception):
    """``code``: ``expired`` (unknown, used or too old) or ``mismatch`` (other action, arguments or actor)."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


def _canon(args: dict | None) -> str:
    return json.dumps(args or {}, sort_keys=True, default=str)


@dataclass(frozen=True)
class PendingConfirm:
    token: str
    action: str
    args: dict  # the request arguments the token is bound to
    actor: str
    summary: str
    expires_at: float  # time.monotonic() based
    details: dict = field(default_factory=dict)
    payload: dict = field(default_factory=dict)  # resolved arguments the action runs with (e.g. a trade plan)

    def expires_in(self, now: float | None = None) -> int:
        return max(0, int(round(self.expires_at - (now if now is not None else time.monotonic()))))


class ConfirmStore:
    def __init__(self, ttl: float = 60.0, clock: Callable[[], float] = time.monotonic):
        self.ttl = ttl
        self.clock = clock
        self._items: dict[str, PendingConfirm] = {}

    def _purge(self) -> None:
        now = self.clock()
        for k in [k for k, v in self._items.items() if v.expires_at < now]:
            del self._items[k]

    def create(self, action: str, args: dict | None, actor: str, summary: str, details: dict | None = None,
               payload: dict | None = None, ttl: float | None = None) -> PendingConfirm:
        self._purge()
        token = "c-" + secrets.token_hex(5)
        pc = PendingConfirm(token, action, dict(args or {}), actor, summary, self.clock() + (ttl or self.ttl),
                            dict(details or {}), dict(payload or {}))
        self._items[token] = pc
        return pc

    def take(self, token: str, actor: str, action: str | None = None, args: dict | None = None) -> PendingConfirm:
        """Consume the token. ``action`` / ``args``: when given (HTTP repeats its request) they must match what
        the token was created for. A mismatching attempt does not burn the token. Raises ConfirmError."""
        pc = self._items.get(token)
        if pc is None:
            raise ConfirmError("expired", "Expired or already used, nothing done.")
        if self.clock() > pc.expires_at:
            del self._items[token]
            raise ConfirmError("expired", "Expired, nothing done.")
        if pc.actor != actor:
            raise ConfirmError("mismatch", "This confirmation belongs to someone else.")
        if (action is not None and action != pc.action) or (args is not None and _canon(args) != _canon(pc.args)):
            raise ConfirmError("mismatch", "This confirmation was issued for a different action.")
        del self._items[token]
        return pc

    def peek(self, token: str) -> PendingConfirm | None:
        """The pending item without consuming it (None when unknown or expired)."""
        pc = self._items.get(token)
        return pc if pc is not None and self.clock() <= pc.expires_at else None

    def discard(self, token: str, actor: str | None = None) -> PendingConfirm | None:
        """Cancel. Returns the pending item when it was still valid (and, if ``actor`` is given, theirs)."""
        pc = self._items.get(token)
        if pc is None or (actor is not None and pc.actor != actor):
            return None
        del self._items[token]
        return pc if self.clock() <= pc.expires_at else None

    def __len__(self) -> int:
        self._purge()
        return len(self._items)
