"""The three surfaces must not shadow each other.

One ASGI app serves the UI at `/`, the REST API at `/api/*` and MCP at `/mcp`.
Mount order decides who answers, and getting it wrong fails silently: the
server starts, the UI loads, the tests pass, and only an external MCP client
discovers that the published endpoint returns 405.

That is exactly what happened. `Mount("/mcp", ...)` matches `/mcp/<something>`
but not a bare `/mcp`, which used to fall through to Starlette's trailing-slash
redirect. Mounting the built UI at `/` claimed that unmatched path first.

These tests pin the published contract rather than the implementation: the URL
in the brief must answer directly, on the method MCP actually uses.
"""

from __future__ import annotations

import httpx
import pytest
import pytest_asyncio

from app.db import create_schema
from app.main import app


@pytest_asyncio.fixture
async def client():
    """An in-process client.

    `ASGITransport` does not run the app's lifespan, so the schema is created
    explicitly here. That is the right trade: driving the real lifespan would
    also start the MCP session manager and seed 3,000 dishes for tests that
    need neither.
    """
    await create_schema()
    transport = httpx.ASGITransport(app=app)
    return httpx.AsyncClient(transport=transport, base_url="http://test")


@pytest.mark.asyncio
async def test_bare_mcp_path_reaches_the_mcp_server(client):
    """POST /mcp must be handled, not 405'd and not redirected.

    401 is the correct answer to an unauthenticated request and proves the
    MCP app saw it. A redirect would also "work" for clients that follow one
    on a POST, but not for those that drop the Authorization header across the
    hop -- so a 3xx is a failure here too.
    """
    async with client as http:
        response = await http.post("/mcp", json={}, headers={"Accept": "application/json"})

    assert response.status_code != 405, "the static UI mount is shadowing /mcp"
    assert response.status_code < 300 or response.status_code >= 400, (
        f"/mcp answered with a redirect ({response.status_code}); it must be served "
        "directly"
    )
    assert response.status_code == 401


@pytest.mark.asyncio
async def test_trailing_slash_form_also_works(client):
    async with client as http:
        response = await http.post("/mcp/", json={}, headers={"Accept": "application/json"})
    assert response.status_code == 401


@pytest.mark.asyncio
async def test_api_routes_are_not_shadowed(client):
    async with client as http:
        response = await http.get("/api/health")
    assert response.status_code == 200
    assert response.json()["status"] == "ok"


@pytest.mark.asyncio
async def test_eval_token_contract_is_reachable_and_mints_a_fresh_user(client):
    """The graded entry point. Two calls must not return the same token."""
    body = {"diet": "veg", "allergens": ["peanut"], "city": "Bengaluru", "budget": 500}
    async with client as http:
        first = await http.post("/api/eval/token", json=body)
        second = await http.post("/api/eval/token", json=body)

    assert first.status_code == 200, first.text
    assert first.json()["token"].startswith("twg_")
    assert first.json()["token"] != second.json()["token"]
    assert first.json()["user_id"] != second.json()["user_id"]


@pytest.mark.asyncio
async def test_eval_token_accepts_everyday_allergen_words(client):
    """A grader writing "nuts" must get a usable token, not a 422.

    The kernel fails closed on allergen tokens it cannot verify, so refusing a
    synonym would not merely be fussy -- it would hand back a profile that can
    never order anything.
    """
    async with client as http:
        response = await http.post(
            "/api/eval/token",
            json={"diet": "nonveg", "allergens": ["nuts", "milk"], "city": "Mumbai"},
        )
    assert response.status_code == 200, response.text
    assert set(response.json()["profile"]["allergens"]) == {"tree_nut", "dairy"}


@pytest.mark.asyncio
async def test_eval_token_still_refuses_an_allergen_it_cannot_verify(client):
    async with client as http:
        response = await http.post(
            "/api/eval/token",
            json={"diet": "veg", "allergens": ["msg"], "city": "Pune"},
        )
    assert response.status_code == 422
