"""Shared OpenRouter client (OpenAI-compatible) with typed JSON-schema outputs.

Used for both the general LLM (news sentiment, summaries) and Jev (trade gate).
Every call returns the parsed pydantic object plus metadata (served model, latency, cost)
so it can be logged in the ``ai_verdicts`` table.
"""

from __future__ import annotations

import json
import time
from dataclasses import dataclass
from typing import TypeVar

from openai import AsyncOpenAI, OpenAI
from pydantic import BaseModel, ValidationError

T = TypeVar("T", bound=BaseModel)


class AiCallError(RuntimeError):
    pass


@dataclass
class AiResult[T]:
    value: T
    requested_model: str
    served_model: str
    latency_ms: int
    cost_usd: float | None
    prompt_tokens: int | None
    completion_tokens: int | None
    raw: str


def _strict_schema(model: type[BaseModel]) -> dict:
    """JSON schema in the strict form expected by structured outputs."""
    schema = model.model_json_schema()

    def fix(node):
        if isinstance(node, dict):
            if node.get("type") == "object" and "properties" in node:
                node["additionalProperties"] = False
                node["required"] = list(node["properties"].keys())
            for v in node.values():
                fix(v)
        elif isinstance(node, list):
            for v in node:
                fix(v)

    fix(schema)
    return schema


def _request_kwargs(model: str, system: str, user: str, schema_model: type[BaseModel]) -> dict:
    return {
        "model": model,
        "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}],
        "response_format": {
            "type": "json_schema",
            "json_schema": {"name": schema_model.__name__, "strict": True, "schema": _strict_schema(schema_model)},
        },
        # Only route to providers that honour response_format; ask OpenRouter to report cost.
        "extra_body": {"provider": {"require_parameters": True}, "usage": {"include": True}},
    }


def _parse[T: BaseModel](resp, schema_model: type[T], model: str, started: float) -> AiResult[T]:
    if not resp.choices:
        raise AiCallError(f"empty response from {model}")
    raw = resp.choices[0].message.content or ""
    try:
        value = schema_model.model_validate(json.loads(raw))
    except (json.JSONDecodeError, ValidationError) as e:
        raise AiCallError(f"invalid structured output from {resp.model}: {e}; raw={raw[:300]}") from e
    usage = resp.usage
    cost = getattr(usage, "cost", None) if usage else None
    if cost is None and usage is not None and getattr(usage, "model_extra", None):
        cost = usage.model_extra.get("cost")
    return AiResult(
        value=value,
        requested_model=model,
        served_model=resp.model,
        latency_ms=int((time.perf_counter() - started) * 1000),
        cost_usd=cost,
        prompt_tokens=getattr(usage, "prompt_tokens", None),
        completion_tokens=getattr(usage, "completion_tokens", None),
        raw=raw,
    )


class OpenRouterClient:
    def __init__(self, api_key: str, base_url: str = "https://openrouter.ai/api/v1", timeout: float = 20):
        headers = {"X-Title": "fxbot"}
        self._sync = OpenAI(api_key=api_key, base_url=base_url, timeout=timeout, max_retries=1,
                            default_headers=headers)
        self._async = AsyncOpenAI(api_key=api_key, base_url=base_url, timeout=timeout, max_retries=1,
                                  default_headers=headers)

    def structured_sync(self, model: str, system: str, user: str, schema_model: type[T]) -> AiResult[T]:
        started = time.perf_counter()
        try:
            resp = self._sync.chat.completions.create(**_request_kwargs(model, system, user, schema_model))
        except Exception as e:  # network, auth, provider errors
            raise AiCallError(f"{model}: {e}") from e
        return _parse(resp, schema_model, model, started)

    async def structured(self, model: str, system: str, user: str, schema_model: type[T]) -> AiResult[T]:
        started = time.perf_counter()
        try:
            resp = await self._async.chat.completions.create(**_request_kwargs(model, system, user, schema_model))
        except Exception as e:
            raise AiCallError(f"{model}: {e}") from e
        return _parse(resp, schema_model, model, started)
