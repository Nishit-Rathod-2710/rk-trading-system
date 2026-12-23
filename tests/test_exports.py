"""Trade report files: CSV, Excel, Word and PDF from the same rows."""

from __future__ import annotations

import io
import sys
from datetime import UTC, datetime, timedelta

import pytest

from fxbot.dashboard import exports, views

FRM, TO = datetime(2026, 12, 1, tzinfo=UTC), datetime(2026, 12, 23, 12, 0, tzinfo=UTC)


def _rows(n: int) -> list[dict]:
    out = []
    for k in range(n):
        opened = FRM + timedelta(hours=k)
        profit = 12.5 if k % 2 else -8.25
        out.append({"id": k + 1, "ticket": 5000 + k, "symbol": "XAUUSD", "side": "buy" if k % 2 else "sell",
                    "volume": 0.01, "open_price": 3650.12, "close_price": 3655.5, "sl": 3640.0, "tp": 3665.0,
                    "opened_at": views.iso(opened), "closed_at": views.iso(opened + timedelta(minutes=95)),
                    "duration_s": 5700.0, "profit": profit, "swap": None, "commission": 0.0,
                    "r_multiple": 1.2 if k % 2 else -1.0, "initial_risk": 10.0, "exit_reason": "time_exit",
                    "source": "auto", "session": "new_york", "signal_id": None})
    return out


def _build(fmt: str, rows: list[dict]) -> bytes:
    stats = views.stats_json(rows, [5000.0, 5010.0], 5000.0, "custom", FRM, TO, 0.0)
    return exports.build(fmt, rows, views.TRADE_FIELDS, stats, FRM, TO)


def test_xlsx_has_a_summary_and_every_trade_field():
    from openpyxl import load_workbook

    wb = load_workbook(io.BytesIO(_build("xlsx", _rows(4))))
    assert wb.sheetnames == ["Summary", "Trades"]
    summary = {r[0]: r[1] for r in wb["Summary"].iter_rows(min_row=4, values_only=True) if r[0]}
    assert summary["Closed trades"] == "4 (2 won, 2 lost)" and summary["Net P/L"] == "+8.50 USD"
    ts = wb["Trades"]
    assert ts.max_row == 5 and ts.max_column == len(views.TRADE_FIELDS)
    row = dict(zip(views.TRADE_FIELDS, next(ts.iter_rows(min_row=2, max_row=2, values_only=True)), strict=True))
    assert row["ticket"] == 5000 and row["profit"] == -8.25 and row["swap"] is None  # numbers stay numbers
    assert row["closed_at"] == datetime(2026, 12, 1, 1, 35)


def test_docx_lists_the_trades():
    from docx import Document

    doc = Document(io.BytesIO(_build("docx", _rows(3))))
    summary, trades = doc.tables
    assert summary.rows[0].cells[1].text == "3 (1 won, 2 lost)"
    assert len(trades.rows) == 4 and trades.rows[0].cells[1].text == "Ticket"
    assert [c.text for c in trades.rows[2].cells][:7] == ["01 Dec 2026 02:35", "5001", "BUY", "0.01", "3,650.12",
                                                          "3,655.50", "+12.50"]


def test_pdf_and_empty_periods():
    pdf = _build("pdf", _rows(120))  # several pages
    assert pdf.startswith(b"%PDF-") and pdf.count(b"/Type /Page\n") >= 3
    for fmt, magic in (("pdf", b"%PDF-"), ("docx", b"PK"), ("xlsx", b"PK"), ("csv", b"id,ticket")):
        assert _build(fmt, []).startswith(magic)


def test_truncated_list_says_so_and_all_time_reads_well():
    from docx import Document

    rows = _rows(5)
    stats = views.stats_json(rows, [], None, "all", FRM, TO, 0.0)
    start = datetime(1970, 1, 1, tzinfo=UTC)
    doc = Document(io.BytesIO(exports.build("docx", rows[:2], views.TRADE_FIELDS, stats, start, TO)))
    text = [p.text for p in doc.paragraphs]
    assert "Only the newest 2 of 5 trades are listed." in text
    assert "All trades up to 23 Dec 2026 12:00 UTC" in text


def test_missing_package_gives_a_clear_error(monkeypatch):
    monkeypatch.setitem(sys.modules, "docx", None)
    with pytest.raises(exports.ExportUnavailable, match="setup_vps"):
        _build("docx", _rows(1))
    assert _build("csv", _rows(1))  # the others still work
