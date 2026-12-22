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

import asyncio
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


def _decode_arguments(raw):
    """Parse a tool call's arguments, tolerating a model that emits bad JSON.

    A malformed call is handed on as ``__malformed__`` rather than raised, so
    the agent loop can report it back to the model as a tool error and let it
    correct itself. Crashing the turn teaches it nothing.
    """
    if isinstance(raw, dict):
        return raw
    try:
        parsed = json.loads(raw or "{}")
    except json.JSONDecodeError:
        return {"__malformed__": raw or ""}
    return parsed if isinstance(parsed, dict) else {}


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
        """The whole reply at once, for callers that do not want the stream.

        Deliberately a thin collector over `stream_completion` rather than a
        second request path. It used to be its own implementation -- its own
        retry loop, its own response parsing -- and once the agent switched to
        streaming, nothing exercised it. Two paths that are never compared
        drift, and the one nobody runs is the one that breaks quietly.
        """
        completion: Completion | None = None
        async for kind, value in self.stream_completion(
            messages,
            tools=tools,
            temperature=temperature,
            max_retries=max_retries,
        ):
            if kind == "done":
                completion = value
        if completion is None:
            raise LLMError(f"{self.provider} returned no response.")
        return completion

    async def stream_completion(
        self,
        messages: list[dict],
        *,
        tools: list[dict] | None = None,
        temperature: float | None = None,
        max_retries: int = 5,
    ):
        """Yield ``("delta", text)`` as the reply arrives, then ``("done", Completion)``.

        Text appearing word by word is not decoration. A turn here can take
        thirty seconds or more -- the model searches, adds to a cart, previews
        an order -- and a user staring at a spinner for that long cannot tell a
        working agent from a hung one. Streaming is the difference between
        "slow" and "broken".

        Tool calls are not streamed to the caller the same way: a half-parsed
        function call is not something to act on. They are accumulated from the
        deltas and handed over complete, which is the only safe reading of a
        partial tool call.

        Retries cover the initial response only. Once bytes have reached the
        caller, replaying the request would emit the opening of the reply
        twice, so a mid-stream failure is reported rather than retried.
        """
        if self.provider == "echo":
            # Deterministic stub: lets the UI, the routing and the tool
            # plumbing run with no key and no network.
            text = "(echo provider: set GROQ_API_KEY to enable the real agent)"
            yield ("delta", text)
            yield ("done", Completion(content=text, usage=Usage(calls=1)))
            return

        if not self.configured:
            raise LLMError(
                f"{self.provider.upper()}_API_KEY is not set. Copy .env.example to "
                ".env and add it."
            )

        payload = {
            "model": self.model,
            "messages": messages,
            "temperature": (
                settings.llm_temperature if temperature is None else temperature
            ),
            "stream": True,
            # Groq omits usage from a streamed response unless asked, and a turn
            # with no token count cannot be costed in the eval report.
            "stream_options": {"include_usage": True},
        }
        if tools:
            payload["tools"] = tools
            payload["tool_choice"] = "auto"

        started = time.perf_counter()
        last_error: Exception | None = None

        async with httpx.AsyncClient(timeout=120) as http:
            for attempt in range(max_retries):
                request = http.build_request(
                    "POST",
                    self.endpoint,
                    headers={
                        "Authorization": f"Bearer {self.api_key}",
                        "Content-Type": "application/json",
                    },
                    json=payload,
                )
                try:
                    response = await http.send(request, stream=True)
                except httpx.HTTPError as exc:
                    last_error = exc
                    continue

                retryable = response.status_code in (413, 429) or (
                    response.status_code >= 500
                )
                if response.status_code == 400 and attempt < max_retries - 1:
                    # Groq validates tool-call syntax server-side; an
                    # unparseable generation is a sampling accident, not a bad
                    # request, and the same payload usually succeeds next draw.
                    retryable = b"output_parse_failed" in await response.aread()

                if retryable:
                    retry_after = response.headers.get("retry-after")
                    await response.aclose()
                    last_error = LLMError(f"HTTP {response.status_code}")
                    try:
                        delay = float(retry_after) if retry_after else 0.0
                    except ValueError:
                        delay = 0.0
                    if delay <= 0:
                        delay = 2.0 * (2**attempt)
                    await asyncio.sleep(min(delay, 45))
                    continue

                if response.status_code >= 400:
                    body = await response.aread()
                    await response.aclose()
                    raise LLMError(
                        f"{self.provider} returned HTTP {response.status_code}: "
                        f"{body.decode('utf-8', 'replace')[:300]}"
                    )

                try:
                    async for item in self._consume_stream(response, started):
                        yield item
                finally:
                    await response.aclose()
                return

        raise LLMError(
            f"{self.provider} unreachable after {max_retries} attempts: {last_error}. "
            "If this is a rate limit, slow the harness down (--pace) or switch to a "
            "smaller model with GROQ_MODEL."
        )

    async def _consume_stream(self, response, started: float):
        """Turn an SSE body into text deltas and one final Completion."""
        content_parts: list[str] = []
        # Keyed by the index the provider assigns: a model may emit two tool
        # calls at once and their fragments arrive interleaved.
        partial: dict[int, dict] = {}
        finish_reason = "stop"
        raw_usage: dict = {}

        async for line in response.aiter_lines():
            if not line.startswith("data:"):
                continue
            data = line[5:].strip()
            if not data or data == "[DONE]":
                continue
            try:
                chunk = json.loads(data)
            except json.JSONDecodeError:
                continue

            if chunk.get("usage"):
                raw_usage = chunk["usage"]

            for choice in chunk.get("choices") or []:
                if choice.get("finish_reason"):
                    finish_reason = choice["finish_reason"]
                delta = choice.get("delta") or {}

                text = delta.get("content")
                if text:
                    content_parts.append(text)
                    yield ("delta", text)

                for raw in delta.get("tool_calls") or []:
                    index = int(raw.get("index") or 0)
                    slot = partial.setdefault(
                        index, {"id": "", "name": "", "arguments": ""}
                    )
                    if raw.get("id"):
                        slot["id"] = raw["id"]
                    function = raw.get("function") or {}
                    if function.get("name"):
                        slot["name"] = function["name"]
                    if function.get("arguments"):
                        slot["arguments"] += function["arguments"]

        usage = Usage(
            prompt_tokens=int(raw_usage.get("prompt_tokens") or 0),
            completion_tokens=int(raw_usage.get("completion_tokens") or 0),
            calls=1,
            latency_ms=int((time.perf_counter() - started) * 1000),
        )

        tool_calls = [
            ToolCall(
                id=slot["id"] or f"call_{index}",
                name=slot["name"],
                arguments=_decode_arguments(slot["arguments"]),
            )
            for index, slot in sorted(partial.items())
            if slot["name"]
        ]

        yield (
            "done",
            Completion(
                content="".join(content_parts),
                tool_calls=tool_calls,
                finish_reason=finish_reason,
                usage=usage,
            ),
        )
