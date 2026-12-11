"""Cached history for backtests: data/history/<SYMBOL>_<TF>.pkl + <SYMBOL>_spec.json.

Pickle, not parquet: Windows Application Control on the dev PC blocks pyarrow's parquet DLL.
These files are only ever written and read by this project (never load pickles from elsewhere).
"""

from __future__ import annotations

import json
from dataclasses import asdict
from pathlib import Path

import pandas as pd

from fxbot.config import PROJECT_ROOT
from fxbot.mt5.market_data import SymbolSpec

HISTORY_DIR = PROJECT_ROOT / "data" / "history"
NEWS_DIR = PROJECT_ROOT / "data" / "news_history"


def bars_path(symbol: str, tf: str, folder: Path = HISTORY_DIR) -> Path:
    return folder / f"{symbol}_{tf}.pkl"


def spec_path(symbol: str, folder: Path = HISTORY_DIR) -> Path:
    return folder / f"{symbol}_spec.json"


def save_bars(df: pd.DataFrame, symbol: str, tf: str, folder: Path = HISTORY_DIR) -> Path:
    folder.mkdir(parents=True, exist_ok=True)
    p = bars_path(symbol, tf, folder)
    df.to_pickle(p)
    return p


def load_bars(symbol: str, tf: str, folder: Path = HISTORY_DIR) -> pd.DataFrame:
    p = bars_path(symbol, tf, folder)
    if not p.exists():
        raise FileNotFoundError(f"{p} missing: run scripts/fetch_history.py first")
    return pd.read_pickle(p)


def save_spec(spec: SymbolSpec, folder: Path = HISTORY_DIR) -> None:
    folder.mkdir(parents=True, exist_ok=True)
    spec_path(spec.name, folder).write_text(json.dumps(asdict(spec), indent=1), encoding="utf-8")


def load_spec(symbol: str, folder: Path = HISTORY_DIR) -> SymbolSpec:
    return SymbolSpec(**json.loads(spec_path(symbol, folder).read_text(encoding="utf-8")))
