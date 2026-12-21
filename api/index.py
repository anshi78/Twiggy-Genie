"""Vercel entrypoint.

Vercel's Python runtime looks for a top-level ASGI callable named `app` in the
file a route points at, and serves it directly -- there is no WSGI shim and no
separate server process to configure.

Nothing is constructed here. The application is assembled in `app.main`, which
is also what `uvicorn app.main:app` runs locally, so local and deployed
behaviour cannot drift apart through a divergent entrypoint. The repository
root is put on `sys.path` because the function's working directory is this
folder, not the project root.
"""

from __future__ import annotations

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.main import app  # noqa: E402

__all__ = ["app"]
