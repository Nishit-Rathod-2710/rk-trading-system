"""One in-memory status snapshot (PLAN section 2.3, item 2), rebuilt every ~2 s by the orchestrator.

The MT5 panel file, Telegram /status and (Phase G4) the dashboard all read this one object, so the numbers they
show always match. Building it only reads: it never changes run state (the pipeline's ``account_state`` writes the
day-start and peak equity; this mirrors its maths without the writes).
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime, timedelta

import MetaTrader5 as mt5
from sqlalchemy import func, select

from fxbot import __version__
from fxbot.config import Settings
from fxbot.control.reads import ai_cost_since, heartbeat_age
from fxbot.core.events import json_safe
from fxbot.logging_setup import get_logger
from fxbot.risk.limits import AccountState, daily_loss_pct, in_daily_break, total_drawdown_pct
from fxbot.storage.models import AiVerdict, Signal, StateKV, Trade
from fxbot.timeutil import server_to_utc, utc_to_server
from fxbot.trading.management import SAFE_SL_REASONS

log = get_logger(__name__)


@dataclass(frozen=True)
class PositionView:
    ticket: int
    symbol: str
    side: str  # buy | sell
    volume: float
    open_price: float
    current_price: float | None
    sl: float | None
    tp: float | None
    profit: float
    swap: float
    r_multiple: float | None  # floating P/L / initial risk
    risk_pct: float | None  # loss if the SL is hit now, % of equity (0 at or past breakeven)
    initial_risk: float | None
    opened_at: datetime | None
    age_s: float | None
    breakeven: bool
    source: str | None
    signal_id: int | None


@dataclass(frozen=True)
class SignalView:
    id: int
    symbol: str
    time: datetime
    direction: str
    outcome: str
    reason: str


@dataclass(frozen=True)
class NewsView:
    time: datetime
    currency: str
    impact: str
    title: str
    minutes_to: int


@dataclass(frozen=True)
class StatusSnapshot:
    updated_at: datetime
    display_name: str
    symbol: str
    symbols: tuple[str, ...]
    digits: int | None
    mode: str
    account: str  # DEMO | LIVE | unknown
    account_login: int | None
    server: str | None
    kill_switch: bool
    kill_reason: str | None
    paused: bool
    paused_reason: str | None
    paused_symbols: dict  # symbol -> ISO time paused until
    mt5_connected: bool
    ai_ok: bool
    ai_detail: str | None
    news_ok: bool
    news_detail: str | None
    market_open: bool
    heartbeat_age_s: float | None
    started_at: datetime
    balance: float | None
    equity: float | None
    margin_free: float | None
    currency: str
    today_pnl: float | None
    today_pnl_pct: float | None
    daily_loss_pct: float
    daily_loss_limit_pct: float
    total_drawdown_pct: float
    total_drawdown_limit_pct: float
    open_risk_pct: float
    open_risk_cap_pct: float
    positions: tuple[PositionView, ...]
    max_positions: int
    trades_today: int
    max_trades_per_day: int
    approvals: tuple[dict, ...]  # pending approval cards (ApprovalCard.to_dict plus signal_id)
    latest_signals: tuple[SignalView, ...]  # newest per symbol
    next_news: NewsView | None
    blackout_active: bool
    sentiment: dict  # usable scores, e.g. {"XAU": -0.3, "USD": 0.2}
    sentiment_updated_at: datetime | None
    bid: float | None
    ask: float | None
    spread: float | None
    timeframes: dict
    ai_cost_month: float
    ai_budget_month: float | None
    version: str = __version__
    extra: dict = field(default_factory=dict)
    paused_until: datetime | None = None  # auto resume time of a timed pause

    def to_dict(self) -> dict:
        """Everything, JSON safe (datetimes as ISO strings)."""
        return json_safe(asdict(self))

    def to_status(self) -> dict:
        """The dashboard's status object (API contract 4.1): counts instead of the lists."""
        d = self.to_dict()
        for k in ("positions", "approvals", "latest_signals", "symbols", "extra", "started_at", "paused_symbols"):
            d.pop(k, None)
        d.update(positions=len(self.positions), approvals=len(self.approvals), max_positions=self.max_positions)
        return d

    def panel_kv(self) -> dict[str, object]:
        """KV lines for the MT5 panel. The first keys are the ones FxBotPanel.mq5 displays; the extra ones
        (open risk, positions vs max, ...) are ignored by older panel builds."""
        cur = self.currency
        nxt = self.next_news
        return {
            "mode": self.mode, "account": self.account,
            "kill_switch": "ON" if self.kill_switch else "off",
            "paused": "yes" if self.paused else "no",
            "equity": f"{self.equity:,.2f} {cur}" if self.equity is not None else "n/a",
            "today_pnl": f"{self.today_pnl:+,.2f}" if self.today_pnl is not None else "n/a",
            "positions": len(self.positions), "approvals": len(self.approvals),
            "next_news": f"{nxt.time:%a %H:%M} UTC {nxt.currency} {nxt.title}" if nxt else "none loaded",
            "sentiment": ", ".join(f"{k} {v:+.2f}" for k, v in self.sentiment.items()) or "none",
            "open_risk": f"{self.open_risk_pct:.2f}% of {self.open_risk_cap_pct:g}% cap",
            "positions_max": f"{len(self.positions)} of {self.max_positions}",
            "trades_today": f"{self.trades_today} of {self.max_trades_per_day}",
            "daily_loss": f"{self.daily_loss_pct:.2f}% of {self.daily_loss_limit_pct:g}%",
            "drawdown": f"{self.total_drawdown_pct:.2f}% of {self.total_drawdown_limit_pct:g}%",
            "display_name": self.display_name,  # panel title (FxBotPanel falls back to "Gold Bot")
        }

    def panel_signals(self) -> list[tuple]:
        return [(v.symbol, f"{v.time:%d %b %H:%M}", v.outcome, v.reason) for v in self.latest_signals]


def _aware(dt: datetime | None) -> datetime | None:
    return None if dt is None else (dt if dt.tzinfo else dt.replace(tzinfo=UTC))


class SnapshotService:
    def __init__(self, settings: Settings, db, state, executor, pipeline, news=None, started_at: datetime | None = None,
                 ai_configured: bool = True):
        self.s = settings
        self.db = db
        self.state = state
        self.ex = executor
        self.pipeline = pipeline
        self.news = news
        self.started_at = started_at or datetime.now(UTC)
        self.ai_configured = ai_configured
        self.latest: StatusSnapshot | None = None

    @property
    def gw(self):
        return self.ex.gw

    def get(self) -> StatusSnapshot | None:
        return self.latest

    async def fresh(self, max_age_s: float = 5.0) -> StatusSnapshot:
        """The latest snapshot, rebuilt first if it is missing or older than ``max_age_s``."""
        snap = self.latest
        if snap is None or (datetime.now(UTC) - snap.updated_at).total_seconds() > max_age_s:
            snap = await self.refresh()
        return snap

    def _kv(self, key: str) -> dict:
        with self.db.session() as s:
            row = s.get(StateKV, key)
            return dict(row.value) if row else {}

    async def refresh(self, now: datetime | None = None) -> StatusSnapshot:
        now = now or datetime.now(UTC)
        s = self.s
        ti = await self.gw.call("terminal_info")
        connected = bool(ti and getattr(ti, "connected", False))
        a = await self.gw.call("account_info")
        equity = float(a.equity) if a is not None else None
        balance = float(a.balance) if a is not None else None
        account = "unknown" if a is None else ("DEMO" if a.trade_mode == mt5.ACCOUNT_TRADE_MODE_DEMO else "LIVE")

        # Day start, peak and initial equity as the pipeline keeps them (read only here).
        server_now = utc_to_server(now)
        server_day = server_now.date().isoformat()
        day = self._kv("day_start")
        day_equity = float(day["equity"]) if day.get("date") == server_day and "equity" in day else equity
        peak = max(float(self._kv("peak_equity").get("value", equity or 0.0)), equity or 0.0)
        initial = float(self._kv("initial_equity").get("value", equity or 0.0))
        day_start_utc = server_to_utc(datetime.fromisoformat(server_day).replace(tzinfo=UTC))
        with self.db.session() as sess:
            trades_today = sess.scalar(select(func.count()).select_from(Trade)
                                       .where(Trade.opened_at >= day_start_utc)) or 0

        positions = await self._positions(now, equity)
        open_risk = sum(p.risk_pct or 0.0 for p in positions)
        acct = AccountState(equity or 0.0, day_equity or 0.0, peak, initial, trades_today)
        sym = s.symbols[0] if s.symbols else "XAUUSD"
        tick = await self.gw.call("symbol_info_tick", sym) if s.symbols else None
        bid = float(tick.bid) if tick is not None and tick.bid else None
        ask = float(tick.ask) if tick is not None and tick.ask else None
        spec = self.pipeline.specs.get(sym)
        nxt, blackout = self._news(now)
        ai_cost = ai_cost_since(self.db, now.replace(day=1, hour=0, minute=0, second=0, microsecond=0))
        ai_ok, ai_detail = self._ai_health(ai_cost)
        news_ok, news_detail = self._news_health(now)
        senti = self.news.sentiment if self.news else None
        snap = StatusSnapshot(
            updated_at=now, display_name=s.display_name, symbol=sym, symbols=tuple(s.symbols),
            digits=spec.digits if spec else None, mode=s.mode, account=account,
            account_login=getattr(a, "login", None), server=getattr(a, "server", None),
            kill_switch=self.state.kill_switch_on, kill_reason=self.state.kill_reason, paused=self.state.paused,
            paused_reason=self.state.paused_reason, paused_symbols=self.state.paused_symbols(now),
            mt5_connected=connected, ai_ok=ai_ok, ai_detail=ai_detail, news_ok=news_ok, news_detail=news_detail,
            market_open=server_now.weekday() < 5 and not in_daily_break(server_now, s.risk.session),
            heartbeat_age_s=heartbeat_age(self.db, now), started_at=self.started_at,
            balance=balance, equity=equity, margin_free=float(a.margin_free) if a is not None else None,
            currency=getattr(a, "currency", "") or "",
            today_pnl=(equity - day_equity) if equity is not None and day_equity is not None else None,
            today_pnl_pct=((equity - day_equity) / day_equity * 100) if equity is not None and day_equity else None,
            daily_loss_pct=round(daily_loss_pct(acct), 3), daily_loss_limit_pct=s.risk.max_daily_loss_pct,
            total_drawdown_pct=round(total_drawdown_pct(acct), 3),
            total_drawdown_limit_pct=s.risk.max_total_drawdown_pct,
            open_risk_pct=round(open_risk, 3), open_risk_cap_pct=s.risk.max_total_open_risk_pct,
            positions=tuple(positions), max_positions=s.risk.max_open_positions, trades_today=int(trades_today),
            max_trades_per_day=s.risk.max_trades_per_day,
            approvals=tuple({**pa.card.to_dict(), "signal_id": pa.signal_id}
                            for pa in self.pipeline.approvals.values()),
            latest_signals=tuple(self._latest_signals()), next_news=nxt, blackout_active=blackout,
            sentiment=dict(self.news.usable_sentiment()) if self.news else {},
            sentiment_updated_at=senti.at if senti else None, bid=bid, ask=ask,
            spread=round(ask - bid, 5) if bid is not None and ask is not None else None,
            timeframes={"entry": s.timeframes.entry, "trend": s.timeframes.trend},
            ai_cost_month=round(ai_cost, 4), ai_budget_month=s.ai.monthly_budget_usd,
            paused_until=self.state.paused_until if self.state.paused else None,
        )
        self.latest = snap
        return snap

    async def _positions(self, now: datetime, equity: float | None) -> list[PositionView]:
        ps = await self.ex.our_positions()
        if not ps:
            return []
        with self.db.session() as sess:
            rows = {t.ticket: (t.initial_risk, _aware(t.opened_at), t.source, t.signal_id,
                               any(h.get("reason") in SAFE_SL_REASONS for h in (t.sl_history or [])))
                    for t in sess.scalars(select(Trade).where(Trade.ticket.in_([p.ticket for p in ps]))).all()}
        ticks: dict[str, object] = {}
        out = []
        for p in ps:
            side = "buy" if p.type == mt5.POSITION_TYPE_BUY else "sell"
            if p.symbol not in ticks:
                ticks[p.symbol] = await self.gw.call("symbol_info_tick", p.symbol)
            t = ticks[p.symbol]
            cur = (float(t.bid) if side == "buy" else float(t.ask)) if t is not None else None
            try:
                money = await self.ex.position_risk(p)
            except Exception as err:  # display only: a failed calc must not break the snapshot
                log.debug("position_risk_failed", ticket=p.ticket, error=str(err)[:120])
                money = None
            init, opened, source, signal_id, be = rows.get(p.ticket, (None, None, None, None, False))
            if opened is None and getattr(p, "time", None):
                opened = server_to_utc(datetime.fromtimestamp(p.time, UTC))
            profit = float(p.profit) + float(getattr(p, "swap", 0.0) or 0.0)
            locked = bool(p.sl) and ((p.sl >= p.price_open) if side == "buy" else (p.sl <= p.price_open))
            out.append(PositionView(
                ticket=int(p.ticket), symbol=p.symbol, side=side, volume=float(p.volume),
                open_price=float(p.price_open), current_price=cur, sl=float(p.sl) or None, tp=float(p.tp) or None,
                profit=round(profit, 2), swap=float(getattr(p, "swap", 0.0) or 0.0),
                r_multiple=round(profit / init, 3) if init else None,
                risk_pct=round(money / equity * 100, 3) if money is not None and equity else None,
                initial_risk=init, opened_at=opened,
                age_s=(now - opened).total_seconds() if opened else None,
                breakeven=be or locked, source=source, signal_id=signal_id))
        return out

    def _latest_signals(self) -> list[SignalView]:
        with self.db.session() as sess:
            rows = sess.scalars(select(Signal).order_by(Signal.created_at.desc()).limit(30)).all()
            latest: dict[str, SignalView] = {}
            for r in rows:
                if r.symbol not in latest:
                    latest[r.symbol] = SignalView(r.id, r.symbol, _aware(r.created_at), r.direction, r.outcome,
                                                  r.outcome_reason or "")
        return list(latest.values())

    def _news(self, now: datetime) -> tuple[NewsView | None, bool]:
        if self.news is None:
            return None, False
        cal = self.news.calendar
        nxt = [ev for ev in (cal.next_event(sym, now) for sym in self.s.symbols) if ev]
        ev = min(nxt, key=lambda x: x.time) if nxt else None
        view = NewsView(ev.time, ev.currency, ev.impact, ev.title, int((ev.time - now).total_seconds() // 60)) \
            if ev else None
        blackout = any(cal.blocking_event(sym, now) for sym in self.s.symbols)
        return view, blackout

    def _ai_health(self, cost_month: float) -> tuple[bool, str | None]:
        if not self.ai_configured:
            return False, "no OpenRouter key: Jev and news sentiment are off"
        budget = self.s.ai.monthly_budget_usd
        if budget and cost_month >= budget:
            return False, f"monthly AI budget reached (${cost_month:.2f} of ${budget:.2f})"
        with self.db.session() as sess:
            last = sess.scalars(select(AiVerdict).order_by(AiVerdict.created_at.desc()).limit(1)).first()
            if last is not None and not last.ok:
                return False, f"last {last.kind} call failed: {(last.error or '')[:120]}"
        return True, None

    def _news_health(self, now: datetime) -> tuple[bool, str | None]:
        if self.news is None:
            return False, "news service off"
        fetched = self.news.calendar_fetched_at
        window = timedelta(minutes=max(self.s.news.refresh_minutes, 30) * 3)
        if fetched is None:
            if self.news.calendar.events:
                return False, (f"calendar download failed, blackout uses {len(self.news.calendar.events)} stored "
                               f"events")
            return False, "calendar not loaded"
        if now - fetched > window:
            return False, f"calendar last loaded {int((now - fetched).total_seconds() // 60)} min ago"
        feeds = len(self.s.news.rss_feeds or [])
        if feeds and len(self.news.last_errors) >= feeds:
            return False, "every RSS feed failed on the last fetch"
        return True, None
