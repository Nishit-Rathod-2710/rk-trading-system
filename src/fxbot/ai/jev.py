"""Jev client for OpenRouter's Decisions API (``POST /api/alpha/decisions``).

Jev answers typed questions about a ``state`` with probabilities, never free text:
  * choice: pick one option from ``criteria`` {name: description}
  * noul:   probability that a yes/no condition holds, ``criteria`` {"true": ..., "false": ...}
  * score:  probability-weighted position over ordered levels, ``criteria`` [level0, level1, ...]

Note: ``typesafe/jev-router`` on the chat-completions API is a *different* product (it uses Jev to
pick a general LLM). Real Jev decisions only come from this endpoint.

Retry rules from the OpenRouter docs: retry 429, 5xx, and 402 with
``limit_source == "openrouter_in_flight_budget"``, honouring Retry-After. Other 4xx are final.
"""

from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass, field
from typing import Any

import httpx

DECISIONS_PATH = "/api/alpha/decisions"


class JevError(RuntimeError):
    pass


def choice(instructions: str, options: dict[str, str]) -> dict:
    return {"type": "choice", "instructions": instructions, "criteria": options}


def noul(instructions: str, true: str, false: str) -> dict:
    return {"type": "noul", "instructions": instructions, "criteria": {"true": true, "false": false}}


def score(instructions: str, levels: list[str]) -> dict:
    if not 2 <= len(levels) <= 10:
        raise ValueError("score questions need 2 to 10 levels")
    return {"type": "score", "instructions": instructions, "criteria": levels}


@dataclass
class JevAnswer:
    type: str
    choice: str | None = None
    noul: float | None = None
    score: float | None = None
    levels: int | None = None
    probabilities: dict[str, float] = field(default_factory=dict)
    confidence: float | None = None

    @property
    def score_fraction(self) -> float | None:
        """Score position scaled to 0..1."""
        if self.score is None or not self.levels or self.levels < 2:
            return None
        return self.score / (self.levels - 1)


@dataclass
class JevResult:
    answers: dict[str, JevAnswer]
    served_model: str
    provider: str | None
    latency_ms: int
    cost_usd: float | None
    input_tokens: int | None
    raw: dict


def _parse(data: dict, started: float) -> JevResult:
    answers = {}
    for name, a in (data.get("answers") or {}).items():
        legend = a.get("legend") or {}
        answers[name] = JevAnswer(
            type=a.get("type", ""),
            choice=a.get("choice"),
            noul=a.get("noul"),
            score=a.get("score"),
            levels=len(legend) if legend else None,
            probabilities={str(k): float(v) for k, v in (a.get("probabilities") or {}).items()},
            confidence=a.get("confidence"),
        )
    usage = data.get("usage") or {}
    return JevResult(
        answers=answers,
        served_model=data.get("model", ""),
        provider=data.get("provider"),
        latency_ms=int((time.perf_counter() - started) * 1000),
        cost_usd=usage.get("cost"),
        input_tokens=usage.get("input_tokens"),
        raw=data,
    )


def _retry_after(resp: httpx.Response, attempt: int) -> float | None:
    """Seconds to wait before retrying, or None if the error is final."""
    retryable = resp.status_code == 429 or resp.status_code >= 500
    if resp.status_code == 402:
        # Only the transient in-flight budget 402 is retryable; others mean credits/key limits are exhausted.
        retryable = "openrouter_in_flight_budget" in resp.text
    if not retryable:
        return None
    header = resp.headers.get("Retry-After")
    try:
        return float(header) if header else min(2.0**attempt, 10.0)
    except ValueError:
        return min(2.0**attempt, 10.0)


class JevClient:
    def __init__(self, api_key: str, model: str, base: str = "https://openrouter.ai", timeout: float = 30,
                 max_attempts: int = 3):
        self.model = model
        self.max_attempts = max_attempts
        headers = {"Authorization": f"Bearer {api_key}", "X-Title": "fxbot"}
        self._sync = httpx.Client(base_url=base, headers=headers, timeout=timeout)
        self._async = httpx.AsyncClient(base_url=base, headers=headers, timeout=timeout)

    def _body(self, state: Any, questions: dict[str, dict], session_id: str | None) -> dict:
        body = {"model": self.model, "state": state, "questions": questions}
        if session_id:
            body["session_id"] = session_id
        return body

    def decide_sync(self, state: Any, questions: dict[str, dict], session_id: str | None = None) -> JevResult:
        body = self._body(state, questions, session_id)
        started = time.perf_counter()
        for attempt in range(1, self.max_attempts + 1):
            try:
                resp = self._sync.post(DECISIONS_PATH, json=body)
            except httpx.HTTPError as e:
                if attempt == self.max_attempts:
                    raise JevError(f"network error: {e}") from e
                time.sleep(min(2.0**attempt, 10.0))
                continue
            if resp.status_code == 200:
                return _parse(resp.json(), started)
            wait = _retry_after(resp, attempt)
            if wait is None or attempt == self.max_attempts:
                raise JevError(f"HTTP {resp.status_code}: {resp.text[:300]}")
            time.sleep(wait)
        raise JevError("unreachable")

    async def decide(self, state: Any, questions: dict[str, dict], session_id: str | None = None) -> JevResult:
        body = self._body(state, questions, session_id)
        started = time.perf_counter()
        for attempt in range(1, self.max_attempts + 1):
            try:
                resp = await self._async.post(DECISIONS_PATH, json=body)
            except httpx.HTTPError as e:
                if attempt == self.max_attempts:
                    raise JevError(f"network error: {e}") from e
                await asyncio.sleep(min(2.0**attempt, 10.0))
                continue
            if resp.status_code == 200:
                return _parse(resp.json(), started)
            wait = _retry_after(resp, attempt)
            if wait is None or attempt == self.max_attempts:
                raise JevError(f"HTTP {resp.status_code}: {resp.text[:300]}")
            await asyncio.sleep(wait)
        raise JevError("unreachable")

    def close(self) -> None:
        self._sync.close()

    async def aclose(self) -> None:
        await self._async.aclose()
