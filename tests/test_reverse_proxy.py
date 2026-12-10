"""The reverse proxy setups in docs/deploy/proxy/ (docs/deploy/reverse-proxy.md) stay right.

Each was tested by hand with the stack once; these keep what made them work from drifting:
the API trusts forwarded headers from exactly the proxy's network, isn't published, sends
secure cookies, and each proxy blocks /metrics, limits request size and passes the headers.
"""

import json
import re
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest
import yaml

DEPLOY = Path(__file__).resolve().parent.parent / "docs" / "deploy"
PROXY = DEPLOY / "proxy"
GUIDE = (DEPLOY / "reverse-proxy.md").read_text()
OVERRIDES = ["compose.caddy.yaml", "compose.nginx.yaml", "compose.npm.yaml"]
SUBNET = "10.247.47.0/24"


class _Loader(yaml.SafeLoader):
    """Reads Compose's `!reset` tag (as None)."""


_Loader.add_constructor("!reset", lambda loader, node: None)


def override(name: str) -> dict[str, Any]:
    loaded: dict[str, Any] = yaml.load((PROXY / name).read_text(), Loader=_Loader)  # noqa: S506
    return loaded


@pytest.mark.parametrize("name", OVERRIDES)
def test_the_api_trusts_only_the_proxy_network_and_isnt_published(name: str) -> None:
    text = (PROXY / name).read_text()
    assert re.search(r"^    ports: !reset \[\]", text, re.M), "the API's port must be unpublished"
    api = override(name)["services"]["api"]
    assert api["environment"]["FORWARDED_ALLOW_IPS"] == SUBNET
    assert api["environment"]["SECURE_COOKIES"] == "true"
    assert "proxy" in api["networks"] and "default" in api["networks"]
    assert f"COMPOSE_FILE=compose.yaml:{name}" in GUIDE


@pytest.mark.parametrize("name", ["compose.caddy.yaml", "compose.nginx.yaml"])
def test_the_proxy_network_is_the_trusted_subnet_and_the_proxy_sees_nothing_else(
    name: str,
) -> None:
    compose = override(name)
    assert compose["networks"]["proxy"]["ipam"]["config"] == [{"subnet": SUBNET}]
    proxy = next(s for n, s in compose["services"].items() if n in ("caddy", "nginx"))
    assert proxy["networks"] == ["proxy"]  # not the stack's default network (db, redis)


def test_npm_uses_the_shared_network_created_as_the_guide_says() -> None:
    compose = override("compose.npm.yaml")
    assert compose["networks"]["proxy"] == {"external": True}
    assert compose["services"]["api"]["networks"]["proxy"] == {"aliases": ["terminator"]}
    assert f"docker network create --subnet {SUBNET} proxy" in GUIDE
    assert "Forward\n     Hostname / IP `terminator`" in GUIDE


def test_the_subnet_is_the_same_everywhere() -> None:
    for text in [GUIDE, (DEPLOY / "env.example").read_text()]:
        assert SUBNET in text
    for name in OVERRIDES:
        assert set(re.findall(r"\d+\.\d+\.\d+\.\d+/\d+", (PROXY / name).read_text())) == {SUBNET}


def test_caddy_blocks_metrics_limits_requests_and_proxies_to_the_api() -> None:
    caddyfile = (PROXY / "Caddyfile").read_text()
    assert "path /metrics /metrics/*" in caddyfile and "respond @metrics 404" in caddyfile
    assert "max_size 1MB" in caddyfile
    assert re.search(r"^\treverse_proxy api:8847$", caddyfile, re.M)


def test_nginx_blocks_metrics_limits_requests_and_passes_the_headers() -> None:
    conf = (PROXY / "nginx.conf").read_text()
    snippet = "location ~ ^/metrics(/|$) {\n    return 404;\n}"
    assert snippet.replace("\n", "\n    ") in conf
    assert "client_max_body_size 1m;" in conf
    for header in [
        "proxy_set_header Host $host;",
        "proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;",
        "proxy_set_header X-Forwarded-Proto $scheme;",
    ]:
        assert header in conf
    assert "set $api http://api:8847;" in conf
    # Nginx Proxy Manager's Advanced box gets the same blocks.
    assert "client_max_body_size 1m;" in GUIDE
    assert snippet.replace("\n", "\n     ") in GUIDE


@pytest.mark.skipif(shutil.which("docker") is None, reason="needs docker compose")
@pytest.mark.parametrize("name", OVERRIDES)
def test_compose_merges_each_override_as_intended(name: str, tmp_path: Path) -> None:
    for f in ["compose.yaml", f"proxy/{name}"]:
        shutil.copy(DEPLOY / f, tmp_path)
    (tmp_path / ".env").write_text(f"POSTGRES_PASSWORD=x\nCOMPOSE_FILE=compose.yaml:{name}\n")
    done = subprocess.run(
        ["docker", "compose", "-p", "proxycheck", "config", "--format", "json"],  # noqa: S607
        cwd=tmp_path,
        capture_output=True,
        text=True,
        check=False,
    )
    if done.returncode != 0 and "unknown" in done.stderr and "compose" in done.stderr:
        pytest.skip("no docker compose plugin")
    assert done.returncode == 0, done.stderr
    api = json.loads(done.stdout)["services"]["api"]
    assert not api.get("ports")
    assert api["environment"]["FORWARDED_ALLOW_IPS"] == SUBNET
    assert "DATABASE_URL" in api["environment"]  # merged with compose.yaml's, not replaced
