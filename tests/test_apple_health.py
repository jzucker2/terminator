"""Apple Health measurements: uploads (with a login or an apple_health key), units and
ranges, replacing and deleting samples, measurements added by hand, the pages, users' own
keys, and that everything stays its owner's."""

from datetime import UTC, datetime, time, timedelta

import pytest
from sqlmodel import select

from app.core.config import get_settings
from app.core.db import sync_session
from app.models import ApiKey, AppleHealthMeasurement, User
from app.models.api_key import ApiKeyScope
from app.models.apple_health import KINDS, MeasurementKind
from app.services import apple_health
from app.services.api_keys import OWN_MAX, new_api_key
from tests.test_web import csrf, other_client, signup

API = "/api/v1/apple-health"
NOW = datetime(2026, 12, 12, 9, tzinfo=UTC)


@pytest.fixture(autouse=True)
def _fixed_time(clock) -> None:
    clock(NOW.astimezone(get_settings().timezone))


def _sample(value: float, *, id: str | None = "s1", type: str = "weight", **extra) -> dict:
    sample = {"type": type, "value": value, "date": "2026-12-11T07:30:00+00:00", **extra}
    if id is not None:
        sample["id"] = id
    return sample


async def _upload(client, headers, samples=(), deleted=(), status: int = 200) -> dict:
    r = await client.post(
        f"{API}/samples", headers=headers, json={"samples": list(samples), "deleted": list(deleted)}
    )
    assert r.status_code == status, r.text
    return r.json()


def _rows() -> list[AppleHealthMeasurement]:
    with sync_session() as s:
        return list(s.exec(select(AppleHealthMeasurement).order_by(AppleHealthMeasurement.kind)))


def _key(scopes=(ApiKeyScope.apple_health,), email: str = "runner@example.com") -> str:
    with sync_session() as s:
        user = s.exec(select(User).where(User.email == email)).one()
        row, key = new_api_key(user, "shortcut", list(scopes))
        s.add(row)
        s.commit()
    return key


# --- Uploads ---------------------------------------------------------------------------


async def test_upload_converts_units_and_refuses_what_it_cant_store(client, auth_headers):
    result = await _upload(
        client,
        auth_headers,
        [
            _sample(165.0, id="w", unit="lb", source_name="Withings"),
            _sample(81.5, id="waist", type="HKQuantityTypeIdentifierWaistCircumference", unit="cm"),
            _sample(18.5, id="fat", type="body_fat", unit="%"),
            _sample(0.4, id="lean-fraction", type="body_fat", unit="fraction"),
            _sample(23.4, id="bmi", type="bmi"),
            _sample(5000, id="steps", type="HKQuantityTypeIdentifierStepCount"),
            _sample(165.0, id="bad-unit", unit="kilos"),
            _sample(0.185, id="fat-as-percent", type="body_fat", unit="%"),
            _sample(70, id="future", date="2026-12-14T07:30:00+00:00"),
        ],
    )
    assert (result["stored"], result["updated"], result["unchanged"]) == (5, 0, 0)
    refused = {r["id"]: r["error"] for r in result["refused"]}
    assert set(refused) == {"steps", "bad-unit", "fat-as-percent", "future"}
    assert "Unknown type" in refused["steps"]
    assert "use one of kg, g, lb, st" in refused["bad-unit"]
    assert "outside 1 to 80 %" in refused["fat-as-percent"]
    assert [r["index"] for r in result["refused"]] == [5, 6, 7, 8]
    stored = {r.sample_id: r for r in _rows()}
    assert stored["w"].value == pytest.approx(74.84274)
    assert stored["w"].source_name == "Withings"
    assert stored["waist"].kind == "waist" and stored["waist"].value == pytest.approx(0.815)
    assert stored["fat"].value == pytest.approx(0.185)
    assert stored["lean-fraction"].value == pytest.approx(0.4)
    assert stored["bmi"].value == 23.4
    assert all(r.source == "health" for r in stored.values())


async def test_sending_again_replaces_and_deleted_ids_go(client, auth_headers):
    await _upload(client, auth_headers, [_sample(70, id="a"), _sample(71, id="b")])
    again = await _upload(client, auth_headers, [_sample(70, id="a"), _sample(72, id="b")])
    assert (again["stored"], again["updated"], again["unchanged"]) == (0, 1, 1)
    assert sorted(r.value for r in _rows()) == [70, 72]
    # Deletions apply first, so a sample deleted and sent in one upload stays.
    gone = await _upload(client, auth_headers, [_sample(73, id="c")], deleted=["a", "nope"])
    assert (gone["deleted"], gone["stored"]) == (1, 1)
    assert sorted(r.sample_id for r in _rows()) == ["b", "c"]


async def test_samples_without_ids_are_keyed_by_kind_and_time(client, auth_headers):
    await _upload(client, auth_headers, [_sample(70, id=None)])
    result = await _upload(client, auth_headers, [_sample(71, id=None)])
    assert (result["stored"], result["updated"]) == (0, 1)
    [row] = _rows()
    assert row.value == 71 and row.sample_id == "weight@2026-12-11T07:30:00+00:00"


async def test_the_same_id_twice_in_one_upload_keeps_the_last(client, auth_headers):
    result = await _upload(client, auth_headers, [_sample(70, id="a"), _sample(71, id="a")])
    assert result["stored"] == 1
    assert [r.value for r in _rows()] == [71]


async def test_times_without_an_offset_are_in_the_server_timezone(client, auth_headers):
    await _upload(client, auth_headers, [_sample(70, date="2026-12-11T07:30:00")])
    [row] = _rows()
    local = datetime.combine(NOW.date() - timedelta(days=1), time(7, 30), get_settings().timezone)
    assert row.measured_at == local


async def test_upload_past_the_limit_stores_nothing(client, auth_headers, monkeypatch):
    monkeypatch.setattr(apple_health, "MAX_PER_USER", 2)
    await _upload(client, auth_headers, [_sample(70, id="a")])
    r = await _upload(
        client, auth_headers, [_sample(71, id="a"), _sample(72, id="b"), _sample(73, id="c")],
        status=422,
    )  # fmt: skip
    assert "more than 2" in r["detail"]
    assert [row.value for row in _rows()] == [70]
    # Replacing what's there is fine at the limit.
    await _upload(client, auth_headers, [_sample(74, id="a"), _sample(75, id="b")])


async def test_upload_size_is_capped(client, auth_headers):
    samples = [_sample(70, id=str(i)) for i in range(1001)]
    await _upload(client, auth_headers, samples, status=422)


# --- Keys --------------------------------------------------------------------------------


async def test_an_apple_health_key_uploads_as_its_owner_and_does_nothing_else(client, auth_headers):
    key = {"Authorization": f"Bearer {_key()}"}
    assert (await _upload(client, key, [_sample(70)]))["stored"] == 1
    with sync_session() as s:
        user = s.exec(select(User)).one()
    assert _rows()[0].user_id == user.id
    # It can't read, add by hand, or stand in for a login anywhere else.
    assert (await client.get(f"{API}/measurements", headers=key)).status_code == 401
    r = await client.post(f"{API}/measurements", headers=key, json={"kind": "weight", "value": 70})
    assert r.status_code == 401
    assert (await client.get("/api/v1/users/me", headers=key)).status_code == 401


async def test_other_keys_and_bad_tokens_cant_upload(client, auth_headers):
    with sync_session() as s:
        user = s.exec(select(User)).one()
        user.is_superuser = True
        s.add(user)
        s.commit()
    metrics_key = {"Authorization": f"Bearer {_key([ApiKeyScope.metrics])}"}
    await _upload(client, metrics_key, [_sample(70)], status=401)
    await _upload(client, {"Authorization": "Bearer tk_nope_nope"}, [_sample(70)], status=401)
    await _upload(client, {"Authorization": "Bearer not-a-token"}, [_sample(70)], status=401)
    await _upload(client, {}, [_sample(70)], status=401)
    # A revoked key stops at once; so does one whose owner is deactivated.
    key = _key()
    headers = {"Authorization": f"Bearer {key}"}
    await _upload(client, headers, [_sample(70)])
    with sync_session() as s:
        user = s.exec(select(User)).one()
        user.is_active = False
        s.add(user)
        s.commit()
    await _upload(client, headers, [_sample(71)], status=401)


# --- By hand, listing, deleting ---------------------------------------------------------


async def test_add_list_and_delete_by_hand(client, auth_headers):
    r = await client.post(
        f"{API}/measurements",
        headers=auth_headers,
        json={"kind": "waist", "value": 32, "unit": "in", "measured_at": "2026-12-10T08:00:00"},
    )
    assert r.status_code == 201, r.text
    added = r.json()
    assert added["kind"] == "waist" and added["unit"] == "m" and added["source"] == "manual"
    assert added["value"] == pytest.approx(0.8128) and added["sample_id"] is None
    await _upload(client, auth_headers, [_sample(70)])

    listed = (await client.get(f"{API}/measurements", headers=auth_headers)).json()
    assert [m["kind"] for m in listed] == ["weight", "waist"]  # newest first
    only = await client.get(f"{API}/measurements?kind=waist", headers=auth_headers)
    assert [m["id"] for m in only.json()] == [added["id"]]
    after = await client.get(f"{API}/measurements?after=2026-12-11", headers=auth_headers)
    assert [m["kind"] for m in after.json()] == ["weight"]

    r = await client.delete(f"{API}/measurements/{added['id']}", headers=auth_headers)
    assert r.status_code == 204
    r = await client.delete(f"{API}/measurements/{added['id']}", headers=auth_headers)
    assert r.status_code == 404


@pytest.mark.parametrize(
    ("body", "error"),
    [
        ({"kind": "weight", "value": 0.5}, "outside"),
        ({"kind": "weight", "value": 70, "unit": "%"}, "can't be in"),
        ({"kind": "height", "value": 1.8, "measured_at": "2026-12-20T08:00:00Z"}, "future"),
    ],
)
async def test_by_hand_refuses_what_it_cant_store(client, auth_headers, body, error):
    r = await client.post(f"{API}/measurements", headers=auth_headers, json=body)
    assert r.status_code == 422 and error in r.json()["detail"]


async def test_nan_and_unknown_kinds_are_refused(client, auth_headers):
    r = await client.post(
        f"{API}/measurements", headers=auth_headers, json={"kind": "steps", "value": 1}
    )
    assert r.status_code == 422
    r = await client.post(
        f"{API}/samples",
        headers={**auth_headers, "Content-Type": "application/json"},
        content=b'{"samples": [{"type": "weight", "value": NaN, "date": "2026-12-11"},'
        b' {"type": "weight", "value": Infinity, "date": "2026-12-11"}]}',
    )
    assert r.status_code == 200
    assert [e["error"] for e in r.json()["refused"]] == ["Weight must be a number."] * 2
    assert _rows() == []


async def test_kinds_lists_each_with_its_units(client, auth_headers):
    kinds = (await client.get(f"{API}/kinds", headers=auth_headers)).json()
    assert [k["kind"] for k in kinds] == [k.value for k in KINDS]
    weight = kinds[0]
    assert weight["healthkit"] == "HKQuantityTypeIdentifierBodyMass"
    assert (weight["unit"], weight["units"]) == ("kg", ["kg", "g", "lb", "st"])


def test_every_kind_has_a_unique_healthkit_type_and_a_sensible_range():
    assert set(KINDS) == set(MeasurementKind)
    assert len({info.healthkit for info in KINDS.values()}) == len(KINDS)
    assert all(0 < info.low < info.high for info in KINDS.values())


async def test_measurements_stay_their_owners(app, client, auth_headers):
    await _upload(client, auth_headers, [_sample(70)])
    [row] = _rows()
    async with await other_client(app) as other:
        await other.post(
            "/api/v1/auth/register", json={"email": "b@example.com", "password": "hunter2hunter2"}
        )
        login = await other.post(
            "/api/v1/auth/login", data={"username": "b@example.com", "password": "hunter2hunter2"}
        )
        theirs = {"Authorization": f"Bearer {login.json()['access_token']}"}
        assert (await other.get(f"{API}/measurements", headers=theirs)).json() == []
        r = await other.delete(f"{API}/measurements/{row.id}", headers=theirs)
        assert r.status_code == 404
        # Their upload with the same sample id is theirs, and leaves this one alone.
        await _upload(other, theirs, [_sample(90)])
    assert sorted(r.value for r in _rows()) == [70, 90]


# --- client_id: retries don't store duplicates (issue #48) --------------------------------

CLIENT_ID = "7A0C6E9E-5B9B-4C43-9C8F-0D0B3C1E2F11"


async def _add(client, headers, **body):
    return await client.post(
        f"{API}/measurements", headers=headers, json={"kind": "weight", "value": 72.5, **body}
    )


async def test_a_retry_with_the_same_client_id_returns_the_first(client, auth_headers):
    first = await _add(client, auth_headers, client_id=CLIENT_ID)
    assert first.status_code == 201, first.text
    assert first.json()["client_id"] == CLIENT_ID
    # Sent again (its answer was lost): the same one, 200, nothing stored, even if the rest
    # differs (it's the same measurement to the client).
    again = await _add(client, auth_headers, client_id=CLIENT_ID, value=80)
    assert again.status_code == 200 and again.json() == first.json()
    assert [(r.value, r.client_id) for r in _rows()] == [(72.5, CLIENT_ID)]
    listed = (await client.get(f"{API}/measurements", headers=auth_headers)).json()
    assert [m["client_id"] for m in listed] == [CLIENT_ID]


async def test_without_a_client_id_each_add_is_new(client, auth_headers):
    """Clients that don't send one work as before; different ids are different measurements."""
    for body in ({}, {}, {"client_id": "a"}, {"client_id": "b"}):
        r = await _add(client, auth_headers, **body)
        assert r.status_code == 201, r.text
    assert sorted((r.client_id or "") for r in _rows()) == ["", "", "a", "b"]


async def test_a_retry_isnt_refused_by_what_changed_since(client, auth_headers, monkeypatch):
    """The first one is found before anything is checked: a retry gets it back even once the
    user is at the limit (or the time has moved on)."""
    assert (await _add(client, auth_headers, client_id=CLIENT_ID)).status_code == 201
    monkeypatch.setattr(apple_health, "MAX_PER_USER", 1)
    assert (await _add(client, auth_headers, client_id=CLIENT_ID)).status_code == 200
    assert (await _add(client, auth_headers, client_id="other")).status_code == 422


async def test_two_copies_at_once_store_one(client, auth_headers, monkeypatch):
    """Two copies of one request at the same moment: neither finds the other first, the
    unique (user_id, client_id) lets one in, and the other gets it back."""
    first = await _add(client, auth_headers, client_id=CLIENT_ID)
    missed = []

    async def not_yet(*args, **kwargs):  # the other copy hasn't committed when this looks
        if not missed:
            missed.append(True)
            return None
        return await real(*args, **kwargs)

    real = apple_health._by_client_id
    monkeypatch.setattr(apple_health, "_by_client_id", not_yet)
    again = await _add(client, auth_headers, client_id=CLIENT_ID)
    assert again.status_code == 200 and again.json()["id"] == first.json()["id"]
    assert len(_rows()) == 1


async def test_two_copies_at_once_at_the_limit_store_one(client, auth_headers, monkeypatch):
    """At the limit, a copy that missed the other on its first look (it hadn't committed yet)
    counts it, and gets it back rather than a refusal (Bugbot on #49)."""
    first = await _add(client, auth_headers, client_id=CLIENT_ID)
    monkeypatch.setattr(apple_health, "MAX_PER_USER", 1)  # the first copy fills it
    missed = []

    async def not_yet(*args, **kwargs):
        if not missed:
            missed.append(True)
            return None
        return await real(*args, **kwargs)

    real = apple_health._by_client_id
    monkeypatch.setattr(apple_health, "_by_client_id", not_yet)
    again = await _add(client, auth_headers, client_id=CLIENT_ID)
    assert again.status_code == 200 and again.json()["id"] == first.json()["id"]
    assert len(_rows()) == 1


async def test_client_ids_are_per_user(app, client, auth_headers):
    await _add(client, auth_headers, client_id=CLIENT_ID)
    async with await other_client(app) as other:
        await other.post(
            "/api/v1/auth/register", json={"email": "b@example.com", "password": "hunter2hunter2"}
        )
        login = await other.post(
            "/api/v1/auth/login", data={"username": "b@example.com", "password": "hunter2hunter2"}
        )
        theirs = {"Authorization": f"Bearer {login.json()['access_token']}"}
        r = await _add(other, theirs, client_id=CLIENT_ID, value=90)
        assert r.status_code == 201 and r.json()["value"] == 90  # theirs, not this user's
    assert sorted(r.value for r in _rows()) == [72.5, 90]


@pytest.mark.parametrize("client_id", ["", "x" * 101])
async def test_client_ids_must_fit(client, auth_headers, client_id):
    assert (await _add(client, auth_headers, client_id=client_id)).status_code == 422


# --- Pages -------------------------------------------------------------------------------


async def test_measurements_page_adds_charts_and_deletes(client):
    await signup(client)
    r = await client.get("/measurements")
    assert r.status_code == 200 and "none yet" in r.text
    # Typed in the user's units: imperial here.
    await client.post("/settings/preferences", data={"units": "imperial", "csrf": csrf(client)})
    for value, when in (("165", "2026-12-01T08:00"), ("163.5", "")):
        r = await client.post(
            "/measurements",
            data={"kind": "weight", "value": value, "measured_at": when, "csrf": csrf(client)},
        )
        assert r.status_code == 303
        assert r.headers["location"] == "/measurements?kind=weight&msg=measurement_added"
    rows = _rows()
    assert sorted(round(r.value, 2) for r in rows) == [74.16, 74.84]
    page = (await client.get("/measurements?kind=weight")).text
    assert "163.5 lb" in page and "165.0 lb" in page
    assert 'class="line"' in page and page.count('class="dot"') == 2
    assert "Added here by hand" in page

    r = await client.post(
        "/measurements",
        data={"kind": "weight", "value": "heavy", "measured_at": "", "csrf": csrf(client)},
    )
    assert r.status_code == 400 and "isn&#39;t a number" in r.text and 'value="heavy"' in r.text

    r = await client.post(f"/measurements/{rows[0].id}/delete", data={"csrf": csrf(client)})
    assert r.headers["location"] == "/measurements?kind=weight&msg=measurement_deleted"
    assert len(_rows()) == 1


async def test_measurements_pages_are_their_owners(app, client):
    await signup(client)
    await client.post(
        "/measurements",
        data={"kind": "height", "value": "180", "measured_at": "", "csrf": csrf(client)},
    )
    [row] = _rows()
    async with await other_client(app) as other:
        await signup(other, "b@example.com")
        assert "none yet" in (await other.get("/measurements?kind=height")).text
        r = await other.post(f"/measurements/{row.id}/delete", data={"csrf": csrf(other)})
        assert r.status_code == 404
    assert len(_rows()) == 1


async def test_users_make_and_revoke_their_own_health_keys(app, client):
    await signup(client)
    page = (await client.get("/integrations")).text
    assert 'id="apple-health"' in page and "/api/v1/apple-health/samples" in page
    r = await client.post(
        "/integrations/apple-health/keys", data={"name": "Shortcut", "csrf": csrf(client)}
    )
    assert r.status_code == 200 and r.headers["cache-control"] == "no-store"
    key = r.text.split('class="key" type="text" value="')[1].split('"')[0]
    assert key.startswith("tk_")
    # With a Copy button (shown by app.js) naming the box.
    assert 'id="new-health-key"' in r.text
    copy = '<button type="button" class="secondary-btn" data-copy="new-health-key" hidden>'
    assert copy in r.text
    with sync_session() as s:
        row = s.exec(select(ApiKey)).one()
    assert row.scopes == ["apple_health"]
    assert (await _upload(client, {"Authorization": f"Bearer {key}"}, [_sample(70)]))["stored"]
    # Shown once: the page lists it by name and prefix only.
    page = (await client.get("/integrations")).text
    assert key not in page and row.prefix in page

    async with await other_client(app) as other:
        await signup(other, "b@example.com")
        assert row.prefix not in (await other.get("/integrations")).text
        r = await other.post(
            f"/integrations/apple-health/keys/{row.id}/revoke", data={"csrf": csrf(other)}
        )
        assert r.status_code == 404

    r = await client.post(
        f"/integrations/apple-health/keys/{row.id}/revoke", data={"csrf": csrf(client)}
    )
    assert r.headers["location"] == "/integrations?msg=health_key_revoked#apple-health"
    await _upload(client, {"Authorization": f"Bearer {key}"}, [_sample(71)], status=401)


async def test_health_keys_are_capped(client):
    await signup(client)
    for i in range(OWN_MAX):
        r = await client.post(
            "/integrations/apple-health/keys", data={"name": f"k{i}", "csrf": csrf(client)}
        )
        assert r.status_code == 200
    assert "the most keys allowed" in r.text
    r = await client.post(
        "/integrations/apple-health/keys", data={"name": "one more", "csrf": csrf(client)}
    )
    assert r.status_code == 400 and f"You have {OWN_MAX} keys" in r.text


def test_charts_label_the_values_recorded_even_when_flat():
    from app.web import charts

    def chart(*values: float) -> charts.LineChart:
        points = [(NOW - timedelta(days=len(values) - i), v) for i, v in enumerate(values)]
        made = charts.line_chart(points, lambda v: f"{v:g}", lambda t: t.date().isoformat())
        assert made is not None
        return made

    rising = chart(70, 72, 71)
    assert (rising.max_label, rising.min_label) == ("72", "70")
    assert rising.top < rising.baseline
    assert [d.y for d in rising.dots][1] == rising.top
    # One value, or all equal: that value, one grid line, the line across the middle.
    for flat in (chart(70), chart(70, 70)):
        assert (flat.max_label, flat.min_label) == ("70", "70")
        assert flat.top == flat.baseline == flat.dots[0].y
        assert charts.CHART_HEIGHT * 0.3 < flat.top < charts.CHART_HEIGHT * 0.7
    # One measurement's date is shown once, not at both ends.
    assert (chart(70).start_label, chart(70).end_label) == (
        (NOW - timedelta(days=1)).date().isoformat(),
        "",
    )
    assert rising.end_label == (NOW - timedelta(days=1)).date().isoformat()


async def test_the_form_says_which_time_zone_it_reads(client):
    await signup(client)
    page = (await client.get("/measurements")).text
    assert f"time zone, {get_settings().timezone}" in page


async def test_deleted_ids_are_capped_like_sample_ids(client, auth_headers):
    await _upload(client, auth_headers, deleted=["x" * 101], status=422)
    await _upload(client, auth_headers, deleted=["x" * 100])


async def test_the_page_says_where_each_measurement_came_from(client):
    await signup(client)
    with sync_session() as s:
        user = s.exec(select(User)).one()
        for i, name in enumerate(("RENPHO", None)):
            s.add(
                AppleHealthMeasurement(
                    user_id=user.id, kind="weight", value=70 + i, source="health",
                    measured_at=NOW - timedelta(days=i + 1), sample_id=f"s{i}", source_name=name,
                )
            )  # fmt: skip
        s.commit()
    await client.post(
        "/measurements",
        data={"kind": "weight", "value": "72", "measured_at": "", "csrf": csrf(client)},
    )
    page = (await client.get("/measurements?kind=weight")).text
    rows = page.split('id="chart"')[1]
    assert 'RENPHO<span class="muted">, via Apple Health</span>' in rows
    assert '<td class="nowrap">Apple Health</td>' in rows
    assert "Added here by hand" in rows


async def test_units_changed_while_the_form_was_open(client):
    """A measurement is in the unit the form showed, whatever the user's is by then."""
    await signup(client)
    token = {"csrf": csrf(client)}
    await client.post("/settings/preferences", data=token | {"units": "imperial"})
    page = (await client.get("/measurements")).text
    assert '<input type="hidden" name="units" value="imperial">' in page
    await client.post("/settings/preferences", data=token | {"units": "metric"})
    form = token | {"kind": "weight", "units": "imperial"}
    r = await client.post("/measurements", data=form | {"value": "heavy"})
    assert r.status_code == 400 and "Weight (lb)" in r.text and 'value="imperial"' in r.text
    r = await client.post("/measurements", data=form | {"value": "150"})
    assert r.status_code == 303
    with sync_session() as s:
        stored = s.exec(select(AppleHealthMeasurement)).one()
    assert stored.value == pytest.approx(68.04, abs=0.01)
