"""PUBLIC_BASE_URL is the setting a deploy is most likely to forget.

It looks cosmetic. It is not: `POST /api/eval/token` returns it as
`mcp_endpoint`, so it is the address an evaluator's MCP client is told to
connect to. Left at its local default in production, the graded MCP item fails
in the politest possible way -- every endpoint answers, the token is valid, and
the client dials its own machine.

Hence two defences, both tested here: take the URL from the platform when
nobody supplied one, and refuse to call the configuration production-ready
while it still names localhost.
"""

from __future__ import annotations

import pytest

from app.config import Settings

PLATFORM = "VERCEL_PROJECT_PRODUCTION_URL"
LIVE = "twiggy-genie.vercel.app"


def build(monkeypatch, **overrides) -> Settings:
    """A Settings built from arguments alone.

    `_env_file=None` keeps the developer's own .env out of the assertions --
    without it these tests pass or fail depending on whose machine runs them.
    """
    for var in (PLATFORM, "VERCEL_URL", "PUBLIC_BASE_URL"):
        monkeypatch.delenv(var, raising=False)
    env = overrides.pop("_env", {})
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    return Settings(_env_file=None, **overrides)


class TestAdoptingThePlatformUrl:
    def test_without_a_platform_the_local_default_stands(self, monkeypatch):
        assert build(monkeypatch).public_base_url == "http://127.0.0.1:8000"

    def test_the_production_domain_is_adopted(self, monkeypatch):
        settings = build(monkeypatch, _env={PLATFORM: LIVE})
        assert settings.public_base_url == f"https://{LIVE}"

    def test_an_explicit_value_beats_the_platform(self, monkeypatch):
        """A custom domain is exactly when the platform's guess is wrong."""
        settings = build(
            monkeypatch,
            _env={PLATFORM: LIVE, "PUBLIC_BASE_URL": "https://twiggy.example.com"},
        )
        assert settings.public_base_url == "https://twiggy.example.com"

    def test_the_per_deployment_url_is_never_used(self, monkeypatch):
        """VERCEL_URL changes on every push.

        A token issued today names this origin and must still resolve in a
        month, so the per-deploy URL would quietly rot.
        """
        settings = build(monkeypatch, _env={"VERCEL_URL": "twiggy-abc123.vercel.app"})
        assert settings.public_base_url == "http://127.0.0.1:8000"

    @pytest.mark.parametrize("given", [LIVE, f"https://{LIVE}", f"{LIVE}/"])
    def test_the_scheme_is_added_once_and_the_slash_dropped(self, monkeypatch, given):
        settings = build(monkeypatch, _env={PLATFORM: given})
        assert settings.public_base_url == f"https://{LIVE}"

    def test_an_empty_platform_variable_is_ignored(self, monkeypatch):
        """Unset and set-to-blank must behave the same."""
        settings = build(monkeypatch, _env={PLATFORM: "  "})
        assert settings.public_base_url == "http://127.0.0.1:8000"


class TestProductionValidation:
    COMPLAINT = "PUBLIC_BASE_URL still points at localhost"

    def ready(self, monkeypatch, **overrides) -> Settings:
        """A config that is production-ready apart from what a test changes."""
        defaults = dict(
            environment="production",
            secret_key="x" * 40,
            database_url="postgresql://u:p@host/db",
            llm_provider="groq",
            groq_api_key="gsk_not_a_real_key",
            public_base_url=f"https://{LIVE}",
        )
        defaults.update(overrides)
        return build(monkeypatch, **defaults)

    def test_a_real_url_raises_no_complaint(self, monkeypatch):
        assert self.ready(monkeypatch).validate_for_production() == []

    @pytest.mark.parametrize(
        "url", ["http://127.0.0.1:8000", "http://localhost:8000"]
    )
    def test_a_local_url_is_reported(self, monkeypatch, url):
        problems = self.ready(monkeypatch, public_base_url=url).validate_for_production()
        assert any(self.COMPLAINT in p for p in problems)

    def test_the_complaint_says_why_it_matters(self, monkeypatch):
        """A warning nobody understands is a warning nobody acts on."""
        problems = self.ready(
            monkeypatch, public_base_url="http://localhost:8000"
        ).validate_for_production()
        message = next(p for p in problems if self.COMPLAINT in p)
        assert "eval/token" in message and "MCP" in message

    def test_nothing_is_checked_outside_production(self, monkeypatch):
        """Locally, localhost is the correct answer."""
        settings = self.ready(
            monkeypatch, environment="local", public_base_url="http://127.0.0.1:8000"
        )
        assert settings.validate_for_production() == []


class TestTheGuardThatStayedSilent:
    """A deployment where ENVIRONMENT was never set.

    This happened. The live site reported `environment: local` and
    `config_warnings: []` while advertising a localhost MCP endpoint -- the
    one check that would have said so was disabled by the same omission.
    """

    def deployed(self, monkeypatch, **overrides) -> Settings:
        monkeypatch.setenv("VERCEL", "1")
        defaults = dict(
            environment="local",
            secret_key="",
            database_url="sqlite+aiosqlite:///./twiggy.db",
            public_base_url="http://127.0.0.1:8000",
        )
        defaults.update(overrides)
        return build(monkeypatch, **defaults)

    def test_a_platform_deploy_is_checked_even_when_not_marked_production(
        self, monkeypatch
    ):
        problems = self.deployed(monkeypatch).validate_for_production()
        assert any("ENVIRONMENT is not 'production'" in p for p in problems)

    def test_the_other_checks_still_run_rather_than_stopping_there(self, monkeypatch):
        """Reporting only the first problem would cost another deploy cycle."""
        problems = self.deployed(monkeypatch).validate_for_production()
        assert any("SECRET_KEY" in p for p in problems)
        assert any("SQLite" in p for p in problems)
        assert any("PUBLIC_BASE_URL" in p for p in problems)

    def test_a_laptop_is_still_left_alone(self, monkeypatch):
        monkeypatch.delenv("VERCEL", raising=False)
        settings = build(
            monkeypatch,
            environment="local",
            secret_key="",
            database_url="sqlite+aiosqlite:///./twiggy.db",
            public_base_url="http://127.0.0.1:8000",
        )
        assert settings.validate_for_production() == []
