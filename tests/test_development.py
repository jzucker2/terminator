"""ENVIRONMENT=development: a development server (docs/deploy/google-cloud.md, "A development
deployment") says so on every page, and asks search engines not to index anything."""

import pytest
from httpx import ASGITransport, AsyncClient

from app.core.config import Settings, get_settings

BANNER = 'class="dev-banner"'


async def _get(environment: str, monkeypatch: pytest.MonkeyPatch, path: str):
    from app.main import create_app

    # Pages read the settings (render), the middleware the app's own: both are development.
    monkeypatch.setattr(get_settings(), "environment", environment)
    app = create_app(Settings(environment=environment))  # type: ignore[call-arg]
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
        return await c.get(path, headers={"Accept": "text/html"})  # as a browser asks


@pytest.mark.parametrize("path", ["/login", "/no-such-page", "/health/live", "/version"])
async def test_a_development_server_asks_not_to_be_indexed(_migrated_db, monkeypatch, path):
    r = await _get("development", monkeypatch, path)
    assert r.headers["X-Robots-Tag"] == "noindex, nofollow"


async def test_a_development_server_says_so_on_every_page(_migrated_db, monkeypatch):
    for path in ("/login", "/no-such-page"):  # a page, and an error page
        page = (await _get("development", monkeypatch, path)).text
        assert BANNER in page and "<strong>Development server</strong>" in page
        assert "<title>[dev] " in page
        assert "deploy/google-cloud/#a-development-deployment" in page


@pytest.mark.parametrize("environment", ["production", "local"])
async def test_other_servers_dont(_migrated_db, monkeypatch, environment):
    r = await _get(environment, monkeypatch, "/login")
    assert "X-Robots-Tag" not in r.headers
    assert BANNER not in r.text and "[dev]" not in r.text
