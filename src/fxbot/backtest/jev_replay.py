"""Jev replay for backtests: cached on disk, prefetched in parallel.

Each candidate is asked once (key: symbol | bar time | direction) and the answer is stored in
data/jev_cache.jsonl, so reruns cost nothing and are deterministic.
Historical currency sentiment does not exist, so snapshots say "not available".
On a Jev error the candidate is treated as "skip" (live, it would go to Telegram for approval).
"""

from __future__ import annotations

import json
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from fxbot.ai.jev import JevClient, JevError
from fxbot.ai.jev_gate import QUESTIONS, apply_policy
from fxbot.config import ConfidenceCfg
from fxbot.strategy.signal import CandidateSignal


def key_of(sig: CandidateSignal) -> str:
    return f"{sig.symbol}|{sig.bar_time.isoformat()}|{sig.direction}"


class RecordingGate:
    """Pass 1: approve everything at full size, remember the snapshots."""

    def __init__(self):
        self.snapshots: dict[str, dict] = {}

    def __call__(self, sig: CandidateSignal, snap: dict) -> str:
        self.snapshots[key_of(sig)] = snap
        return "full"


class CachedJevGate:
    def __init__(self, client: JevClient, cfg: ConfidenceCfg, cache_path: Path):
        self.client = client
        self.cfg = cfg
        self.path = cache_path
        self._lock = threading.Lock()
        self.cache: dict[str, dict] = {}
        self.calls = 0
        self.errors = 0
        self.cost = 0.0
        if cache_path.exists():
            for line in cache_path.read_text(encoding="utf-8").splitlines():
                if line.strip():
                    row = json.loads(line)
                    if row.get("model") == client.model:
                        self.cache[row["key"]] = row

    def _ask(self, key: str, snap: dict) -> dict:
        try:
            res = self.client.decide_sync(snap, QUESTIONS, session_id="backtest")
        except JevError as e:
            with self._lock:
                self.errors += 1
            return {"key": key, "model": self.client.model, "error": str(e)[:200]}
        v = apply_policy(res, self.cfg)
        row = {"key": key, "model": self.client.model, "served": res.served_model, "action": v.action,
               "decision": v.decision, "confidence10": v.confidence10, "news_risk": v.news_risk,
               "trend_p": v.trend_aligned_p, "probs": v.decision_probs, "cost": res.cost_usd}
        with self._lock:
            self.calls += 1
            self.cost += res.cost_usd or 0.0
            self.cache[key] = row
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with self.path.open("a", encoding="utf-8") as f:
                f.write(json.dumps(row) + "\n")
        return row

    def prefetch(self, snapshots: dict[str, dict], workers: int = 8) -> None:
        todo = {k: s for k, s in snapshots.items() if k not in self.cache}
        with ThreadPoolExecutor(max_workers=workers) as pool:
            list(pool.map(lambda kv: self._ask(*kv), todo.items()))

    def __call__(self, sig: CandidateSignal, snap: dict) -> str:
        key = key_of(sig)
        row = self.cache.get(key) or self._ask(key, snap)
        return row.get("action", "skip")
