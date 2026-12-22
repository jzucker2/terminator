"""A NUL character (`\\u0000`), which Postgres can't store, is never a 500."""

import re
import uuid
from urllib.parse import quote

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy.exc import DBAPIError
from sqlmodel import select

from app.core.db import sync_session
from app.models import BugReport, User
from app.models.apple_health import AppleHealthMeasurement
from app.web.session import CSRF_FIELD
from tests.test_web import csrf, signup

BAD = "a\0b"
API = "/api/v1"


def _resolve(spec: dict, schema: dict) -> dict:
    """The schema itself: a reference followed, and the first choice that isn't null."""
    while True:
        if "$ref" in schema:
            schema = spec["components"]["schemas"][schema["$ref"].rsplit("/", 1)[1]]
        elif "anyOf" in schema:
            schema = next(s for s in schema["anyOf"] if s.get("type") != "null")
        else:
            return schema


def _text(spec: dict, schema: dict) -> bool:
    schema = _resolve(spec, schema)
    return schema.get("type") == "string" and not {"format", "enum", "const"} & schema.keys()


def _valid(spec: dict, schema: dict):
    """Something the schema accepts, with only what it requires."""
    schema = _resolve(spec, schema)
    if "enum" in schema:
        return schema["enum"][0]
    match schema.get("type"):
        case "object":
            needed = schema.get("required", [])
            return {k: _valid(spec, schema["properties"][k]) for k in needed}
        case "array":
            return []
        case "boolean":
            return True
        case "integer" | "number":
            return schema.get("minimum", 1)
    known = {"date": "2026-12-01", "date-time": "2026-12-01T08:00:00Z", "email": "a@example.com"}
    known |= {"uuid": str(uuid.uuid4()), "uri": "https://example.com/"}
    return known.get(schema.get("format", ""), "x" * max(1, schema.get("minLength", 1)))


def _requests(spec: dict):
    """One request for each text input of each endpoint, with a NUL in that one."""
    for path, methods in spec["paths"].items():
        for method, operation in methods.items():
            params = operation.get("parameters", [])
            in_path = {p["name"]: p["schema"] for p in params if p["in"] == "path"}
            url = re.sub(r"{(\w+)}", lambda m: str(_valid(spec, in_path[m[1]])), path)  # noqa: B023
            for name, schema in in_path.items():
                if _text(spec, schema):
                    yield method, path.replace(f"{{{name}}}", quote(BAD)), {}
            for p in params:
                schema = _resolve(spec, p["schema"])
                one = schema["items"] if schema.get("type") == "array" else schema
                if p["in"] == "query" and _text(spec, one):
                    yield method, url, {"params": {p["name"]: BAD}}
            for kind, content in operation.get("requestBody", {}).get("content", {}).items():
                body = _resolve(spec, content["schema"])
                key = "json" if kind == "application/json" else "data"
                for name, schema in body.get("properties", {}).items():
                    inner = _resolve(spec, schema)
                    if _text(spec, schema):
                        yield method, url, {key: {**_valid(spec, body), name: BAD}}
                    elif inner.get("type") == "array" and _text(spec, inner["items"]):
                        yield method, url, {key: {**_valid(spec, body), name: [BAD]}}


async def test_no_endpoint_answers_500(app, client, auth_headers):
    """Every text input in the API's own description, so a new endpoint is tested as well."""
    with sync_session() as session:
        session.exec(select(User)).one().is_superuser = True
        session.commit()
    sent, failed = 0, []
    # Answers 500 as a server does, where the usual client raises the error.
    transport = ASGITransport(app=app, raise_app_exceptions=False)
    async with AsyncClient(transport=transport, base_url="http://test") as http:
        for method, url, extra in _requests(app.openapi()):
            sent += 1
            r = await http.request(method, url, headers=auth_headers, **extra)
            if r.status_code >= 500:
                failed.append((method, url, extra))
    assert not failed
    assert sent > 60  # it did find them


@pytest.mark.parametrize("job_id", ["a%00b", "a%20b"])
async def test_what_cant_be_a_job_id_is_a_404(client, auth_headers, job_id):
    assert (await client.get(f"{API}/jobs/{job_id}", headers=auth_headers)).status_code == 404


async def test_items_that_exist(client, auth_headers):
    """The ones the sweep above can't reach: it has no item of anybody's to change."""
    new = {"name": "Knee", "started_on": "2026-12-01"}
    injury = (await client.post(f"{API}/injuries", headers=auth_headers, json=new)).json()
    one = f"{API}/injuries/{injury['id']}"
    for method, url, body in (
        ("POST", f"{API}/injuries", {**new, "note": BAD}),
        ("POST", f"{API}/injuries", {**new, "client_id": BAD}),
        ("PATCH", one, {"note": BAD}),
        ("POST", f"{one}/check-ins", {"pain": 3, "note": BAD}),
        ("POST", f"{one}/check-ins", {"pain": 3, "client_id": BAD}),
    ):
        r = await client.request(method, url, headers=auth_headers, json=body)
        assert r.status_code == 422, (method, url, body, r.text)
        assert "NUL" in r.json()["detail"][0]["msg"]
    after = (await client.get(f"{API}/injuries", headers=auth_headers)).json()
    assert len(after["items"] if isinstance(after, dict) else after) == 1  # nothing was added


async def test_one_bad_sample_doesnt_lose_the_upload(client, auth_headers):
    sample = {"type": "weight", "value": 80, "unit": "kg", "date": "2026-12-01T08:00:00Z"}
    body = {
        "samples": [
            {**sample, "id": BAD},
            {**sample, "id": "good", "source_name": "Sc\0ale"},
        ],
        "deleted": [BAD],
    }
    r = await client.post(f"{API}/apple-health/samples", headers=auth_headers, json=body)
    assert r.status_code == 200, r.text
    assert r.json()["stored"] == 1 and [x["index"] for x in r.json()["refused"]] == [0]
    with sync_session() as session:
        assert session.exec(select(AppleHealthMeasurement)).one().source_name == "Scale"


async def test_a_bug_report_is_kept_without_it(client, auth_headers):
    body = {"summary": "It st\0opped", "report": "log\0 line", "app_version": "1.0\0"}
    r = await client.post(f"{API}/bug-reports", headers=auth_headers, json=body)
    assert r.status_code == 201, r.text
    with sync_session() as session:
        stored = session.exec(select(BugReport)).one()
    assert (stored.summary, stored.report, stored.app_version) == ("It stopped", "log line", "1.0")
    # Nothing but NULs is an empty report, which is refused as before.
    r = await client.post(f"{API}/bug-reports", headers=auth_headers, json={"report": "\0"})
    assert r.status_code == 422


async def test_other_database_errors_are_still_raised(app, client):
    @app.get("/api/v1/broken")
    async def broken() -> None:
        raise DBAPIError("SELECT 1", {}, Exception("something else"))

    with pytest.raises(DBAPIError):
        await client.get("/api/v1/broken")


async def test_the_web_app_says_so_on_a_page(client):
    await signup(client)
    form = {CSRF_FIELD: csrf(client), "name": "Knee", "started_on": "2026-12-01", "note": BAD}
    r = await client.post("/injuries", data=form, headers={"Accept": "text/html"})
    assert r.status_code == 400 and "aren&#39;t valid" in r.text
    assert (await client.get("/integrations/jobs/a%20b")).status_code == 404
