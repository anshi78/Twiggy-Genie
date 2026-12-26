"""Runtime configuration.

Everything tunable lives here and is overridable by environment variable, so the
same image runs locally against SQLite and on Vercel against Neon with no code
change. See `.env.example` for the full list.
"""

from __future__ import annotations

import os
import secrets
from functools import lru_cache
from typing import Literal

from pydantic import model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env", env_file_encoding="utf-8", extra="ignore"
    )

    # ---------------------------------------------------------------- core
    app_name: str = "Twiggy Genie"
    environment: Literal["local", "production"] = "local"

    #: The origin this deployment is reachable at. Not cosmetic: it is the
    #: `mcp_endpoint` handed back by POST /api/eval/token, the `resource` in the
    #: OAuth token metadata, and the server's advertised `website_url`. Left at
    #: the local default in production, the graded eval endpoint would politely
    #: tell a grader's MCP client to connect to its own machine.
    #:
    #: `_adopt_platform_url` below fills it in from the platform where it can,
    #: so the common deploy does not depend on remembering it.
    public_base_url: str = "http://127.0.0.1:8000"

    #: Signs JWTs and confirmation ids. Generated per-process if unset, which is
    #: fine locally and fatal in production -- a regenerated key on each cold
    #: start would invalidate every live token. `validate_for_production` below
    #: refuses to let that happen silently.
    secret_key: str = ""

    # ------------------------------------------------------------ database
    #: SQLite by default so `git clone && run` works with no external service.
    database_url: str = "sqlite+aiosqlite:///./twiggy.db"

    # ---------------------------------------------------------------- auth
    access_token_ttl_minutes: int = 60 * 24 * 7      # 7 days for web sessions
    mcp_token_ttl_minutes: int = 60 * 24 * 30        # 30 days for MCP clients

    # ------------------------------------------------------- confirmations
    #: How long a preview_order confirmation id stays usable. Short enough that
    #: a stale approval cannot be replayed hours later, long enough for a human
    #: to actually read the cart and answer.
    confirmation_ttl_seconds: int = 300

    # -------------------------------------------------------- order sim
    #: Wall-clock seconds that represent one simulated minute.
    #: 60.0 is true real time. The default of 1.0 is therefore a 60x speed-up,
    #: turning a 45-minute delivery into a 45-second one -- long enough to watch
    #: the lifecycle advance in a demo, short enough that nobody waits.
    simulation_seconds_per_minute: float = 1.0

    #: Statuses advance on elapsed time rather than a background worker, because
    #: the Vercel Python runtime gives no guarantee that a process survives a
    #: response. See ARCHITECTURE.md.
    order_accept_fraction: float = 0.08
    order_prepare_fraction: float = 0.18

    # ----------------------------------------------------------------- llm
    llm_provider: Literal["groq", "gemini", "echo"] = "groq"
    groq_api_key: str = ""
    # Groq retired the Llama 3.x chat models from the free/developer plans
    # in 2026; gpt-oss-120b is the strongest tool-calling model still served
    # there. Verify with scripts/check_models.py before changing.
    groq_model: str = "openai/gpt-oss-120b"
    gemini_api_key: str = ""
    gemini_model: str = "gemini-2.5-flash"
    llm_temperature: float = 0.2
    llm_max_tool_iterations: int = 10

    # --------------------------------------------------------------- misc
    seed_on_startup: bool = True
    cors_origins: str = "*"

    @model_validator(mode="after")
    def _adopt_platform_url(self) -> "Settings":
        """Take the deployment URL from the host when nobody supplied one.

        Vercel exports `VERCEL_PROJECT_PRODUCTION_URL` (the stable production
        domain, no scheme) into every function. Preferring it to the per-deploy
        `VERCEL_URL` matters because tokens issued today name this origin and
        must still resolve in a month -- the per-deploy URL changes on every
        push, so a token minted against it would point at a stale deployment.

        An explicit PUBLIC_BASE_URL always wins: a custom domain is exactly the
        case where the platform's own guess is wrong.
        """
        if "public_base_url" in self.model_fields_set:
            return self

        host = os.getenv("VERCEL_PROJECT_PRODUCTION_URL", "").strip()
        if host:
            self.public_base_url = "https://" + host.removeprefix("https://").rstrip("/")
        return self

    @property
    def is_sqlite(self) -> bool:
        return self.database_url.startswith("sqlite")

    @property
    def effective_secret(self) -> str:
        return self.secret_key or _EPHEMERAL_SECRET

    @property
    def on_a_hosting_platform(self) -> bool:
        """True when a deployment platform is running this, not a laptop.

        Vercel sets VERCEL=1 in both build and runtime environments.
        """
        return bool(os.getenv("VERCEL"))

    def validate_for_production(self) -> list[str]:
        """Return the reasons this config is unsafe to deploy, if any."""
        problems: list[str] = []
        if self.environment != "production":
            if not self.on_a_hosting_platform:
                # A laptop is not a deployment; localhost is the right answer
                # for every check below.
                return problems
            # The failure this exists for: a real deployment where ENVIRONMENT
            # was never set. Everything below would have been skipped, so the
            # one guard that reports a broken deploy is switched off by the
            # very setting most likely to be forgotten. Report, then carry on
            # and run the rest anyway.
            problems.append(
                "ENVIRONMENT is not 'production' but this is running on a "
                "hosting platform. The checks below were nearly skipped."
            )
        if not self.secret_key:
            problems.append(
                "SECRET_KEY is unset. On serverless, each cold start would mint a "
                "different key and invalidate every issued token."
            )
        if self.is_sqlite:
            problems.append(
                "DATABASE_URL still points at SQLite. Serverless filesystems are "
                "ephemeral, so orders would vanish between requests."
            )
        if "127.0.0.1" in self.public_base_url or "localhost" in self.public_base_url:
            problems.append(
                "PUBLIC_BASE_URL still points at localhost. It is returned as "
                "`mcp_endpoint` by POST /api/eval/token, so an evaluator would be "
                "told to connect its MCP client to its own machine."
            )
        if self.llm_provider == "groq" and not self.groq_api_key:
            problems.append("LLM_PROVIDER is groq but GROQ_API_KEY is empty.")
        if self.llm_provider == "gemini" and not self.gemini_api_key:
            problems.append("LLM_PROVIDER is gemini but GEMINI_API_KEY is empty.")
        return problems


#: Used only when SECRET_KEY is unset, i.e. local development.
_EPHEMERAL_SECRET = secrets.token_urlsafe(48)


@lru_cache
def get_settings() -> Settings:
    return Settings()


settings = get_settings()
