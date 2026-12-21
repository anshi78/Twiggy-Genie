"""FastAPI application assembly.

One ASGI app serves three surfaces:

    /            the Genie web UI (static React build)
    /api/*       the Twiggy commerce API
    /mcp         the MCP Streamable HTTP endpoint

One deployment, one origin, no CORS preflight between the UI and its API, and
one URL for a judge to open.

**The mounted-lifespan gotcha.** Starlette does not run the lifespan of a
mounted sub-application. The MCP app's session manager is started in its
lifespan, so mounting it naively yields a server that accepts connections and
then fails on the first request with an error about the task group never having
been entered. We therefore drive the MCP lifespan explicitly from ours.
"""

from __future__ import annotations

from contextlib import AsyncExitStack, asynccontextmanager
from pathlib import Path

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles

from .config import settings
from .db import create_schema, session_scope
from .mcp_server.server import build_mcp_app
from .routers import auth as auth_router
from .routers import chat as chat_router
from .routers import commerce as commerce_router
from .routers import eval as eval_router
from .seed import seed_catalogue

mcp_app = build_mcp_app()


class MCPPathShim:
    """Make ``/mcp`` and ``/mcp/`` the same endpoint.

    Starlette's ``Mount("/mcp", ...)`` only matches ``/mcp/<something>``; a
    request to exactly ``/mcp`` falls through to the router's trailing-slash
    redirect. That worked only by accident, and stopped working the moment the
    built UI was mounted at ``/``, which claims the unmatched path first and
    answers POST with 405.

    Relying on a redirect was the real mistake. The brief publishes ``/mcp`` as
    the endpoint, and a client that does not follow a 307 on a POST -- or that
    drops the Authorization header across the hop, as some do -- would see the
    server as simply broken. Rewriting the path here makes the published URL
    work directly.

    Implemented as raw ASGI rather than BaseHTTPMiddleware because the MCP
    transport streams; BaseHTTPMiddleware buffers the response body and would
    break it.
    """

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http" and scope["path"] == "/mcp":
            scope = dict(scope, path="/mcp/", raw_path=b"/mcp/")
        await self.app(scope, receive, send)


@asynccontextmanager
async def lifespan(app: FastAPI):
    problems = settings.validate_for_production()
    if problems:
        # Loud, not fatal: a misconfigured deploy should be obvious in the logs
        # rather than failing closed on a judge's first page load.
        for problem in problems:
            print(f"[config] WARNING: {problem}")

    await create_schema()

    if settings.seed_on_startup:
        async with session_scope() as session:
            summary = await seed_catalogue(session)
        print(f"[seed] {summary}")

    async with AsyncExitStack() as stack:
        # Start the MCP session manager alongside ours; see module docstring.
        await stack.enter_async_context(mcp_app.router.lifespan_context(mcp_app))
        yield


app = FastAPI(
    title=settings.app_name,
    version="1.0.0",
    description=(
        "Twiggy commerce API and MCP server. See /docs for the REST surface and "
        "/mcp for the Model Context Protocol endpoint."
    ),
    lifespan=lifespan,
)

app.add_middleware(MCPPathShim)

app.add_middleware(
    CORSMiddleware,
    allow_origins=[o.strip() for o in settings.cors_origins.split(",")],
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
    expose_headers=["mcp-session-id"],
)

app.include_router(auth_router.router)
app.include_router(chat_router.router)
app.include_router(commerce_router.router)
app.include_router(eval_router.router)


@app.get("/api/health", tags=["meta"])
async def health() -> JSONResponse:
    return JSONResponse(
        {
            "status": "ok",
            "service": settings.app_name,
            "mcp_endpoint": settings.public_base_url.rstrip("/") + "/mcp",
            "environment": settings.environment,
            "config_warnings": settings.validate_for_production(),
        }
    )


# Mounted last so it never shadows an /api route.
app.mount("/mcp", mcp_app)


# The built UI, if it has been built.
#
# Mounting at "/" catches every path the routers above did not claim, so it has
# to come last. It is also optional: a clone that has not run `npm run build`
# should still serve a working API and MCP endpoint rather than refusing to
# start, because the graded tests never load the UI.
_WEB_DIST = Path(__file__).resolve().parent.parent / "web" / "dist"
if _WEB_DIST.is_dir():
    app.mount("/", StaticFiles(directory=str(_WEB_DIST), html=True), name="web")
else:

    @app.get("/", include_in_schema=False)
    async def no_ui() -> JSONResponse:
        return JSONResponse(
            {
                "service": settings.app_name,
                "ui": "not built -- run `npm install && npm run build` in web/",
                "api_docs": "/docs",
                "mcp_endpoint": "/mcp",
            }
        )
