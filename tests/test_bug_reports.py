"""Bug reports from the phone app: sending one (POST /bug-reports, safe to send again), the
limits, secrets hidden again, and reading and deleting them on Admin (API and GUI)."""

import base64

import pytest
from sqlmodel import select

from app.core.db import sync_session
from app.models import BugReport, User
from app.models.bug_report import REPORT_MAX_BYTES, SUMMARY_MAX, BugReportCreate
from app.services import bug_reports
from tests.test_web import csrf, make_superuser, other_client, signup

API = "/api/v1/bug-reports"
ADMIN = "/api/v1/admin/bug-reports"
CLIENT_ID = "8C1D3F2B-4F0B-6E4A-9A7C-2D5E8F1A3B6C"
REPORT = "# Terminator bug report\n\n## Logs\n\n2026-12-17T08:30:00Z [sync] notice: done\n"


def _stored() -> list[BugReport]:
    with sync_session() as s:
        return list(s.exec(select(BugReport)).all())


async def _send(client, headers, **body):
    return await client.post(API, headers=headers, json={"report": REPORT, **body})


async def _other_headers(other) -> dict[str, str]:
    await other.post(
        "/api/v1/auth/register", json={"email": "other@example.com", "password": "x" * 12}
    )
    login = await other.post(
        "/api/v1/auth/login", data={"username": "other@example.com", "password": "x" * 12}
    )
    return {"Authorization": f"Bearer {login.json()['access_token']}"}


async def test_send_one(client, auth_headers):
    r = await _send(client, auth_headers, summary="  Steps are wrong.  ", app_version="1.4.0 (12)")
    assert r.status_code == 201
    body = r.json()
    assert body["summary"] == "Steps are wrong." and body["app_version"] == "1.4.0 (12)"
    assert body["client_id"] is None and "report" not in body
    [stored] = _stored()
    assert stored.report == REPORT and str(stored.id) == body["id"]
    # Without a client_id, each request stores one.
    assert (await _send(client, auth_headers)).status_code == 201
    assert len(_stored()) == 2


async def test_a_login_is_needed(client):
    assert (await client.post(API, json={"report": REPORT})).status_code == 401


@pytest.mark.parametrize(
    "body",
    [
        {"report": ""},
        {"report": "x" * (REPORT_MAX_BYTES + 1)},
        {"report": "x", "summary": "x" * 4001},
        {"report": "x", "app_version": "x" * 51},
        {"report": "x", "client_id": ""},
        {"report": "x", "client_id": "x" * 101},
    ],
)
async def test_what_doesnt_fit_is_refused(client, auth_headers, body):
    assert (await client.post(API, headers=auth_headers, json=body)).status_code == 422
    assert _stored() == []


async def test_secrets_are_hidden_again(client, auth_headers):
    # Made up, and built here so nothing secret-looking sits in the source.
    made_up = "_".join(("tk", "0123456789ab", "A" * 43))
    jwt = ".".join(
        base64.urlsafe_b64encode(part).decode().rstrip("=")
        for part in (b'{"alg":"HS256"}', b'{"sub":"x"}', b"signature")
    )
    push = "ab" * 32
    text = f"key {made_up}\njwt {jwt}\nheader: Bearer abc.def-ghi\ntoken {push}\nfine: 1234\n"
    await _send(client, auth_headers, summary=f"pasted {made_up}", report=text)
    [stored] = _stored()
    assert stored.report == (
        "key <api key>\njwt <token>\nheader: Bearer <token>\ntoken <push token>\nfine: 1234\n"
    )
    assert stored.summary == "pasted <api key>"


async def test_sending_one_again_gets_the_first_back(client, auth_headers, app):
    first = await _send(client, auth_headers, summary="First", client_id=CLIENT_ID)
    assert first.status_code == 201 and first.json()["client_id"] == CLIENT_ID
    again = await _send(client, auth_headers, summary="Changed", client_id=CLIENT_ID)
    assert again.status_code == 200 and again.json() == first.json()
    assert len(_stored()) == 1
    # Each user's own: the same id from someone else is their report.
    async with await other_client(app) as other:
        theirs = await _send(other, await _other_headers(other), client_id=CLIENT_ID)
        assert theirs.status_code == 201 and theirs.json()["id"] != first.json()["id"]
    assert len(_stored()) == 2


async def test_a_day_s_limit(client, auth_headers, monkeypatch):
    monkeypatch.setattr(bug_reports, "PER_DAY", 2)
    assert (await _send(client, auth_headers, client_id="a")).status_code == 201
    assert (await _send(client, auth_headers)).status_code == 201
    r = await _send(client, auth_headers)
    assert r.status_code == 429 and 0 < int(r.headers["Retry-After"]) <= bug_reports.DAY_S
    # A retry of one stored still gets its answer, and isn't counted.
    assert (await _send(client, auth_headers, client_id="a")).status_code == 200
    assert len(_stored()) == 2


async def test_the_most_stored(client, auth_headers, monkeypatch):
    monkeypatch.setattr(bug_reports, "MAX_STORED", 2)
    assert (await _send(client, auth_headers, client_id="a")).status_code == 201
    assert (await _send(client, auth_headers)).status_code == 201
    r = await _send(client, auth_headers)
    assert r.status_code == 409 and "2 bug reports waiting" in r.text
    assert (await _send(client, auth_headers, client_id="a")).status_code == 200
    # Refused ones aren't counted against the day: once one is deleted, sending works again.
    monkeypatch.setattr(bug_reports, "PER_DAY", 3)
    with sync_session() as s:
        s.delete(s.exec(select(BugReport).where(BugReport.client_id == "a")).one())
        s.commit()
    assert (await _send(client, auth_headers)).status_code == 201


def _missing_once(monkeypatch) -> None:
    """The other copy hasn't committed when this one first looks."""
    real = bug_reports._by_client_id
    missed: list[bool] = []

    async def not_yet(*args, **kwargs):
        if not missed:
            missed.append(True)
            return None
        return await real(*args, **kwargs)

    monkeypatch.setattr(bug_reports, "_by_client_id", not_yet)


@pytest.mark.parametrize("at_the_limit", [False, True])
async def test_two_copies_at_once_store_one(client, auth_headers, monkeypatch, at_the_limit):
    first = (await _send(client, auth_headers, client_id=CLIENT_ID)).json()
    if at_the_limit:
        monkeypatch.setattr(bug_reports, "MAX_STORED", 1)  # the first copy fills it
    _missing_once(monkeypatch)
    again = await _send(client, auth_headers, client_id=CLIENT_ID)
    assert again.status_code == 200 and again.json()["id"] == first["id"]
    assert len(_stored()) == 1


# --- Admin ---------------------------------------------------------------------------------


async def test_admin_api(client, auth_headers):
    sent = (await _send(client, auth_headers, summary="Steps", app_version="1.4.0")).json()
    assert (await client.get(ADMIN, headers=auth_headers)).status_code == 403
    assert (await client.get(f"{ADMIN}/{sent['id']}", headers=auth_headers)).status_code == 403
    r = await client.delete(f"{ADMIN}/{sent['id']}", headers=auth_headers)
    assert r.status_code == 403
    make_superuser()
    [listed] = (await client.get(ADMIN, headers=auth_headers)).json()
    assert listed["email"] == "runner@example.com" and listed["size"] == len(REPORT)
    assert listed["summary"] == "Steps" and "report" not in listed
    one = (await client.get(f"{ADMIN}/{sent['id']}", headers=auth_headers)).json()
    assert one["report"] == REPORT
    r = await client.delete(f"{ADMIN}/{sent['id']}", headers=auth_headers)
    assert r.status_code == 204
    assert (await client.get(f"{ADMIN}/{sent['id']}", headers=auth_headers)).status_code == 404
    assert (await client.delete(f"{ADMIN}/{sent['id']}", headers=auth_headers)).status_code == 404
    assert _stored() == []


def _add_report(summary: str = "The Home tab is blank") -> BugReport:
    with sync_session() as s:
        user = s.exec(select(User).where(User.email == "runner@example.com")).one()
        report = BugReport(user_id=user.id, summary=summary, report=REPORT, app_version="1.4.0")
        s.add(report)
        s.commit()
        s.refresh(report)
        return report


async def test_admin_pages(client):
    await signup(client)
    report = _add_report()
    assert (await client.get("/admin/bug-reports")).status_code == 403
    assert (await client.get(f"/admin/bug-reports/{report.id}")).status_code == 403
    make_superuser()
    page = (await client.get("/admin/bug-reports")).text
    assert 'href="/admin/bug-reports"' in page  # the tab
    assert f'href="/admin/bug-reports/{report.id}"' in page
    assert "The Home tab is blank" in page and "runner@example.com" in page
    r = await client.get(f"/admin/bug-reports/{report.id}")
    assert r.headers["Cache-Control"] == "no-store"
    assert "[sync] notice: done" in r.text
    url = f"/admin/bug-reports/{report.id}/delete"
    assert (await client.post(url)).status_code == 403  # no CSRF token
    r = await client.post(url, data={"csrf": csrf(client)})
    assert r.status_code == 303 and r.headers["location"].startswith("/admin/bug-reports")
    assert "msg=bug_report_deleted" in r.headers["location"]
    assert _stored() == []
    assert "No bug reports." in (await client.get("/admin/bug-reports")).text
    r = await client.post(url, data={"csrf": csrf(client)})
    assert r.status_code == 404


async def test_admin_page_escapes_what_users_wrote(client):
    await signup(client)
    make_superuser()
    report = _add_report(summary="<script>alert(1)</script>")
    for url in ("/admin/bug-reports", f"/admin/bug-reports/{report.id}"):
        page = (await client.get(url)).text
        assert "<script>alert(1)</script>" not in page
        assert "&lt;script&gt;" in page


async def test_the_limit_is_in_bytes(client, auth_headers):
    """What the proxies count: 4-byte characters fill it four times as fast."""
    fits = "🏃" * (REPORT_MAX_BYTES // 4)
    assert (await _send(client, auth_headers, report=fits)).status_code == 201
    r = await _send(client, auth_headers, report=fits + "🏃")
    assert r.status_code == 422 and "400,000 bytes" in r.text


async def test_a_summary_lengthened_by_redacting_still_fits(client, auth_headers):
    summary = ("Bearer x " * 500)[:SUMMARY_MAX]
    assert (await _send(client, auth_headers, summary=summary)).status_code == 201
    [stored] = _stored()
    assert len(stored.summary) == SUMMARY_MAX and stored.summary.startswith("Bearer <token> ")


async def _at_once(first: BugReportCreate, second: BugReportCreate) -> list[object]:
    """Store two reports from the same user in two sessions, the second starting while the
    first has inserted its row but not yet committed it (its commit is slowed). Returns what
    each gave: (report, new) or the BugReportError."""
    import asyncio

    import fakeredis

    from app.core.db import _async_sessionmaker

    with sync_session() as s:
        user_id = s.exec(select(User.id).where(User.email == "runner@example.com")).one()
    redis = fakeredis.FakeRedis()
    make = _async_sessionmaker()

    async def store(new: BugReportCreate, slow: bool) -> object:
        async with make() as session:
            if slow:
                commit = session.commit

                async def slow_commit() -> None:
                    await asyncio.sleep(0.5)
                    await commit()

                session.commit = slow_commit  # type: ignore[method-assign]
            else:
                await asyncio.sleep(0.2)  # the first has inserted by now
            try:
                return await bug_reports.create(session, redis, user_id, new)
            except bug_reports.BugReportError as error:
                return error

    return list(await asyncio.gather(store(first, True), store(second, False)))


async def test_a_retry_while_the_first_is_being_stored_waits_for_it(auth_headers, monkeypatch):
    """A retry arriving before the first copy is committed waits for it (a lock on the user)
    and gets it back, rather than a refusal at the day's limit."""
    monkeypatch.setattr(bug_reports, "PER_DAY", 1)
    copy = BugReportCreate(report=REPORT, client_id=CLIENT_ID)
    (first, new), (again, again_new) = await _at_once(copy, copy)  # type: ignore[misc]
    assert (new, again_new) == (True, False) and again.id == first.id
    assert len(_stored()) == 1


async def test_reports_at_once_stay_within_the_most_stored(auth_headers, monkeypatch):
    monkeypatch.setattr(bug_reports, "MAX_STORED", 1)
    stored, refused = await _at_once(BugReportCreate(report=REPORT), BugReportCreate(report=REPORT))
    assert isinstance(stored, tuple) and stored[1] is True
    assert isinstance(refused, bug_reports.BugReportError) and refused.kind == "full"
    assert len(_stored()) == 1


# --- Crash reports the app sends on its own (source="crash_report", #120) ----------------------


async def test_a_crash_report_is_stored_as_one(client, auth_headers):
    r = await _send(client, auth_headers, source="crash_report", client_id="metrickit-" + "a" * 32)
    assert r.status_code == 201 and r.json()["source"] == "crash_report"
    assert (await _send(client, auth_headers)).json()["source"] == "user"  # the default
    assert sorted(b.source for b in _stored()) == ["crash_report", "user"]
    r = await _send(client, auth_headers, source="something_else")
    assert r.status_code == 422


async def test_crash_reports_never_use_up_a_persons_room(client, auth_headers, monkeypatch):
    """Each source has its own limits: crash reports filling theirs (a crash loop) leave the
    person's room alone, and the other way round. Nothing is deleted to make room."""
    monkeypatch.setattr(bug_reports, "CRASH_MAX_STORED", 2)
    monkeypatch.setattr(bug_reports, "MAX_STORED", 2)
    for _ in range(2):
        assert (await _send(client, auth_headers, source="crash_report")).status_code == 201
    r = await _send(client, auth_headers, source="crash_report")
    assert r.status_code == 409 and "2 crash reports waiting" in r.text
    # The person still has all their room, and filling it leaves the crash reports alone.
    for _ in range(2):
        assert (await _send(client, auth_headers, summary="Mine")).status_code == 201
    r = await _send(client, auth_headers)
    assert r.status_code == 409 and "2 bug reports waiting" in r.text
    assert len(_stored()) == 4


async def test_crash_reports_have_a_day_of_their_own(client, auth_headers, monkeypatch):
    monkeypatch.setattr(bug_reports, "CRASH_PER_DAY", 1)
    monkeypatch.setattr(bug_reports, "PER_DAY", 1)
    assert (await _send(client, auth_headers, source="crash_report")).status_code == 201
    r = await _send(client, auth_headers, source="crash_report")
    assert r.status_code == 429 and "crash reports today" in r.text
    assert (await _send(client, auth_headers)).status_code == 201  # a person's: their own day
    assert (await _send(client, auth_headers)).status_code == 429


async def test_crash_reports_at_once_stay_within_their_most_stored(auth_headers, monkeypatch):
    monkeypatch.setattr(bug_reports, "CRASH_MAX_STORED", 1)
    crash = BugReportCreate(report=REPORT, source="crash_report")
    stored, refused = await _at_once(crash, crash)
    assert isinstance(stored, tuple) and stored[1] is True
    assert isinstance(refused, bug_reports.BugReportError) and refused.kind == "full"
    assert refused.source == "crash_report"


async def test_admin_shows_which_are_crash_reports(client, auth_headers):
    await _send(client, auth_headers, summary="Sent by the app: it crashed", source="crash_report")
    await _send(client, auth_headers, summary="Steps are wrong")
    make_superuser()
    listed = (await client.get(ADMIN, headers=auth_headers)).json()
    assert {r["summary"]: r["source"] for r in listed} == {
        "Sent by the app: it crashed": "crash_report",
        "Steps are wrong": "user",
    }
    crash = next(r for r in listed if r["source"] == "crash_report")
    assert (await client.get(f"{ADMIN}/{crash['id']}", headers=auth_headers)).json()[
        "source"
    ] == "crash_report"


async def test_admin_pages_mark_crash_reports(client):
    await signup(client)
    make_superuser()
    report = _add_report()
    page = (await client.get("/admin/bug-reports")).text
    assert '<span class="tag">Crash report</span> The Home' not in page
    with sync_session() as s:
        row = s.get(BugReport, report.id)
        row.source = "crash_report"
        s.add(row)
        s.commit()
    page = (await client.get("/admin/bug-reports")).text
    assert '<span class="tag">Crash report</span> The Home tab is blank' in page
    detail = (await client.get(f"/admin/bug-reports/{report.id}")).text
    assert "The app, from a crash report iOS made" in detail
