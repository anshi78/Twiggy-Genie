"""The connection string is the one setting no other test can cover.

`tests/conftest.py` overwrites `DATABASE_URL` before anything imports the
application, because the engine is built at import time and the suite must run
against its own throwaway SQLite file. That is the right call, and it has a
consequence worth stating out loud: **a `DATABASE_URL` that cannot be parsed
will not fail a single test**. The suite never sees the real one.

So the parsing is tested here directly, on strings in the exact shapes the Neon
dashboard hands out.
"""

from __future__ import annotations

import pytest

from app.db import _normalise, _unwrap, build_engine

# A deliberately recognisable password, so a test can assert it never appears
# in an error message.
SECRET = "pw-must-never-be-echoed"
NEON = (
    f"postgresql://alice:{SECRET}@ep-cool-bird-123456-pooler"
    ".ap-southeast-1.aws.neon.tech/neondb"
)


class TestDriverRewriting:
    def test_the_legacy_postgres_scheme_becomes_asyncpg(self):
        out = _normalise("postgres://u:p@host/db")
        assert out == "postgresql+asyncpg://u:p@host/db"

    def test_the_modern_postgresql_scheme_becomes_asyncpg(self):
        out = _normalise("postgresql://u:p@host/db")
        assert out == "postgresql+asyncpg://u:p@host/db"

    def test_sqlite_is_left_exactly_as_it_is(self):
        url = "sqlite+aiosqlite:///./twiggy.db"
        assert _normalise(url) == url

    def test_an_already_async_url_is_not_rewritten_twice(self):
        url = "postgresql+asyncpg://u:p@host/db"
        assert _normalise(url) == url


class TestLibpqQueryParameters:
    """asyncpg rejects libpq-style parameters outright, so they must go."""

    def test_sslmode_is_removed(self):
        assert _normalise(f"{NEON}?sslmode=require").endswith("/neondb")

    def test_channel_binding_is_removed(self):
        assert _normalise(f"{NEON}?channel_binding=require").endswith("/neondb")

    @pytest.mark.parametrize(
        "query",
        [
            "?sslmode=require&channel_binding=require",
            "?channel_binding=require&sslmode=require",
        ],
    )
    def test_both_go_whichever_order_they_arrive_in(self, query):
        """Neon has shipped both orderings; neither may leave a stray '&'."""
        out = _normalise(NEON + query)
        assert out.endswith("/neondb")
        assert "?" not in out and "&" not in out

    def test_they_are_only_stripped_for_asyncpg(self):
        """A psycopg URL would still want them, so leave it alone."""
        url = "postgresql+psycopg://u:p@host/db?sslmode=require"
        assert _normalise(url) == url


class TestPasteAccidents:
    """The ways the string arrives wrapped rather than bare."""

    def test_the_neon_psql_snippet_is_unwrapped(self):
        """This is the button the dashboard makes most obvious."""
        assert _unwrap(f"psql '{NEON}'") == NEON

    @pytest.mark.parametrize("quote", ["'", '"'])
    def test_surrounding_shell_quotes_are_dropped(self, quote):
        assert _unwrap(f"{quote}{NEON}{quote}") == NEON

    def test_a_duplicated_variable_name_is_dropped(self):
        assert _unwrap(f"DATABASE_URL={NEON}") == NEON

    def test_surrounding_whitespace_is_dropped(self):
        assert _unwrap(f"  {NEON}\n") == NEON

    def test_a_quote_inside_the_password_is_not_treated_as_a_wrapper(self):
        """Only a matched pair at both ends is a wrapper."""
        url = "postgresql://u:pa'ss@host/db"
        assert _unwrap(url) == url

    def test_unwrapping_reaches_normalise(self):
        """The two halves are wired together, not merely both present."""
        out = _normalise(f"psql '{NEON}?sslmode=require'")
        assert out.startswith("postgresql+asyncpg://")
        assert out.endswith("/neondb")


class TestUnparseableUrls:
    def test_the_error_names_the_setting_and_the_likely_cause(self, monkeypatch):
        monkeypatch.setattr("app.db.settings.database_url", "not a url at all")
        with pytest.raises(RuntimeError) as caught:
            build_engine()
        message = str(caught.value)
        assert "DATABASE_URL" in message
        assert "Neon" in message

    def test_the_error_never_echoes_the_password(self, monkeypatch):
        """A broken value is often broken *around* a real credential."""
        monkeypatch.setattr("app.db.settings.database_url", f"psql{SECRET}@@@")
        with pytest.raises(RuntimeError) as caught:
            build_engine()
        assert SECRET not in str(caught.value)

    def test_a_placeholder_left_unedited_is_rejected_loudly(self, monkeypatch):
        monkeypatch.setattr("app.db.settings.database_url", "<your-neon-url>")
        with pytest.raises(RuntimeError):
            build_engine()
