# Activity follow-ups

Follow-ups are work that starts by itself when a **new** activity arrives (from a sync or a
Strava webhook event), as background jobs of their own. Full details are always fetched (one
Strava call each). The rest are optional. Weather and air
quality: every user turns on the ones they want, a superuser can turn either off for everyone,
and the server has to be set up for it. Outbound webhooks: a user adds them for their own
activities, and a superuser can turn them all off for everyone.

| Follow-up | What it adds | Server setup | Status |
| --- | --- | --- | --- |
| [Full details](full-details.md) | Calories, temperature, perceived exertion, the description, and in `raw` laps, splits, best efforts and more | none | built |
| [Weather](weather-and-air-quality.md#weather-national-weather-service) | The weather at the start: conditions, temperature, humidity, dew point, wind | `NWS_USER_AGENT` | built |
| [Air quality](weather-and-air-quality.md#air-quality-epa-airnow) | The AQI at the start, its category and pollutant | `AIRNOW_API_KEY` | built |
| [Open-Meteo](weather-and-air-quality.md#open-meteo-worldwide-modelled) | Its weather and air quality too, worldwide, from models, beside the others | `OPEN_METEO` | built |
| [Outbound webhooks](webhooks.md) | POSTs each new activity (with its weather and air quality) to URLs you choose, signed | none (`WEBHOOKS_ALLOW_PRIVATE` optional) | built |

Results show on the activity page under "Conditions at the start", and in the API:

```bash
curl -s localhost:8847/api/v1/activities/<id>/conditions -H "Authorization: Bearer $TOKEN"
# {"weather": {"provider": "nws", "station_id": "KNYC", "temperature_c": 5.0, ...,
#   "source": "National Weather Service"},
#  "air_quality": {"provider": "airnow", "aqi": 57, "category": "Moderate", ...},
#  "weather_sources": [{"provider": "nws", ...}, {"provider": "open_meteo", ...}],
#  "air_quality_sources": [{"provider": "airnow", ...}, {"provider": "open_meteo", ...}]}
```

Every source's answer is kept, a row per activity and source (`provider`: `nws` or
`open_meteo` for weather, `airnow` or `open_meteo` for air quality), and listed in
`weather_sources` and `air_quality_sources`, observations first. `weather` and `air_quality`
are NWS's and AirNow's, as before Open-Meteo (null without one, even when Open-Meteo has an
answer), so their fields mean what they did and readers of those keep working.

Either is `null` when nothing was found (or that follow-up was off).

## Turning follow-ups on and off

Full details have no switches (they're always fetched, within Strava's rate limit). Every
other follow-up runs only when all three of its switches are on:

| Switch | Who | Default |
| --- | --- | --- |
| Set up on the server (its setting, below) | whoever runs the server | off until set |
| On for everyone: Admin › Weather and air quality, or `PATCH /admin/conditions` `{"weather": false}` (`GET /admin/conditions` shows each one's state) | superusers | on |
| On for you: Settings › Weather and air quality, or `PATCH /users/me/preferences` `{"look_up_weather": true, "look_up_air_quality": true}`, and `"look_up_open_meteo": true` for Open-Meteo's of whichever of those is on | each user, per follow-up | **off**, because it sends the activity's start location to that service |

So a superuser can turn one off for everyone while its service isn't working, without anyone
losing their own choice, and each user can have the weather without the air quality (or the
reverse). Jobs check all three again when they run, so turning one off also stops jobs already
queued. Settings tells users when one they turned on is unavailable, and why. The admin
switches live in the `server_settings` table (Postgres, so every process sees them; no row
means the default).

Server settings, in `.env` (both examples, `.env.example` for development and
`docs/deploy/env.example` for servers, list them, commented out):

| Setting | Default | What it does |
| --- | --- | --- |
| `NWS_USER_AGENT` | unset (weather off) | Turns weather on. See [Weather](weather-and-air-quality.md#weather-national-weather-service). |
| `AIRNOW_API_KEY` | unset (air quality off) | Turns air quality on. See [Air quality](weather-and-air-quality.md#air-quality-epa-airnow). |
| `OPEN_METEO` | `false` | Turns Open-Meteo's weather and air quality on (no key). See [Open-Meteo](weather-and-air-quality.md#open-meteo-worldwide-modelled). |
| `OPEN_METEO_API_KEY` | unset (its free API) | A key for its paid API, for commercial use: requests go to its customer servers. |
| `FOLLOWUP_MAX_AGE_DAYS` | `3` (1 to 6) | Only activities that started within this many days get follow-ups. |
| `AIRNOW_HISTORY` | `false` | "Look up missing" also looks up AirNow's air quality for activities up to `AIRNOW_HISTORY_DAYS` old. See [Air quality for older activities](#air-quality-for-older-activities). |
| `AIRNOW_HISTORY_DAYS` | `365` (7 to 3650) | How far back `AIRNOW_HISTORY` reaches. |
| `AIRNOW_HISTORY_PER_HOUR` | `200` (1 to 450) | At most this many older activities' AirNow lookups are queued an hour (UTC), for everyone together. |
| `OPEN_METEO_HISTORY` | `false` | "Look up missing" also looks up Open-Meteo's weather and air quality for activities up to `OPEN_METEO_HISTORY_DAYS` old. See [Open-Meteo for older activities](#open-meteo-for-older-activities). |
| `OPEN_METEO_HISTORY_DAYS` | `365` (7 to 30000) | How far back `OPEN_METEO_HISTORY` reaches. |
| `OPEN_METEO_HISTORY_PER_HOUR` | `200` (1 to 400) | At most this many older activities' Open-Meteo lookups (weather and air quality each count) are queued an hour (UTC), for everyone together. |
| `STRAVA_DETAILS_PER_DAY` | `300` | At most this many background details jobs for older activities start in a UTC day (backfills, the API's `details-job`, retries). See [Full details](full-details.md). |
| `STRAVA_DETAILS_READ_MARGIN` | `150` | Those jobs wait for midnight UTC once Strava's own count of the day's reads is within this many of its limit. See [Full details](full-details.md). |
| `STRAVA_DETAILS_TRICKLE_PERCENT` | `67` | The nightly trickle's share of each day's `STRAVA_DETAILS_PER_DAY`; the rest is kept for people's own backfills. |
| `WEBHOOKS_ALLOW_PRIVATE` | `false` | Lets outbound webhooks reach private addresses (and use plain `http://` there). See [Outbound webhooks](webhooks.md). |

Settings are read when the API and worker start, so after changing `.env` run
`docker compose up -d` on a server (or `make up` locally) to recreate both. A blank value
(`AIRNOW_API_KEY=`) counts as unset.

## How follow-ups run

Syncs and webhook events report activities stored for the first time to
`app/worker/followups.py` (`new_activities`), after they're committed. Each new activity
that's outdoors (not on a trainer, has a start location, an outdoor sport type such as Run,
Ride, Hike or Swim) and recent (`FOLLOWUP_MAX_AGE_DAYS`) gets one job per follow-up that's on
for its owner: `fetch_weather` (NWS), `fetch_air_quality` (AirNow), and with Open-Meteo,
`fetch_open_meteo_weather` and `fetch_open_meteo_air_quality`. Each job re-checks the
switches, looks its data up and stores it in its table (`activity_weather`,
`activity_air_quality`: a row per activity and source, the values in SI columns, what the
source sent in `raw`); running one again just updates its own row.

- **Only new, recent activities.** A full sync of years of activities doesn't send thousands
  of requests. Gaps among recent ones can be filled without Strava (see
  [Looking up missing](#looking-up-missing-weather-and-air-quality)).
- **One at a time per service.** Each follow-up's jobs run one at a time across all users (an
  RQ `RateLimit`), which is polite to free services and keeps well inside AirNow's hourly
  limit.
- **Retries for outages.** When a service fails (down, 5xx), the job is retried after 1
  minute, 10 minutes and 1 hour, then shows as failed in `GET /jobs`
  (`source` `nws`, `airnow` or `open_meteo`; `kind` `weather`, `air_quality`,
  `open_meteo_weather` or `open_meteo_air_quality`). Nothing found (outside the US, no
  station or reporting area nearby; before Open-Meteo's data starts) isn't a failure: nothing
  is stored and nothing is retried.
- **NWS and AirNow are US only**; Open-Meteo covers the world, from models.

## Looking up missing weather and air quality

Follow-ups start only when an activity is stored for the first time, so some recent activities
can lack them: you turned a follow-up on after they synced, a superuser turned one back on or
set up `AIRNOW_API_KEY`, or a lookup failed after its retries. A Strava sync wouldn't help
(the activities aren't new), so a separate action fills the gaps from what's already stored,
**without calling Strava**:

- **Settings › Weather and air quality › Look up missing weather and air quality** (shown
  when one is on for you and available), or `POST /activities/conditions/lookup-missing`:
  your activities.
- **Admin › Jobs › Look up missing for everyone**, or
  `POST /admin/conditions/lookup-missing`: every user's.

Either queues one `lookup_missing` job (one per user, or one for everyone, at a time; asking
again returns it with `"already_queued": true`). It finds outdoor activities with a start
location from the last `FOLLOWUP_MAX_AGE_DAYS` that have no weather or air quality row for a
follow-up their owner turned on, and queues the usual lookup jobs: same job ids (so an
activity already queued isn't queued twice), the same one-at-a-time limits and retries, and
the same three switches, checked again when each runs. Its result says how many activities
and lookups, and how many older ones had to wait or were left out (below): `{"activities": 4,
"queued": 6, "deferred": 0, "tried_before": 0}`. Each source on its own: an activity
with AirNow's air quality but not Open-Meteo's (Open-Meteo turned on later, say) gets only
Open-Meteo's looked up, and the other way round. NWS's weather for older activities is out of
reach: it keeps only about a week of observations. A lookup that found nothing (outside the US, no station nearby) stores nothing,
so those activities count as missing and are looked up again each time, until they're older
than `FOLLOWUP_MAX_AGE_DAYS` (or `AIRNOW_HISTORY_DAYS` and `OPEN_METEO_HISTORY_DAYS`, with
those on).

### Following the lookups

The press's result says what it queued, not what the lookups found: they run afterwards, one
at a time per source, with retries, and with a long history that can take a while.
`GET /activities/conditions/lookup-missing` says where they've got to:

```json
{"asked_at": "2026-12-21T09:30:00Z", "queueing": false,
 "lookups": 8, "waiting": 5, "running": 1, "finished": 2, "failed": 0, "found": 2,
 "done": false,
 "by_kind": {"weather": {"lookups": 4, "found": 2}, "air_quality": {"lookups": 4, "found": 0}}}
```

- `lookups`: every lookup your last press queued (or found already pending), with those of the
  press before that still wait, and older ones it left out as asked before (`tried_before`)
  whose jobs are still pending (Admin's press for everyone may have queued them). What it
  `deferred` to a later hour isn't in it. A press that fails partway still counts what it
  queued.
- `waiting` (for its source's turn, or a retry), `running`, `finished` (found something or
  not), `failed` (out of retries): its job's status. `found`: a reading is stored for it now.
  `by_kind`: per kind (`weather`, `air_quality`, `open_meteo_weather`,
  `open_meteo_air_quality`), how many were asked and found.
- `queueing`: the press itself hasn't run yet, or is being queued (`asked_at` is `null` until
  your first one has run).
  `done`: not queueing, and nothing waiting or running, so there's nothing more to ask.
- `404`: you haven't pressed it, or not within `JOB_RESULT_TTL_S` (a week). Admin's press for
  everyone isn't anyone's to follow.

It reads Redis (the press's list, kept as long as job results, and its jobs' statuses, in one
go) and what's stored (one query per table), never a source; poll it every few seconds at
most, and stop once `done`. A job Redis no longer holds (cleared from Admin › Jobs) counts as
finished.

### Older activities

AirNow and Open-Meteo keep years of data, so they can reach much further back than NWS. Each
has a setting of its own, off by default, its own reach in days, its own number an hour and
its own counter, so one source reaching back never spends the other's.

#### Air quality for older activities

AirNow keeps years of daily readings, so air quality can reach much further back than the
weather. With `AIRNOW_HISTORY` on, "Look up missing" (yours, or Admin's for everyone) also
looks up air quality for outdoor activities up to `AIRNOW_HISTORY_DAYS` old (a year by
default), for users who turned air quality on. Nothing else changes: syncs still queue
lookups only for activities from the last `FOLLOWUP_MAX_AGE_DAYS`, so linking Strava or a full
sync never spends anything on a user's history by itself.

It's **off by default** because of what it costs. Each older activity is one request to
AirNow, on the server's one key (`AIRNOW_API_KEY`), which AirNow allows about 500 requests an
hour; a user with a year of outdoor runs could spend a few hundred with one press. So at most
`AIRNOW_HISTORY_PER_HOUR` (200) older lookups are queued an hour (UTC), for everyone together,
newest activities first; the rest are left for a later press (the result's `deferred`, and
`terminator_air_quality_history_lookups_total{result="deferred"}`). New activities' lookups
don't count against it, and the jobs still run one at a time. Each older activity is asked
about once: one that found nothing (abroad, no monitor nearby) or failed stores nothing, so
it's left out of presses for the next 30 days (`tried_before`) rather than taking the hour's
number every time, ahead of older ones (two presses at once, yours and Admin's, ask about it
once between them). One whose job didn't ask AirNow (turned off before it ran) isn't left
out. A failed one can still be retried from Admin › Jobs. Nothing new is sent: AirNow
already gets an activity's start location when its owner turns air quality on.

To turn it on, with Docker Compose, add to `.env` and recreate the API and worker:

```sh
AIRNOW_HISTORY=true
# AIRNOW_HISTORY_DAYS=365
# AIRNOW_HISTORY_PER_HOUR=200
```

```sh
docker compose up -d
```

On Google Cloud ([Settings](deploy/google-cloud.md#settings)):

```sh
scripts/gcp/settings.sh --project my-project --region us-central1 AIRNOW_HISTORY=true
```

Then each user presses **Settings › Weather and air quality › Look up missing weather and air
quality** (or a superuser presses **Admin › Jobs › Look up missing for everyone**), again an
hour later if some were deferred. Turning it off again stops lookups already queued for older
activities (the jobs check when they run) and keeps what was found.

#### Open-Meteo for older activities

With `OPEN_METEO` and `OPEN_METEO_HISTORY` on, "Look up missing" also looks up Open-Meteo's
weather and air quality for outdoor activities up to `OPEN_METEO_HISTORY_DAYS` old (a year by
default), for users who turned Open-Meteo on (each for whichever of weather and air quality
they have on). Its weather goes back to 1940; its air quality to about 2023 (an activity
before that finds none, once). Syncs still never queue them for a user's history.

It's **off by default** for the same reason: each is one request (weather and air quality
each), and its free API allows 10,000 a day and 5,000 an hour for the whole server, new
activities' lookups included. So at most `OPEN_METEO_HISTORY_PER_HOUR` (200) are queued an
hour (UTC), for everyone together, newest activities first, claimed, given back and asked
about once in 30 days exactly as AirNow's are (above), with
`terminator_open_meteo_history_lookups_total{result}` counting them. At its highest, 400, a
day of presses stays under the free API's 10,000.

To turn it on, with Docker Compose (`OPEN_METEO` too, if it isn't on yet):

```sh
OPEN_METEO=true
OPEN_METEO_HISTORY=true
# OPEN_METEO_HISTORY_DAYS=365
# OPEN_METEO_HISTORY_PER_HOUR=200
```

```sh
docker compose up -d
```

On Google Cloud:

```sh
scripts/gcp/settings.sh --project my-project --region us-central1 OPEN_METEO=true OPEN_METEO_HISTORY=true
```

Then presses of **Look up missing** fill it in, as for AirNow's.

## Adding a follow-up

1. A service in `app/services/` for the third party (sync httpx, tested with
   `httpx.MockTransport`, never the real service), and its settings in `Settings`, in **both**
   env examples and in the server settings table above (`tests/test_env_examples.py` fails
   when an env example misses a setting).
2. A job in `app/worker/followups.py`, queued from `new_activities` with a job id per
   activity, a `RateLimit` and a `Retry`, and registered in `JOB_KINDS`.
3. Its three switches: configured (its setting), an admin switch (a key in
   `services/server_settings.py`) and a per-user opt-in on `User`, all checked in
   `services/conditions.py` when queuing and when running, with
   `test_every_combination_of_switches` extended to cover it.
4. Its table, shown on the activity page and in the API, and a row in the table at the top of
   this section.

## Why our own clients

`app/services/nws.py` and `app/services/airnow.py` are small httpx
clients (a few GET requests each) rather than libraries from PyPI. These were considered:

| Library | Why not (as of December 2026) |
| --- | --- |
| [pyairnow](https://pypi.org/project/pyairnow/) (MIT; Home Assistant uses it) | Async only (aiohttp), and our jobs are sync RQ functions, so each would need its own event loop and the image a second HTTP stack. It wraps current observations and forecasts but **not historical observations**, which most of our lookups use (activities usually sync more than two hours after they start). Its error handling doesn't tell us whether the API key can end up in messages, so we'd still wrap it. It's well kept, though: it followed AirNow's 2026 API, and its code was our reference for the new endpoint and fields. |
| [pynws](https://pypi.org/project/pynws/) (MIT; Home Assistant uses it) | Async only (aiohttp, plus `metar` and `yarl`), and built for *current* conditions: pick a station, fetch its latest observation. We need the observation nearest an activity's start, possibly days ago (`start`/`end` on `/stations/{id}/observations`). It converts wind to km/h where we store m/s, and caches stations in memory where we keep them in Redis for all workers. |
| [noaa-sdk](https://pypi.org/project/noaa-sdk/) | Last released in 2022; looks observations up by zip code, with no time range or unit conversion. |

Owning the clients means noticing when an API changes, as AirNow's did in 2026. A failed
lookup shows in `GET /jobs` as a failed `weather` or `air_quality` job with a message such as
`AirNowError: AirNow answered 404 for /aq/observation/current/ziplatlong` (never the URL or
key), and pyairnow's releases are a good early warning for AirNow changes. Revisit a library
if the jobs become async, or if one covers what we use.
