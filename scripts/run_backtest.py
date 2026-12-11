"""Phase 4: run a backtest on cached history and write an HTML + CSV report to reports/.

Examples:
  .venv\\Scripts\\python.exe scripts\\run_backtest.py                  # rules + news filter
  .venv\\Scripts\\python.exe scripts\\run_backtest.py --compare        # rules-only vs +news vs +news+Jev
  .venv\\Scripts\\python.exe scripts\\run_backtest.py --jev --start 2025-01-01
Run scripts\\fetch_history.py first. --jev / --compare call Jev via OpenRouter (cached, about $0.03 per 1000).
"""

from __future__ import annotations

import argparse
import time
from datetime import date

import pandas as pd

from fxbot.backtest.data import NEWS_DIR, load_bars, load_spec
from fxbot.backtest.engine import Backtester, SymbolData, trades_frame
from fxbot.backtest.jev_replay import CachedJevGate, RecordingGate
from fxbot.backtest.metrics import summarize
from fxbot.backtest.report import write_report
from fxbot.config import PROJECT_ROOT, load_secrets, load_settings
from fxbot.indicators import add_indicators
from fxbot.news.calendar import BlackoutCalendar
from fxbot.news.history import historical_events


def apply_overrides(settings, items: list[str]):
    """Return a copy of settings with dotted-key overrides (values parsed as YAML)."""
    import yaml

    s = settings.model_copy(deep=True)
    for item in items:
        key, _, raw = item.partition("=")
        *path, last = key.strip().split(".")
        obj = s
        for part in path:
            obj = getattr(obj, part)
        if not hasattr(obj, last):
            raise SystemExit(f"unknown setting: {key}")
        setattr(obj, last, yaml.safe_load(raw))
    return s


def load_data(settings, symbols):
    data = {}
    for sym in symbols:
        data[sym] = SymbolData(
            load_spec(sym),
            add_indicators(load_bars(sym, settings.timeframes.entry), settings.strategy),
            add_indicators(load_bars(sym, settings.timeframes.trend), settings.strategy),
        )
    return data


def main() -> int:
    settings, _ = load_settings()
    ap = argparse.ArgumentParser()
    ap.add_argument("--start", default=settings.backtest.start)
    ap.add_argument("--end", default=None)
    ap.add_argument("--symbols", nargs="*", default=settings.symbols)
    ap.add_argument("--no-news", action="store_true")
    ap.add_argument("--jev", action="store_true", help="use the Jev gate (two-pass with parallel prefetch)")
    ap.add_argument("--compare", action="store_true", help="rules only vs + news vs + news + Jev")
    ap.add_argument("--no-kill-switch", action="store_true",
                    help="research mode: keep trading after the total-drawdown limit (noted in the report)")
    ap.add_argument("--name", default=None)
    ap.add_argument("--set", action="append", default=[], metavar="KEY=VALUE",
                    help="override a setting for this run, e.g. --set strategy.min_sl_atr=1.0")
    args = ap.parse_args()
    settings = apply_overrides(settings, args.set)

    t0 = time.time()
    data = load_data(settings, args.symbols)
    start = pd.Timestamp(args.start, tz="UTC")
    end = pd.Timestamp(args.end, tz="UTC") if args.end else None
    events, src = historical_events(date(2022, 1, 1), date.today(), NEWS_DIR)
    calendar = BlackoutCalendar(events, settings.news)
    print(f"loaded {len(data)} symbols in {time.time() - t0:.1f}s; news: {len(calendar.events)} events, {src}")

    def bt(news: bool, gate=None):
        t = time.time()
        r = Backtester(settings, data, calendar if news else None, src if news else "off", gate, start, end,
                       enforce_kill_switch=not args.no_kill_switch).run()
        m = summarize(trades_frame(r.trades), r.equity, r.initial_balance)
        print(f"  run: {m['trades']} trades, win {m.get('win_rate') or 0:.1%}, PF {m.get('profit_factor') or 0:.2f}, "
              f"return {m.get('return_pct', 0):.1f}%, maxDD {m.get('max_drawdown_pct', 0):.1f}% "
              f"({time.time() - t:.0f}s)")
        return r, m

    def jev_gate():
        secrets = load_secrets()
        from fxbot.ai.jev import JevClient

        client = JevClient(secrets.openrouter_api_key.get_secret_value(), settings.ai.jev_model, settings.ai.jev_base,
                           timeout=60)
        return CachedJevGate(client, settings.ai.confidence, PROJECT_ROOT / "data" / "jev_cache.jsonl")

    def with_jev(news: bool):
        print("  Jev pass 1: collecting candidates")
        rec = RecordingGate()
        bt(news, rec)
        gate = jev_gate()
        print(f"  Jev prefetch: {len(rec.snapshots)} candidates, {len(gate.cache)} cached")
        gate.prefetch(rec.snapshots)
        r, m = bt(news, gate)
        print(f"  Jev calls {gate.calls}, errors {gate.errors}, cost ${gate.cost:.4f}")
        return r, m

    news_on = settings.backtest.news_filter and not args.no_news
    comparisons = None
    if args.compare:
        print("Variant: rules only")
        _, m_rules = bt(False)
        print("Variant: rules + news filter")
        r_news, m_news = bt(True)
        print("Variant: rules + news filter + Jev")
        r, m_jev = with_jev(True)
        comparisons = [("Rules only", m_rules), ("+ news filter", m_news), ("+ news + Jev", m_jev)]
        name = args.name or "backtest_compare"
        title = "Backtest: rules vs news filter vs Jev"
    elif args.jev:
        r, _ = with_jev(news_on)
        name = args.name or "backtest_jev"
        title = "Backtest: rules + news filter + Jev" if news_on else "Backtest: rules + Jev"
    else:
        r, _ = bt(news_on)
        name = args.name or "backtest_rules"
        title = "Backtest: rules + news filter" if news_on else "Backtest: rules only"

    summary = {
        "symbols": ", ".join(args.symbols),
        "timeframes": f"trend {settings.timeframes.trend}, entry {settings.timeframes.entry}",
        "risk per trade": f"{settings.risk.risk_per_trade_pct}%",
        "limits": f"daily loss {settings.risk.max_daily_loss_pct}%, total drawdown "
                  f"{settings.risk.max_total_drawdown_pct}%, max {settings.risk.max_trades_per_day} trades/day",
        "min rule score": settings.strategy.min_rule_score,
        "min reward:risk": settings.risk.min_reward_risk,
        "overrides": ", ".join(args.set) or "none",
        "trade management": f"breakeven at {settings.trade_management.breakeven_at_r}R, max "
                            f"{settings.trade_management.max_trade_duration_hours}h, Supertrend-flip exit "
                            f"{settings.trade_management.exit_on_supertrend_flip}, trailing "
                            f"{settings.trade_management.trailing.enabled}",
    }
    out = PROJECT_ROOT / "reports" / f"{name}.html"
    write_report(r, out, title, summary, settings.backtest.in_sample_fraction, comparisons)
    print(f"report: {out}\ntrades: {out.with_suffix('.csv')}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
