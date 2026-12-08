"""The installable app: manifest, icons, the service worker and its offline page."""

import json
import struct

from app.web import routes
from tests.test_web import signup


def _png_size(name: str) -> tuple[int, int]:
    data = (routes.STATIC_DIR / name).read_bytes()
    assert data[:8] == b"\x89PNG\r\n\x1a\n"
    width, height = struct.unpack(">II", data[16:24])
    return width, height


def test_manifest_icons_for_android_and_ios():
    manifest = json.loads((routes.STATIC_DIR / "manifest.webmanifest").read_text())
    assert (manifest["id"], manifest["start_url"], manifest["scope"]) == ("/", "/", "/")
    assert manifest["display"] == "standalone"
    purposes: dict[str, list[str]] = {}
    for icon in manifest["icons"]:
        name = icon["src"].removeprefix("/static/")
        assert (routes.STATIC_DIR / name).is_file()
        purposes.setdefault(icon["purpose"], []).append(icon["sizes"])
        if icon["type"] == "image/png":
            assert _png_size(name) == tuple(int(n) for n in icon["sizes"].split("x"))
    # Android wants 192 and 512, and a maskable one (it crops icons to its own shape).
    assert {"192x192", "512x512"} <= set(purposes["any"])
    assert purposes["maskable"] == ["512x512"]
    # iOS uses the apple-touch-icon, 180 square.
    assert _png_size("apple-touch-icon.png") == (180, 180)


async def test_pages_link_the_icons_and_show_it_by_the_name(client):
    page = (await client.get("/login")).text
    assert '<link rel="apple-touch-icon" href="/static/apple-touch-icon.png?v=' in page
    assert '<meta name="apple-mobile-web-app-title" content="terminator">' in page
    brand = page.split('<a class="brand" href="/">', 1)[1].split("</a>", 1)[0]
    assert '<img class="brand-icon" src="/static/favicon.svg?v=' in brand and 'alt=""' in brand
    assert '<span class="brand-name">terminator</span>' in brand


async def test_service_worker_is_served_from_the_root(client):
    r = await client.get("/sw.js")
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("text/javascript")
    assert r.headers["cache-control"] == "no-cache"
    assert "script-src 'self'" in r.headers["content-security-policy"]
    script = r.text
    # It precaches the hashed addresses pages use, and the offline page.
    for name in routes.PRECACHE_STATIC:
        assert json.dumps(routes.static_url(name)) in script
    assert 'const OFFLINE = "/offline";' in script
    assert "skipWaiting" in script and "clients.claim" in script


async def test_service_worker_cache_follows_the_files(client, tmp_path, monkeypatch):
    """The cache name carries the files' hashes, so a changed file means a new worker and a
    fresh cache, and an unchanged one keeps the same script."""
    for name in routes.PRECACHE_STATIC:
        (tmp_path / name).write_text(name)
    monkeypatch.setattr(routes, "STATIC_DIR", tmp_path)
    first = (await client.get("/sw.js")).text
    assert (await client.get("/sw.js")).text == first
    (tmp_path / "app.css").write_text("body { color: red; }")  # new contents and mtime
    second = (await client.get("/sw.js")).text
    cache = [line for line in second.splitlines() if line.startswith("const CACHE")]
    assert cache and cache[0] not in first


async def test_offline_page_shows_no_one_s_data(client):
    """The worker caches it when it installs, so it must be the same for everyone."""
    anonymous = (await client.get("/offline")).text
    assert "You're offline" in anonymous and "<nav>" not in anonymous
    await signup(client)
    r = await client.get("/offline")
    assert r.status_code == 200
    assert "<nav>" not in r.text and "Log out" not in r.text


async def test_pages_register_the_service_worker(client):
    script = (routes.STATIC_DIR / "app.js").read_text()
    assert 'navigator.serviceWorker.register("/sw.js")' in script
