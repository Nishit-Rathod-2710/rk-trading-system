"""Status file for the MT5 chart panel (FxBotPanel.mq5) and the panel's STOP ALL flag.

Files live in the MT5 *Common* Files folder so the EA can read them with FILE_COMMON:
  <Common>/Files/fxbot/status.txt   written by Python every few seconds (line based, easy to parse in MQL5)
  <Common>/Files/fxbot/stop.flag    written by the panel's STOP ALL button, consumed by Python
Line format (UTF-8, "|" separated):
  KV|key|value
  POS|ticket|symbol|side|volume|open|sl|tp|profit
  SIG|symbol|time|outcome|reason
The content comes from the shared status snapshot (``core.snapshot_service``), so the panel shows the same numbers
as Telegram /status and the dashboard. The EA looks KV keys up by name, so extra keys (open risk, positions vs
max) are simply not shown by panel builds that do not know them.
"""

from __future__ import annotations

import os
from datetime import UTC, datetime
from pathlib import Path

import MetaTrader5 as mt5


def clean(x) -> str:
    return str(x).replace("|", "/").replace("\n", " ").replace("\r", " ")[:120]


def build_status(kv: dict[str, object], positions: list, signals: list[tuple]) -> str:
    lines = [f"KV|{clean(k)}|{clean(v)}" for k, v in kv.items()]
    for p in positions:
        if hasattr(p, "side"):  # snapshot PositionView
            side, price_open, sl, tp = p.side.upper(), p.open_price, p.sl or 0.0, p.tp or 0.0
        else:  # raw MT5 position
            side = "BUY" if p.type == mt5.POSITION_TYPE_BUY else "SELL"
            price_open, sl, tp = p.price_open, p.sl, p.tp
        lines.append(f"POS|{p.ticket}|{p.symbol}|{side}|{p.volume}|{price_open}|{sl}|{tp}|{p.profit:.2f}")
    for sym, when, outcome, reason in signals:
        lines.append(f"SIG|{clean(sym)}|{clean(when)}|{clean(outcome)}|{clean(reason)}")
    return "\n".join(lines) + "\n"


def write_atomic(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)


class PanelBridge:
    def __init__(self, common_files: Path):
        self.folder = common_files / "fxbot"
        self.status = self.folder / "status.txt"
        self.stop_flag = self.folder / "stop.flag"

    def write(self, kv: dict, positions: list, signals: list[tuple]) -> None:
        kv = {"updated_utc": datetime.now(UTC).strftime("%Y.%m.%d %H:%M:%S"), **kv}
        write_atomic(self.status, build_status(kv, positions, signals))

    def write_snapshot(self, snap) -> None:
        """Write the panel file from a ``StatusSnapshot``."""
        self.write(snap.panel_kv(), list(snap.positions), snap.panel_signals())

    def take_stop_request(self) -> str | None:
        """Return the stop request text and delete the flag, or None if there is none."""
        if not self.stop_flag.exists():
            return None
        try:
            text = self.stop_flag.read_text(encoding="utf-8", errors="replace").strip()
        finally:
            self.stop_flag.unlink(missing_ok=True)
        return text or "STOP ALL from MT5 panel"
