from __future__ import annotations

import httpx
import pytest

from fxbot.ai.jev import JevClient, JevError, _parse, _retry_after, score
from fxbot.ai.jev_gate import QUESTIONS, apply_policy
from fxbot.config import ConfidenceCfg

# Shape recorded from a real typesafe/jev-1.14 Decisions API response (2026-11-09).
RECORDED = {
    "model": "typesafe/jev-1.14-20261014",
    "provider": "TypeSafe",
    "answers": {
        "decision": {"type": "choice", "choice": "take", "probabilities": {"take": 0.91, "take_half": 0.08,
                                                                             "skip": 0.01}, "confidence": 0.9},
        "confidence": {"type": "score", "score": 3.1,
                       "legend": {"0": "Very low", "1": "Low", "2": "Moderate", "3": "High", "4": "Very high"},
                       "probabilities": {"0": 0, "1": 0, "2": 0.1, "3": 0.7, "4": 0.2}, "confidence": 0.6},
        "trend_aligned": {"type": "noul", "noul": 0.88},
        "news_risk": {"type": "choice", "choice": "low", "probabilities": {"low": 0.8, "medium": 0.15,
                                                                            "high": 0.05}},
    },
    "usage": {"input_tokens": 800, "output_tokens": 70, "cost": 3.4e-05},
}


def recorded(**overrides):
    import copy

    data = copy.deepcopy(RECORDED)
    for path, value in overrides.items():
        q, field = path.split("__")
        data["answers"][q][field] = value
    return _parse(data, 0.0)


def test_parse_recorded_response():
    r = _parse(RECORDED, 0.0)
    assert r.served_model.startswith("typesafe/jev-1.14")
    assert r.answers["decision"].choice == "take"
    assert r.answers["confidence"].levels == 5
    assert r.answers["confidence"].score_fraction == pytest.approx(3.1 / 4)
    assert r.answers["trend_aligned"].noul == 0.88
    assert r.cost_usd == pytest.approx(3.4e-05)


CFG = ConfidenceCfg(skip_below=4, half_size_below=7)


def test_policy_full_size():
    v = apply_policy(recorded(), CFG)
    assert v.action == "full" and v.confidence10 == pytest.approx(7.8)


def test_policy_skip_when_jev_says_skip():
    assert apply_policy(recorded(decision__choice="skip"), CFG).action == "skip"


def test_policy_skip_when_confidence_low():
    v = apply_policy(recorded(confidence__score=1.2), CFG)  # 3.0 / 10
    assert v.action == "skip" and "confidence" in v.reason


def test_policy_half_when_mid_confidence_or_take_half_or_medium_news():
    assert apply_policy(recorded(confidence__score=2.4), CFG).action == "half"  # 6.0
    assert apply_policy(recorded(decision__choice="take_half"), CFG).action == "half"
    assert apply_policy(recorded(news_risk__choice="medium"), CFG).action == "half"


def test_policy_skip_on_high_news_risk_even_if_take():
    assert apply_policy(recorded(news_risk__choice="high"), CFG).action == "skip"


def test_questions_are_well_formed():
    assert set(QUESTIONS) == {"decision", "confidence", "trend_aligned", "news_risk", "chasing"}
    assert set(QUESTIONS["decision"]["criteria"]) == {"take_strong", "take", "take_half", "skip"}
    assert len(QUESTIONS["confidence"]["criteria"]) == 5
    with pytest.raises(ValueError):
        score("x", [str(i) for i in range(11)])


def test_retry_rules():
    req = httpx.Request("POST", "https://x")
    assert _retry_after(httpx.Response(429, request=req, headers={"Retry-After": "3"}), 1) == 3.0
    assert _retry_after(httpx.Response(503, request=req), 1) == 2.0
    assert _retry_after(httpx.Response(400, request=req), 1) is None
    assert _retry_after(httpx.Response(402, request=req, text='{"error":{"message":"no credits"}}'), 1) is None
    inflight = '{"error":{"metadata":{"limit_source":"openrouter_in_flight_budget"}}}'
    assert _retry_after(httpx.Response(402, request=req, text=inflight), 1) == 2.0


def test_client_raises_on_final_error(monkeypatch):
    client = JevClient("k", "typesafe/jev-1.14", max_attempts=2)
    monkeypatch.setattr(client._sync, "post", lambda *a, **k: httpx.Response(
        401, request=httpx.Request("POST", "https://x"), text="bad key"))
    with pytest.raises(JevError, match="401"):
        client.decide_sync({"a": 1}, QUESTIONS)
