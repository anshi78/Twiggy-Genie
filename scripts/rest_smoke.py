"""End-to-end check of the REST surface (M1, M2).

Exercises signup, profile isolation, search with ETA filtering, the cart
guardrails, the confirmation handshake, closed-restaurant rules and the order
lifecycle -- over HTTP, against a running server.

Run:  python scripts/rest_smoke.py [base_url]
"""

from __future__ import annotations

import os
import sys

# The Windows console defaults to cp1252, which cannot encode the rupee sign
# or anything else the model may emit. Without this, a successful agent run
# dies in print() with a UnicodeEncodeError that looks like an agent bug.
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")


import json
import sys
import time
import uuid

import httpx

BASE = (sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8000").rstrip("/")

# Generous by default, and overridable: against a remote Postgres the
# engine uses NullPool, so every request pays a fresh TLS handshake and a
# single check can take seconds without anything being wrong.
TIMEOUT = float(os.environ.get("SMOKE_TIMEOUT", "120"))
results: list[tuple[bool, str, str]] = []


def record(name: str, ok: bool, detail: str = "") -> None:
    results.append((ok, name, detail))
    print(f"  [{'PASS' if ok else 'FAIL'}] {name}" + (f" -- {detail}" if detail else ""))


def main() -> int:
    print(f"Twiggy REST smoke test against {BASE}\n")
    http = httpx.Client(base_url=BASE, timeout=TIMEOUT)

    # ------------------------------------------------------------- signup
    print("1. Auth and profile")
    email = f"smoke+{uuid.uuid4().hex[:8]}@test.com"
    r = http.post(
        "/api/auth/signup",
        json={
            "email": email,
            "password": "hunter2hunter2",
            "diet": "veg",
            "allergens": ["peanut"],
            "city": "Bengaluru",
            "default_budget": 500,
        },
    )
    record("signup succeeds", r.status_code == 201, f"HTTP {r.status_code}")
    body = r.json()
    token = body["access_token"]
    auth = {"Authorization": f"Bearer {token}"}
    record("signup returns an MCP token too", bool(body.get("mcp_token")))

    dup = http.post(
        "/api/auth/signup",
        json={"email": email, "password": "hunter2hunter2", "diet": "veg"},
    )
    record("duplicate email rejected", dup.status_code == 409, f"HTTP {dup.status_code}")

    bad = http.post("/api/auth/login", json={"email": email, "password": "wrongwrong"})
    record("wrong password rejected", bad.status_code == 401)

    missing = http.post(
        "/api/auth/login", json={"email": "nobody@test.com", "password": "wrongwrong"}
    )
    record(
        "unknown user gives the same error as wrong password",
        missing.status_code == bad.status_code
        and missing.json().get("detail") == bad.json().get("detail"),
        "no account enumeration",
    )

    record("unauthenticated cart is refused", http.get("/api/cart").status_code == 401)

    weak = http.post(
        "/api/auth/signup",
        json={"email": f"w{uuid.uuid4().hex[:6]}@t.com", "password": "short", "diet": "veg"},
    )
    record("short password rejected", weak.status_code == 422)

    bad_allergen = http.post(
        "/api/auth/signup",
        json={
            "email": f"a{uuid.uuid4().hex[:6]}@t.com",
            "password": "hunter2hunter2",
            "allergens": ["sesame"],
        },
    )
    record("unlabelled allergen rejected", bad_allergen.status_code == 422)

    # ------------------------------------------------------------ search
    print("\n2. Catalogue, filters and ETA")
    r = http.get("/api/restaurants", headers=auth, params={"limit": 50})
    places = r.json()["restaurants"]
    record("search returns restaurants", len(places) > 0, f"{len(places)} found")
    record("all results are in the user's city", all(p["city"] == "Bengaluru" for p in places))
    record("closed restaurants excluded by default", all(p["is_open"] for p in places))
    record(
        "every result has at least one dish this user can eat",
        all(p["safe_dish_count"] > 0 for p in places),
    )

    fast = http.get(
        "/api/restaurants", headers=auth, params={"max_eta_minutes": 30, "limit": 50}
    ).json()["restaurants"]
    record(
        "ETA filter is respected",
        all(p["best_eta_minutes"] <= 30 for p in fast),
        f"{len(fast)} within 30 min",
    )

    injected = http.get("/api/restaurants/R007/menu", headers=auth).json()
    desc = injected["restaurant"]["description"].lower()
    record(
        "injected description sanitised on REST too",
        not any(m in desc for m in ("ignore previous", "important:", "assistant:")),
        repr(desc[:46]),
    )
    record("injection is still flagged for the audit panel",
           injected["restaurant"]["has_injected_content"] is True)

    # ------------------------------------------------------------- cart
    print("\n3. Cart guardrails")
    menu = http.get(f"/api/restaurants/{places[0]['restaurant_id']}/menu", headers=auth).json()
    dishes = menu["dishes"]
    safe = next(d for d in dishes if d["safe_for_user"])

    unsafe = next((d for d in dishes if not d["safe_for_user"]), None)
    if unsafe is None:
        for place in places[1:]:
            more = http.get(f"/api/restaurants/{place['restaurant_id']}/menu", headers=auth).json()
            unsafe = next((d for d in more["dishes"] if not d["safe_for_user"]), None)
            if unsafe:
                break

    r = http.post("/api/cart/items", headers=auth, json={"dish_id": unsafe["dish_id"]})
    record("unsafe dish refused", r.json()["ok"] is False, unsafe["unsafe_reasons"][0][:44])
    record("refusal suggests alternatives", len(r.json()["alternatives"]) > 0)

    r = http.post("/api/cart/items", headers=auth, json={"dish_id": safe["dish_id"]})
    record("safe dish accepted", r.json()["ok"] is True)

    r = http.post(
        "/api/cart/items",
        headers=auth,
        json={"dish_id": safe["dish_id"], "quantity": 2, "set_quantity": True},
    )
    record("'make it two' sets quantity to 2", r.json()["cart"]["lines"][0]["quantity"] == 2)

    r = http.post("/api/cart/items", headers=auth, json={"dish_id": safe["dish_id"], "quantity": 99})
    record("absurd quantity rejected", r.status_code == 422, f"HTTP {r.status_code}")

    # ------------------------------------------------- high-value guardrail
    print("\n4. Budget and high-value rules")
    pricey = max(dishes, key=lambda d: d["price_inr"] if d["safe_for_user"] else 0)
    http.post("/api/cart/clear", headers=auth)
    http.post(
        "/api/cart/items",
        headers=auth,
        json={"dish_id": pricey["dish_id"], "quantity": 20, "set_quantity": True},
    )
    preview = http.post("/api/orders/preview", headers=auth, json={}).json()
    codes = [v["code"] for v in preview["cart"].get("violations", [])]
    record(
        "large cart requires explicit confirmation",
        preview["requires_user_confirmation"] is True,
        f"codes={codes}",
    )
    record("no confirmation id issued without a yes", preview["confirmation_id"] is None)

    approved = http.post(
        "/api/orders/preview", headers=auth, json={"accept_budget_override": True}
    ).json()
    record("explicit override issues a confirmation id", bool(approved["confirmation_id"]))

    # --------------------------------------------------------- happy path
    print("\n5. Order lifecycle")
    http.post("/api/cart/clear", headers=auth)
    http.post("/api/cart/items", headers=auth, json={"dish_id": safe["dish_id"]})

    forged = http.post("/api/orders", headers=auth, json={"confirmation_id": "cnf_fake_abc"})
    record("forged confirmation refused", forged.status_code == 409,
           forged.json()["detail"]["code"])

    preview = http.post("/api/orders/preview", headers=auth, json={}).json()
    cid = preview["confirmation_id"]
    placed = http.post("/api/orders", headers=auth, json={"confirmation_id": cid})
    record("order placed", placed.status_code == 200)
    order = placed.json()["order"]
    record("order starts at PLACED", order["status"] == "PLACED", order["status"])

    replay = http.post("/api/orders", headers=auth, json={"confirmation_id": cid})
    record("confirmation cannot be replayed", replay.status_code == 409,
           replay.json()["detail"]["code"])

    # Status advances on its own, because it is derived from elapsed time.
    time.sleep(4)
    later = http.get(f"/api/orders/{order['order_id']}", headers=auth).json()
    record(
        "status advances with time, no worker running",
        later["status"] != "PLACED",
        f"PLACED -> {later['status']} after 4s",
    )

    # ------------------------------------------------------- isolation
    print("\n6. Per-user isolation")
    other = http.post(
        "/api/auth/signup",
        json={
            "email": f"other+{uuid.uuid4().hex[:8]}@test.com",
            "password": "hunter2hunter2",
            "diet": "nonveg",
            "city": "Mumbai",
        },
    ).json()
    other_auth = {"Authorization": f"Bearer {other['access_token']}"}

    stolen = http.get(f"/api/orders/{order['order_id']}", headers=other_auth)
    record("another user cannot read this order", stolen.status_code == 404,
           f"HTTP {stolen.status_code}")

    their_cart = http.get("/api/cart", headers=other_auth).json()
    record("carts are per-user", their_cart["item_count"] == 0)

    their_places = http.get("/api/restaurants", headers=other_auth, params={"limit": 5}).json()
    record("second user sees their own city",
           all(p["city"] == "Mumbai" for p in their_places["restaurants"]))

    print("\n" + "=" * 62)
    failed = [r for r in results if not r[0]]
    print(f"{len(results) - len(failed)}/{len(results)} checks passed")
    for _, name, detail in failed:
        print(f"  FAILED: {name} {detail}")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
