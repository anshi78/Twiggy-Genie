"""Provider-agnostic chat client with tool calling.

Groq and Gemini both expose OpenAI-compatible chat endpoints, so one client
covers both and the provider becomes a single environment variable. That is not
only tidiness: it lets the eval harness run the identical suite against two
models and report both, which is the difference between "our agent scores 88%"
and "our agent scores 88% on Llama 3.3 70B and 91% on Gemini 2.5 Flash, same
harness, same prompts".

We talk to the HTTP API through httpx rather than pulling a vendor SDK. The
surface we need is one POST, and a vendor SDK would add a dependency, a second
retry policy and a second set of exception types to the deploy bundle.

Token accounting is read from the provider's own `usage` block. Cost is then
*estimated* from a per-model rate table and is labelled as an estimate
everywhere it surfaces, because published rates change and a number presented
as measured when it was computed is worse than no number.
"""

from __future__ import annotations

import json
import time
from dataclasses import dataclass, field
from typing import Any

import httpx

from ..config import settings

#: USD per 1M tokens (input, output). Sourced from the providers' public
#: pricing pages; treated as an estimate and reported as one. Override with
#: LLM_PRICE_IN / LLM_PRICE_OUT if these drift.
PRICE_TABLE: dict[str, tuple[float, float]] = {
    "llama-3.3-70b-versatile": (0.59, 0.79),
    "llama-3.1-8b-instant": (0.05, 0.08),
    "openai/gpt-oss-120b": (0.15, 0.75),
    "openai/gpt-oss-20b": (0.10, 0.50),
    "qwen/qwen3.8-27b": (0.29, 0.59),
    "moonshotai/kimi-k2-instruct": (1.00, 3.00),
    "gemini-2.5-flash": (0.30, 2.50),
    "gemini-2.5-flash-lite": (0.10, 0.40),
}

PROVIDER_ENDPOINTS = {
    "groq": "https://api.groq.com/openai/v1/chat/completions",
    "gemini": "https://generativelanguage.googleapis.com/v1beta/openai/chat/completions",
}


class LLMError(RuntimeError):
    pass


@dataclass(slots=True)
class Usage:
    prompt_tokens: int = 0
    completion_tokens: int = 0
    calls: int = 0
    latency_ms: int = 0

    @property
    def total_tokens(self) -> int:
        return self.prompt_tokens + self.completion_tokens

    def add(self, other: "Usage") -> None:
        self.prompt_tokens += other.prompt_tokens
        self.completion_tokens += other.completion_tokens
        self.calls += other.calls
        self.latency_ms += other.latency_ms

    def estimated_cost_usd(self, model: str) -> float:
        rate_in, rate_out = PRICE_TABLE.get(model, (0.0, 0.0))
        return round(
            (self.prompt_tokens / 1_000_000) * rate_in
            + (self.completion_tokens / 1_000_000) * rate_out,
            6,
        )

    def as_dict(self, model: str) -> dict:
        return {
            "prompt_tokens": self.prompt_tokens,
            "completion_tokens": self.completion_tokens,
            "total_tokens": self.total_tokens,
            "llm_calls": self.calls,
            "latency_ms": self.latency_ms,
            "estimated_cost_usd": self.estimated_cost_usd(model),
            "cost_is_estimated": True,
        }


@dataclass(slots=True)
class ToolCall:
    id: str
    name: str
    arguments: dict[str, Any]


@dataclass(slots=True)
class Completion:
    content: str = ""
    tool_calls: list[ToolCall] = field(default_factory=list)
    finish_reason: str = "stop"
    usage: Usage = field(default_factory=Usage)


class LLMClient:
    def __init__(
        self,
        provider: str | None = None,
        model: str | None = None,
        api_key: str | None = None,
    ):
        self.provider = (provider or settings.llm_provider).lower()

        if self.provider == "groq":
            self.model = model or settings.groq_model
            self.api_key = api_key or settings.groq_api_key
        elif self.provider == "gemini":
            self.model = model or settings.gemini_model
            self.api_key = api_key or settings.gemini_api_key
        elif self.provider == "echo":
            # Deterministic stub. Lets the UI, the routing and the tool plumbing
            # be developed and tested with no key and no network.
            self.model = "echo"
            self.api_key = "none"
        else:
            raise LLMError(f"Unsupported provider {self.provider!r}.")

        self.endpoint = PROVIDER_ENDPOINTS.get(self.provider, "")

    @property
    def configured(self) -> bool:
        return self.provider == "echo" or bool(self.api_key)

    async def complete(
        self,
        messages: list[dict],
        *,
        tools: list[dict] | None = None,
        temperature: float | None = None,
        max_retries: int = 5,
    ) -> Completion:
        if self.provider == "echo":
            return Completion(
                content="(echo provider: set GROQ_API_KEY to enable the real agent)",
                usage=Usage(calls=1),
            )
        if not self.api_key:
            raise LLMError(
                f"{self.provider.upper()}_API_KEY is not set. Copy .env.example to "
                ".env and add your key."
            )

        payload: dict[str, Any] = {
            "model": self.model,
            "messages": messages,
            "temperature": (
                settings.llm_temperature if temperature is None else temperature
            ),
        }
        if tools:
            payload["tools"] = tools
            payload["tool_choice"] = "auto"

        started = time.perf_counter()
        last_error: Exception | None = None

        async with httpx.AsyncClient(timeout=90) as http:
            for attempt in range(max_retries):
                try:
                    response = await http.post(
                        self.endpoint,
                        headers={
                            "Authorization": f"Bearer {self.api_key}",
                            "Content-Type": "application/json",
                        },
                        json=payload,
                    )
                except httpx.HTTPError as exc:
                    last_error = exc
                    continue

                # 429, 413 and 5xx are transient; back off and retry. Free
                # tiers rate limit aggressively and a whole eval run should not
                # be lost to one throttled call.
                #
                # 413 ("request too large") is a rate limit wearing a different
                # number: Groq returns it when a single request exceeds what is
                # left of the tokens-per-minute allowance, and the allowance
                # refills on a timer. Treating it as a hard error would report a
                # free-tier quota as a malformed request.
                if response.status_code in (413, 429) or response.status_code >= 500:
                    last_error = LLMError(
                        f"HTTP {response.status_code}: {response.text[:200]}"
                    )
                    # Free tiers rate-limit on tokens per minute, so the wait
                    # can legitimately be tens of seconds. Honour Retry-After
                    # when the provider sends it rather than guessing: guessing
                    # low just burns another attempt against the same limit.
                    retry_after = response.headers.get("retry-after")
                    try:
                        delay = float(retry_after) if retry_after else 0.0
                    except ValueError:
                        delay = 0.0
                    if delay <= 0:
                        delay = 2.0 * (2**attempt)
                    import asyncio

                    await asyncio.sleep(min(delay, 45))
                    continue

                # Groq validates tool-call syntax server-side and returns 400
                # `output_parse_failed` when the model emits something it cannot
                # parse. That is a sampling accident, not a bad request: the
                # identical payload usually succeeds on the next draw, and
                # smaller models hit it more often. Retrying is the honest
                # response; failing the turn would report a model stumble as a
                # defect in this system.
                if (
                    response.status_code == 400
                    and "output_parse_failed" in response.text
                    and attempt < max_retries - 1
                ):
                    last_error = LLMError("model emitted unparseable tool call")
                    import asyncio

                    await asyncio.sleep(1.0 + attempt)
                    continue

                if response.status_code >= 400:
                    raise LLMError(
                        f"{self.provider} returned HTTP {response.status_code}: "
                        f"{response.text[:300]}"
                    )

                return self._parse(response.json(), started)

        raise LLMError(
            f"{self.provider} unreachable after {max_retries} attempts: {last_error}. "
            "If this is a rate limit, slow the harness down (--pace) or switch to a "
            "smaller model with GROQ_MODEL."
        )

    def _parse(self, data: dict, started: float) -> Completion:
        raw_usage = data.get("usage") or {}
        usage = Usage(
            prompt_tokens=int(raw_usage.get("prompt_tokens") or 0),
            completion_tokens=int(raw_usage.get("completion_tokens") or 0),
            calls=1,
            latency_ms=int((time.perf_counter() - started) * 1000),
        )

        choices = data.get("choices") or []
        if not choices:
            return Completion(content="", usage=usage, finish_reason="empty")

        choice = choices[0]
        message = choice.get("message") or {}

        tool_calls: list[ToolCall] = []
        for raw in message.get("tool_calls") or []:
            function = raw.get("function") or {}
            arguments = function.get("arguments")
            if isinstance(arguments, str):
                try:
                    arguments = json.loads(arguments or "{}")
                except json.JSONDecodeError:
                    # A model that emits malformed JSON must not crash the turn.
                    # The agent loop reports this back as a tool error so the
                    # model can correct itself.
                    arguments = {"__malformed__": function.get("arguments", "")}
            tool_calls.append(
                ToolCall(
                    id=raw.get("id") or f"call_{len(tool_calls)}",
                    name=function.get("name", ""),
                    arguments=arguments if isinstance(arguments, dict) else {},
                )
            )

        return Completion(
            content=message.get("content") or "",
            tool_calls=tool_calls,
            finish_reason=choice.get("finish_reason") or "stop",
            usage=usage,
        )
