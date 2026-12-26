"""Prove the chat endpoint really streams, wherever it is running.

A buffered stream is the worst kind of deployment regression: nothing errors,
the reply is correct, every test passes, and the only symptom is that the user
stares at a blank panel for thirty seconds and then sees the whole answer
appear at once. Platforms differ in whether they forward a response body as it
is produced, so this is a property of the deployment, not of the code, and the
only honest way to know is to measure it against the live URL.

The measurement: record when each server-sent event arrives, relative to the
request. If the platform is streaming, the first event lands long before the
last. If it is buffering, every event lands at the same instant, at the end.

Run:
    python scripts/stream_smoke.py                      # local, port 8000
    python scripts/stream_smoke.py https://your.app     # the deployed one
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
import time

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

import httpx

BASE = (sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8000").rstrip("/")
TIMEOUT = float(os.environ.get("SMOKE_TIMEOUT", "180"))

#: A deployed URL must advertise itself correctly; a dev server need not.
LOOPBACK = any(h in BASE for h in ("127.0.0.1", "localhost", "[::1]"))

#: Chosen to require tool use: it cannot be answered without a search, so a
#: run that produces no tool_call event has told us something real.
MESSAGE = "I'm hungry. What vegetarian places are near me?"

PROFILE = {
    "diet": "veg",
    "allergens": ["peanut"],
    "city": "Bengaluru",
    "budget": 500,
}

PASS, FAIL = "[PASS]", "[FAIL]"
failures: list[str] = []


def check(ok: bool, label: str, detail: str = "") -> None:
    print(f"  {PASS if ok else FAIL} {label}{' -- ' + detail if detail else ''}")
    if not ok:
        failures.append(label)


async def main() -> int:
    print(f"Twiggy streaming smoke test against {BASE}\n")

    async with httpx.AsyncClient(timeout=TIMEOUT) as http:
        print("1. A fresh evaluation user")
        response = await http.post(f"{BASE}/api/eval/token", json=PROFILE)
        if response.status_code != 200:
            print(f"  {FAIL} POST /api/eval/token -- HTTP {response.status_code}")
            print(f"        {response.text[:300]}")
            return 1
        payload = response.json()
        token = payload.get("token", "")
        check(bool(token), "a token was issued", f"{len(token)} chars")
        advertised = payload.get("mcp_endpoint", "(missing)")
        if LOOPBACK:
            # Locally PUBLIC_BASE_URL is whatever .env says, which need not be
            # the port this run happens to use. Report it, but do not fail:
            # the check exists to catch a *deployment* pointing somewhere else.
            print(f"  [note] mcp_endpoint advertised as {advertised}")
        else:
            check(
                advertised.startswith(BASE),
                "mcp_endpoint points at this deployment",
                advertised,
            )

        print("\n2. Streaming a turn")
        events: list[tuple[float, str]] = []
        started = time.perf_counter()
        body = {"message": MESSAGE, "history": []}
        headers = {"Authorization": f"Bearer {token}"}

        try:
            async with http.stream(
                "POST", f"{BASE}/api/chat/stream", json=body, headers=headers
            ) as stream:
                if stream.status_code != 200:
                    text = (await stream.aread()).decode("utf-8", "replace")
                    print(f"  {FAIL} HTTP {stream.status_code} -- {text[:300]}")
                    return 1
                check(
                    stream.headers.get("content-type", "").startswith(
                        "text/event-stream"
                    ),
                    "served as text/event-stream",
                    stream.headers.get("content-type", "(none)"),
                )
                async for line in stream.aiter_lines():
                    if line.startswith("event: "):
                        events.append((time.perf_counter() - started, line[7:].strip()))
        except httpx.ReadTimeout:
            print(f"  {FAIL} the stream never completed within {TIMEOUT:.0f}s")
            return 1

        total = time.perf_counter() - started

    if not events:
        print(f"  {FAIL} no events arrived at all")
        return 1

    first, last = events[0][0], events[-1][0]
    kinds = [kind for _, kind in events]

    print(f"\n  {len(events)} events over {total:.1f}s")
    print(f"  first at {first:.2f}s, last at {last:.2f}s")

    print("\n3. Was it actually streamed?")
    # Buffering shows up as every event landing together at the very end. Real
    # streaming puts the first event far earlier than the last.
    spread = last - first
    check(
        first < total * 0.7,
        "the first event arrived well before the response ended",
        f"{first:.2f}s of {total:.1f}s",
    )
    check(
        spread > 0.3,
        "events were spread over time, not delivered in one batch",
        f"spread {spread:.2f}s",
    )

    print("\n4. The tool trace is visible to the client")
    check("tool_call" in kinds, "a tool call was announced", f"{kinds.count('tool_call')} seen")
    check("tool_result" in kinds, "its result was announced")
    check("text_delta" in kinds, "the reply arrived as deltas", f"{kinds.count('text_delta')} deltas")
    check(kinds[-1] == "done", "the stream closed cleanly", f"last event '{kinds[-1]}'")
    check("error" not in kinds, "no error event")

    print("\n" + "=" * 62)
    if failures:
        print(f"{len(failures)} check(s) failed:")
        for name in failures:
            print(f"  - {name}")
        return 1
    print(f"all checks passed -- {len(events)} events, first byte at {first:.2f}s")
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
