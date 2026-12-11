"""Entry point:  .venv\\Scripts\\python.exe -m fxbot.main [--mode paper|semi_auto|auto]"""

from __future__ import annotations

import argparse
import asyncio
import signal

from fxbot.config import load_secrets, load_settings
from fxbot.logging_setup import get_logger, setup_logging


async def amain(mode: str | None) -> int:
    settings, limits = load_settings()
    setup_logging(settings.storage.log_path())
    log = get_logger("fxbot")
    from fxbot.control.settings import load_overrides

    applied = load_overrides(settings, limits)
    if applied:
        log.info("telegram_overrides_applied", overrides=applied)
    if mode:
        settings.mode = mode
    from fxbot.core.orchestrator import Orchestrator

    secrets = load_secrets()
    notifier = None
    if secrets.telegram_bot_token and secrets.allowed_chat_ids:
        try:
            from fxbot.telegram.bot import TelegramNotifier
        except ImportError:
            TelegramNotifier = None  # noqa: N806
        if TelegramNotifier is not None:
            notifier = TelegramNotifier(settings, secrets)
    orch = Orchestrator(settings, secrets, notifier)
    if notifier is not None and hasattr(notifier, "attach"):
        notifier.attach(orch)
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, orch.stop)
        except NotImplementedError:  # Windows: Ctrl+C raises KeyboardInterrupt instead
            pass
    log.info("starting", mode=settings.mode, symbols=settings.symbols)
    try:
        if notifier is not None and hasattr(notifier, "start"):
            await notifier.start()
        await orch.run()
    finally:
        if notifier is not None and hasattr(notifier, "stop"):
            await notifier.stop()
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description="Gold Bot (fxbot): AI-assisted XAUUSD trading on MT5")
    ap.add_argument("--mode", choices=["paper", "semi_auto", "auto"], default=None)
    args = ap.parse_args()
    try:
        return asyncio.run(amain(args.mode))
    except KeyboardInterrupt:
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
