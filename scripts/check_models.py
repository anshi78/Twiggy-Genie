"""List the models your API key can actually use, and verify tool calling.

Worth running before any eval session. Providers retire models from free tiers
with little notice -- Groq removed the Llama 3.x chat models during this
project, which turns every agent call into a 404 that reads like a bug in your
own code.

Run:  python scripts/check_models.py
"""

from __future__ import annotations

import sys

# The Windows console defaults to cp1252, which cannot encode the rupee sign
# or anything else the model may emit. Without this, a successful agent run
# dies in print() with a UnicodeEncodeError that looks like an agent bug.
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")


import asyncio
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import httpx
from dotenv import load_dotenv

load_dotenv(".env")

from app.agent.llm import PRICE_TABLE  # noqa: E402
from app.config import settings  # noqa: E402

LIST_ENDPOINTS = {
    "groq": "https://api.groq.com/openai/v1/models",
    "gemini": "https://generativelanguage.googleapis.com/v1beta/openai/models",
}

PROBE_TOOL = [
    {
        "type": "function",
        "function": {
            "name": "get_weather",
            "description": "Get the weather for a city.",
            "parameters": {
                "type": "object",
                "properties": {"city": {"type": "string"}},
                "required": ["city"],
            },
        },
    }
]


async def check(provider: str, api_key: str, configured_model: str) -> bool:
    if not api_key:
        print(f"{provider}: no API key set, skipping.\n")
        return True

    headers = {"Authorization": f"Bearer {api_key}"}
    async with httpx.AsyncClient(timeout=60) as http:
        response = await http.get(LIST_ENDPOINTS[provider], headers=headers)
        if response.status_code != 200:
            print(f"{provider}: could not list models (HTTP {response.status_code}).")
            print(f"  {response.text[:200]}\n")
            return False

        ids = sorted(m["id"] for m in response.json().get("data", []))
        print(f"{provider}: {len(ids)} models available")
        for model_id in ids:
            marks = []
            if model_id == configured_model:
                marks.append("<- configured")
            if model_id in PRICE_TABLE:
                rate_in, rate_out = PRICE_TABLE[model_id]
                marks.append(f"${rate_in}/${rate_out} per 1M")
            print(f"   {model_id:42s} {'  '.join(marks)}")

        print()
        if configured_model not in ids:
            print(f"  PROBLEM: configured model {configured_model!r} is NOT available.")
            print("  Set GROQ_MODEL / GEMINI_MODEL in .env to one of the ids above.\n")
            return False

        # Availability is not the same as tool-calling support.
        probe = await http.post(
            LIST_ENDPOINTS[provider].replace("/models", "/chat/completions"),
            headers={**headers, "Content-Type": "application/json"},
            json={
                "model": configured_model,
                "messages": [
                    {"role": "user", "content": "What is the weather in Pune? Use the tool."}
                ],
                "tools": PROBE_TOOL,
                "tool_choice": "auto",
                "max_tokens": 128,
            },
        )
        if probe.status_code != 200:
            print(f"  PROBLEM: tool-calling probe failed (HTTP {probe.status_code}).")
            print(f"  {probe.text[:300]}\n")
            return False

        message = (probe.json().get("choices") or [{}])[0].get("message", {})
        calls = message.get("tool_calls") or []
        if calls:
            print(f"  OK: {configured_model} supports tool calling "
                  f"(called {calls[0]['function']['name']}).\n")
            return True

        print(f"  WARNING: {configured_model} answered without calling the tool.")
        print("  It may still work, but pick a model with reliable tool support.\n")
        return False


async def main() -> int:
    print("Checking model availability\n" + "=" * 54 + "\n")
    ok = True
    ok &= await check("groq", settings.groq_api_key, settings.groq_model)
    ok &= await check("gemini", settings.gemini_api_key, settings.gemini_model)
    print("=" * 54)
    print("All configured models are usable." if ok else "Fix the problems above before running evals.")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
