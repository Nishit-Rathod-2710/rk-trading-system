# ruff: noqa: E501  (long lines are fake fixture data in this test-only mock)
"""Mock of the Gold Bot dashboard API (src/fxbot/dashboard/web/API_CONTRACT.md).

Serves the static frontend and returns realistic fake JSON for every contract endpoint, including a live SSE
stream (/api/stream) with a moving XAUUSD price, changing status, positions, approvals and feed events, and the
two-step confirm flow for control POSTs. No MT5, no database. Only the trade report download imports fxbot.

Run:
    .venv\\Scripts\\python.exe scripts/dashboard_mock_server.py --port 8090
    .venv\\Scripts\\python.exe scripts/dashboard_mock_server.py --port 8090 --remote   (login: admin / demo)

Then open http://127.0.0.1:8090/ . Nothing here talks to a broker; all numbers are invented.
"""

from __future__ import annotations

import argparse
import json
import math
import mimetypes
import random
import secrets
import threading
import time
from datetime import UTC, datetime, timedelta
from http import cookies
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlsplit

ROOT = Path(__file__).resolve().parents[1]
WEB = ROOT / "src" / "fxbot" / "dashboard" / "web"
REPORTS = ROOT / "reports"
SYMBOL = "XAUUSD"
CONTRACT = 100.0  # oz per lot
DIGITS = 2
TF_SECONDS = {"M5": 300, "M15": 900, "M30": 1800, "H1": 3600, "H4": 14400, "D1": 86400}
REMOTE = False
USER, PASSWORD = "admin", "demo"
STARTED = datetime.now(UTC)


def now() -> datetime:
    return datetime.now(UTC)


def iso(dt: datetime | None) -> str | None:
    return None if dt is None else dt.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_time(s: str | None, end: bool = False) -> datetime | None:
    if not s:
        return None
    s = s.strip()
    try:
        if len(s) == 10:
            d = datetime.strptime(s, "%Y-%m-%d").replace(tzinfo=UTC)
            return d + timedelta(days=1, seconds=-1) if end else d
        return datetime.fromisoformat(s.replace("Z", "+00:00")).astimezone(UTC)
    except ValueError:
        return None


class ApiError(Exception):
    def __init__(self, status: int, code: str, detail):
        super().__init__(code)
        self.status, self.code, self.detail = status, code, detail


# ----------------------------------------------------------------------------------------------- state
class State:
    def __init__(self) -> None:
        self.lock = threading.RLock()
        self.cond = threading.Condition(self.lock)
        self.rng = random.Random(7)
        self.price = 4012.40
        self.mode = "auto"
        self.account = "DEMO"
        self.kill = False
        self.kill_reason: str | None = None
        self.paused = False
        self.paused_reason: str | None = None
        self.paused_until: datetime | None = None
        self.balance = 10000.0
        self.day_start_equity = 10041.5
        self.peak_equity = 10360.0
        self.trades_today = 2
        self.next_ticket = 50123500
        self.csrf = secrets.token_hex(16)
        self.sessions: dict[str, datetime] = {}
        self.login_fails: list[float] = []
        self.confirms: dict[str, dict] = {}
        self.bus: list[tuple[int, str, dict, int | None]] = []  # (seq, sse event name, data, event id)
        self.seq = 0
        self.event_id = 1000
        self.events: list[dict] = []
        self.audit: list[dict] = []
        self.audit_id = 3300
        self.approvals: dict[str, dict] = {}
        self.ai_cost = 3.41
        self.settings = make_settings()
        self.positions: list[dict] = []
        self.trades: list[dict] = []
        self.signals: list[dict] = []
        self.bars: dict[str, list[dict]] = {}
        self.news_events = make_news()
        self._seed()

    # --- seed data
    def _seed(self) -> None:
        t = now()
        self.positions = [
            self._pos(50123456, "buy", 0.12, 4001.85, 3993.40, 4018.75, t - timedelta(hours=2, minutes=30), "auto", 812),
            self._pos(50123470, "sell", 0.05, 4019.60, 4029.10, 4000.60, t - timedelta(minutes=40), "approved", 815),
        ]
        rng = random.Random(11)
        tr = []
        ticket = 50120000
        cursor = t - timedelta(days=45)
        while cursor < t - timedelta(hours=3):
            cursor += timedelta(hours=rng.uniform(6, 22))
            if cursor >= t - timedelta(hours=3):
                break
            side = rng.choice(["buy", "sell"])
            r = rng.choice([-1.0, -1.0, -1.0, -0.6, 0.0, 0.4, 1.0, 1.6, 2.0, 2.0, 2.4])
            r = round(r + rng.uniform(-0.08, 0.08), 2)
            risk = round(rng.uniform(80, 110), 2)
            dur = rng.uniform(1.0, 30.0) * 3600
            entry = round(3900 + 120 * math.sin(cursor.timestamp() / 400000) + rng.uniform(-20, 20), 2)
            dist = rng.uniform(7, 14)
            vol = round(max(0.01, risk / (dist * CONTRACT)), 2)
            sgn = 1 if side == "buy" else -1
            exit_p = round(entry + sgn * dist * r, 2)
            reason = "tp" if r >= 1.9 else "sl" if r <= -0.9 else rng.choice(["breakeven", "trailing", "time_exit", "supertrend", "manual"])
            ticket += rng.randint(3, 40)
            opened = cursor
            closed = cursor + timedelta(seconds=dur)
            if closed > t - timedelta(minutes=5):
                closed = t - timedelta(minutes=5)
            tr.append({
                "id": len(tr) + 1, "ticket": ticket, "symbol": SYMBOL, "side": side, "volume": vol,
                "open_price": entry, "close_price": exit_p, "sl": round(entry - sgn * dist, 2), "tp": round(entry + sgn * dist * 2, 2),
                "opened_at": iso(opened), "closed_at": iso(closed), "duration_s": round((closed - opened).total_seconds(), 0),
                "profit": round(r * risk, 2), "swap": round(-rng.uniform(0, 4) if dur > 20 * 3600 else 0.0, 2),
                "commission": 0.0, "r_multiple": r, "initial_risk": risk, "exit_reason": reason,
                "source": rng.choice(["auto", "auto", "auto", "approved", "manual"]), "session": session_of(opened),
                "signal_id": None,
            })
        self.trades = tr
        self.balance = round(10000 + sum(x["profit"] for x in tr), 2)
        self.day_start_equity = round(self.balance - 60.0, 2)
        self.peak_equity = max(self.balance + 120, 10000)
        self.signals = make_signals(tr, self.positions)
        for kind, lvl, text in [
            ("system", "info", "Gold Bot started on DEMO, mode auto, XAUUSD M15/H1."),
            ("trade_opened", "info", "OPENED XAUUSD BUY 0.12 lots #50123456 at 4001.85, SL 3993.40, TP 4018.75 (risk 101.40 USD)"),
            ("signal_skipped", "info", "SKIPPED XAUUSD sell: Jev skip: confidence 3.9 below 4."),
            ("approval", "warning", "APPROVAL needed: XAUUSD SELL at 4019.60 (semi-auto)."),
            ("trade_opened", "info", "OPENED XAUUSD SELL 0.05 lots #50123470 at 4019.60 (approved from Telegram)"),
            ("news", "warning", "News blackout soon: USD Core CPI m/m at 13:30 UTC."),
        ]:
            self.publish_event(kind, lvl, text)
        for actor, action, detail in [
            ("telegram:5583021", "set_mode", {"old": "semi_auto", "new": "auto"}),
            ("dashboard:local", "set_setting", {"key": "risk.risk_per_trade_pct", "old": 1.0, "new": 1.0}),
            ("mt5_panel", "stop_all_request", {"handled": False, "note": "test flag, ignored"}),
            ("system", "start", {"version": "0.9.0"}),
        ]:
            self.add_audit(actor, action, detail)
        for tf in TF_SECONDS:
            self.bars[tf] = make_bars(tf, self.price, 1500)

    def _pos(self, ticket, side, vol, open_p, sl, tp, opened, source, sid) -> dict:
        risk = abs(open_p - sl) * vol * CONTRACT
        return {"ticket": ticket, "symbol": SYMBOL, "side": side, "volume": vol, "open_price": open_p,
                "current_price": open_p, "sl": sl, "tp": tp, "profit": 0.0, "swap": 0.0, "r_multiple": 0.0,
                "opened_at": iso(opened), "age_s": 0.0, "risk_pct": 0.0, "initial_risk": round(risk, 2),
                "breakeven": False, "source": source, "signal_id": sid}

    # --- derived numbers
    def bid_ask(self) -> tuple[float, float]:
        spread = 0.27 + abs(math.sin(time.time() / 50)) * 0.1
        return round(self.price, 2), round(self.price + spread, 2)

    def update_positions(self) -> None:
        bid, ask = self.bid_ask()
        eq = self.equity()
        t = now()
        for p in self.positions:
            buy = p["side"] == "buy"
            cur = bid if buy else ask
            p["current_price"] = cur
            p["profit"] = round(((cur - p["open_price"]) if buy else (p["open_price"] - cur)) * p["volume"] * CONTRACT, 2)
            p["r_multiple"] = round(p["profit"] / p["initial_risk"], 2) if p["initial_risk"] else None
            opened = parse_time(p["opened_at"])
            p["age_s"] = round((t - opened).total_seconds(), 0) if opened else 0
            be = (p["sl"] >= p["open_price"]) if buy else (p["sl"] <= p["open_price"])
            p["breakeven"] = be
            p["risk_pct"] = 0.0 if be else round(abs(p["open_price"] - p["sl"]) * p["volume"] * CONTRACT / eq * 100, 2)

    def equity(self) -> float:
        return round(self.balance + sum(p["profit"] for p in self.positions), 2)

    def status(self) -> dict:
        bid, ask = self.bid_ask()
        eq = self.equity()
        self.peak_equity = max(self.peak_equity, eq)
        today = eq - self.day_start_equity
        nxt = next((e for e in self.news_events if parse_time(e["time"]) > now() and e["impact"] == "high" and e["currency"] == "USD"), None)
        blk = self.blackout()
        s = self.settings_by_key()
        return {
            "display_name": "Gold Bot", "symbol": SYMBOL, "digits": DIGITS, "mode": self.mode, "account": self.account,
            "account_login": 5039416, "server": "MetaQuotes-Demo",
            "kill_switch": self.kill, "kill_reason": self.kill_reason,
            "paused": self.paused, "paused_reason": self.paused_reason, "paused_until": iso(self.paused_until),
            "mt5_connected": True, "ai_ok": True, "ai_detail": None, "news_ok": True, "news_detail": None,
            "market_open": now().weekday() < 5, "heartbeat_age_s": round(self.rng.uniform(0.2, 2.4), 1),
            "balance": self.balance, "equity": eq, "margin_free": round(eq - sum(p["volume"] for p in self.positions) * 800, 2),
            "currency": "USD",
            "today_pnl": round(today, 2), "today_pnl_pct": round(today / self.day_start_equity * 100, 2),
            "daily_loss_pct": round(max(0.0, -today) / self.day_start_equity * 100, 2),
            "daily_loss_limit_pct": s["risk.max_daily_loss_pct"]["value"],
            "total_drawdown_pct": round(max(0.0, (self.peak_equity - eq) / self.peak_equity * 100), 2),
            "total_drawdown_limit_pct": s["risk.max_total_drawdown_pct"]["value"],
            "open_risk_pct": round(sum(p["risk_pct"] for p in self.positions), 2),
            "open_risk_cap_pct": s["risk.max_total_open_risk_pct"]["value"],
            "positions": len(self.positions), "max_positions": s["risk.max_open_positions"]["value"],
            "trades_today": self.trades_today, "max_trades_per_day": s["risk.max_trades_per_day"]["value"],
            "bid": bid, "ask": ask, "spread": round(ask - bid, 2), "timeframes": {"entry": "M15", "trend": "H1"},
            "next_news": None if nxt is None else {
                "time": nxt["time"], "currency": nxt["currency"], "impact": nxt["impact"], "title": nxt["title"],
                "minutes_to": int((parse_time(nxt["time"]) - now()).total_seconds() // 60),
                "blackout_start": nxt["blackout_start"], "blackout_end": nxt["blackout_end"]},
            "blackout_active": blk is not None,
            "sentiment": {"XAU": 0.35, "USD": -0.2}, "sentiment_updated_at": iso(now().replace(minute=0, second=0, microsecond=0)),
            "approvals": len(self.approvals), "ai_cost_month": round(self.ai_cost, 2), "ai_budget_month": 20.0,
            "version": "0.9.0-mock", "updated_at": iso(now()),
        }

    def blackout(self) -> dict | None:
        t = now()
        for e in self.news_events:
            if e["blocks_trading"] and parse_time(e["blackout_start"]) <= t <= parse_time(e["blackout_end"]):
                return e
        return None

    def settings_by_key(self) -> dict:
        return {i["key"]: i for i in self.settings}

    # --- bus
    def publish(self, name: str, data: dict, event_id: int | None = None) -> None:
        with self.cond:
            self.seq += 1
            self.bus.append((self.seq, name, data, event_id))
            if len(self.bus) > 500:
                del self.bus[:100]
            self.cond.notify_all()

    def publish_event(self, kind: str, level: str, text: str, ticket: int | None = None, signal_id: int | None = None) -> dict:
        with self.lock:
            self.event_id += 1
            ev = {"id": self.event_id, "time": iso(now()), "level": level, "kind": kind, "text": text,
                  "ticket": ticket, "signal_id": signal_id}
            self.events.append(ev)
            del self.events[:-500]
            self.publish("event", ev, ev["id"])
            return ev

    def add_audit(self, actor: str, action: str, detail: dict) -> None:
        with self.lock:
            self.audit_id += 1
            ch = ("dashboard" if actor.startswith("dashboard") else "telegram" if actor.startswith("telegram")
                  else "mt5_panel" if actor == "mt5_panel" else "system")
            self.audit.append({"id": self.audit_id, "created_at": iso(now()), "actor": actor, "channel": ch,
                               "action": action, "detail": detail})

    # --- simulation tick (1 s)
    def tick(self) -> None:
        with self.lock:
            self.price = max(3500.0, self.price + self.rng.gauss(0, 0.45))
            for tf, bars in self.bars.items():
                roll_bars(bars, tf, self.price)
            self.update_positions()
            t = now()
            for p in list(self.positions):
                buy = p["side"] == "buy"
                hit_sl = (p["current_price"] <= p["sl"]) if buy else (p["current_price"] >= p["sl"])
                hit_tp = (p["current_price"] >= p["tp"]) if buy else (p["current_price"] <= p["tp"])
                if hit_sl or hit_tp:
                    self.close_position(p, "tp" if hit_tp else "sl", actor="system")
            for a in list(self.approvals.values()):
                if parse_time(a["expires_at"]) < t:
                    del self.approvals[a["id"]]
                    self.publish("approval", {"action": "expired", "approval": a, "resolved_by": None, "result": None})
                    self.publish_event("approval", "info", f"Approval {a['id']} expired: no answer in time.")
            if self.paused and self.paused_until and t >= self.paused_until:
                self.paused, self.paused_reason, self.paused_until = False, None, None
                self.publish_event("control", "info", "Pause ended: new entries resumed.")
            r = self.rng.random()
            if r < 0.04:
                self.publish_event(*self.rng.choice([
                    ("signal_skipped", "info", "SKIPPED XAUUSD buy: limit: spread 0.71 above 0.15 ATR (0.52)."),
                    ("signal_skipped", "info", "SKIPPED XAUUSD sell: sentiment XAU +0.35 against a sell."),
                    ("system", "info", "Sentiment updated: XAU +0.35, USD -0.20."),
                    ("trade_modified", "info", "MODIFIED XAUUSD #50123456: SL moved to breakeven 4001.85."),
                    ("error", "warning", "RSS feed timeout: fxstreet (will retry)."),
                    ("signal", "info", "Bar close XAUUSD M15: no setup (price outside the Fib zone)."),
                ]))
            elif r < 0.05 and len(self.approvals) < 2:
                self.new_approval()
            elif r < 0.055 and len(self.positions) < 4 and self.mode == "auto" and not self.kill and not self.paused:
                self.open_position(self.rng.choice(["buy", "sell"]), "auto", None)

    def new_approval(self) -> dict:
        bid, ask = self.bid_ask()
        side = self.rng.choice(["buy", "sell"])
        entry = ask if side == "buy" else bid
        dist = round(self.rng.uniform(7, 12), 2)
        sgn = 1 if side == "buy" else -1
        lots = round(100 / (dist * CONTRACT), 2)
        sid = (self.signals[0]["id"] + 1) if self.signals else 1
        a = {"id": secrets.token_hex(4), "symbol": SYMBOL, "side": side, "entry": entry,
             "sl": round(entry - sgn * dist, 2), "tp": round(entry + sgn * dist * 2, 2), "lots_full": lots,
             "risk_full": round(lots * dist * CONTRACT, 2), "reward_risk": 2.0,
             "suggested_factor": self.rng.choice([1.0, 0.5]),
             "reasons": ["H1 trend aligned (EMA21 > EMA50 > EMA200)" if side == "buy" else "H1 trend down (EMA21 < EMA50 < EMA200)",
                         "Pullback into the 50 to 61.8% zone", "Rejection candle on M15"],
             "gate_summary": "Jev: take (take 58%, take_half 30%, skip 12%), confidence 6.4/10, news risk low",
             "notes": ["Sentiment: XAU +0.35 supports buy" if side == "buy" else "Sentiment: XAU +0.35 against sell, half size"],
             "signal_id": sid, "created_at": iso(now()), "expires_at": iso(now() + timedelta(minutes=5))}
        self.approvals[a["id"]] = a
        self.signals.insert(0, signal_row(sid, now(), side, entry, a["sl"], a["tp"], "pending", "waiting for approval",
                                          approval_id=a["id"], rng=self.rng))
        self.publish("approval", {"action": "added", "approval": a, "resolved_by": None, "result": None})
        self.publish_event("approval", "warning", f"APPROVAL needed: XAUUSD {side.upper()} at {entry:.2f}, "
                                                  f"SL {a['sl']:.2f}, TP {a['tp']:.2f}. Expires in 5 min.", signal_id=sid)
        return a

    def open_position(self, side: str, source: str, signal_id: int | None, lots: float | None = None,
                      sl: float | None = None, tp: float | None = None) -> dict:
        bid, ask = self.bid_ask()
        entry = ask if side == "buy" else bid
        sgn = 1 if side == "buy" else -1
        dist = round(self.rng.uniform(7, 12), 2)
        sl = sl if sl is not None else round(entry - sgn * dist, 2)
        tp = tp if tp is not None else round(entry + sgn * abs(entry - sl) * 2, 2)
        lots = lots if lots is not None else round(max(0.01, 100 / (abs(entry - sl) * CONTRACT)), 2)
        self.next_ticket += self.rng.randint(1, 9)
        p = self._pos(self.next_ticket, side, lots, entry, sl, tp, now(), source, signal_id)
        self.positions.append(p)
        self.trades_today += 1
        self.update_positions()
        self.publish("position", {"action": "opened", "position": p})
        self.publish_event("trade_opened", "info", f"OPENED XAUUSD {side.upper()} {lots} lots #{p['ticket']} at {entry:.2f}, "
                                                   f"SL {sl:.2f}, TP {tp:.2f} (risk {p['initial_risk']:.2f} USD)",
                           ticket=p["ticket"], signal_id=signal_id)
        return p

    def close_position(self, p: dict, reason: str, actor: str) -> dict:
        self.positions = [x for x in self.positions if x["ticket"] != p["ticket"]]
        self.balance = round(self.balance + p["profit"], 2)
        opened = parse_time(p["opened_at"])
        t = now()
        tr = {"id": len(self.trades) + 1, "ticket": p["ticket"], "symbol": SYMBOL, "side": p["side"], "volume": p["volume"],
              "open_price": p["open_price"], "close_price": p["current_price"], "sl": p["sl"], "tp": p["tp"],
              "opened_at": p["opened_at"], "closed_at": iso(t), "duration_s": round((t - opened).total_seconds(), 0),
              "profit": p["profit"], "swap": p.get("swap", 0.0), "commission": 0.0, "r_multiple": p["r_multiple"], "initial_risk": p["initial_risk"],
              "exit_reason": reason, "source": p["source"], "session": session_of(opened), "signal_id": p["signal_id"]}
        self.trades.append(tr)
        self.publish("position", {"action": "closed", "position": p})
        side = p["side"].upper()
        self.publish_event("trade_closed", "info", f"CLOSED XAUUSD {side} #{p['ticket']}: {reason}, P/L {p['profit']:+,.2f} "
                                                   f"({p['r_multiple']:+.2f}R)", ticket=p["ticket"])
        return tr


def session_of(dt: datetime) -> str:
    h = dt.hour
    return "london" if 7 <= h < 13 else "new_york" if 13 <= h < 22 else "asia"


# ----------------------------------------------------------------------------------------------- fake data builders
def make_settings() -> list[dict]:
    def item(key, label, group, typ, value, mn=None, mx=None, ceiling=None, floor=None, step=None, unit=None, desc="", choices=None):
        return {"key": key, "label": label, "group": group, "type": typ, "value": value, "default": value,
                "min": mn, "max": mx, "ceiling": ceiling, "floor": floor, "step": step, "unit": unit,
                "choices": choices, "overridden": False, "description": desc}
    return [
        item("risk.risk_per_trade_pct", "Risk per trade", "Risk", "float", 1.0, 0.01, 5.0, 2.0, None, 0.05, "%", "Money risked per full-size trade, % of equity."),
        item("risk.max_daily_loss_pct", "Daily loss limit", "Risk", "float", 3.0, 0.1, 20.0, 5.0, None, 0.1, "%", "Pause until tomorrow when today's loss reaches this."),
        item("risk.max_total_drawdown_pct", "Total drawdown limit", "Risk", "float", 10.0, 1.0, 50.0, 20.0, None, 0.5, "%", "Kill switch when the drawdown from the peak reaches this."),
        item("risk.max_trades_per_day", "Trades per day", "Risk", "int", 5, 1, 50, 15, None, 1, None, "New trades allowed per UTC day."),
        item("risk.max_open_positions", "Open positions (N)", "Risk", "int", 5, 1, 20, 6, None, 1, None, "Gold positions open at once."),
        item("risk.max_positions_per_symbol", "Positions per symbol", "Risk", "int", 5, 1, 20, 6, None, 1, None, "Positions on XAUUSD at once."),
        item("risk.max_total_open_risk_pct", "Total open risk cap", "Risk", "float", 3.0, 0.1, 20.0, 5.0, None, 0.1, "%", "Sum of open risk across all positions."),
        item("risk.min_entry_spacing_atr", "Entry spacing", "Risk", "float", 1.0, 0.0, 10.0, None, None, 0.1, "ATR", "A new entry must be at least this far from the last one."),
        item("risk.max_spread_atr", "Max spread", "Risk", "float", 0.15, 0.01, 1.0, 0.3, None, 0.01, "ATR", "Skip entries when the spread is wider than this fraction of ATR."),
        item("risk.min_reward_risk", "Min reward : risk", "Risk", "float", 1.5, 0.5, 10.0, None, None, 0.1, None, "Skip setups with a smaller target."),
        item("strategy.min_rule_score", "Min rule score", "Strategy", "float", 0.6, 0.0, 1.0, None, None, 0.05, None, "Rule engine score needed for a candidate."),
        item("ai.on_outage", "When the AI is down", "AI", "choice", "approval", desc="approval: send an approval card. skip: drop the signal.", choices=["approval", "skip"]),
        item("ai.confidence.skip_below", "Jev: skip below", "AI", "int", 4, 0, 10, None, None, 1, "/10", "Skip when Jev's confidence is below this."),
        item("ai.confidence.half_size_below", "Jev: half size below", "AI", "int", 7, 0, 10, None, None, 1, "/10", "Half size when Jev's confidence is below this."),
        item("news.blackout.high_minutes_before", "Blackout before news", "News", "int", 30, 0, 240, None, None, 5, "min", "No entries this long before a high-impact USD event."),
        item("news.blackout.high_minutes_after", "Blackout after news", "News", "int", 30, 0, 240, None, None, 5, "min", "No entries this long after it."),
        item("news.sentiment.strong", "Strong sentiment", "News", "float", 0.5, 0.0, 1.0, None, None, 0.05, None, "Score that blocks a trade against it."),
        item("news.sentiment.moderate", "Moderate sentiment", "News", "float", 0.25, 0.0, 1.0, None, None, 0.05, None, "Score that halves a trade against it."),
        item("trade_management.breakeven_at_r", "Breakeven at", "Trade management", "float", 1.0, 0.0, 10.0, None, None, 0.1, "R", "Move SL to entry at this profit."),
        item("trade_management.max_trade_duration_hours", "Max trade duration", "Trade management", "float", 48.0, 1.0, 720.0, None, None, 1, "h", "Close trades older than this."),
        item("telegram.approval_timeout_minutes", "Approval timeout", "Approvals", "int", 5, 1, 120, None, None, 1, "min", "Approval cards expire after this."),
    ]


def make_news() -> list[dict]:
    t = now().replace(second=0, microsecond=0)
    base = t.replace(minute=30) + timedelta(hours=2)
    rows = [
        (-20, "USD", "medium", "Unemployment Claims", "221K", "219K", "224K"),
        (-3, "EUR", "medium", "ECB President Speaks", None, None, None),
        (0, "USD", "high", "Core CPI m/m", "0.3%", "0.2%", None),
        (0, "USD", "high", "CPI y/y", "2.9%", "3.0%", None),
        (5, "USD", "medium", "FOMC Member Speaks", None, None, None),
        (22, "USD", "high", "Retail Sales m/m", "0.4%", "0.1%", None),
        (26, "CNY", "high", "Industrial Production y/y", "5.4%", "5.2%", None),
        (46, "USD", "high", "Prelim UoM Consumer Sentiment", "71.2", "70.5", None),
        (70, "USD", "low", "Baker Hughes Rig Count", None, None, None),
        (118, "USD", "high", "FOMC Meeting Minutes", None, None, None),
    ]
    out = []
    for h, cur, imp, title, f, p, a in rows:
        when = base + timedelta(hours=h)
        blocks = cur == "USD" and imp == "high"
        out.append({"time": iso(when), "currency": cur, "impact": imp, "title": title, "forecast": f, "previous": p,
                    "actual": a, "blackout_start": iso(when - timedelta(minutes=30)) if blocks else None,
                    "blackout_end": iso(when + timedelta(minutes=30)) if blocks else None, "blocks_trading": blocks})
    return out


def make_bars(tf: str, last_price: float, n: int) -> list[dict]:
    sec = TF_SECONDS[tf]
    rng = random.Random(sum(map(ord, tf)))
    end = int(time.time() // sec * sec)
    vol = 0.9 * math.sqrt(sec / 60)
    closes = [last_price]
    drift = rng.uniform(-0.05, 0.05) * vol
    for i in range(n - 1):
        wave = math.sin(i / 37) * vol * 0.35
        closes.append(closes[-1] - drift - wave * 0.2 + rng.gauss(0, vol * 0.55))
    closes.reverse()
    bars = []
    prev = closes[0]
    for i, c in enumerate(closes):
        o = prev
        hi = max(o, c) + abs(rng.gauss(0, vol * 0.3))
        lo = min(o, c) - abs(rng.gauss(0, vol * 0.3))
        bars.append({"t": end - (n - 1 - i) * sec, "open": round(o, 2), "high": round(hi, 2), "low": round(lo, 2),
                     "close": round(c, 2), "volume": int(rng.uniform(400, 3000) * math.sqrt(sec / 900))})
        prev = c
    return bars


def roll_bars(bars: list[dict], tf: str, price: float) -> None:
    sec = TF_SECONDS[tf]
    cur = int(time.time() // sec * sec)
    last = bars[-1]
    if cur > last["t"]:
        bars.append({"t": cur, "open": last["close"], "high": max(last["close"], price), "low": min(last["close"], price),
                     "close": round(price, 2), "volume": 0})
        del bars[:-1500]
        last = bars[-1]
    last["close"] = round(price, 2)
    last["high"] = round(max(last["high"], price), 2)
    last["low"] = round(min(last["low"], price), 2)
    last["volume"] += 3


def ema(values: list[float], period: int) -> list[float | None]:
    k = 2 / (period + 1)
    out: list[float | None] = []
    e = None
    for i, v in enumerate(values):
        if i < period - 1:
            out.append(None)
            continue
        if e is None:
            e = sum(values[i - period + 1:i + 1]) / period
        else:
            e = v * k + e * (1 - k)
        out.append(e)
    return out


def signal_row(sid, created, side, entry, sl, tp, outcome, reason, ticket=None, approval_id=None, rng=None) -> dict:
    rng = rng or random.Random(sid)
    take = rng.uniform(0.2, 0.75)
    half = rng.uniform(0.05, 1 - take - 0.02)
    skip = max(0.0, 1 - take - half)
    probs = {"take": round(take, 3), "take_half": round(half, 3), "skip": round(skip, 3)}
    decision = max(probs, key=probs.get)
    conf10 = round(rng.uniform(2.5, 8.5), 1)
    news_risk = rng.choice(["low", "low", "medium", "high"])
    action = "skip" if decision == "skip" or conf10 < 4 or news_risk == "high" else "half" if decision == "take_half" or conf10 < 7 or news_risk == "medium" else "full"
    ai_ok = rng.random() > 0.05
    checks = {"trend": True, "fib_zone": rng.random() > 0.2, "trigger": rng.random() > 0.15, "volume": rng.random() > 0.4,
              "supertrend": rng.random() > 0.3}
    ver_fail = [] if outcome != "skipped" or rng.random() > 0.35 else [rng.choice([
        "reward:risk 1.2 below 1.5", "spread 0.71 above 0.15 ATR", "USD news blackout (Core CPI m/m)", "SL inside the 3.00 USD floor"])]
    sent_text = rng.choice(["XAU +0.35 supports buy", "XAU +0.35 against sell: half size", "sentiment neutral"])
    jev_text = "Jev: {} ({}), confidence {}/10, news risk {}, trend aligned {:.0%}".format(
        decision, ", ".join(f"{k} {v:.0%}" for k, v in sorted(probs.items(), key=lambda kv: -kv[1])), conf10, news_risk, 0.8)
    bar_time = created.replace(minute=created.minute // 15 * 15, second=0, microsecond=0) - timedelta(minutes=15)
    return {
        "id": sid, "created_at": iso(created), "bar_time": iso(bar_time), "symbol": SYMBOL, "timeframe": "M15", "direction": side,
        "entry": round(entry, 2), "sl": round(sl, 2), "tp": round(tp, 2),
        "reward_risk": round(abs(tp - entry) / abs(entry - sl), 2) if entry != sl else None,
        "rule_score": round(rng.uniform(0.6, 0.95), 2),
        "reasons": ["H1 trend aligned: EMA21, EMA50, EMA200 stacked" if side == "buy" else "H1 trend down: EMAs stacked lower",
                    "Pullback into the 50 to 61.8% Fibonacci zone", rng.choice(["Bullish engulfing", "Pin bar rejection", "Break of the M15 swing"])],
        "checks": checks,
        "verification": {"passed": not ver_fail, "failures": ver_fail},
        "sentiment": None if ver_fail else {"text": sent_text, "factor": 0.5 if "half" in sent_text else 1.0, "XAU": 0.35, "USD": -0.2},
        "jev": None if ver_fail else {
            "decision": decision if ai_ok else None, "action": action if ai_ok else None, "probs": probs if ai_ok else {},
            "confidence": round(conf10 / 10, 3) if ai_ok else None, "confidence10": conf10 if ai_ok else None,
            "news_risk": news_risk if ai_ok else None, "trend_aligned_p": 0.8 if ai_ok else None,
            "reason": ("Jev decision: " + decision) if ai_ok else "AI unavailable",
            "text": jev_text if ai_ok else "AI unavailable (timeout after 20 s)", "ok": ai_ok,
            "error": None if ai_ok else "timeout after 20 s", "model": "jev-gate-v3", "latency_ms": rng.randint(900, 3200),
            "cost_usd": round(rng.uniform(0.002, 0.006), 4)},
        "outcome": outcome, "outcome_reason": "; ".join(ver_fail) if ver_fail else reason,
        "factor": 1.0 if action == "full" else 0.5, "lots": round(rng.uniform(0.04, 0.14), 2), "risk_amount": round(rng.uniform(80, 105), 2),
        "ticket": ticket, "approval_id": approval_id,
        "leg_id": f"XAUUSD-M15-{bar_time:%Y%m%dT%H%M}-{'up' if side == 'buy' else 'down'}",
    }


def make_signals(trades: list[dict], positions: list[dict]) -> list[dict]:
    rng = random.Random(5)
    rows = []
    sid = 700
    for tr in trades:
        sid += 1
        tr["signal_id"] = sid
        rows.append(signal_row(sid, parse_time(tr["opened_at"]) - timedelta(seconds=40), tr["side"], tr["open_price"], tr["sl"], tr["tp"],
                               "traded", f"order filled #{tr['ticket']}", ticket=tr["ticket"], rng=rng))
        for _ in range(rng.randint(0, 2)):
            sid += 1
            created = parse_time(tr["opened_at"]) - timedelta(hours=rng.uniform(1, 8))
            side = rng.choice(["buy", "sell"])
            e = tr["open_price"] + rng.uniform(-15, 15)
            sgn = 1 if side == "buy" else -1
            outcome = rng.choice(["skipped", "skipped", "skipped", "paper", "failed"])
            reason = {"skipped": rng.choice(["Jev skip: confidence 3.2 below 4", "limit: 5 trades today", "approval expired",
                                             "sentiment strongly against sell"]),
                      "paper": "paper trade 0.08 lots", "failed": "order_send retcode 10018 market closed"}[outcome]
            rows.append(signal_row(sid, created, side, e, e - sgn * 9, e + sgn * 18, outcome, reason, rng=rng))
    for p in positions:
        sid += 1
        p["signal_id"] = sid
        rows.append(signal_row(sid, parse_time(p["opened_at"]) - timedelta(seconds=30), p["side"], p["open_price"], p["sl"], p["tp"],
                               "traded", f"order filled #{p['ticket']}", ticket=p["ticket"], rng=rng))
    rows.sort(key=lambda r: r["created_at"], reverse=True)
    return rows


def stats_for(trades: list[dict], eq_points: list[dict], period: str, frm: datetime, to: datetime, ai_cost: float) -> dict:
    def block(rows: list[dict]) -> dict:
        n = len(rows)
        wins = [r for r in rows if r["profit"] > 0]
        losses = [r for r in rows if r["profit"] <= 0]
        gp = sum(r["profit"] for r in wins)
        gl = sum(r["profit"] for r in losses)
        rs = [r["r_multiple"] for r in rows if r["r_multiple"] is not None]
        pf_inf = n > 0 and gl == 0 and gp > 0
        return {
            "trades": n, "wins": len(wins), "losses": len(losses),
            "win_rate": round(len(wins) / n, 4) if n else None,
            "net_profit": round(gp + gl, 2), "gross_profit": round(gp, 2), "gross_loss": round(gl, 2),
            "profit_factor": round(gp / -gl, 3) if gl < 0 else None, "profit_factor_infinite": pf_inf,
            "expectancy_r": round(sum(rs) / len(rs), 3) if rs else None,
            "avg_win_r": round(sum(r["r_multiple"] for r in wins) / len(wins), 3) if wins else None,
            "avg_loss_r": round(sum(r["r_multiple"] for r in losses) / len(losses), 3) if losses else None,
            "swap": round(sum(r.get("swap") or 0 for r in rows), 2),
            "commission": round(sum(r.get("commission") or 0 for r in rows), 2),
        }

    out = {"period": period, "from": iso(frm), "to": iso(to)} | block(trades)
    run = best = 0
    for r in sorted(trades, key=lambda x: x["closed_at"]):
        run = run + 1 if r["profit"] <= 0 else 0
        best = max(best, run)
    peak, mdd = None, 0.0
    for p in eq_points:
        peak = p["equity"] if peak is None else max(peak, p["equity"])
        mdd = max(mdd, (peak - p["equity"]) / peak * 100)
    out.update({
        "best_trade": max((r["profit"] for r in trades), default=None),
        "worst_trade": min((r["profit"] for r in trades), default=None),
        "avg_duration_s": round(sum(r["duration_s"] for r in trades) / len(trades), 0) if trades else None,
        "max_consecutive_losses": best if trades else None,
        "max_drawdown_pct": round(mdd, 2) if eq_points else None,
        "return_pct": round(out["net_profit"] / 10000 * 100, 2) if trades else None,
        "ai_cost": round(ai_cost, 2),
    })
    for name, key in (("by_session", "session"), ("by_direction", "side"), ("by_exit_reason", "exit_reason")):
        groups: dict[str, list] = {}
        for r in trades:
            groups.setdefault(r[key], []).append(r)
        out[name] = [{"key": k} | block(v) for k, v in sorted(groups.items(), key=lambda kv: -len(kv[1]))]
    return out


def equity_points(st: State, frm: datetime, to: datetime, max_points: int) -> list[dict]:
    closed = sorted(st.trades, key=lambda x: x["closed_at"])
    start_bal = 10000.0
    first = now() - timedelta(days=46)
    pts = [{"time": iso(first), "balance": start_bal, "equity": start_bal, "kind": "initial"}]
    t = first.replace(minute=0, second=0, microsecond=0) + timedelta(hours=1)
    i, bal = 0, start_bal
    rng = random.Random(3)
    while t <= now():
        while i < len(closed) and parse_time(closed[i]["closed_at"]) <= t:
            bal += closed[i]["profit"]
            i += 1
        kind = "day_start" if t.hour == 0 else "periodic"
        pts.append({"time": iso(t), "balance": round(bal, 2), "equity": round(bal + rng.gauss(0, 25), 2), "kind": kind})
        t += timedelta(hours=1)
    pts.append({"time": iso(now()), "balance": st.balance, "equity": st.equity(), "kind": "periodic"})
    sel = [p for p in pts if frm <= parse_time(p["time"]) <= to]
    if len(sel) > max_points:
        step = len(sel) / max_points
        keep = {int(k * step) for k in range(max_points)} | {0, len(sel) - 1}
        sel = [p for j, p in enumerate(sel) if j in keep or p["kind"] == "day_start"]
    return sel


def period_range(period: str, q: dict) -> tuple[datetime, datetime]:
    t = now()
    if period == "today":
        return t.replace(hour=0, minute=0, second=0, microsecond=0), t
    if period == "week":
        d = t.replace(hour=0, minute=0, second=0, microsecond=0)
        return d - timedelta(days=d.weekday()), t
    if period == "month":
        return t.replace(day=1, hour=0, minute=0, second=0, microsecond=0), t
    if period == "all":
        return t - timedelta(days=3650), t
    if period == "custom":
        frm, to = parse_time(q.get("from")), parse_time(q.get("to"), end=True)
        if not frm or not to:
            raise ApiError(422, "validation_error", "period=custom needs from and to")
        return frm, to
    raise ApiError(422, "validation_error", f"unknown period {period!r}; use today, week, month, all or custom")


STATE: State  # set in main()


# ----------------------------------------------------------------------------------------------- HTTP handler
class Handler(BaseHTTPRequestHandler):
    server_version = "GoldBotMock/1.0"

    def log_message(self, fmt, *args):  # quieter console
        if "/api/stream" not in (args[0] if args else ""):
            super().log_message(fmt, *args)

    # --- helpers
    def send_json(self, status: int, obj, extra_headers: dict | None = None) -> None:
        body = json.dumps(obj).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        for k, v in (extra_headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def redirect(self, location: str, cookie: str | None = None) -> None:
        self.send_response(303)
        self.send_header("Location", location)
        if cookie:
            self.send_header("Set-Cookie", cookie)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def session_user(self) -> str | None:
        if not REMOTE:
            return "local"
        c = cookies.SimpleCookie(self.headers.get("Cookie", ""))
        sid = c["goldbot_session"].value if "goldbot_session" in c else None
        exp = STATE.sessions.get(sid or "")
        return USER if exp and exp > now() else None

    def query(self) -> dict:
        return {k: v[-1] for k, v in parse_qs(urlsplit(self.path).query).items()}

    def read_json(self) -> dict:
        n = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(n) if n else b""
        if not raw:
            return {}
        try:
            data = json.loads(raw)
        except json.JSONDecodeError as e:
            raise ApiError(400, "bad_request", f"invalid JSON: {e}") from e
        if not isinstance(data, dict):
            raise ApiError(400, "bad_request", "body must be a JSON object")
        return data

    # --- verbs
    def do_GET(self):
        path = unquote(urlsplit(self.path).path)
        try:
            if path.startswith("/api/"):
                if path not in ("/api/session",) and self.session_user() is None:
                    raise ApiError(401, "unauthorized", "Please sign in.")
                if path == "/api/stream":
                    return self.stream()
                if path == "/api/trades" and self.query().get("format") in ("csv", "xlsx", "docx", "pdf"):
                    return self.trades_file(self.query()["format"])
                fn = GET_ROUTES.get(path)
                if fn is None:
                    raise ApiError(404, "not_found", f"no endpoint {path}")
                with STATE.lock:
                    obj = fn(self, self.query())
                return self.send_json(200, obj)
            return self.static(path)
        except ApiError as e:
            self.send_json(e.status, {"error": e.code, "detail": e.detail})
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            pass
        except Exception as e:  # noqa: BLE001 - mock: report, never crash
            self.send_json(500, {"error": "internal_error", "detail": str(e)[:200]})

    def do_POST(self):
        path = unquote(urlsplit(self.path).path)
        try:
            if path == "/login":
                return self.login()
            if self.session_user() is None:
                raise ApiError(401, "unauthorized", "Please sign in.")
            if self.headers.get("X-CSRF-Token") != STATE.csrf:
                raise ApiError(403, "csrf_failed", "Missing or wrong X-CSRF-Token header.")
            body = self.read_json()
            if path == "/logout":
                jar = cookies.SimpleCookie(self.headers.get("Cookie", ""))
                if "goldbot_session" in jar:
                    STATE.sessions.pop(jar["goldbot_session"].value, None)
                c ="goldbot_session=; HttpOnly; SameSite=Strict; Path=/; Max-Age=0"
                return self.send_json(200, {"ok": True}, {"Set-Cookie": c})
            with STATE.lock:
                obj = post_route(path, body, "dashboard:" + (self.session_user() or "local"))
            return self.send_json(200, obj)
        except ApiError as e:
            self.send_json(e.status, {"error": e.code, "detail": e.detail})
        except Exception as e:  # noqa: BLE001
            self.send_json(500, {"error": "internal_error", "detail": str(e)[:200]})

    # --- auth
    def login(self):
        n = int(self.headers.get("Content-Length") or 0)
        form = {k: v[-1] for k, v in parse_qs(self.rfile.read(n).decode("utf-8")).items()}
        nxt = form.get("next", "")
        nxt = nxt if nxt.startswith("#/") and nxt[2:].replace("-", "").isalpha() else ""
        if not REMOTE:
            return self.redirect("/" + nxt)
        t = time.time()
        STATE.login_fails = [x for x in STATE.login_fails if t - x < 900]
        if len(STATE.login_fails) >= 5:
            return self.redirect("/login.html?error=rate_limited")
        if form.get("username") == USER and form.get("password") == PASSWORD:
            sid = secrets.token_urlsafe(24)
            STATE.sessions[sid] = now() + timedelta(hours=12)
            STATE.add_audit("dashboard:" + USER, "login", {})
            return self.redirect("/" + nxt, f"goldbot_session={sid}; HttpOnly; SameSite=Strict; Path=/; Max-Age=43200")
        STATE.login_fails.append(t)
        STATE.add_audit("dashboard:" + (form.get("username") or "?"), "login_failed", {})
        return self.redirect("/login.html?error=invalid")

    # --- static files
    def static(self, path: str):
        if path in ("/", "/index.html") and self.session_user() is None:
            return self.redirect("/login.html")
        if path == "/":
            path = "/index.html"
        if path.startswith("/reports/"):
            if self.session_user() is None:
                return self.redirect("/login.html")
            return self.report_file(path[len("/reports/"):])
        target = (WEB / path.lstrip("/")).resolve()
        if WEB.resolve() not in target.parents or not target.is_file() or target.suffix == ".md":
            self.send_response(404)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.end_headers()
            self.wfile.write(b"Not found")
            return
        data = target.read_bytes()
        ctype = {".js": "text/javascript; charset=utf-8", ".css": "text/css; charset=utf-8",
                 ".html": "text/html; charset=utf-8", ".txt": "text/plain; charset=utf-8"}.get(
            target.suffix, mimetypes.guess_type(target.name)[0] or "application/octet-stream")
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-cache")
        self.end_headers()
        self.wfile.write(data)

    def report_file(self, name: str):
        target = (REPORTS / name).resolve()
        if REPORTS.exists() and REPORTS.resolve() in target.parents and target.is_file() and target.suffix == ".html":
            data = target.read_bytes()
        elif name == "sample_report.html":
            data = b"<!doctype html><meta charset=utf-8><title>Sample report</title><h1>Sample backtest report (mock)</h1>"
        else:
            self.send_response(404)
            self.end_headers()
            return
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def trades_file(self, fmt: str):
        q = self.query()
        with STATE.lock:
            rows = api_trades(self, q)["trades"]
            stats = api_stats(self, {**q, "period": "custom"})
        fields = ["id", "ticket", "symbol", "side", "volume", "open_price", "close_price", "sl", "tp", "opened_at", "closed_at",
                  "duration_s", "profit", "swap", "commission", "r_multiple", "initial_risk", "exit_reason", "source",
                  "session", "signal_id"]
        from fxbot.dashboard import exports  # the real files (needs the project's .venv)

        data = exports.build(fmt, rows, fields, stats, parse_time(stats["from"]), parse_time(stats["to"]))
        frm, to = (q.get("from") or "start")[:10], (q.get("to") or "now")[:10]
        self.send_response(200)
        self.send_header("Content-Type", exports.MEDIA_TYPES[fmt])
        self.send_header("Content-Disposition", f'attachment; filename="goldbot-trades-{frm}-{to}.{fmt}"')
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    # --- SSE
    def stream(self):
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Accel-Buffering", "no")
        self.end_headers()

        def send(name: str, data: dict, eid: int | None = None) -> None:
            msg = (f"id: {eid}\n" if eid is not None else "") + f"event: {name}\ndata: {json.dumps(data)}\n\n"
            self.wfile.write(msg.encode("utf-8"))
            self.wfile.flush()

        try:
            last_id = int(self.headers.get("Last-Event-ID") or 0)
        except ValueError:
            last_id = 0
        with STATE.lock:
            my_seq = STATE.seq
            replay = [e for e in STATE.events if e["id"] > last_id][-200:] if last_id else []
            hello = {"server_time": iso(now()), "version": "0.9.0-mock", "remote": REMOTE, "user": self.session_user(),
                     "last_event_id": STATE.event_id}
        try:
            self.wfile.write(b"retry: 3000\n\n")
            send("hello", hello)
            for e in replay:
                send("event", e, e["id"])
            next_status = 0.0
            next_ping = time.time() + 15
            while True:
                with STATE.cond:
                    STATE.cond.wait(timeout=0.5)
                    pending = [b for b in STATE.bus if b[0] > my_seq]
                    if pending:
                        my_seq = pending[-1][0]
                    snap = None
                    if time.time() >= next_status:
                        STATE.update_positions()
                        snap = (STATE.status(), [dict(p) for p in STATE.positions])
                for _, name, data, eid in pending:
                    send(name, data, eid)
                if snap:
                    next_status = time.time() + 2
                    send("status", snap[0])
                    for p in snap[1]:
                        send("position", {"action": "updated", "position": p})
                if time.time() >= next_ping:
                    self.wfile.write(b": ping\n\n")
                    self.wfile.flush()
                    next_ping = time.time() + 15
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
            return


# ----------------------------------------------------------------------------------------------- GET endpoints
def int_param(q: dict, name: str, default: int, lo: int, hi: int) -> int:
    raw = q.get(name)
    if raw in (None, ""):
        return default
    try:
        v = int(raw)
    except ValueError as e:
        raise ApiError(422, "validation_error", f"{name} must be an integer") from e
    if not lo <= v <= hi:
        raise ApiError(422, "validation_error", f"{name} must be between {lo} and {hi}")
    return v


def api_session(h: Handler, q: dict) -> dict:
    user = h.session_user()
    return {"remote": REMOTE, "authenticated": user is not None, "user": user,
            "expires_at": iso(now() + timedelta(hours=12)) if REMOTE and user else None, "display_name": "Gold Bot"}


def api_csrf(h, q):
    return {"csrf_token": STATE.csrf}


def api_status(h, q):
    STATE.update_positions()
    return STATE.status()


def api_positions(h, q):
    STATE.update_positions()
    return {"positions": sorted(STATE.positions, key=lambda p: p["opened_at"]), "updated_at": iso(now())}


def api_approvals(h, q):
    return {"approvals": sorted(STATE.approvals.values(), key=lambda a: a["created_at"])}


def api_pending(h, q):
    bid, _ = STATE.bid_ask()
    t = now()

    def row(kind, strategy, name, side, tf, level, dist, lots, status, ready, since, until):
        sgn = 1 if side == "buy" else -1
        return {"kind": kind, "strategy": strategy, "name": name, "symbol": SYMBOL, "side": side, "timeframe": tf,
                "level": level, "sl": round(level - sgn * dist, 2) if level else None,
                "tp": round(level + sgn * dist * 1.5, 2) if level else None, "lots": lots, "status": status,
                "ready": ready, "since": iso(since), "expires_at": iso(until) if until else None, "ticket": None}

    items = [row("approval", "approval", "Waiting for your approval", a["side"], "M15", a["entry"], abs(a["entry"] - a["sl"]),
                 a["lots_full"], "Approve or reject it on the Overview page or in Telegram", None, t, parse_time(a["expires_at"]))
             for a in STATE.approvals.values()]
    items += [
        row("waiting", "london", "London breakout", "buy", "M15", round(bid - 4.2, 2), 18.5, 0.05,
            "Checks pass now, waiting for price to come back to the level", True, t - timedelta(minutes=30), t + timedelta(minutes=95)),
        row("waiting", "crossover", "EMA / SMA 9/21 crossover", "sell", "M15", round(bid + 3.1, 2), 21.0, 0.04,
            "Blocked for now: MACD histogram +0.41 against the sell", False, t - timedelta(minutes=45), t + timedelta(minutes=80)),
        row("scheduled", "daily_min", "Daily minimum trade", "buy", "M15", None, 0, None,
            "Opens at market price from 12:00 UTC, only if no other trade opens first. Side follows the trend at that moment",
            None, t, t + timedelta(hours=5))]
    return {"items": items, "blocked": None, "errors": [], "updated_at": iso(t)}


def api_events(h, q):
    limit = int_param(q, "limit", 50, 1, 500)
    after = int_param(q, "after_id", 0, 0, 10**12)
    return {"events": [e for e in STATE.events if e["id"] > after][-limit:]}


def api_trades(h, q):
    frm = parse_time(q.get("from")) or now() - timedelta(days=30)
    to = parse_time(q.get("to"), end=True) or now()
    limit = int_param(q, "limit", 500, 1, 5000)
    rows = [t for t in STATE.trades if frm <= parse_time(t["closed_at"]) <= to]
    rows.sort(key=lambda t: t["closed_at"], reverse=True)
    rows = rows[:limit]
    return {"from": iso(frm), "to": iso(to), "count": len(rows), "trades": rows}


def api_stats(h, q):
    period = q.get("period") or "month"
    frm, to = period_range(period, q)
    rows = [t for t in STATE.trades if frm <= parse_time(t["closed_at"]) <= to]
    return stats_for(rows, equity_points(STATE, frm, to, 5000), period, frm, to, STATE.ai_cost)


def api_equity(h, q):
    frm = parse_time(q.get("from")) or now() - timedelta(days=30)
    to = parse_time(q.get("to"), end=True) or now()
    mp = int_param(q, "max_points", 1000, 10, 10000)
    return {"from": iso(frm), "to": iso(to), "currency": "USD", "initial_balance": 10000.0,
            "points": equity_points(STATE, frm, to, mp)}


def api_signals(h, q):
    limit = int_param(q, "limit", 100, 1, 1000)
    outcome, direction = q.get("outcome"), q.get("direction")
    if outcome and outcome not in ("traded", "skipped", "pending", "paper", "failed"):
        raise ApiError(422, "validation_error", "outcome must be traded, skipped, pending, paper or failed")
    if direction and direction not in ("buy", "sell"):
        raise ApiError(422, "validation_error", "direction must be buy or sell")
    rows = [s for s in STATE.signals if (not outcome or s["outcome"] == outcome) and (not direction or s["direction"] == direction)]
    return {"signals": rows[:limit]}


def api_bars(h, q):
    tf = q.get("tf") or "M15"
    if tf not in TF_SECONDS:
        raise ApiError(422, "validation_error", "tf must be one of " + ", ".join(TF_SECONDS))
    n = int_param(q, "n", 300, 10, 1500)
    if (q.get("symbol") or SYMBOL) != SYMBOL:
        raise ApiError(422, "validation_error", "only XAUUSD is traded")
    full = STATE.bars[tf]
    closes = [b["close"] for b in full]
    emas = {p: ema(closes, p) for p in (9, 36, 200)}
    start = len(full) - n
    bars = full[start:]
    candles = [{"time": iso(datetime.fromtimestamp(b["t"], UTC)), "open": b["open"], "high": b["high"], "low": b["low"],
                "close": b["close"], "volume": b["volume"]} for b in bars]
    ema_out = {str(p): [{"time": candles[i]["time"], "value": round(v, 2)} for i, v in enumerate(emas[p][start:]) if v is not None]
               for p in (9, 36, 200)}
    look = bars[-60:]
    hi_i = max(range(len(look)), key=lambda i: look[i]["high"])
    lo_i = min(range(len(look)), key=lambda i: look[i]["low"])
    up = lo_i < hi_i
    a, b = (look[lo_i], look[hi_i]) if up else (look[hi_i], look[lo_i])
    p0 = a["low"] if up else a["high"]
    p1 = b["high"] if up else b["low"]
    levels = [{"ratio": r, "price": round(p1 - (p1 - p0) * r, 2)} for r in (0.0, 0.236, 0.382, 0.5, 0.618, 0.786, 1.0)]
    z = sorted([round(p1 - (p1 - p0) * 0.5, 2), round(p1 - (p1 - p0) * 0.618, 2)])
    t_a, t_b = datetime.fromtimestamp(a["t"], UTC), datetime.fromtimestamp(b["t"], UTC)
    fib = {"leg_id": f"XAUUSD-{tf}-{t_a:%Y%m%dT%H%M}-{'up' if up else 'down'}", "direction": "up" if up else "down",
           "start": {"time": iso(t_a), "price": p0}, "end": {"time": iso(t_b), "price": p1}, "levels": levels,
           "zone": {"from_ratio": 0.5, "to_ratio": 0.618, "low": z[0], "high": z[1]}}
    lo_all = min(x["low"] for x in bars)
    hi_all = max(x["high"] for x in bars)
    step = 10 if hi_all - lo_all < 150 else 25
    sr = []
    lvl = math.ceil(lo_all / step) * step
    while lvl < hi_all:
        if abs(lvl - STATE.price) > 2:
            sr.append({"price": float(lvl), "kind": "support" if lvl < STATE.price else "resistance",
                       "strength": 1 + int(abs(math.sin(lvl)) * 3)})
        lvl += step * 2
    t_first, t_last = bars[0]["t"], bars[-1]["t"]
    m1 = bars[len(bars) // 3]
    m2 = bars[-8]
    trend = [{"kind": "support" if m2["low"] > m1["low"] else "resistance",
              "from": {"time": iso(datetime.fromtimestamp(m1["t"], UTC)), "price": m1["low"]},
              "to": {"time": iso(datetime.fromtimestamp(m2["t"], UTC)), "price": m2["low"]}}]
    markers = []
    for t in STATE.trades + [dict(p, closed_at=None) for p in STATE.positions]:
        ot = parse_time(t["opened_at"]).timestamp()
        if t_first <= ot <= t_last + TF_SECONDS[tf]:
            markers.append({"time": t["opened_at"], "ticket": t["ticket"], "kind": "entry", "side": t["side"],
                            "price": t["open_price"], "text": f"{t['side'].upper()} {t['volume']}"})
        if t.get("closed_at"):
            ct = parse_time(t["closed_at"]).timestamp()
            if t_first <= ct <= t_last + TF_SECONDS[tf]:
                markers.append({"time": t["closed_at"], "ticket": t["ticket"], "kind": "exit", "side": t["side"],
                                "price": t["close_price"], "text": f"{t['exit_reason']} {t['profit']:+.2f}"})
    news = [{"time": e["time"], "currency": e["currency"], "impact": e["impact"], "title": e["title"]}
            for e in STATE.news_events if e["currency"] == "USD" and e["impact"] == "high"
            and t_first <= parse_time(e["time"]).timestamp() <= t_last + 48 * 3600]
    # one past event inside the range so news markers show on the chart
    past = datetime.fromtimestamp(bars[-40]["t"], UTC)
    news.insert(0, {"time": iso(past), "currency": "USD", "impact": "high", "title": "Unemployment Claims"})
    return {"symbol": SYMBOL, "tf": tf, "digits": DIGITS, "timeframes": {"entry": "M15", "trend": "H1"}, "candles": candles,
            "ema": ema_out, "fib": fib, "sr_levels": sr, "trendlines": trend, "markers": markers, "news": news}


def api_news(h, q):
    blk = STATE.blackout()
    t = now()
    s = STATE.settings_by_key()
    return {
        "now": iso(t),
        "blackout": {"active": blk is not None, "until": blk["blackout_end"] if blk else None, "event": blk},
        "blackout_rules": {"currencies": ["USD"], "high_minutes_before": s["news.blackout.high_minutes_before"]["value"],
                           "high_minutes_after": s["news.blackout.high_minutes_after"]["value"],
                           "always_avoid": ["FOMC", "Interest Rate", "Non-Farm", "CPI", "PCE", "GDP", "Fed Chair", "Powell"]},
        "events": STATE.news_events,
        "sentiment": {
            "XAU": {"score": 0.35, "confidence": 0.7, "drivers": ["Fed cut bets rise after soft PPI", "Central bank buying (PBoC, 12th month)",
                                                                 "US real yields lower"], "updated_at": iso(t.replace(minute=0, second=0, microsecond=0)), "stale": False},
            "USD": {"score": -0.2, "confidence": 0.6, "drivers": ["Soft retail sales", "Treasury yields slip"],
                    "updated_at": iso(t.replace(minute=0, second=0, microsecond=0)), "stale": False},
        },
        "headlines": [
            {"published_at": iso(t - timedelta(minutes=m)), "source": src, "title": title, "link": link, "currencies": cur}
            for m, src, title, link, cur in [
                (12, "Kitco", "Gold holds near 4,010 ahead of US CPI", "https://www.kitco.com/news/", ["XAU", "USD"]),
                (48, "Reuters", "Dollar slips as traders add to Fed rate-cut bets", "https://www.reuters.com/markets/currencies/", ["USD"]),
                (95, "FXStreet", "XAU/USD: buyers defend the 4,000 handle", "https://www.fxstreet.com/news", ["XAU"]),
                (160, "Kitco", "Central banks keep buying gold, WGC says", "https://www.kitco.com/news/", ["XAU"]),
                (240, "ForexLive", "US 10-year real yield falls to a three-week low", "https://www.forexlive.com/", ["USD", "XAU"]),
                (420, "Reuters", "Gold ETF holdings rise for a fifth week", "https://www.reuters.com/markets/commodities/", ["XAU"]),
            ]],
    }


def api_settings(h, q):
    return {"mode": STATE.mode, "modes": ["auto", "semi_auto", "paper"], "account": STATE.account,
            "kill_switch": STATE.kill, "kill_reason": STATE.kill_reason, "items": STATE.settings,
            "manual": {"default_risk_pct": 1.0, "max_risk_pct": 2.0, "min_lots": 0.01, "max_lots": 5.0, "lot_step": 0.01},
            "test_signal_allowed": STATE.account == "DEMO"}


def api_audit(h, q):
    limit = int_param(q, "limit", 100, 1, 500)
    before = int_param(q, "before_id", 10**12, 0, 10**12)
    ch, act = q.get("channel"), q.get("action")
    rows = [a for a in reversed(STATE.audit) if a["id"] < before and (not ch or a["channel"] == ch) and (not act or a["action"] == act)]
    return {"entries": rows[:limit], "has_more": len(rows) > limit}


def api_health(h, q):
    t = now()
    checks = [("mt5", True, "connected, last tick 0.8 s ago"), ("database", True, "fxbot.db 14.2 MB"),
              ("jev", True, "last call 1.8 s"), ("news_calendar", True, f"{len(STATE.news_events)} events, refreshed hourly"),
              ("rss", True, "6 of 6 feeds ok"), ("telegram", True, "polling"), ("panel_file", True, "written 2 s ago")]
    loops = [("bars", 5), ("kill", 2), ("sync", 10), ("equity", 60), ("jump", 1), ("health", 30), ("news", 3600),
             ("sentiment", 3600), ("panel", 3), ("web", 0)]
    return {
        "ok": True, "version": "0.9.0-mock", "started_at": iso(STARTED), "uptime_s": round((t - STARTED).total_seconds(), 0),
        "checks": [{"name": n, "ok": ok, "detail": d, "checked_at": iso(t)} for n, ok, d in checks],
        "loops": [{"name": n, "ok": n != "news", "interval_s": s or None, "last_run_at": iso(t - timedelta(seconds=min(s, 30))),
                   "errors_24h": 2 if n == "news" else 0, "last_error": "RSS feed timeout: fxstreet" if n == "news" else None,
                   "last_error_at": iso(t - timedelta(hours=4)) if n == "news" else None} for n, s in loops],
        "recent_errors": [{"time": iso(t - timedelta(hours=4)), "source": "news", "message": "RSS feed timeout: fxstreet"},
                          {"time": iso(t - timedelta(hours=9)), "source": "jev", "message": "Jev timeout after 20 s (approval card sent)"}],
    }


def api_ai_cost(h, q):
    t = now()
    days = [{"date": f"{t:%Y-%m}-{d:02d}", "calls": 25 + (d * 7) % 13, "cost_usd": round(0.18 + (d * 37 % 11) / 100, 4)}
            for d in range(1, t.day + 1)]
    return {"month": f"{t:%Y-%m}", "total_usd": round(STATE.ai_cost, 2), "budget_usd": 20.0,
            "pct_of_budget": round(STATE.ai_cost / 20.0 * 100, 2), "calls": sum(d["calls"] for d in days), "errors": 3,
            "by_kind": [{"kind": "jev_gate", "calls": 58, "errors": 1, "cost_usd": 0.24},
                        {"kind": "sentiment", "calls": 354, "errors": 2, "cost_usd": round(STATE.ai_cost - 0.24, 4)}],
            "by_day": days}


def api_report_monthly(h, q):
    """Contract 5.17 with fake numbers: the seeded trades of the month plus made-up signal and Jev counts."""
    t = now()
    month = (q.get("month") or "").strip() or f"{t:%Y-%m}"
    try:
        y, m = int(month[:4]), int(month[5:7])
        if len(month) != 7 or month[4] != "-" or not 1 <= m <= 12:
            raise ValueError
    except ValueError:
        raise ApiError(422, "validation_error", f"month must look like YYYY-MM, got {month!r}") from None
    start = datetime(y, m, 1, tzinfo=UTC)
    end = datetime(y + (m == 12), m % 12 + 1, 1, tzinfo=UTC)
    rows = [x for x in STATE.trades if start <= parse_time(x["closed_at"]) < end]
    base = stats_for(rows, equity_points(STATE, start, min(end, t), 5000), "custom", start, min(end, t), 0.0)

    def brief(x):
        return None if x is None else {"ticket": x["ticket"], "symbol": SYMBOL, "side": x["side"], "volume": x["volume"],
                                       "profit": x["profit"], "r_multiple": x["r_multiple"],
                                       "closed_at": x["closed_at"], "exit_reason": x["exit_reason"]}

    n = len(rows)
    skipped = 9 * n + 4
    cost = round(0.11 * n + 0.9, 4) if n else 0.0
    return {
        "month": month, "from": iso(start), "to": iso(min(end, t)), "complete": end <= t, "generated_at": iso(t),
        **{k: base[k] for k in ("trades", "wins", "losses", "win_rate", "net_profit", "gross_profit", "gross_loss",
                                "swap", "commission", "profit_factor", "profit_factor_infinite", "expectancy_r",
                                "max_drawdown_pct", "return_pct")},
        "best_trade": brief(max(rows, key=lambda x: x["profit"]) if rows else None),
        "worst_trade": brief(min(rows, key=lambda x: x["profit"]) if rows else None),
        "start_equity": 10000.0 if n else None, "end_equity": round(10000 + base["net_profit"], 2) if n else None,
        "signals": {"evaluated": n + skipped + 2, "traded": n, "skipped": skipped, "paper": 0, "pending": 0, "failed": 2,
                    "skip_reasons": [{"reason": "price not in the Fibonacci zone", "count": skipped // 2},
                                     {"reason": "spread # above # ATR", "count": skipped // 5},
                                     {"reason": "Jev skip: Jev decision: skip", "count": skipped // 8},
                                     {"reason": "news blackout: USD Core CPI m/m", "count": 3},
                                     {"reason": "limit: # positions open (max #)", "count": 1}]},
        "jev": {"calls": n + skipped // 8 + 1, "full": max(0, n - 2), "half": min(n, 2), "skip": skipped // 8, "errors": 1},
        "ai": {"cost_usd": cost, "calls": 40 * n + 12, "budget_usd": 20.0, "pct_of_budget": round(cost / 20.0 * 100, 2)},
        "events": [{"time": iso(start + timedelta(days=9, hours=14)), "kind": "daily_limit", "actor": "risk",
                    "reason": "daily loss limit: daily loss 3.02% hit the 3.0% limit"}] if n > 5 else [],
    }


def api_logs(h, q):
    n = int_param(q, "n", 200, 1, 2000)
    t = now()
    msgs = ["INFO fxbot.core.orchestrator bar close XAUUSD M15", "INFO fxbot.core.pipeline no setup: price outside the Fib zone",
            "INFO fxbot.news.sentiment sentiment XAU +0.35 USD -0.20", "WARNING fxbot.news.rss feed timeout: fxstreet",
            "INFO fxbot.trading.live_manager sync: 2 positions, nothing to do", "INFO fxbot.dashboard.server GET /api/status 200"]
    lines = [f"{(t - timedelta(seconds=(n - i) * 7)):%Y-%m-%d %H:%M:%S} {msgs[i % len(msgs)]}" for i in range(n)]
    return {"file": "logs/fxbot.log (mock)", "lines": lines}


def api_reports(h, q):
    out = []
    if REPORTS.exists():
        for p in sorted(REPORTS.glob("*.html"), key=lambda p: p.stat().st_mtime, reverse=True):
            st = p.stat()
            out.append({"name": p.name, "url": "/reports/" + p.name, "modified_at": iso(datetime.fromtimestamp(st.st_mtime, UTC)),
                        "size_bytes": st.st_size})
    if not out:
        out.append({"name": "sample_report.html", "url": "/reports/sample_report.html", "modified_at": iso(now()), "size_bytes": 2048})
    return {"reports": out}


GET_ROUTES = {
    "/api/session": api_session, "/api/csrf": api_csrf, "/api/status": api_status, "/api/positions": api_positions,
    "/api/approvals": api_approvals, "/api/pending": api_pending, "/api/events": api_events, "/api/trades": api_trades, "/api/stats": api_stats,
    "/api/equity": api_equity, "/api/signals": api_signals, "/api/bars": api_bars, "/api/news": api_news,
    "/api/settings": api_settings, "/api/audit": api_audit, "/api/health": api_health, "/api/ai-cost": api_ai_cost,
    "/api/logs": api_logs, "/api/reports": api_reports, "/api/report/monthly": api_report_monthly,
}


# ----------------------------------------------------------------------------------------------- POST endpoints
def confirm_step(action: str, params: dict, body: dict, summary: str, details: dict, typed: str | None = None,
                 double: bool = False) -> dict | None:
    """Return the step-1 response, or None when a valid token is present (then the caller executes)."""
    token = body.get("confirm_token")
    key = json.dumps(params, sort_keys=True)
    t = time.time()
    for k in [k for k, v in STATE.confirms.items() if v["exp"] < t - 300]:
        del STATE.confirms[k]
    if not token:
        tok = "c-" + secrets.token_hex(5)
        STATE.confirms[tok] = {"action": action, "key": key, "exp": t + 60}
        return {"confirm_required": True, "confirm_token": tok, "summary": summary, "expires_in": 60, "details": details,
                "double_confirm": double, "typed_confirm": "LIVE" if double else typed, "warnings": []}
    c = STATE.confirms.pop(token, None)
    if c is None or c["exp"] < t:
        raise ApiError(409, "confirm_expired", "The confirm token expired or was already used. Start again.")
    if c["action"] != action or c["key"] != key:
        raise ApiError(409, "confirm_mismatch", "The confirm token was issued for a different action.")
    if double and body.get("typed") != "LIVE":
        raise ApiError(422, "validation_error", 'Type "LIVE" to switch a live account to auto.')
    return None


def done(message: str, result: dict, ok: bool = True) -> dict:
    return {"ok": ok, "message": message, "result": result}


def floating() -> float:
    return round(sum(p["profit"] for p in STATE.positions), 2)


def post_route(path: str, body: dict, actor: str) -> dict:
    st = STATE
    if path == "/api/control/stop-all":
        n = len(st.positions)
        r = confirm_step("stop-all", {}, body, f"Close ALL {n} open XAUUSD positions (floating P/L {floating():+,.2f} USD) "
                                                "and turn ON the kill switch.", {"positions": n, "floating_pnl": floating()}, typed="STOP")
        if r:
            return r
        closed = [p["ticket"] for p in list(st.positions)]
        for p in list(st.positions):
            st.close_position(p, "stop_all", actor)
        st.kill, st.kill_reason = True, f"STOP ALL from {actor}" + (f": {body.get('reason')}" if body.get("reason") else "")
        st.add_audit(actor, "stop_all", {"closed": closed})
        st.publish_event("control", "critical", f"STOP ALL by {actor}: {len(closed)} closed, kill switch ON.")
        return done(f"Stop All done: {len(closed)} closed, 0 failed. Kill switch ON.", {"closed": closed, "failed": [], "kill_switch": True})

    if path == "/api/control/reset-kill":
        if not st.kill:
            raise ApiError(409, "not_engaged", "The kill switch is not on.")
        r = confirm_step("reset-kill", {}, body, "Reset the kill switch so the bot can open new trades again.", {"kill_reason": st.kill_reason})
        if r:
            return r
        st.kill, st.kill_reason = False, None
        st.add_audit(actor, "reset_kill", {})
        st.publish_event("control", "warning", f"Kill switch reset by {actor}.")
        return done("Kill switch reset. New trades allowed.", {"kill_switch": False})

    if path == "/api/control/pause":
        minutes = body.get("minutes")
        if minutes is not None and (not isinstance(minutes, int) or not 1 <= minutes <= 10080):
            raise ApiError(422, "validation_error", "minutes must be an integer from 1 to 10080, or null")
        st.paused = True
        st.paused_reason = "dashboard" + (f": {body['reason']}" if body.get("reason") else "")
        st.paused_until = now() + timedelta(minutes=minutes) if minutes else None
        st.add_audit(actor, "pause", {"reason": body.get("reason"), "minutes": minutes})
        st.publish_event("control", "warning", f"New entries paused by {actor}" + (f" for {minutes} min." if minutes else " until resumed."))
        return done("Paused. Open trades are still managed.", {"paused": True, "paused_reason": st.paused_reason, "paused_until": iso(st.paused_until)})

    if path == "/api/control/resume":
        st.paused, st.paused_reason, st.paused_until = False, None, None
        st.add_audit(actor, "resume", {})
        st.publish_event("control", "info", f"New entries resumed by {actor}.")
        msg = "Resumed." + (" The kill switch is still ON, so new trades stay blocked until it is reset." if st.kill else "")
        return done(msg, {"paused": False})

    if path == "/api/control/mode":
        mode = body.get("mode")
        if mode not in ("auto", "semi_auto", "paper"):
            raise ApiError(422, "validation_error", "mode must be auto, semi_auto or paper")
        if mode == st.mode:
            raise ApiError(409, "conflict", f"Mode is already {mode}.")
        double = mode == "auto" and st.account == "LIVE"
        r = confirm_step("mode", {"mode": mode}, body, f"Switch mode from {st.mode} to {mode} on the {st.account} account.",
                         {"old": st.mode, "new": mode, "account": st.account}, double=double)
        if r:
            return r
        old, st.mode = st.mode, mode
        st.add_audit(actor, "set_mode", {"old": old, "new": mode})
        st.publish_event("control", "warning", f"Mode changed from {old} to {mode} by {actor}.")
        return done(f"Mode is now {mode}.", {"mode": mode})

    if path == "/api/settings/preview":
        key, raw = body.get("key"), body.get("value")
        it = st.settings_by_key().get(key)
        if it is None:
            raise ApiError(422, "validation_error", f"{key} cannot be changed. Allowed: " + ", ".join(i["key"] for i in st.settings))
        value = coerce(it, raw)
        if value == it["value"]:
            raise ApiError(409, "conflict", "That is already the current value.")
        tok = "s-" + secrets.token_hex(5)
        st.confirms[tok] = {"action": "settings", "key": json.dumps({"key": key, "value": value}), "exp": time.time() + 60}
        warnings = ["Above 1.5 % per trade: losses add up fast with 5 positions."] if key == "risk.risk_per_trade_pct" and value > 1.5 else []
        unit = it["unit"]
        return {"confirm_required": True, "confirm_token": tok, "expires_in": 60,
                "summary": f"{it['label']}: {it['value']}{' ' + unit if unit else ''} to {value}{' ' + unit if unit else ''}",
                "details": {"key": key, "label": it["label"], "old": it["value"], "new": value, "ceiling": it["ceiling"],
                            "floor": it["floor"], "unit": unit},
                "double_confirm": False, "typed_confirm": None, "warnings": warnings}

    if path == "/api/settings/apply":
        tok = body.get("confirm_token")
        c = st.confirms.pop(tok or "", None)
        if c is None or c["exp"] < time.time() or c["action"] != "settings":
            raise ApiError(409, "confirm_expired", "The preview expired or was already used. Preview again.")
        ch = json.loads(c["key"])
        it = st.settings_by_key()[ch["key"]]
        old = it["value"]
        it["value"], it["overridden"] = ch["value"], True
        st.add_audit(actor, "set_setting", {"key": ch["key"], "old": old, "new": ch["value"]})
        st.publish_event("control", "info", f"Setting {ch['key']} changed from {old} to {ch['value']} by {actor}.")
        return done(f"{it['label']} is now {ch['value']}.", {"key": ch["key"], "old": old, "new": ch["value"]})

    if path.startswith("/api/positions/") and path.endswith("/close") and path != "/api/positions/close-all":
        try:
            ticket = int(path.split("/")[3])
        except ValueError as e:
            raise ApiError(404, "not_found", "bad ticket") from e
        p = next((x for x in st.positions if x["ticket"] == ticket), None)
        if p is None:
            raise ApiError(404, "not_found", f"No open position #{ticket}.")
        r = confirm_step("close", {"ticket": ticket}, body, f"Close #{ticket} {p['side'].upper()} {p['volume']} lots "
                                                            f"(floating P/L {p['profit']:+,.2f} USD).",
                         {"ticket": ticket, "side": p["side"], "volume": p["volume"], "profit": p["profit"]})
        if r:
            return r
        tr = st.close_position(p, "manual", actor)
        st.add_audit(actor, "close", {"ticket": ticket})
        return done(f"Closed #{ticket}, P/L {tr['profit']:+,.2f} USD.", {"ticket": ticket, "closed": True,
                                                                          "close_price": tr["close_price"], "profit": tr["profit"]})

    if path == "/api/positions/close-all":
        if not st.positions:
            raise ApiError(409, "conflict", "There are no open positions.")
        n = len(st.positions)
        r = confirm_step("close-all", {}, body, f"Close all {n} open positions (floating P/L {floating():+,.2f} USD). "
                                                "The kill switch is not changed.", {"positions": n, "floating_pnl": floating()})
        if r:
            return r
        closed = [p["ticket"] for p in list(st.positions)]
        for p in list(st.positions):
            st.close_position(p, "manual", actor)
        st.add_audit(actor, "close_all", {"closed": closed})
        return done(f"Closed {len(closed)} positions.", {"closed": closed, "failed": []})

    if path.startswith("/api/approvals/"):
        aid = path.split("/")[3]
        action = body.get("action")
        if action not in ("approve", "half", "reject"):
            raise ApiError(422, "validation_error", "action must be approve, half or reject")
        a = st.approvals.pop(aid, None)
        if a is None:
            raise ApiError(409, "already_handled", {"message": "This approval was already answered or expired.",
                                                    "resolved_by": "telegram:5583021", "result": "rejected"})
        result = {"approve": "approved", "half": "half", "reject": "rejected"}[action]
        st.publish("approval", {"action": "resolved", "approval": a, "resolved_by": actor, "result": result})
        st.add_audit(actor, "approval", {"id": aid, "result": result})
        for s in st.signals:
            if s.get("approval_id") == aid:
                s["outcome"], s["outcome_reason"] = ("skipped", "rejected by user") if action == "reject" else ("traded", "approved")
        if action == "reject":
            st.publish_event("approval", "info", f"Approval {aid} rejected by {actor}.")
            return done("Rejected. No order sent.", {"status": "skipped", "reason": "rejected", "ticket": None, "signal_id": a["signal_id"]})
        factor = 0.5 if action == "half" else a["suggested_factor"]
        lots = max(0.01, round(a["lots_full"] * factor, 2))
        p = st.open_position(a["side"], "approved", a["signal_id"], lots=lots, sl=a["sl"], tp=a["tp"])
        return done(f"Approved: order filled #{p['ticket']}, {lots} lots.",
                    {"status": "opened", "reason": "order filled", "ticket": p["ticket"], "signal_id": a["signal_id"]})

    if path == "/api/manual-trade":
        side = body.get("side")
        if side not in ("buy", "sell"):
            raise ApiError(422, "validation_error", "side must be buy or sell")
        has_r, has_l = body.get("risk_pct") is not None, body.get("lots") is not None
        if has_r == has_l:
            raise ApiError(422, "validation_error", "give exactly one of risk_pct or lots")
        if st.kill:
            raise ApiError(409, "conflict", "The kill switch is on. Reset it first.")
        bid, ask = st.bid_ask()
        entry = ask if side == "buy" else bid
        sgn = 1 if side == "buy" else -1
        sl = round(entry - sgn * 13.72, 2)
        tp = round(entry + sgn * 27.44, 2)
        eq = st.equity()
        if has_r:
            rp = float(body["risk_pct"])
            if rp <= 0:
                raise ApiError(422, "validation_error", "risk_pct must be above 0")
            if rp > 2.0:
                raise ApiError(422, "hard_limit", {"key": "risk_pct", "message": f"{rp} % is above the hard limit of 2.0 %", "ceiling": 2.0})
            lots = max(0.01, round(eq * rp / 100 / (13.72 * CONTRACT), 2))
        else:
            lots = float(body["lots"])
            if not 0.01 <= lots <= 5.0:
                raise ApiError(422, "validation_error", "lots must be between 0.01 and 5.0")
        risk = round(lots * 13.72 * CONTRACT, 2)
        risk_pct = round(risk / eq * 100, 2)
        if risk_pct > 2.0:
            raise ApiError(422, "hard_limit", {"key": "lots", "message": f"{lots} lots risks {risk_pct} %, above the 2.0 % hard limit", "ceiling": 2.0})
        params = {"side": side, "risk_pct": body.get("risk_pct"), "lots": body.get("lots")}
        r = confirm_step("manual", params, body, f"Manual {side.upper()} XAUUSD {lots} lots at about {entry:.2f}, "
                                                 f"SL {sl:.2f}, TP {tp:.2f}, risk {risk:.2f} USD ({risk_pct} %).",
                         {"side": side, "entry": entry, "sl": sl, "tp": tp, "lots": lots, "risk_amount": risk, "risk_pct": risk_pct,
                          "reward_risk": 2.0, "mode": st.mode})
        if r:
            return r
        st.add_audit(actor, "manual_trade", params)
        if st.mode == "paper":
            st.publish_event("trade_opened", "info", f"PAPER manual {side.upper()} {lots} lots: no order sent (paper mode).")
            return done("Paper mode: no order was sent.", {"ticket": None, "lots": lots, "entry": entry})
        p = st.open_position(side, "manual", None, lots=lots, sl=sl, tp=tp)
        return done(f"Order filled #{p['ticket']}, {lots} lots at {p['open_price']:.2f}.", {"ticket": p["ticket"], "lots": lots, "entry": p["open_price"]})

    if path == "/api/test-signal":
        if st.account != "DEMO":
            raise ApiError(403, "demo_only", "Test signals are only allowed on a DEMO account.")
        side = body.get("side")
        if side not in ("buy", "sell"):
            raise ApiError(422, "validation_error", "side must be buy or sell")
        noai = bool(body.get("noai"))
        then = {"paper": "only a PAPER message, no order", "semi_auto": "an approval card (order only if you approve)",
                "auto": "a real DEMO order"}[st.mode]
        r = confirm_step("test", {"side": side, "noai": noai}, body,
                         f"Send a TEST {side.upper()} signal through the full pipeline{' without the Jev gate' if noai else ''}. Result: {then}.",
                         {"side": side, "noai": noai, "mode": st.mode, "then": then})
        if r:
            return r
        st.add_audit(actor, "test_signal", {"side": side, "noai": noai})
        sid = (st.signals[0]["id"] + 1) if st.signals else 1
        if not noai:
            st.signals.insert(0, signal_row(sid, now(), side, st.price, st.price - 10, st.price + 20, "skipped",
                                            "Jev skip: Jev decision: skip (test signal has no strategy score)", rng=st.rng))
            st.publish_event("signal_skipped", "info", f"TEST {side.upper()}: Jev skip (forced signals have no strategy score). Try noai.", signal_id=sid)
            return done("Test signal skipped by Jev. Use noai to bypass the AI gate.", {"status": "skipped", "reason": "Jev skip", "signal_id": sid, "ticket": None, "approval_id": None})
        if st.mode == "semi_auto":
            a = st.new_approval()
            return done("Test signal sent: approval card created.", {"status": "approval", "reason": "waiting for approval", "signal_id": a["signal_id"], "ticket": None, "approval_id": a["id"]})
        if st.mode == "paper":
            st.publish_event("signal", "info", f"PAPER TEST {side.upper()} XAUUSD: no order.")
            return done("Paper mode: logged only.", {"status": "paper", "reason": "paper mode", "signal_id": sid, "ticket": None, "approval_id": None})
        p = st.open_position(side, "auto", sid)
        return done(f"Test signal traded: #{p['ticket']}.", {"status": "opened", "reason": "order filled", "signal_id": sid, "ticket": p["ticket"], "approval_id": None})

    raise ApiError(404, "not_found", f"no endpoint {path}")


def coerce(it: dict, raw):
    if it["type"] == "choice":
        if raw not in (it["choices"] or []):
            raise ApiError(422, "validation_error", {"key": it["key"], "message": f"{it['key']} must be one of {', '.join(it['choices'])}"})
        return raw
    try:
        v = float(raw)
    except (TypeError, ValueError) as e:
        raise ApiError(422, "validation_error", {"key": it["key"], "message": f"{it['key']} needs a {it['type']}, got {raw!r}"}) from e
    if it["type"] == "int":
        if v != int(v):
            raise ApiError(422, "validation_error", {"key": it["key"], "message": f"{it['key']} needs a whole number"})
        v = int(v)
    if it["ceiling"] is not None and v > it["ceiling"]:
        raise ApiError(422, "hard_limit", {"key": it["key"], "message": f"{v} is above the hard limit {it['ceiling']} (hard_limits.yaml)", "ceiling": it["ceiling"]})
    if it["floor"] is not None and v < it["floor"]:
        raise ApiError(422, "hard_limit", {"key": it["key"], "message": f"{v} is below the hard floor {it['floor']}", "ceiling": None})
    if (it["min"] is not None and v < it["min"]) or (it["max"] is not None and v > it["max"]):
        raise ApiError(422, "validation_error", {"key": it["key"], "message": f"{it['key']} must be between {it['min']} and {it['max']}"})
    return v


# ----------------------------------------------------------------------------------------------- main
def ticker(stop: threading.Event) -> None:
    while not stop.wait(1.0):
        try:
            STATE.tick()
        except Exception as e:  # noqa: BLE001
            print("tick error:", e)


def main() -> None:
    global STATE, REMOTE
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=8090)
    ap.add_argument("--remote", action="store_true", help="require login (user admin, password demo)")
    ap.add_argument("--live", action="store_true", help="pretend the account is LIVE (to test the double confirm)")
    args = ap.parse_args()
    REMOTE = args.remote
    STATE = State()
    if args.live:
        STATE.account = "LIVE"
        STATE.mode = "semi_auto"
    stop = threading.Event()
    threading.Thread(target=ticker, args=(stop,), daemon=True).start()
    srv = ThreadingHTTPServer((args.host, args.port), Handler)
    srv.daemon_threads = True
    print(f"Gold Bot dashboard mock on http://{args.host}:{args.port}/  (remote={REMOTE}, account={STATE.account})")
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        stop.set()
        srv.server_close()


if __name__ == "__main__":
    main()
