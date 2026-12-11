"""Phase 0: Telegram bot check.

1. Create a bot with @BotFather and put the token in .env (TELEGRAM_BOT_TOKEN).
2. Send any message to your bot from your Telegram account.
3. Run:  .venv\\Scripts\\python.exe scripts\\telegram_test.py
   It prints the chat ids that messaged the bot. Put yours in TELEGRAM_ALLOWED_CHAT_IDS.
4. Run it again: it sends a test message to every allowed chat id.
"""

from __future__ import annotations

import asyncio

from telegram import Bot

from fxbot.config import load_secrets


async def main() -> int:
    secrets = load_secrets()
    if not secrets.telegram_bot_token:
        print("TELEGRAM_BOT_TOKEN missing in .env")
        return 1
    bot = Bot(secrets.telegram_bot_token.get_secret_value())
    async with bot:
        me = await bot.get_me()
        print(f"Bot: @{me.username} (id {me.id})")
        updates = await bot.get_updates(timeout=5)
        seen = {}
        for u in updates:
            chat = u.effective_chat
            if chat:
                seen[chat.id] = chat.username or chat.title or chat.first_name
        print("Chats that messaged the bot:", seen or "none (send the bot a message first)")
        allowed = secrets.allowed_chat_ids
        if not allowed:
            print("TELEGRAM_ALLOWED_CHAT_IDS is empty, add your chat id from the list above.")
            return 1
        for cid in allowed:
            await bot.send_message(cid, "fxbot: Telegram connection test OK.")
            print(f"Sent test message to {cid}")
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
