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
            completion = await self.complete(
                messages, tools=tools, temperature=temperature
            )
            if completion.content:
                yield ("delta", completion.content)
            yield ("done", completion)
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
