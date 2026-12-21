"""Test-wide setup.

The application builds its database engine at import time from `DATABASE_URL`,
so the variable has to be set **before** any `app.*` module is imported. pytest
loads conftest first, which makes this the only reliable place to do it.

Pointing the suite at its own file keeps tests from writing eval users and
orders into the development database, where they would quietly accumulate and
make `/api/chat/suggestions` ("your usual") report history nobody created.
"""

from __future__ import annotations

import os
import tempfile
from pathlib import Path

_TEST_DB = Path(tempfile.gettempdir()) / "twiggy_pytest.sqlite3"
if _TEST_DB.exists():
    _TEST_DB.unlink()

os.environ.setdefault("ENVIRONMENT", "local")
os.environ["DATABASE_URL"] = f"sqlite+aiosqlite:///{_TEST_DB.as_posix()}"
os.environ.setdefault("SECRET_KEY", "test-secret-not-used-in-production")
# Nothing in the suite calls a model; an accidental live call should fail fast
# and loudly rather than spend money or silently depend on a key being present.
os.environ.setdefault("GROQ_API_KEY", "")
os.environ.setdefault("SEED_ON_STARTUP", "false")
