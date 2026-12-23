"""Closed-trade report files for ``GET /api/trades?format=``: CSV, Excel, Word and PDF.

CSV and the Excel "Trades" sheet carry every trade field. Word and PDF are for reading: a summary, then the same
columns as the table on the Trades page. All times are UTC. The document libraries are imported on first use, so a
machine that has not installed them yet still runs the bot and the CSV export (``ExportUnavailable`` otherwise).
"""

from __future__ import annotations

import csv
import io
from datetime import UTC, datetime

MEDIA_TYPES = {
    "csv": "text/csv; charset=utf-8",
    "xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    "docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    "pdf": "application/pdf",
}
TITLE = "Gold Bot trade report"
RIGHT = {"Lots", "Open", "Close", "P/L", "Swap", "Comm.", "R", "Duration"}
GREEN, RED, HEAD = "1B7F3B", "B3261E", "1F2937"


class ExportUnavailable(RuntimeError):
    pass


def _dt(s: str | None) -> datetime | None:
    return datetime.fromisoformat(s.replace("Z", "+00:00")).astimezone(UTC) if s else None


def _when(s: str | None) -> str:
    d = _dt(s)
    return d.strftime("%d %b %Y %H:%M") if d else "-"


def _n(v, nd: int = 2, sign: bool = False, suffix: str = "") -> str:
    if v is None:
        return "-"
    return f"{v:{'+' if sign and round(v, nd) else ''},.{nd}f}{suffix}"


def _duration(s: float | None) -> str:
    if s is None:
        return "-"
    m = int(s) // 60
    return f"{m // 1440}d {m % 1440 // 60}h" if m >= 1440 else f"{m // 60}h {m % 60}m" if m >= 60 else f"{m}m"


def _words(v) -> str:
    return str(v or "-").replace("_", " ")


def summary_rows(stats: dict, currency: str) -> list[tuple[str, str]]:
    pf = "no losses" if stats["profit_factor_infinite"] else _n(stats["profit_factor"])
    wr = "-" if stats["win_rate"] is None else f"{stats['win_rate'] * 100:.1f} %"
    return [
        ("Closed trades", f"{stats['trades']} ({stats['wins']} won, {stats['losses']} lost)"),
        ("Net P/L", f"{_n(stats['net_profit'], sign=True)} {currency}"),
        ("Return", _n(stats["return_pct"], sign=True, suffix=" %")),
        ("Win rate", wr),
        ("Profit factor", pf),
        ("Expectancy", _n(stats["expectancy_r"], sign=True, suffix="R")),
        ("Best / worst trade",
         f"{_n(stats['best_trade'], sign=True)} / {_n(stats['worst_trade'], sign=True)} {currency}"),
        ("Max drawdown", _n(stats["max_drawdown_pct"], suffix=" %")),
        ("Swap / commission", f"{_n(stats['swap'], sign=True)} / {_n(stats['commission'], sign=True)} {currency}"),
    ]


def period_text(frm: datetime, to: datetime) -> str:
    end = f"{to:%d %b %Y %H:%M} UTC"
    return f"All trades up to {end}" if frm.year < 2010 else f"{frm:%d %b %Y %H:%M} to {end}"


def _table(rows: list[dict], digits: int) -> tuple[list[str], list[list[str]]]:
    head = ["Closed (UTC)", "Ticket", "Side", "Lots", "Open", "Close", "P/L", "Swap", "Comm.", "R", "Duration", "Exit",
            "Session", "Source"]
    body = [[_when(r["closed_at"]), str(r["ticket"]), str(r["side"] or "").upper(), _n(r["volume"]),
             _n(r["open_price"], digits), _n(r["close_price"], digits), _n(r["profit"], sign=True),
             _n(r["swap"], sign=True), _n(r["commission"], sign=True), _n(r["r_multiple"], sign=True, suffix="R"),
             _duration(r["duration_s"]), _words(r["exit_reason"]), _words(r["session"]), _words(r["source"])]
            for r in rows]
    return head, body


def _csv(rows, fields) -> bytes:
    buf = io.StringIO()
    w = csv.DictWriter(buf, fieldnames=fields)
    w.writeheader()
    for r in rows:
        w.writerow({k: "" if r.get(k) is None else r.get(k) for k in fields})
    return buf.getvalue().encode("utf-8")


def _xlsx(rows, fields, summary, period, note, digits) -> bytes:
    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Font, PatternFill
    from openpyxl.utils import get_column_letter

    wb = Workbook()
    ws = wb.active
    ws.title = "Summary"
    ws["A1"] = TITLE
    ws["A1"].font = Font(bold=True, size=16)
    ws["A2"] = period
    for i, (k, v) in enumerate(summary, start=4):
        ws.cell(i, 1, k).font = Font(bold=True)
        ws.cell(i, 2, v)
    if note:
        ws.cell(5 + len(summary), 1, note)
    ws.column_dimensions["A"].width, ws.column_dimensions["B"].width = 24, 36

    ts = wb.create_sheet("Trades")
    price = "0." + "0" * digits
    formats = {"volume": "0.00", "open_price": price, "close_price": price, "sl": price, "tp": price,
               "profit": "+0.00;-0.00;0.00", "swap": "0.00", "commission": "0.00", "r_multiple": "+0.00;-0.00;0.00",
               "initial_risk": "0.00", "opened_at": "yyyy-mm-dd hh:mm:ss", "closed_at": "yyyy-mm-dd hh:mm:ss"}
    titles = {"opened_at": "Opened (UTC)", "closed_at": "Closed (UTC)", "duration_s": "Duration (s)", "id": "ID",
              "sl": "SL", "tp": "TP", "r_multiple": "R", "signal_id": "Signal ID"}
    ts.append([titles.get(f, f.replace("_", " ").capitalize()) for f in fields])
    for c in ts[1]:
        c.font, c.fill = Font(bold=True, color="FFFFFF"), PatternFill("solid", fgColor=HEAD)
        c.alignment = Alignment(horizontal="center")
    for r in rows:
        ts.append([_dt(r[f]).replace(tzinfo=None) if f in ("opened_at", "closed_at") and r[f] else r[f]
                   for f in fields])
    for i, f in enumerate(fields, start=1):
        col = get_column_letter(i)
        ts.column_dimensions[col].width = 20 if f in ("opened_at", "closed_at") else 13
        if f in formats:
            for c in ts[col][1:]:
                c.number_format = formats[f]
        if f == "profit":
            for c in ts[col][1:]:
                if c.value:
                    c.font = Font(color=GREEN if c.value > 0 else RED)
    ts.freeze_panes = "A2"
    ts.auto_filter.ref = ts.dimensions
    out = io.BytesIO()
    wb.save(out)
    return out.getvalue()


def _docx(head, body, summary, period, note) -> bytes:
    from docx import Document
    from docx.enum.section import WD_ORIENT
    from docx.enum.text import WD_ALIGN_PARAGRAPH
    from docx.oxml import OxmlElement
    from docx.oxml.ns import qn
    from docx.shared import Mm, Pt, RGBColor

    doc = Document()
    sec = doc.sections[0]
    sec.orientation, sec.page_width, sec.page_height = WD_ORIENT.LANDSCAPE, Mm(297), Mm(210)
    sec.left_margin = sec.right_margin = sec.top_margin = sec.bottom_margin = Mm(12)
    doc.styles["Normal"].font.name, doc.styles["Normal"].font.size = "Calibri", Pt(10)
    doc.core_properties.title = TITLE
    doc.add_heading(TITLE, 0)
    doc.add_paragraph(period)
    doc.add_heading("Summary", 1)
    t = doc.add_table(rows=0, cols=2, style="Light List Accent 1")
    for k, v in summary:
        cells = t.add_row().cells
        cells[0].text, cells[1].text = k, v
    doc.add_heading("Closed trades", 1)
    if note:
        doc.add_paragraph(note)
    if not body:
        doc.add_paragraph("No closed trades in this period.")
    else:
        t = doc.add_table(rows=1 + len(body), cols=len(head), style="Light Grid Accent 1")
        repeat = OxmlElement("w:tblHeader")
        repeat.set(qn("w:val"), "true")
        t.rows[0]._tr.get_or_add_trPr().append(repeat)
        cells = t._cells  # one lookup: row.cells is slow on long tables
        for y, row in enumerate([head, *body]):
            for x, text in enumerate(row):
                p = cells[y * len(head) + x].paragraphs[0]
                run = p.add_run(text)
                run.font.size, run.font.bold = Pt(8), y == 0
                if head[x] in RIGHT:
                    p.alignment = WD_ALIGN_PARAGRAPH.RIGHT
                if y and head[x] == "P/L" and text[0] in "+-" and len(text) > 1:
                    run.font.color.rgb = RGBColor.from_string(GREEN if text[0] == "+" else RED)
    out = io.BytesIO()
    doc.save(out)
    return out.getvalue()


def _pdf(head, body, summary, period, note) -> bytes:
    from reportlab.lib import colors
    from reportlab.lib.pagesizes import A4, landscape
    from reportlab.lib.styles import getSampleStyleSheet
    from reportlab.lib.units import mm
    from reportlab.platypus import LongTable, Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle

    st = getSampleStyleSheet()
    st["Title"].alignment = 0  # left, in line with the rest
    out = io.BytesIO()

    def footer(canvas, doc):
        canvas.saveState()
        canvas.setFont("Helvetica", 8)
        canvas.setFillColor(colors.grey)
        canvas.drawRightString(landscape(A4)[0] - 12 * mm, 7 * mm, f"Page {doc.page}")
        canvas.restoreState()

    dark, line = colors.HexColor("#" + HEAD), colors.HexColor("#D1D5DB")
    sm = Table([list(r) for r in summary], colWidths=[45 * mm, 75 * mm], hAlign="LEFT")
    sm.setStyle(TableStyle([("FONT", (0, 0), (0, -1), "Helvetica-Bold", 9), ("FONT", (1, 0), (1, -1), "Helvetica", 9),
                            ("LINEBELOW", (0, 0), (-1, -1), 0.4, line)]))
    flow = [Paragraph(TITLE, st["Title"]), Paragraph(period, st["Normal"]), Spacer(1, 5 * mm),
            Paragraph("Summary", st["Heading2"]), sm, Spacer(1, 5 * mm), Paragraph("Closed trades", st["Heading2"])]
    if note:
        flow.append(Paragraph(note, st["Normal"]))
    if body:
        widths = [w * mm for w in (31, 21, 12, 12, 19, 19, 20, 15, 15, 15, 18, 25, 20, 19)]
        style = [("FONT", (0, 0), (-1, 0), "Helvetica-Bold", 8), ("FONT", (0, 1), (-1, -1), "Helvetica", 8),
                 ("BACKGROUND", (0, 0), (-1, 0), dark), ("TEXTCOLOR", (0, 0), (-1, 0), colors.white),
                 ("ROWBACKGROUNDS", (0, 1), (-1, -1), [colors.white, colors.HexColor("#F3F4F6")]),
                 ("LINEBELOW", (0, 0), (-1, -1), 0.3, line), ("VALIGN", (0, 0), (-1, -1), "MIDDLE")]
        style += [("ALIGN", (x, 0), (x, -1), "RIGHT") for x, h in enumerate(head) if h in RIGHT]
        pl = head.index("P/L")
        style += [("TEXTCOLOR", (pl, y), (pl, y), colors.HexColor("#" + (GREEN if r[pl][0] == "+" else RED)))
                  for y, r in enumerate(body, start=1) if r[pl][0] in "+-" and len(r[pl]) > 1]
        flow.append(LongTable([head, *body], colWidths=widths, repeatRows=1, hAlign="LEFT", style=TableStyle(style)))
    else:
        flow.append(Paragraph("No closed trades in this period.", st["Normal"]))
    SimpleDocTemplate(out, pagesize=landscape(A4), leftMargin=12 * mm, rightMargin=12 * mm, topMargin=12 * mm,
                      bottomMargin=14 * mm, title=TITLE, author="Gold Bot").build(flow, footer, footer)
    return out.getvalue()


def build(fmt: str, rows: list[dict], fields: list[str], stats: dict, frm: datetime, to: datetime,
          currency: str = "USD", digits: int = 2) -> bytes:
    """The report file. ``rows``: ``views.trade_json`` rows, newest first; ``stats``: ``views.stats_json``."""
    if fmt == "csv":
        return _csv(rows, fields)
    summary, period = summary_rows(stats, currency), period_text(frm, to)
    note = ""
    if stats["trades"] > len(rows):
        note = f"Only the newest {len(rows)} of {stats['trades']} trades are listed."
    try:
        if fmt == "xlsx":
            return _xlsx(rows, fields, summary, period, note, digits)
        head, body = _table(rows, digits)
        return (_docx if fmt == "docx" else _pdf)(head, body, summary, period, note)
    except ImportError as e:
        raise ExportUnavailable(f"The {fmt.upper()} export needs the package '{e.name}'. Run deploy\\setup_vps.ps1 "
                                "again to install it, or use CSV.") from e


__all__ = ["MEDIA_TYPES", "ExportUnavailable", "build", "period_text", "summary_rows"]
