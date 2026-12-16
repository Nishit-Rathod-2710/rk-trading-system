"""Telegram bot (PLAN Phase 7): alerts, approvals, status, Stop All, settings, manual trades.

Security: only chat ids in TELEGRAM_ALLOWED_CHAT_IDS are served; anything else is ignored and audited.
Destructive or risky actions (Stop All, auto mode, kill-switch reset, settings changes, manual trades,
closes) need a Confirm button press within 60 seconds.

Phase G3: the bot is one channel of the shared layer. Commands call the ControlService (``orch.control``), which
validates, audits (actor ``telegram:<chat_id>``) and runs them exactly as for the MT5 panel and the dashboard;
the Confirm buttons carry the control layer's confirm token. Alerts arrive as a subscriber of the event bus
and go out through the rate-limited send queue. /status reads the shared status snapshot.
"""

from __future__ import annotations

import asyncio
import html
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

from telegram import BotCommand, InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.constants import ParseMode
from telegram.ext import Application, CallbackQueryHandler, CommandHandler, ContextTypes, MessageHandler, filters

from fxbot.config import Secrets, Settings
from fxbot.control.audit import audit, channel_of
from fxbot.control.confirm import ConfirmError
from fxbot.control.reads import news_overview
from fxbot.control.reports import month_of, monthly_report, parse_month
from fxbot.core.events import Event, Subscription, run_subscriber
from fxbot.core.notifier import ApprovalCard, should_announce_on_telegram
from fxbot.logging_setup import get_logger
from fxbot.telegram.logic import (
    e,
    monthly_report_text,
    parse_manual_trade_args,
    parse_testsignal_args,
    pnl_text,
    position_line,
    send_monthly_if_due,
    settings_text,
    signals_text,
)

log = get_logger(__name__)
LEVEL_TAG = {"info": "", "warning": "[WARNING] ", "error": "[ERROR] ", "critical": "[CRITICAL] "}
MENU = [
    ("status", "Mode, equity, P/L today, positions, next news"),
    ("positions", "Open trades with Close buttons"),
    ("pnl", "Performance: today, week, month or all"),
    ("signals", "Latest signals and why"),
    ("news", "Upcoming events and currency sentiment"),
    ("stopall", "Close everything and block new trades"),
    ("resetkill", "Allow trading again after Stop All"),
    ("pause", "Stop new entries"),
    ("resume", "Restart new entries"),
    ("mode", "paper, semi_auto or auto"),
    ("settings", "Show current settings"),
    ("set", "Change a setting: /set key value"),
    ("buy", "Manual buy: /buy [SYMBOL] [risk%] or /buy [SYMBOL] 0.05 lots"),
    ("sell", "Manual sell: /sell [SYMBOL] [risk%] or /sell [SYMBOL] 0.05 lots"),
    ("close", "Close: /close [TICKET, SYMBOL or all]"),
    ("report", "Today's report, or /report month [YYYY-MM]"),
    ("testsignal", "Demo only: /testsignal [SYMBOL] buy|sell [noai]"),
    ("help", "All commands"),
]

HELP = """<b>Gold Bot commands</b> (SYMBOL is optional and defaults to XAUUSD)
/status - mode, equity, P/L today, positions, next news, heartbeat
/positions - open trades (with Close buttons)
/pnl [today|week|month|all] - performance
/signals - latest signals and why they were taken or skipped
/news - upcoming high-impact events and currency sentiment
/stopall - close everything and block new trades (confirm)
/resetkill - allow trading again after a Stop All (confirm)
/pause, /resume - stop / restart new entries (open trades are still managed)
/mode paper|semi_auto|auto - switch run mode (auto needs confirm)
/settings - current settings
/set key value - change a setting within the hard limits (confirm)
/buy [SYMBOL] [risk%], /sell [SYMBOL] [risk%] - manual trade with auto SL/TP (confirm)
/buy [SYMBOL] 0.05 lots, /sell 0.1lot - same, with a fixed lot size; refused above the risk per trade or the
    open-risk budget
/close [TICKET|SYMBOL|all] - close positions, all XAUUSD ones by default (confirm)
/report - today's report
/report month [YYYY-MM] - monthly report (this month so far by default; the last month is also sent
    automatically on the 1st at the daily report time)
/testsignal [SYMBOL] buy|sell [noai] - DEMO ONLY: fake signal through the full pipeline (confirm)
    noai skips only the Jev AI gate"""


# Approvals answered on these channels update the Telegram card ("already handled by ...").
OTHER_HUMAN_CHANNELS = ("dashboard", "mt5_panel")


def is_trading_day(now: datetime) -> bool:
    """Monday to Friday in ``now``'s own time zone. Gold does not trade on Saturday or Sunday, so the daily report
    is skipped then (the monthly report on the 1st still goes out)."""
    return now.weekday() < 5


class TelegramNotifier:
    def __init__(self, settings: Settings, secrets: Secrets):
        self.s = settings
        self.allowed = secrets.allowed_chat_ids
        self.app = Application.builder().token(secrets.telegram_bot_token.get_secret_value()).build()
        self.orch = None
        self._queue: asyncio.Queue = asyncio.Queue()
        self._sender: asyncio.Task | None = None
        self._daily: asyncio.Task | None = None
        self._events: asyncio.Task | None = None
        self._sub: Subscription | None = None
        self._confirms: dict[str, tuple[datetime, str]] = {}  # confirm token -> (expiry, question shown)
        self._approval_msgs: dict[str, list[tuple[int, int]]] = {}
        self._register()

    def attach(self, orch) -> None:
        """Bind to the orchestrator and subscribe to its event bus (before start, so nothing is missed)."""
        self.orch = orch
        bus = getattr(orch, "bus", None)
        if bus is not None and self._sub is None:
            self._sub = bus.subscribe("telegram")

    @property
    def control(self):
        return self.orch.control

    @property
    def default_symbol(self) -> str:
        """Commands that take a pair default to the first configured symbol (XAUUSD)."""
        return self.s.symbols[0] if self.s.symbols else "XAUUSD"

    # Lifecycle ------------------------------------------------------------------
    async def start(self) -> None:
        await self.app.initialize()
        # Register the command menu so Telegram shows the list when "/" is typed.
        try:
            await self.app.bot.set_my_commands([BotCommand(c, d) for c, d in MENU])
        except Exception as err:  # the bot still works without the menu
            log.warning("telegram_set_commands_failed", error=str(err)[:200])
        await self.app.start()
        # Commands sent while the bot was offline are dropped on purpose (a stale /stopall or /buy
        # should not fire hours later); the start message tells the user the bot is listening.
        await self.app.updater.start_polling(drop_pending_updates=True)
        self._sender = asyncio.create_task(self._send_loop())
        self._daily = asyncio.create_task(self._daily_loop())
        if self._sub is not None:
            self._events = asyncio.create_task(run_subscriber(self._sub, self.on_event))

    async def stop(self) -> None:
        try:  # give queued alerts (e.g. the shutdown notice) a moment to go out
            async with asyncio.timeout(10):
                if self._sub is not None and self._events is not None:
                    await self._sub.join()
                await self._queue.join()
        except TimeoutError:
            pass
        for t in (self._sender, self._daily, self._events):
            if t:
                t.cancel()
        if self._sub is not None:
            self._sub.close()
        try:
            await self.app.updater.stop()
            await self.app.stop()
            await self.app.shutdown()
        except Exception as err:  # shutting down anyway
            log.warning("telegram_stop_error", error=str(err)[:200])

    # Event bus subscriber ------------------------------------------------------------
    async def on_event(self, ev: Event) -> None:
        if ev.kind == "approval_created":
            await self.approval(ApprovalCard.from_dict(ev.data["approval"]))
        elif ev.kind == "approval_resolved":
            await self._approval_resolved_elsewhere(ev)
        elif should_announce_on_telegram(ev):
            await self.send(ev.text, ev.level)

    async def _approval_resolved_elsewhere(self, ev: Event) -> None:
        """Answered on the dashboard or panel: remove the buttons and say who handled it."""
        if channel_of(ev.actor) not in OTHER_HUMAN_CHANNELS:
            return
        aid = ev.data.get("approval_id")
        note = (f"Already handled by {ev.actor}: {ev.data.get('result')}"
                + (f" ({ev.data.get('status')}: {ev.data.get('reason')})" if ev.data.get("status") else ""))
        for chat, mid in self._approval_msgs.pop(aid, []):
            try:
                await self.app.bot.edit_message_reply_markup(chat, mid, reply_markup=None)
                await self.app.bot.send_message(chat, e(note), parse_mode=ParseMode.HTML, reply_to_message_id=mid)
            except Exception as err:
                log.warning("telegram_card_update_failed", error=str(err)[:200])

    # Notifier interface -----------------------------------------------------------
    async def send(self, text: str, level: str = "info", is_html: bool = False, **_ignored) -> None:
        body = text if is_html else html.escape(text)
        await self._queue.put((LEVEL_TAG.get(level, "") + body, None, None))

    async def approval(self, card: ApprovalCard) -> None:
        mins = max(1, int((card.expires_at - datetime.now(UTC)).total_seconds() // 60))
        reasons = "\n".join(f"- {e(r)}" for r in card.reasons[:5])
        text = (f"<b>APPROVAL NEEDED</b> {e(card.symbol)} {e(card.direction.upper())}\n"
                f"Entry ~{card.entry:.5g}  SL {card.sl:.5g}  TP {card.tp:.5g}  R:R {card.reward_risk:.2f}\n"
                f"Full size {card.lots_full} lots, risk ${card.risk_full:,.0f}. "
                f"Suggested size x{card.suggested_factor}\n"
                f"{e(card.gate_summary)}\n{e('; '.join(card.notes))}\n{reasons}\n<i>Expires in {mins} min.</i>")
        kb = InlineKeyboardMarkup([[
            InlineKeyboardButton("Approve", callback_data=f"ap|{card.id}|full"),
            InlineKeyboardButton("Approve half", callback_data=f"ap|{card.id}|half"),
            InlineKeyboardButton("Reject", callback_data=f"ap|{card.id}|no"),
        ]])
        await self._queue.put((text, kb, card.id))

    async def _send_loop(self) -> None:
        while True:
            text, kb, approval_id = await self._queue.get()
            try:
                for chat in self.allowed:
                    for attempt in range(3):
                        try:
                            msg = await self.app.bot.send_message(chat, text[:4000], parse_mode=ParseMode.HTML,
                                                                  reply_markup=kb, disable_web_page_preview=True)
                            if approval_id:
                                self._approval_msgs.setdefault(approval_id, []).append((chat, msg.message_id))
                            break
                        except Exception as err:
                            log.warning("telegram_send_failed", attempt=attempt, error=str(err)[:200])
                            await asyncio.sleep(2 * (attempt + 1))
                    await asyncio.sleep(0.05)  # stay well under Telegram's rate limits
            finally:
                self._queue.task_done()

    async def _daily_loop(self) -> None:
        tz = ZoneInfo(self.s.telegram.timezone)
        hh, mm = (int(x) for x in self.s.telegram.daily_report_time.split(":"))
        while True:
            now = datetime.now(tz)
            target = now.replace(hour=hh, minute=mm, second=0, microsecond=0)
            if target <= now:
                target += timedelta(days=1)
            await asyncio.sleep((target - now).total_seconds())
            if is_trading_day(datetime.now(tz)):  # no daily report on Saturday or Sunday (report time zone)
                try:
                    await self.send(await self._report_text(), is_html=True)
                except Exception as err:
                    log.warning("daily_report_failed", error=str(err)[:200])
            try:  # on the 1st: last month's report, at most once per month (StateKV marker)
                month = await send_monthly_if_due(self.orch.db, self.orch.s, datetime.now(tz),
                                                  lambda text: self.send(text, is_html=True))
                if month:
                    log.info("monthly_report_sent", month=month)
            except Exception as err:
                log.warning("monthly_report_failed", error=str(err)[:200])

    # Handlers -------------------------------------------------------------------
    def _register(self) -> None:
        cmds = {
            "start": self.c_help, "help": self.c_help, "status": self.c_status, "positions": self.c_positions,
            "pnl": self.c_pnl, "signals": self.c_signals, "news": self.c_news, "stopall": self.c_stopall,
            "resetkill": self.c_resetkill, "pause": self.c_pause, "resume": self.c_resume, "mode": self.c_mode,
            "settings": self.c_settings, "set": self.c_set, "buy": self.c_buy, "sell": self.c_sell,
            "close": self.c_close, "report": self.c_report, "testsignal": self.c_testsignal,
        }
        for name, fn in cmds.items():
            self.app.add_handler(CommandHandler(name, self._guard(name, fn)))
        self.app.add_handler(CallbackQueryHandler(self._guard("button", self.on_button)))
        self.app.add_handler(MessageHandler(filters.ALL, self._guard("message", self.c_help)))

    def _guard(self, name: str, fn):
        async def wrapper(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
            chat = update.effective_chat.id if update.effective_chat else None
            self._audit(f"telegram:{chat}", name, {"text": getattr(update.effective_message, "text", None),
                                                   "allowed": chat in self.allowed})
            if chat not in self.allowed:
                log.warning("telegram_unauthorised", chat=chat, command=name)
                return
            if self.orch is None:
                await update.effective_message.reply_text("Bot is starting, try again in a moment.")
                return
            try:
                await fn(update, ctx)
            except Exception as err:
                log.exception("telegram_handler_error", command=name)
                await update.effective_message.reply_text(f"Error: {str(err)[:300]}")
        return wrapper

    def _audit(self, actor: str, action: str, detail: dict) -> None:
        if self.orch is None:
            return
        audit(self.orch.db, actor, action, detail)

    @staticmethod
    def _actor(update: Update) -> str:
        return f"telegram:{update.effective_chat.id}"

    async def reply(self, update: Update, text: str, kb=None) -> None:
        await update.effective_message.reply_text(text[:4000], parse_mode=ParseMode.HTML, reply_markup=kb,
                                                  disable_web_page_preview=True)

    async def confirm(self, update: Update, action: str, question, fail_prefix: str = "", **args) -> None:
        """Ask the control layer for a confirm token, then show Confirm / Cancel buttons carrying it.
        ``question``: HTML text, or a function of the action's details (e.g. old and new value)."""
        r = await self.control.request(action, self._actor(update), **args)
        if r.code != "confirm_required":
            await self.reply(update, fail_prefix + e(r.message))
            return
        text = question(r.data["details"]) if callable(question) else question
        await self._show_confirm(update, r.data["confirm_token"], text)

    async def on_button(self, update: Update, ctx) -> None:
        q = update.callback_query
        await q.answer()
        kind, token, *rest = q.data.split("|")
        actor = self._actor(update)
        if kind in ("cf", "cx"):
            question = (self._confirms.pop(token, None) or (None, ""))[1]
            if kind == "cx":
                if self.control.confirms.discard(token, actor) is None:
                    await q.edit_message_text("Expired, nothing done.")
                    return
                await q.edit_message_text(f"Cancelled: {html.escape(question)}", parse_mode=ParseMode.HTML)
                return
            try:
                pc = self.control.confirms.take(token, actor)
            except ConfirmError:
                await q.edit_message_text("Expired, nothing done.")
                return
            await q.edit_message_text(f"Working: {question}", parse_mode=ParseMode.HTML)
            result = await self.control.run_confirmed(pc)
            self._audit(actor, "confirmed", {"question": question, "result": result.message[:300]})
            await q.edit_message_text(f"{question}\n<b>{e(result.message)}</b>", parse_mode=ParseMode.HTML)
        elif kind == "cl":
            chosen = [p for p in await self.orch.ex.our_positions() if str(p.ticket) == token]
            if not chosen:
                await q.message.reply_text("That position is already closed.")
                return
            await self._confirm_close(update, chosen)
        elif kind == "ap":
            choice = rest[0] if rest else "no"
            res = await self.control.resolve_approval(actor, token, choice)
            for chat, mid in self._approval_msgs.pop(token, []):
                try:
                    await self.app.bot.edit_message_reply_markup(chat, mid, reply_markup=None)
                except Exception:
                    pass
            await q.message.reply_text(f"Approval {choice}: {res.message}")

    # Commands -------------------------------------------------------------------
    async def c_help(self, update, ctx):
        await self.reply(update, HELP)

    async def c_status(self, update, ctx):
        snap = await self.orch.snapshots.fresh()
        nxt = snap.next_news
        hb = snap.heartbeat_age_s
        equity = f"{snap.equity:,.2f}" if snap.equity is not None else "n/a"
        today = f"{snap.today_pnl:+,.2f}" if snap.today_pnl is not None else "n/a"
        balance = f"{snap.balance:,.2f}" if snap.balance is not None else "n/a"
        lines = [
            f"<b>Mode</b> {e(snap.mode)} | kill switch <b>{'ON' if snap.kill_switch else 'off'}</b> | "
            f"paused {'yes' if snap.paused else 'no'}",
            f"<b>Equity</b> {equity} {e(snap.currency)} (today {today}) | balance {balance}",
            f"<b>Open positions</b> {len(snap.positions)} | pending approvals {len(snap.approvals)}",
            f"<b>Next news</b> {nxt.time:%a %H:%M} UTC {e(nxt.currency)} {e(nxt.title)}" if nxt
            else "<b>Next news</b> none loaded",
            f"<b>Sentiment</b> {e(snap.sentiment or 'none usable')}",
            f"<b>Heartbeat</b> {f'{hb:.0f}s ago' if hb is not None else 'n/a'} | running since "
            f"{snap.started_at:%d %b %H:%M} UTC",
        ]
        await self.reply(update, "\n".join(lines))

    async def c_positions(self, update, ctx):
        positions = await self.orch.ex.our_positions()
        if not positions:
            await self.reply(update, "No open positions.")
            return
        kb = InlineKeyboardMarkup([[InlineKeyboardButton(f"Close #{p.ticket} {p.symbol}",
                                                         callback_data=f"cl|{p.ticket}")] for p in positions])
        await self.reply(update, "\n".join(position_line(p) for p in positions), kb)

    async def c_pnl(self, update, ctx):
        period = (ctx.args[0] if ctx.args else "today").lower()
        if period not in ("today", "week", "month", "all"):
            period = "today"
        await self.reply(update, pnl_text(self.orch.db, period))

    async def c_signals(self, update, ctx):
        await self.reply(update, signals_text(self.orch.db))

    async def c_news(self, update, ctx):
        view = news_overview(self.orch.news)
        lines = ["<b>News that moves gold (next 48 h, USD)</b>"]
        lines += [f"{ev['time']:%a %d %b %H:%M} UTC {e(ev['currency'])} {e(ev['title'])}"
                  for ev in view["events"][:15]] or ["none"]
        snap = view["sentiment"]
        if snap:
            lines.append(f"\n<b>Sentiment</b> ({snap['at']:%H:%M} UTC, {snap['headline_count']} headlines)")
            for c, v in sorted(snap["scores"].items(), key=lambda kv: -kv[1]["confidence"]):
                lines.append(f"{e(c)} {v['score']:+.2f} (conf {v['confidence']:.2f}) {e('; '.join(v['drivers'][:1]))}")
        await self.reply(update, "\n".join(lines))

    async def c_stopall(self, update, ctx):
        await self.confirm(update, "stop_all", "<b>STOP ALL</b>: close every fxbot position and block new trades?",
                           reason="Telegram /stopall")

    async def c_resetkill(self, update, ctx):
        await self.confirm(update, "reset_kill_switch", "Reset the kill switch and allow new trades?")

    async def c_pause(self, update, ctx):
        res = await self.control.pause(self._actor(update), "Telegram /pause")
        await self.reply(update, e(res.message))

    async def c_resume(self, update, ctx):
        res = await self.control.resume(self._actor(update))
        await self.reply(update, e(res.message))

    async def c_mode(self, update, ctx):
        mode = ctx.args[0] if ctx.args else ""
        if mode not in ("paper", "semi_auto", "auto"):
            await self.reply(update, f"Current mode: {e(self.orch.s.mode)}. Use /mode paper|semi_auto|auto")
            return
        if mode == "auto":
            await self.confirm(update, "set_mode", "Switch to <b>AUTO</b>: trades will be placed without asking you?",
                               mode=mode)
        else:
            res = await self.control.set_mode(self._actor(update), mode)
            await self.reply(update, e(res.message))

    async def c_settings(self, update, ctx):
        await self.reply(update, settings_text(self.orch.s))

    async def c_set(self, update, ctx):
        if len(ctx.args) != 2:
            await self.reply(update, "Usage: /set key value, e.g. /set risk.risk_per_trade_pct 0.5\nSee /settings.")
            return
        await self.confirm(update, "apply_setting",
                           lambda d: f"Change <code>{e(d['key'])}</code> from {e(d['old'])} to <b>{e(d['new'])}</b>?",
                           fail_prefix="Rejected: ", key=ctx.args[0], value=ctx.args[1])

    async def c_buy(self, update, ctx):
        await self._manual(update, ctx, "buy")

    async def c_sell(self, update, ctx):
        await self._manual(update, ctx, "sell")

    async def _manual(self, update, ctx, direction: str):
        o = self.orch
        try:
            symbol, risk_pct, lots = parse_manual_trade_args(list(ctx.args or []), self.default_symbol,
                                                             o.s.risk.risk_per_trade_pct)
        except ValueError:
            await self.reply(update, f"Usage: /{direction} [SYMBOL] [risk%] or /{direction} [SYMBOL] 0.05 lots, "
                                     f"e.g. /{direction}, /{direction} 0.5 or /{direction} 0.05 lots")
            return
        # The control layer refuses a lot size that risks more than the risk per trade or the open-risk budget.
        r = await self.control.request("manual_trade", self._actor(update), symbol=symbol, direction=direction,
                                       risk_pct=risk_pct, lots=lots)
        if r.code == "paper":
            await self.reply(update, f"{e(r.message)}\nTo place a real demo order: /mode semi_auto")
            return
        if r.code != "confirm_required":
            await self.reply(update, e(r.message))
            return
        # The control layer already validated and issued the token; show it with Telegram's wording.
        d, token = r.data["details"], r.data["confirm_token"]
        text = (f"Manual <b>{direction.upper()} {e(symbol)}</b> {d['lots']} lots @ ~{d['entry']:.5g}\n"
                f"SL {d['sl']:.5g}  TP {d['tp']:.5g} (2R), risk ${d['risk_amount']:,.0f} ({d['risk_pct']}%)")
        await self._show_confirm(update, token, text)

    async def _show_confirm(self, update, token: str, text: str) -> None:
        now = datetime.now(UTC)
        self._confirms = {k: v for k, v in self._confirms.items() if v[0] > now}
        self._confirms[token] = (now + timedelta(seconds=60), text)
        kb = InlineKeyboardMarkup([[InlineKeyboardButton("Confirm", callback_data=f"cf|{token}"),
                                    InlineKeyboardButton("Cancel", callback_data=f"cx|{token}")]])
        await self.reply(update, f"{text}\n<i>Confirm within 60 seconds.</i>", kb)

    async def c_testsignal(self, update, ctx):
        """DEMO ONLY: push a forced signal through the full automatic pipeline, to see how it works."""
        o = self.orch
        parsed = parse_testsignal_args(list(ctx.args or []), self.default_symbol)
        if parsed is None:
            await self.reply(update, "Usage: /testsignal [SYMBOL] buy|sell [noai]\nDemo only. Sends a fake signal "
                                     "through the same steps as a real one (limits, news, AI gate, sizing, current "
                                     "mode). <b>noai</b> skips only the Jev AI gate, which rejects fake signals.")
            return
        symbol, direction, skip_ai = parsed
        ai = "\nJev AI gate: <b>bypassed</b> (noai). All other checks still run." if skip_ai else ""
        await self.confirm(update, "test_signal",
                           lambda d: f"Send a <b>TEST {direction.upper()} {e(symbol)}</b> signal through the pipeline?"
                                     f"\nMode is <b>{e(o.s.mode)}</b>, so the result is {d['then']}.{ai}",
                           symbol=symbol, direction=direction, noai=skip_ai)

    async def c_close(self, update, ctx):
        o = self.orch
        target = (ctx.args[0] if ctx.args else self.default_symbol).upper()
        positions = await o.ex.our_positions()
        chosen = [p for p in positions if target == "ALL" or p.symbol == target or str(p.ticket) == target]
        if not chosen:
            await self.reply(update, f"No open position matches {e(target)}. Usage: /close [TICKET|SYMBOL|all].")
            return
        await self._confirm_close(update, chosen)

    async def _confirm_close(self, update, chosen):
        await self.confirm(update, "close_positions",
                           "Close: " + ", ".join(f"#{p.ticket} {e(p.symbol)}" for p in chosen) + "?",
                           tickets=[int(p.ticket) for p in chosen])

    async def c_report(self, update, ctx):
        args = [a.lower() for a in (ctx.args or [])]
        if not args:
            await self.reply(update, await self._report_text())
            return
        if args[0] != "month" or len(args) > 2:
            await self.reply(update, "Usage: /report (today) or /report month [YYYY-MM]")
            return
        month = args[1] if len(args) == 2 else month_of(datetime.now(UTC))
        try:
            parse_month(month)
        except ValueError:
            await self.reply(update, "Month must look like 2026-11. Usage: /report month [YYYY-MM]")
            return
        await self.reply(update, monthly_report_text(monthly_report(self.orch.db, self.orch.s, month)))

    async def _report_text(self) -> str:
        o = self.orch
        a = await o.gw.call("account_info")
        return (f"<b>Daily report</b> {datetime.now(ZoneInfo(o.s.telegram.timezone)):%d %b %Y}\n"
                f"Equity {a.equity:,.2f} {e(a.currency)}\n{pnl_text(o.db, 'today')}\n\n{signals_text(o.db, 5)}")
