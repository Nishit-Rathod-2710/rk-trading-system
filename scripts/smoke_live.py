"""Run the live orchestrator for a short time in PAPER mode (no orders can be sent) and stop cleanly.

Run:  .venv\\Scripts\\python.exe scripts\\smoke_live.py [--seconds 90] [--telegram]
Uses the normal database; paper signals are recorded with outcome "paper".
With --telegram, notifications go to the real bot and commands such as /status can be tried.
"""

from __future__ import annotations

import argparse
import asyncio

from fxbot.config import load_secrets, load_settings
from fxbot.core.orchestrator import Orchestrator
from fxbot.logging_setup import setup_logging


async def main(seconds: int, telegram: bool) -> int:
    settings, _ = load_settings()
    settings = settings.model_copy(update={"mode": "paper"})
    setup_logging(settings.storage.log_path())
    secrets = load_secrets()
    notifier = None
    if telegram:
        from fxbot.telegram.bot import TelegramNotifier

        notifier = TelegramNotifier(settings, secrets)
    orch = Orchestrator(settings, secrets, notifier)
    if notifier:
        notifier.attach(orch)
        await notifier.start()
    task = asyncio.create_task(orch.run())
    await asyncio.sleep(seconds)
    orch.stop()
    await task
    if notifier:
        await notifier.stop()
    else:
        print("\nNotifications sent:")
        for level, text in orch.notifier.messages:
            print(f"  [{level}] {text}")
    return 0


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--seconds", type=int, default=90)
    ap.add_argument("--telegram", action="store_true", help="send notifications to the real Telegram bot")
    args = ap.parse_args()
    raise SystemExit(asyncio.run(main(args.seconds, args.telegram)))
