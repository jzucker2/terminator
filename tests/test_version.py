import tomllib
from pathlib import Path

from app.core.version import SEMVER, VERSION_FILE, get_version

ROOT = Path(__file__).resolve().parents[1]


def test_version_file_is_semver():
    assert VERSION_FILE == ROOT / "VERSION"
    assert SEMVER.match(get_version()), get_version()


def test_pyproject_matches_version_file():
    # `make bump` keeps these in step; the release workflow refuses a mismatch too.
    pyproject = tomllib.loads((ROOT / "pyproject.toml").read_text())
    assert pyproject["project"]["version"] == get_version()


def test_semver_pattern():
    for good in ["0.1.0", "1.20.3", "10.0.0"]:
        assert SEMVER.match(good), good
    for bad in ["1.0", "v1.0.0", "01.0.0", "1.0.0.0", "1.0.0 ", "1.0.0-rc.1", "1.0.0rc1"]:
        assert not SEMVER.match(bad), bad


async def test_version_endpoint(client):
    r = await client.get("/version")
    assert r.status_code == 200
    assert r.json() == {"version": get_version()}


async def test_openapi_reports_version(client):
    r = await client.get("/api/v1/openapi.json")
    assert r.json()["info"]["version"] == get_version()
