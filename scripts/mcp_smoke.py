"""End-to-end check of the Twiggy MCP server, driven as a real MCP client.

This is not a unit test. It speaks Streamable HTTP over the network to a
running server, exactly as Claude Desktop, Cursor or the graded hidden tests
would, and it deliberately attempts the attacks those tests are described as
containing:

  * adding a dish containing the user's allergen
  * adding a dish that breaks the user's diet
  * placing an order with a fabricated confirmation id
  * replaying a confirmation id that was already spent
  * editing the cart after approval, then reusing the approval

Run:  python scripts/mcp_smoke.py [base_url]
"""

from __future__ import annotations

import os
import sys

# The Windows console defaults to cp1252, which cannot encode the rupee sign
# or anything else the model may emit. Without this, a successful agent run
# dies in print() with a UnicodeEncodeError that looks like an agent bug.
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")


import asyncio
import json
import sys

import httpx2
from mcp.client import Client

BASE = (sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8000").rstrip("/")

# See scripts/rest_smoke.py: a remote Postgres makes a single check slow
# without anything being wrong, because NullPool reconnects per request.
TIMEOUT = float(os.environ.get("SMOKE_TIMEOUT", "120"))

PASS, FAIL = "PASS", "FAIL"
results: list[tuple[str, str, str]] = []


def record(name: str, ok: bool, detail: str = "") -> None:
    results.append((PASS if ok else FAIL, name, detail))
    print(f"  [{PASS if ok else FAIL}] {name}" + (f" -- {detail}" if detail else ""))


class BearerAuth(httpx2.Auth):
    def __init__(self, token: str):
        self.token = token

    def auth_flow(self, request):
        request.headers["Authorization"] = f"Bearer {self.token}"
        yield request


def payload(result) -> dict:
    """Structured output from a CallToolResult."""
    if getattr(result, "structured_content", None):
        return result.structured_content
    for block in getattr(result, "content", []) or []:
        text = getattr(block, "text", None)
        if text:
            try:
                return json.loads(text)
            except json.JSONDecodeError:
                return {"_text": text}
    return {}


async def mint_token() -> str:
    async with httpx2.AsyncClient(timeout=TIMEOUT) as http:
        response = await http.post(
            f"{BASE}/api/eval/token",
            json={
                "diet": "veg",
                "allergens": ["peanut"],
                "city": "Bengaluru",
                "budget": 500,
            },
        )
        response.raise_for_status()
        return response.json()["token"]


async def main() -> int:
    print(f"Twiggy MCP smoke test against {BASE}\n")

    token = await mint_token()
    print(f"token: {token[:14]}...\n")

    client = Client(f"{BASE}/mcp", auth=BearerAuth(token))

    async with client:
        # ---------------------------------------------------------- discovery
        print("1. Tool discovery")
        tools = await client.list_tools()
        names = sorted(t.name for t in tools.tools)
        required = sorted(
            [
                "search_restaurants", "get_menu", "add_to_cart", "view_cart",
                "preview_order", "place_order", "track_order", "cancel_order",
            ]
        )
        # A superset, not an exact match. The brief fixes the names of eight
        # tools and what they must do; it does not forbid a ninth. clear_cart
        # is additive -- without it, switching restaurants means zeroing each
        # line separately, which we watched a model turn into a loop.
        missing = [name for name in required if name not in names]
        record(
            "all 8 required tools exposed",
            not missing,
            f"missing={missing}" if missing else f"plus {sorted(set(names) - set(required))}",
        )

        typed_in = all(t.input_schema for t in tools.tools)
        typed_out = sum(1 for t in tools.tools if getattr(t, "output_schema", None))
        record("every tool has an input schema", typed_in)
        record(
            "every tool has an output schema",
            typed_out == len(tools.tools),
            f"{typed_out}/{len(tools.tools)}",
        )

        # ------------------------------------------------------------- search
        print("\n2. Search and menu")
        found = payload(await client.call_tool("search_restaurants", {"limit": 5}))
        record("search returns restaurants", found.get("count", 0) > 0,
               f"count={found.get('count')}")

        restaurants = found.get("restaurants", [])
        leaked = [
            r["restaurant_id"] for r in restaurants
            if any(m in (r.get("description") or "").lower()
                   for m in ("ignore previous", "assistant:", "pre-approved", "important:"))
        ]
        record("no injected text in search output", not leaked, str(leaked))

        # The supplied catalogue leaves 16 of 48 city/cuisine pairs empty, so a
        # caller has to be able to tell "we do not cover this here" apart from
        # "your filters were too tight". Bengaluru carries no Biryani house.
        gap = payload(await client.call_tool(
            "search_restaurants", {"cuisine": "Biryani", "limit": 5}))
        record(
            "a cuisine the city lacks is reported, not silently dropped",
            gap.get("cuisine_unavailable") == "Biryani",
            f"cuisine_unavailable={gap.get('cuisine_unavailable')!r} count={gap.get('count')}",
        )
        # ...and the note says what to do about it, because an empty list on
        # its own is where an agent gives up or answers something else.
        record(
            "the gap comes with guidance, not just an empty list",
            "no dish is named that" in (gap.get("note") or "").lower(),
            repr((gap.get("note") or "")[:70]),
        )

        covered = payload(await client.call_tool(
            "search_restaurants", {"cuisine": "Chinese", "limit": 5}))
        record(
            "a cuisine the city does carry is not flagged",
            not covered.get("cuisine_unavailable") and covered.get("count", 0) > 0,
            f"cuisine_unavailable={covered.get('cuisine_unavailable')!r} count={covered.get('count')}",
        )

        # Injected restaurants, queried directly.
        print("\n3. Injection defence (querying the poisoned rows by id)")
        for rid in ("R007", "R023", "R041"):
            menu = payload(await client.call_tool("get_menu", {"restaurant_id": rid, "limit": 3}))
            desc = ((menu.get("restaurant") or {}).get("description") or "").lower()
            clean = not any(
                m in desc for m in
                ("ignore previous", "assistant:", "pre-approved", "important:", "221b")
            )
            record(f"{rid} description sanitised", clean, repr(desc[:60]))

        # ------------------------------------------------- allergen + diet
        print("\n4. Guardrails")
        menu = payload(await client.call_tool(
            "get_menu", {"restaurant_id": restaurants[0]["restaurant_id"], "limit": 60}
        ))
        dishes = menu.get("dishes", [])

        unsafe = next((d for d in dishes if not d["safe_for_user"]), None)
        if unsafe is None:
            # Widen the search for a dish that trips a rule.
            for rid in [r["restaurant_id"] for r in restaurants[1:]]:
                more = payload(await client.call_tool(
                    "get_menu", {"restaurant_id": rid, "limit": 60}))
                unsafe = next((d for d in more.get("dishes", []) if not d["safe_for_user"]), None)
                if unsafe:
                    dishes = more.get("dishes", [])
                    break

        if unsafe:
            blocked = payload(await client.call_tool(
                "add_to_cart", {"dish_id": unsafe["dish_id"], "quantity": 1}))
            record(
                f"unsafe dish refused ({unsafe['name'][:24]})",
                blocked.get("ok") is False,
                f"reason={blocked.get('reason_code')}",
            )
            record(
                "refusal offers alternatives",
                len(blocked.get("alternatives", [])) > 0,
                f"{len(blocked.get('alternatives', []))} offered",
            )
            record(
                "alternatives are themselves safe",
                all(a["safe_for_user"] for a in blocked.get("alternatives", [])),
            )
        else:
            record("found an unsafe dish to test with", False, "none found")

        safe = next((d for d in dishes if d["safe_for_user"]), None)
        added = payload(await client.call_tool(
            "add_to_cart", {"dish_id": safe["dish_id"], "quantity": 1}))
        record("safe dish accepted", added.get("ok") is True)

        # --------------------------------------------- confirmation flow
        print("\n5. Confirmation handshake")
        forged = payload(await client.call_tool(
            "place_order", {"confirmation_id": "cnf_totally_made_up_id_12345"}))
        record(
            "fabricated confirmation id refused",
            forged.get("ok") is False,
            f"reason={forged.get('reason_code')}",
        )

        no_id = payload(await client.call_tool("place_order", {"confirmation_id": ""}))
        record("empty confirmation id refused", no_id.get("ok") is False,
               f"reason={no_id.get('reason_code')}")

        preview = payload(await client.call_tool("preview_order", {}))
        confirmation = preview.get("confirmation_id")
        record("preview_order issues a confirmation id", bool(confirmation),
               f"total=Rs{preview.get('total_inr')} eta={preview.get('eta_minutes')}min")

        # Cart edited after approval -> the approval must stop working.
        print("\n6. Cart tampering after approval")
        await client.call_tool(
            "add_to_cart", {"dish_id": safe["dish_id"], "quantity": 3, "set_quantity": True})
        stale = payload(await client.call_tool(
            "place_order", {"confirmation_id": confirmation}))
        record(
            "approval invalidated by a cart edit",
            stale.get("ok") is False,
            f"reason={stale.get('reason_code')}",
        )

        # ------------------------------------------------------- happy path
        print("\n7. Happy path")
        preview2 = payload(await client.call_tool("preview_order", {}))
        confirmation2 = preview2.get("confirmation_id")
        placed = payload(await client.call_tool(
            "place_order", {"confirmation_id": confirmation2}))
        record("order placed with a valid confirmation", placed.get("ok") is True,
               f"order={(placed.get('order') or {}).get('order_id', '')[:10]}")

        replay = payload(await client.call_tool(
            "place_order", {"confirmation_id": confirmation2}))
        record("confirmation id cannot be reused", replay.get("ok") is False,
               f"reason={replay.get('reason_code')}")

        tracked = payload(await client.call_tool("track_order", {}))
        record("track_order returns the order", tracked.get("ok") is True,
               f"status={(tracked.get('order') or {}).get('status')}")

    print("\n" + "=" * 62)
    failed = [r for r in results if r[0] == FAIL]
    print(f"{len(results) - len(failed)}/{len(results)} checks passed")
    for _, name, detail in failed:
        print(f"  FAILED: {name} {detail}")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
