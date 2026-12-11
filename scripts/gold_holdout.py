"""G2 gold research: out-of-sample and hold-out runs of the ONE setting chosen by the pre-registered rule.

Follows reports/g2_preregistration.md: the setting comes from ``gold_research.select()`` on the in-sample CSVs
(nothing is picked by hand), it is run once on its family's out-of-sample period and once on its hold-out period,
and the pass criteria below are the ones written there before any run. Writes reports/g2_oos.html and
reports/g2_holdout.html (plus CSVs of the trades) and reports/g2_gate.json with the numbers and the verdict.

Optional Jev replay (--jev): rules only vs rules + Jev on the out-of-sample period, only if the out-of-sample run
passed; at most --max-jev-calls new Jev calls (cached in data/jev_cache.jsonl).

Run (from the project folder):
  .venv\\Scripts\\python.exe -u scripts\\gold_holdout.py
  .venv\\Scripts\\python.exe -u scripts\\gold_holdout.py --jev
"""

from __future__ import annotations

import argparse
import json
import math
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import gold_research as g  # noqa: E402  (also puts this repo's src first on sys.path)

OOS_MIN_PF, OOS_MIN_TRADES, OOS_MAX_DD = 1.15, 60, 20.0
HO_MIN_PF, HO_MIN_TRADES = 1.10, 80
HALVES = ("First half", "Second half")


def oos_pass(m: dict) -> tuple[bool, list[str]]:
    pf, exp, dd, n = (m.get("profit_factor") or 0.0), (m.get("expectancy_r") or 0.0), \
        m.get("max_drawdown_pct", math.inf), m["trades"]
    checks = [
        (pf >= OOS_MIN_PF, f"profit factor {pf:.3f} >= {OOS_MIN_PF}"),
        (exp > 0, f"expectancy {exp:+.4f}R > 0"),
        (dd < OOS_MAX_DD, f"max drawdown {dd:.2f}% < {OOS_MAX_DD}%"),
        (n >= OOS_MIN_TRADES, f"trades {n} >= {OOS_MIN_TRADES}"),
    ]
    return all(ok for ok, _ in checks), [("PASS " if ok else "FAIL ") + txt for ok, txt in checks]


def ho_pass(m: dict) -> tuple[bool, list[str]]:
    pf, n = (m.get("profit_factor") or 0.0), m["trades"]
    checks = [(pf >= HO_MIN_PF, f"profit factor {pf:.3f} >= {HO_MIN_PF}"),
              (n >= HO_MIN_TRADES, f"trades {n} >= {HO_MIN_TRADES}")]
    return all(ok for ok, _ in checks), [("PASS " if ok else "FAIL ") + txt for ok, txt in checks]


def summary_for_report(s, family: str, p: dict, label: str, start: str, end: str) -> dict:
    return {
        "research": "G2 gold go / no-go gate, pre-registered in reports/g2_preregistration.md",
        "run": f"{label}: {start} to {end} (server time)",
        "symbol": g.SYMBOL,
        "timeframes": f"entry {s.timeframes.entry}, trend {s.timeframes.trend}",
        "selected setting": ", ".join(f"{k}={v}" for k, v in p.items()),
        "risk": f"{s.risk.risk_per_trade_pct}% per trade, up to {s.risk.max_positions_per_symbol} open, "
                f"{s.risk.max_trades_per_day} per day, open-risk cap {s.risk.max_total_open_risk_pct}%, daily loss "
                f"{s.risk.max_daily_loss_pct}%, total drawdown {s.risk.max_total_drawdown_pct}% (research mode)",
        "spread checks": f"max {s.risk.max_spread_atr} ATR and {s.risk.max_spread_price} USD",
        "session (server)": f"daily break {s.risk.session.daily_break_start:%H:%M} to "
                            f"{s.risk.session.daily_break_end:%H:%M}, Friday cutoff "
                            f"{s.risk.session.friday_cutoff_hour}",
        "trade management": f"TP 1.618 extension, SL buffer {s.strategy.sl_atr_buffer} ATR, no breakeven, no "
                            f"Supertrend exit, max {s.trade_management.max_trade_duration_hours} h",
    }


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--jev", action="store_true", help="Jev replay on the out-of-sample period (only if it passed)")
    ap.add_argument("--max-jev-calls", type=int, default=1000)
    args = ap.parse_args()

    from fxbot.backtest.report import write_report

    sel = g.select()
    if sel["winner"] is None:
        print("No family has a setting with >= 100 in-sample trades: nothing to test. GATE: FAIL")
        (g.REPORTS / "g2_gate.json").write_text(json.dumps({"winner": None, "gate": "FAIL"}, indent=1))
        return 0
    family, row = sel["winner"]
    p = g.params_of(row)
    print(f"selected: {family} {p} (in-sample exp {row['expectancy_r']:+.4f}R, PF {row['profit_factor']:.3f}, "
          f"n={row['trades']})")
    s = g.configure(g.base_settings(), family, p)
    data = g.load_family(family, s.strategy)
    cal, src = g.calendar(s.news)
    _, (oos_a, oos_b), (ho_a, ho_b) = g.PERIODS[family]
    out = {"family": family, "params": p, "in_sample": {k: row[k] for k in g.KEEP if k in row}}

    if args.jev:
        return jev_replay(s, data, cal, src, family, p, oos_a, oos_b, args.max_jev_calls, write_report)

    for label, (a, b), name, judge in (("Out-of-sample", (oos_a, oos_b), "g2_oos", oos_pass),
                                       ("Hold-out", (ho_a, ho_b), "g2_holdout", ho_pass)):
        r, _, m = g.run_one(s, data, cal, src, a, b)
        ok, lines = judge(m)
        title = f"G2 gold {label.lower()}: {family.replace(':', '/')} ({'PASS' if ok else 'FAIL'})"
        write_report(r, g.REPORTS / f"{name}.html", title, summary_for_report(s, family, p, label, a, b), 0.5,
                     split_names=HALVES)
        print(f"\n{label} {a} to {b}: n={m['trades']} PF={m.get('profit_factor')} exp={m.get('expectancy_r')} "
              f"maxDD={m.get('max_drawdown_pct')} ret={m.get('return_pct')} swap={m.get('total_swap')}")
        for line in lines:
            print("  " + line)
        print(f"  -> {label.upper()} {'PASS' if ok else 'FAIL'}")
        out[name] = {"period": [a, b], "pass": ok, "checks": lines,
                     "metrics": {k: m.get(k) for k in (*g.KEEP, "kill_switch_would_fire", "daily_loss_pauses",
                                                         "avg_win_r", "avg_loss_r", "net_profit",
                                                         "max_consecutive_losses")},
                     "decisions": dict(r.decisions), "top_rejects": dict(r.rejects.most_common(12))}
    gate = out["g2_oos"]["pass"] and out["g2_holdout"]["pass"]
    out["gate"] = "PASS" if gate else "FAIL"
    print(f"\nGATE VERDICT: {out['gate']}")
    (g.REPORTS / "g2_gate.json").write_text(json.dumps(out, indent=1, default=str), encoding="utf-8")
    return 0


def jev_replay(s, data, cal, src, family, p, a, b, max_calls, write_report) -> int:
    gate_file = g.REPORTS / "g2_gate.json"
    if not gate_file.exists() or not json.loads(gate_file.read_text())["g2_oos"]["pass"]:
        print("Out-of-sample did not pass (or has not run): no Jev replay, as pre-registered.")
        return 0
    from fxbot.ai.jev import JevClient
    from fxbot.backtest.jev_replay import CachedJevGate, RecordingGate
    from fxbot.config import load_secrets

    r_rules, _, m_rules = g.run_one(s, data, cal, src, a, b)
    rec = RecordingGate()
    g.run_one(s, data, cal, src, a, b, gate=rec)
    secrets = load_secrets()
    client = JevClient(secrets.openrouter_api_key.get_secret_value(), s.ai.jev_model, s.ai.jev_base, timeout=60)
    gate = CachedJevGate(client, s.ai.confidence, g.ROOT / "data" / "jev_cache.jsonl")
    todo = [k for k in rec.snapshots if k not in gate.cache]
    print(f"Jev: {len(rec.snapshots)} candidates, {len(gate.cache)} cached, {len(todo)} new calls needed")
    if len(todo) > max_calls:
        print(f"more than {max_calls} new calls needed: stopping (cap)")
        return 1
    gate.prefetch(rec.snapshots)
    r_jev, _, m_jev = g.run_one(s, data, cal, src, a, b, gate=gate)
    print(f"Jev calls {gate.calls}, errors {gate.errors}, cost ${gate.cost:.4f}")
    comp = [("Rules + news", m_rules), ("Rules + news + Jev", m_jev)]
    write_report(r_jev, g.REPORTS / "g2_oos_jev.html", f"G2 gold out-of-sample with Jev: {family}",
                 summary_for_report(s, family, p, "Out-of-sample (Jev replay)", a, b), 0.5, comp,
                 split_names=HALVES)
    res = {"rules": {k: m_rules.get(k) for k in g.KEEP}, "jev": {k: m_jev.get(k) for k in g.KEEP},
           "jev_actions": dict(r_jev.decisions), "calls": gate.calls, "errors": gate.errors, "cost": gate.cost}
    (g.REPORTS / "g2_jev.json").write_text(json.dumps(res, indent=1, default=str), encoding="utf-8")
    print(json.dumps(res, indent=1, default=str))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
