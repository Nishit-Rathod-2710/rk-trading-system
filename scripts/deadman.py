"""External dead-man check: alert on Telegram if the Gold Bot heartbeat is stale.

Runs independently of the bot (every 2 minutes from Windows Task Scheduler). It only reads the database and
calls the Telegram Bot API; it never touches MT5 or orders. Alerts once per outage and once on recovery (state
kept in data/deadman_state.txt).

The heartbeat is the ``heartbeat`` row of the StateKV table (``{"at": ISO UTC, "started": ISO UTC}``), written by
the orchestrator's ``sync`` loop every 30 s (Phase G3 kept it there). The ``/api/status`` ``heartbeat_age_s`` and
Telegram ``/status`` read the same row.

Run:  .venv\\Scripts\\python.exe scripts\\deadman.py [--max-age 120] [--dry-run]
      --dry-run prints what it would send and changes nothing (no Telegram message, no state file write).
Scheduler: scripts\\install_deadman_task.ps1 registers the "GoldBot DeadMan" task (every 2 minutes, as the
current user, only when logged on, not elevated). Use -WhatIf to preview it and -Uninstall to remove it.
"""

from __future__ import annotations

import argparse
from datetime import UTC, datetime

import httpx

from fxbot.config import PROJECT_ROOT, load_secrets, load_settings
from fxbot.storage.db import Database
from fxbot.storage.models import StateKV

STATE = PROJECT_ROOT / "data" / "deadman_state.txt"


def send(text: str, dry_run: bool = False) -> None:
    if dry_run:
        print("dry run; would send:", text)
        return
    sec = load_secrets()
    if not sec.telegram_bot_token:
        print("no Telegram token; would send:", text)
        return
    url = f"https://api.telegram.org/bot{sec.telegram_bot_token.get_secret_value()}/sendMessage"
    for chat in sec.allowed_chat_ids:
        httpx.post(url, json={"chat_id": chat, "text": text}, timeout=20)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--max-age", type=int, default=120, help="seconds before the heartbeat counts as stale")
    ap.add_argument("--dry-run", action="store_true", help="print instead of sending; do not change the state file")
    args = ap.parse_args()
    s, _ = load_settings()
    name = s.display_name or "Gold Bot"
    db = Database(s.storage.db_file())
    with db.session() as sess:
        row = sess.get(StateKV, "heartbeat")
        at = datetime.fromisoformat(row.value["at"]) if row else None
    age = (datetime.now(UTC) - at).total_seconds() if at else None
    stale = age is None or age > args.max_age
    was_alerting = STATE.exists() and STATE.read_text().strip() == "alerting"
    if stale and not was_alerting:
        send(f"[DEAD-MAN] {name} heartbeat is {'missing' if age is None else f'{age:.0f}s old'}. The bot may be "
             "down. Open positions keep their broker-side SL/TP. Check the VPS/PC.", args.dry_run)
        if not args.dry_run:
            STATE.parent.mkdir(exist_ok=True)
            STATE.write_text("alerting")
    elif not stale and was_alerting:
        send(f"[DEAD-MAN] {name} heartbeat is back ({age:.0f}s old).", args.dry_run)
        if not args.dry_run:
            STATE.write_text("ok")
    print(f"heartbeat age: {age if age is not None else 'none'} s, stale={stale}, alerting before={was_alerting}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
