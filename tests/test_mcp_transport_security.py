"""The MCP endpoint answered `421 Invalid Host header` on its first deploy.

`streamable_http_app()` takes a `host` argument that defaults to "127.0.0.1",
and when it sees that value it helpfully enables DNS rebinding protection with
an allowlist of localhost only. We never passed `host`, so the protection was
switched on with a list that could not contain the deployment's own domain.

The result is the worst kind of bug to find late: every local test passed,
`mcp_smoke.py` passed 22/22 against `127.0.0.1`, and the graded endpoint
returned 421 to every real client. Nothing on a laptop can reproduce it,
because on a laptop the Host header *is* localhost.

These tests check the allowlist against Host values a deployment actually
receives, using the SDK's own validator rather than re-implementing it.
"""

from __future__ import annotations

import pytest
from mcp.server.transport_security import TransportSecurityMiddleware

from app.mcp_server import server as mcp_server

LIVE = "twiggy-genie-vert-delta.vercel.app"
PREVIEW = "twiggy-genie-abc123-anshika.vercel.app"

PLATFORM_VARS = ("VERCEL_PROJECT_PRODUCTION_URL", "VERCEL_URL", "VERCEL_BRANCH_URL")


@pytest.fixture
def deployed(monkeypatch):
    """A process configured the way the live function is."""
    for var in PLATFORM_VARS:
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setattr(
        mcp_server.settings, "public_base_url", f"https://{LIVE}", raising=False
    )
    return mcp_server


def accepts(host: str) -> bool:
    """Ask the SDK's own validator, not a copy of its logic."""
    middleware = TransportSecurityMiddleware(mcp_server._transport_security())
    return middleware._validate_host(host)


class TestTheHostThatWasRejected:
    def test_the_deployments_own_domain_is_accepted(self, deployed):
        assert accepts(LIVE)

    def test_the_header_is_matched_case_insensitively(self, deployed):
        """Host headers are not required to preserve case."""
        assert accepts(LIVE.upper())

    def test_an_unrelated_domain_is_still_rejected(self, deployed):
        """The fix must not be 'allow everything'."""
        assert not accepts("attacker.example.com")

    def test_a_missing_host_header_is_rejected(self, deployed):
        assert not accepts(None)


class TestLocalDevelopment:
    def test_loopback_still_works(self, deployed):
        """The deployment fix must not break running it on a laptop."""
        assert accepts("127.0.0.1:8000")
        assert accepts("localhost:5173")

    def test_any_port_on_loopback(self, deployed):
        """Ports vary between uvicorn, the Vite proxy and the smoke scripts."""
        assert accepts("127.0.0.1:8010")


class TestPreviewDeployments:
    def test_a_per_deployment_url_is_accepted(self, monkeypatch, deployed):
        monkeypatch.setenv("VERCEL_URL", PREVIEW)
        assert accepts(PREVIEW)

    def test_the_scheme_is_stripped_if_the_platform_includes_one(
        self, monkeypatch, deployed
    ):
        monkeypatch.setenv("VERCEL_BRANCH_URL", f"https://{PREVIEW}/")
        assert accepts(PREVIEW)

    def test_production_is_unaffected_by_a_preview_variable(
        self, monkeypatch, deployed
    ):
        monkeypatch.setenv("VERCEL_URL", PREVIEW)
        assert accepts(LIVE)


class TestTheProtectionItself:
    def test_it_is_not_simply_turned_off(self, deployed):
        """The lazy fix for a 421 is to disable the check. Not that.

        DNS rebinding protection is what stops a web page using a visitor's
        browser to reach a server it could not reach itself.
        """
        assert mcp_server._transport_security().enable_dns_rebinding_protection

    def test_the_host_check_is_still_enforced(self, deployed):
        assert mcp_server._transport_security().validate_host

    def test_no_wildcard_crept_into_the_allowlist(self, deployed):
        """`*` is not a wildcard here, but it would read like one."""
        assert "*" not in mcp_server._allowed_hosts()
