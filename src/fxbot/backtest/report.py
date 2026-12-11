"""Self-contained HTML backtest report (inline SVG charts, no external assets)."""

from __future__ import annotations

import html
import math
from pathlib import Path

import numpy as np
import pandas as pd

from fxbot.backtest.engine import BacktestResult, server_session, trades_frame
from fxbot.backtest.metrics import breakdown, split_in_out, summarize

CSS = """
:root{--bg:#f7f7f5;--card:#ffffff;--text:#1d1d1f;--muted:#6b6b70;--line:#e3e3e0;--pos:#1a7f4b;--neg:#c0392b;
--accent:#2f5bd3;--dd:#c0392b33}
@media (prefers-color-scheme: dark){:root:not([data-theme="light"]){--bg:#141416;--card:#1d1d20;--text:#ececef;
--muted:#9a9aa2;--line:#2d2d31;--pos:#3ecf8e;--neg:#ff6b5b;--accent:#7ea2ff;--dd:#ff6b5b33}}
:root[data-theme="dark"]{--bg:#141416;--card:#1d1d20;--text:#ececef;--muted:#9a9aa2;--line:#2d2d31;--pos:#3ecf8e;
--neg:#ff6b5b;--accent:#7ea2ff;--dd:#ff6b5b33}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--text);
font:14px/1.5 system-ui,-apple-system,Segoe UI,Roboto,sans-serif}
main{max-width:1100px;margin:0 auto;padding:24px 16px 64px}h1{font-size:22px;margin:0 0 4px}
h2{font-size:16px;margin:32px 0 10px}.muted{color:var(--muted)}
.grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(150px,1fr));gap:10px}
.card{background:var(--card);border:1px solid var(--line);border-radius:10px;padding:12px}
.k{color:var(--muted);font-size:12px}.v{font-size:20px;font-weight:600;font-variant-numeric:tabular-nums}
.pos{color:var(--pos)}.neg{color:var(--neg)}
.tbl{width:100%;border-collapse:collapse;background:var(--card);border:1px solid var(--line);border-radius:10px;
overflow:hidden;font-variant-numeric:tabular-nums}.tbl th,.tbl td{padding:6px 10px;border-bottom:1px solid var(--line);
text-align:right;white-space:nowrap}.tbl th:first-child,.tbl td:first-child{text-align:left}
.tbl th{font-weight:600;color:var(--muted);font-size:12px}.scroll{overflow-x:auto}
ul.notes{margin:6px 0;padding-left:18px;color:var(--muted)}svg{width:100%;height:auto;display:block}
.chart{background:var(--card);border:1px solid var(--line);border-radius:10px;padding:10px}
"""


def _fmt(v, kind: str = "num") -> str:
    if v is None or (isinstance(v, float) and math.isnan(v)):
        return "n/a"
    if isinstance(v, float) and math.isinf(v):
        return "inf"
    if kind == "pct":
        return f"{v * 100:.1f}%"
    if kind == "pct100":
        return f"{v:.2f}%"
    if kind == "money":
        return f"{v:,.0f}"
    if kind == "r":
        return f"{v:+.2f}R"
    if isinstance(v, float):
        return f"{v:.2f}"
    return html.escape(str(v))


def _cls(v) -> str:
    try:
        return "pos" if v > 0 else "neg" if v < 0 else ""
    except TypeError:
        return ""


def _cards(m: dict) -> str:
    items = [
        ("Net profit", _fmt(m.get("net_profit"), "money"), _cls(m.get("net_profit"))),
        ("Return", _fmt(m.get("return_pct"), "pct100"), _cls(m.get("return_pct"))),
        ("Trades", _fmt(m.get("trades")), ""),
        ("Win rate", _fmt(m.get("win_rate"), "pct"), ""),
        ("Profit factor", _fmt(m.get("profit_factor")), _cls((m.get("profit_factor") or 1) - 1)),
        ("Expectancy", _fmt(m.get("expectancy_r"), "r"), _cls(m.get("expectancy_r"))),
        ("Max drawdown", _fmt(m.get("max_drawdown_pct"), "pct100"), "neg"),
        ("Sharpe (daily)", _fmt(m.get("sharpe")), _cls(m.get("sharpe"))),
        ("Trades / week", _fmt(m.get("trades_per_week")), ""),
        ("Avg duration", f"{m.get('avg_hours', 0) or 0:.1f} h", ""),
        ("Avg win / loss", f"{_fmt(m.get('avg_win_r'), 'r')} / {_fmt(m.get('avg_loss_r'), 'r')}", ""),
        ("Max losing streak", _fmt(m.get("max_consecutive_losses")), ""),
    ]
    if m.get("total_swap"):
        items.append(("Swap (total / per trade)", f"{_fmt(m.get('total_swap'), 'money')} / "
                      f"{_fmt(m.get('swap_per_trade'), 'money')}", _cls(m.get("total_swap"))))
    return '<div class="grid">' + "".join(
        f'<div class="card"><div class="k">{k}</div><div class="v {c}">{v}</div></div>' for k, v, c in items
    ) + "</div>"


def _table(df: pd.DataFrame, index_name: str) -> str:
    if df.empty:
        return '<p class="muted">No trades.</p>'
    rows = []
    for idx, r in df.iterrows():
        rows.append(
            f"<tr><td>{html.escape(str(idx))}</td><td>{int(r['trades'])}</td><td>{_fmt(r['win_rate'], 'pct')}</td>"
            f"<td class='{_cls(r['expectancy_r'])}'>{_fmt(r['expectancy_r'], 'r')}</td>"
            f"<td>{_fmt(r['profit_factor'])}</td><td class='{_cls(r['net_profit'])}'>"
            f"{_fmt(r['net_profit'], 'money')}</td></tr>"
        )
    return (f'<div class="scroll"><table class="tbl"><tr><th>{index_name}</th><th>Trades</th><th>Win rate</th>'
            f"<th>Expectancy</th><th>Profit factor</th><th>Net</th></tr>{''.join(rows)}</table></div>")


def _equity_svg(equity: pd.Series, cut: pd.Timestamp | None) -> str:
    if equity.empty:
        return ""
    daily = equity.resample("1D").last().dropna()
    w, h, pad = 1000, 300, 40
    ys = daily.to_numpy()
    lo, hi = float(ys.min()), float(ys.max())
    if hi == lo:
        hi = lo + 1
    xs = np.linspace(pad, w - 10, len(ys))

    def y(v):
        return h - pad - (v - lo) / (hi - lo) * (h - 2 * pad)

    pts = " ".join(f"{x:.1f},{y(v):.1f}" for x, v in zip(xs, ys, strict=True))
    peak = np.maximum.accumulate(ys)
    dd = (ys - peak) / peak
    dd_h = 90
    ddmin = min(float(dd.min()), -1e-9)
    dd_pts = " ".join(f"{x:.1f},{(d / ddmin) * (dd_h - 10):.1f}" for x, d in zip(xs, dd, strict=True))
    grid = ""
    for k in range(5):
        v = lo + (hi - lo) * k / 4
        grid += (f'<line x1="{pad}" x2="{w - 10}" y1="{y(v):.1f}" y2="{y(v):.1f}" stroke="var(--line)"/>'
                 f'<text x="{pad - 4}" y="{y(v) + 4:.1f}" font-size="10" text-anchor="end" fill="var(--muted)">'
                 f"{v / 1000:.0f}k</text>")
    years = ""
    for yr in sorted({d.year for d in daily.index})[1:]:
        j = daily.index.searchsorted(pd.Timestamp(f"{yr}-01-01", tz=daily.index.tz))
        if 0 < j < len(xs):
            years += (f'<line x1="{xs[j]:.1f}" x2="{xs[j]:.1f}" y1="{pad / 2}" y2="{h - pad}" stroke="var(--line)" '
                      f'stroke-dasharray="3 3"/><text x="{xs[j] + 3:.1f}" y="{h - pad + 14}" font-size="10" '
                      f'fill="var(--muted)">{yr}</text>')
    cut_svg = ""
    if cut is not None:
        j = daily.index.searchsorted(cut)
        if 0 < j < len(xs):
            cut_svg = (f'<line x1="{xs[j]:.1f}" x2="{xs[j]:.1f}" y1="{pad / 2}" y2="{h - pad}" stroke="var(--accent)" '
                       f'stroke-width="1.5"/><text x="{xs[j] + 4:.1f}" y="{pad / 2 + 10}" font-size="11" '
                       f'fill="var(--accent)">out-of-sample</text>')
    eq = (f'<svg viewBox="0 0 {w} {h}" role="img" aria-label="Equity curve">{grid}{years}{cut_svg}'
          f'<polyline points="{pts}" fill="none" stroke="var(--accent)" stroke-width="1.8"/></svg>')
    dds = (f'<svg viewBox="0 0 {w} {dd_h}" role="img" aria-label="Drawdown"><polygon points="{pad},0 {dd_pts} '
           f'{w - 10},0" fill="var(--dd)" stroke="var(--neg)" stroke-width="1"/><text x="{pad}" y="{dd_h - 4}" '
           f'font-size="10" fill="var(--muted)">drawdown, max {-dd.min() * 100:.1f}%</text></svg>')
    return f'<div class="chart">{eq}{dds}</div>'


def _trades_table(tf: pd.DataFrame, limit: int = 150) -> str:
    if tf.empty:
        return ""
    rows = []
    for _, t in tf.tail(limit).iloc[::-1].iterrows():
        rows.append(
            f"<tr><td>{t['entry_time']:%Y-%m-%d %H:%M}</td><td>{t['symbol']}</td><td>{t['direction']}</td>"
            f"<td>{t['volume']:.2f}</td><td>{t['entry']:.5g}</td><td>{t['exit']:.5g}</td>"
            f"<td>{html.escape(t['exit_reason'])}</td><td>{html.escape(t['gate_action'])}</td>"
            f"<td class='{_cls(t['r'])}'>{t['r']:+.2f}</td><td class='{_cls(t['pnl'])}'>{t['pnl']:,.0f}</td></tr>"
        )
    return ('<div class="scroll"><table class="tbl"><tr><th>Entry (server)</th><th>Pair</th><th>Side</th><th>Lots</th>'
            "<th>Entry</th><th>Exit</th><th>Exit reason</th><th>Gate</th><th>R</th><th>P/L</th></tr>"
            + "".join(rows) + "</table></div>")


def _compare_table(rows: list[tuple[str, dict]]) -> str:
    head = "".join(f"<th>{html.escape(n)}</th>" for n, _ in rows)
    keys = [("trades", "Trades", "num"), ("win_rate", "Win rate", "pct"), ("profit_factor", "Profit factor", "num"),
            ("expectancy_r", "Expectancy", "r"), ("return_pct", "Return", "pct100"),
            ("max_drawdown_pct", "Max drawdown", "pct100"), ("sharpe", "Sharpe", "num")]
    body = ""
    for k, label, kind in keys:
        body += f"<tr><td>{label}</td>" + "".join(f"<td>{_fmt(m.get(k), kind)}</td>" for _, m in rows) + "</tr>"
    return f'<div class="scroll"><table class="tbl"><tr><th>Metric</th>{head}</tr>{body}</table></div>'


def write_report(result: BacktestResult, path: Path, title: str, settings_summary: dict, in_sample_fraction: float,
                 comparisons: list[tuple[str, dict]] | None = None,
                 split_names: tuple[str, str] = ("In-sample", "Out-of-sample")) -> dict:
    """``split_names`` labels the two parts of the time split (a run that is itself an out-of-sample or hold-out
    test passes e.g. ("First half", "Second half"))."""
    tf = trades_frame(result.trades)
    m = summarize(tf, result.equity, result.initial_balance)
    ins, outs, cut = split_in_out(tf, result.equity, in_sample_fraction, result.initial_balance) if len(tf) else (
        {}, {}, None)
    parts = [f"<h1>{html.escape(title)}</h1>"]
    if len(result.equity):
        parts.append(f'<p class="muted">{result.equity.index[0]:%Y-%m-%d} to {result.equity.index[-1]:%Y-%m-%d} '
                     f"(server time) &middot; start balance {result.initial_balance:,.0f}</p>")
    if result.halted_at is not None:
        parts.append(f'<p class="neg"><b>Kill switch engaged at {result.halted_at:%Y-%m-%d %H:%M}</b>: total drawdown '
                     f"limit reached, no new trades after that.</p>")
    parts.append(_cards(m))
    parts.append("<h2>Equity and drawdown</h2>" + _equity_svg(result.equity, cut))
    if comparisons:
        parts.append("<h2>Variants compared</h2>" + _compare_table(comparisons))
    a, b = split_names
    parts.append(f"<h2>{html.escape(a)} vs {html.escape(b.lower())}</h2>"
                 + _compare_table([(f"{a} (first {in_sample_fraction:.0%})", ins),
                                   (f"{b} (last {1 - in_sample_fraction:.0%})", outs)]))
    if len(tf):
        tf = tf.assign(session=tf["entry_time"].map(server_session), year=tf["entry_time"].dt.year)
        parts.append("<h2>By pair</h2>" + _table(breakdown(tf, "symbol"), "Pair"))
        parts.append("<h2>By direction</h2>" + _table(breakdown(tf, "direction"), "Direction"))
        parts.append("<h2>By session (UTC)</h2>" + _table(breakdown(tf, "session"), "Session"))
        parts.append("<h2>By exit reason</h2>" + _table(breakdown(tf, "exit_reason"), "Exit"))
        parts.append("<h2>By year</h2>" + _table(breakdown(tf, "year"), "Year"))
        if tf["gate_action"].nunique() > 1:
            parts.append("<h2>By gate decision</h2>" + _table(breakdown(tf, "gate_action"), "Gate"))
    dec = "".join(f"<li>{html.escape(k)}: {v}</li>" for k, v in result.decisions.most_common())
    rej = "".join(f"<li>{html.escape(k)}: {v}</li>" for k, v in result.rejects.most_common(15))
    parts.append(f"<h2>Signal funnel</h2><div class='grid' style='grid-template-columns:1fr 1fr'><div class='card'>"
                 f"<b>Decisions</b><ul class='notes'>{dec}</ul></div><div class='card'><b>Top reject reasons</b>"
                 f"<ul class='notes'>{rej}</ul></div></div>")
    cfg = "".join(f"<li>{html.escape(k)}: {html.escape(str(v))}</li>" for k, v in settings_summary.items())
    notes = "".join(f"<li>{html.escape(n)}</li>" for n in result.notes)
    parts.append(f"<h2>Settings and assumptions</h2><ul class='notes'>{cfg}{notes}"
                 "<li>Past performance does not guarantee future results.</li></ul>")
    parts.append("<h2>Latest trades</h2>" + _trades_table(tf))

    doc = (f'<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" '
           f'content="width=device-width,initial-scale=1"><title>Backtest Report</title><style>{CSS}</style></head>'
           f"<body><main>{''.join(parts)}</main></body></html>")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(doc, encoding="utf-8")
    tf.to_csv(path.with_suffix(".csv"), index=False)
    return {"all": m, "in_sample": ins, "out_of_sample": outs}
