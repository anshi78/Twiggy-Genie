"""The app has to work where the ASGI lifespan never runs.

Vercel's Python runtime does not reliably run it (vercel/vercel#11677), and
the failure mode is silent and total: no tables, no catalogue, and an MCP
session manager that was never started, so `/mcp` -- the one endpoint the
graded tests use -- fails for every caller.

Every test here drives the app through `ASGITransport`, which does **not**
send lifespan events, so it reproduces that environment exactly. Before this
existed, the only check of startup was running uvicorn, which always runs it.
"""

from __future__ import annotations

import asyncio

import httpx
import pytest
import pytest_asyncio


@pytest_asyncio.fixture
async def cold_app():
    """A freshly "cold-started" worker, with no lifespan ever run."""
    from app import main

    previous, main.startup = main.startup, main._Startup()

    yield main.app

    current = main.startup
    if current.task is not None:
        current.task.cancel()
        try:
            await current.task
        except BaseException:
            pass
    main.startup = previous


def _client(app):
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://cold"
    )


@pytest.mark.asyncio
async def test_the_database_is_ready_without_a_lifespan(cold_app):
    """The schema has to exist by the time the first request is answered."""
    async with _client(cold_app) as client:
        response = await client.post(
            "/api/eval/token",
            json={"diet": "veg", "allergens": [], "city": "Delhi", "budget": 500},
        )
    assert response.status_code == 200, response.text
    assert response.json()["token"].startswith("twg_")


@pytest.mark.asyncio
async def test_mcp_answers_rather_than_crashing_without_a_lifespan(cold_app):
    """401 means the manager ran and refused us. 500 means it never started."""
    async with _client(cold_app) as client:
        response = await client.post(
            "/mcp",
            json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
            headers={"Accept": "application/json, text/event-stream"},
        )
    assert response.status_code == 401, f"{response.status_code}: {response.text[:200]}"


@pytest.mark.asyncio
async def test_startup_runs_once_however_many_requests_arrive(cold_app):
    """Concurrent cold requests must not each seed the catalogue."""
    from app import main

    async with _client(cold_app) as client:
        await asyncio.gather(*(client.get("/api/health") for _ in range(8)))

    assert main.startup.task is not None
    assert main.startup.ready(asyncio.get_running_loop()) is True
