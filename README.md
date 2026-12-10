# terminator

FastAPI service that links users' Strava accounts and syncs their activities into
Postgres, with background jobs on Redis. It has a JSON API and a web GUI.

**Stack:** Python 3.13, FastAPI, SQLModel (SQLAlchemy 2 + Pydantic 2), Alembic,
Postgres 17, Redis 8 + RQ, stravalib, JWT auth (PyJWT, argon2 via pwdlib), Jinja2 + htmx for
the GUI, uv, Docker Compose.

## Contents

- [Quick start](#quick-start)
- [Web GUI](#web-gui)
  - [Installing it as an app](#installing-it-as-an-app)
- [Deploying on another machine](#deploying-on-another-machine)
- [Using the API](#using-the-api)
  - [Access tokens](#access-tokens)
  - [Syncing](#syncing)
  - [Reading activities](#reading-activities)
  - [Totals](#totals)
  - [Gear](#gear)
  - [Workout rotation](#workout-rotation)
  - [Timezone](#timezone)
  - [Jobs](#jobs)
  - [How jobs run, and what happens when something fails](#how-jobs-run-and-what-happens-when-something-fails)
  - [Why RQ](#why-rq)
  - [Superusers](#superusers)
  - [API keys](#api-keys)
  - [Metrics](#metrics)
- [Activity follow-ups](#activity-follow-ups)
  - [Turning follow-ups on and off](#turning-follow-ups-on-and-off)
  - [How follow-ups run](#how-follow-ups-run)
  - [Looking up missing weather and air quality](#looking-up-missing-weather-and-air-quality)
  - [Full details](#full-details)
  - [Weather (National Weather Service)](#weather-national-weather-service)
  - [Air quality (EPA AirNow)](#air-quality-epa-airnow)
  - [Outbound webhooks for new activities](#outbound-webhooks-for-new-activities)
  - [Adding a follow-up](#adding-a-follow-up)
  - [Why our own clients](#why-our-own-clients)
- [Accounts and sign-ups](#accounts-and-sign-ups)
- [Phone app devices](#phone-app-devices)
- [To do](#to-do)
- [Strava webhook (optional, off by default)](#strava-webhook-optional-off-by-default)
- [Development](#development)
  - [Upgrading from 0.4.x: the Compose project is now `terminator`](#upgrading-from-04x-the-compose-project-is-now-terminator)
- [CI / images](#ci--images)
- [Versioning and releases](#versioning-and-releases)
- [Security notes](#security-notes)

## Quick start

1. Create a Strava API app at <https://www.strava.com/settings/api>. Set
   **Authorization Callback Domain** to `localhost`. When you connect, leave the activity
   permission checked; the callback refuses links without it.
2. Set up and run:

   ```bash
   make env          # creates .env with generated SECRET_KEY / TOKEN_ENCRYPTION_KEY
   # edit .env: STRAVA_CLIENT_ID, STRAVA_CLIENT_SECRET
   make up           # db, redis, migrations, api, worker
   ```

3. Open <http://localhost:8847/> for the web GUI (sign up, then link Strava from Account),
   or <http://localhost:8847/docs> for the API.

## Web GUI

The API container also serves a web GUI at `/` (turn it off with `WEB_ENABLED=false`; the API
works either way). Who can sign up is up to `SIGNUPS` (see [Accounts and sign-ups](#accounts-and-sign-ups)).

| Page | What's there |
| --- | --- |
| Home | The page you land on: this week's totals per sport type and its activities; ← and → page through earlier weeks. Weeks start on Monday, or Sunday if you choose it in Settings (Totals and `GET /activities/totals` follow it too) |
| Activities | Your synced activities, filtered by sport, gear, dates and whether they've been renamed, with a Rename button on each row and the columns you pick ("Columns": heart rate, power, calories, gear, device, kudos and more; the home page's list follows it); each one with its stats (calories, temperature and perceived exertion too, once its full details are fetched: new activities get them by themselves, older ones from "Get full details from Strava" or a backfill in Settings), route shape, a link to Strava, Rename and Edit |
| Totals | Distance, moving time, elevation or count per week, month or year, as a bar chart and a table. For all sports, each bar is split by sport (the five you do most get their own colour, and a sport keeps its colour whatever you're looking at; the rest are "Other"), with a legend and a per-sport table; pick one sport for plain bars. Or split by name preset (each preset its colour, in your presets' order, with its icon; only activities renamed with a preset or named like one count), or pick one preset |
| Gear | Bikes and shoes with Strava's distance and their synced activities; active gear only unless you filter, with columns you pick, and checkboxes to mark several not active (or running) at once. Each item's page sets it active or not and running or not. Make any of them your local default (this app only; Strava keeps its own) from its row or its page; the default of each kind is highlighted |
| Rotation | Your workout rotation: what you did yesterday, what's on today (and what of it is done) and what's next tomorrow, and the days you rotate through. Optionally on Home too |
| Account | Link or unlink Strava, start a sync (incremental or full) and watch it run, recent jobs |
| Admin | Superusers only: every account with its Strava link and activity count (deactivate, activate, log out everywhere), invite codes, the weather, air quality and webhooks switches, and full details overnight |
| Settings | Name, password, log out everywhere, week start, units (metric or imperial) and clock (24-hour or 12-hour), both display only, whether edits may remove gear, full details for your last 10, 50 or 100 activities without them, name presets, server settings, build info, and a "Report a bug" link that opens a GitHub issue with the version and commit filled in. Superusers also manage API keys here |

How it works:

- Pages are rendered on the server (Jinja2) and use [htmx](https://htmx.org) (vendored in
  `app/web/static`, no CDN) to update filters, pages and job status in place. Charts and route
  shapes are SVG drawn on the server: no chart library, no map tiles from other sites.
- Login is a cookie (`terminator_session`, httpOnly, SameSite=Lax, lasting
  `REFRESH_TOKEN_EXPIRE_DAYS`). HTTPS is optional: once you serve the GUI over HTTPS, set
  `SECURE_COOKIES=true` so browsers never send the cookie over plain http. Every form carries a CSRF token. Pages send a strict Content-Security-Policy.
- **Renaming** an activity (the Rename button opens a dialog) changes it on Strava and here by
  default, and adds `Updated by terminator v<version>` to the end of its Strava description
  (replacing an earlier such line). Or pick "Only here": Strava keeps its name and syncs never
  undo it (it's stored as `local_name`, which the API returns too). Renaming on Strava needs
  the `activity:write` permission, which isn't asked for when linking: "Allow editing
  activities" on the Account page asks Strava for it. That re-link only catches up with an
  incremental sync, not a full backfill.
  The API does the same: `POST /api/v1/activities/{id}/rename` with
  `{"name": "...", "strava": true}` (`false` for here only), and
  `GET /api/v1/strava/connect?write=true` for the permission.
- **Editing** an activity (the Edit button on its page) changes its sport type, gear,
  description, and commute and trainer flags on Strava, then stores what Strava returns. Only
  what you changed is sent, and the description gets the same `Updated by terminator` line as a
  rename. It needs the same `activity:write` permission; if Strava refuses, nothing changes here.
  The API: `PATCH /api/v1/activities/{id}` with any of `sport_type`, `gear_id`, `description`,
  `commute` and `trainer`.
  **Removing gear is off by default**, so no edit takes an activity's shoes or bike off by
  accident: turn on "Allow removing gear from activities" under Settings › Strava edits (only in
  the GUI, never the API). Then the edit dialog offers "Remove gear", and the API takes
  `"remove_gear": true` (403 while it's off). `gear_id: null` is always refused.
- **Name presets** are one-click names in the rename dialog, per Strava sport type. Each user
  edits their own under Settings; until then Workout offers Planks & Abs, Back & Bis,
  Chest & Tris, Leg Day and Post Run Stretch. Other sport types just take a custom name.
  The API: `GET /api/v1/users/me/name-presets`, `PUT .../name-presets/{sport_type}` with
  `{"names": [...]}`, `DELETE .../name-presets/{sport_type}`, and `DELETE .../name-presets` to
  go back to the defaults. Settings uses the same code (`services/presets.py`).
  Renaming with a preset also **links** the activity to it (`preset_name`, tagged "Preset"), so
  it's known to be that workout, not just named like it; a custom name drops the link, and
  syncs never change it. In the API, rename with `"preset": true` (422 if the name isn't one
  of your presets).
- **Generic names**: Strava names new activities "<time of day> <sport>", such as "Morning
  Run" or "Lunch Activity". Activities still named like that are tagged "Not renamed", and the
  Activities page's Name filter (or `generic_name=true` on the API) finds them;
  `generic_name=false` finds the renamed ones. A local rename counts as renamed. The sport
  labels are Strava's English ones (`GENERIC_SPORTS` in `app/models/strava.py`); a name with
  one not listed there counts as renamed.
- Linking Strava from the GUI goes through the same `/api/v1/strava/callback`, which then sends
  the browser back to Account with a message (instead of answering with JSON).
- The commit and build date on the settings page come from the image: CI and `make up` pass
  them as build args (`BUILD_SHA`, `BUILD_DATE`). Elsewhere they show "unknown".

### Installing it as an app

The GUI is a progressive web app: add it to your home screen (iOS: Share › Add to Home Screen
in Safari; Android: Chrome's "Install app" or "Add to Home screen") and it opens full screen,
with its own icon. Browsers allow that, and the service worker, only over HTTPS or on
`localhost`.

- **Icons** (`app/web/static`): `favicon.svg` is the source; `apple-touch-icon.png` (180, iOS),
  `icon-192.png` and `icon-512.png` are it full-bleed, and `icon-maskable-512.png` (Android,
  which crops icons to its own shape) has the face at 80% so no crop cuts into it.
  `manifest.webmanifest` lists them.
- **Service worker** (`/sw.js`, from `app/web/templates/sw.js`): served from `/` so it controls
  every page. It never stores pages (they hold your data and a CSRF token): pages always come
  from the network, and when that fails it shows `/offline`, a page without anyone's data.
  The scripts, styles, icon and manifest pages use have content-hashed addresses (`static_url`), so it
  caches them by full URL. The script lists those addresses, so it changes whenever one of
  the files does: the browser then installs the new worker, which takes over at once
  (`skipWaiting`, `clients.claim`) and deletes the old cache. Bump `REVISION` in it when
  its caching changes in a way that needs a fresh cache.

## Deploying on another machine

[`docs/deploy/`](docs/deploy/) has a `compose.yaml` that runs the published image
(`ghcr.io/jzucker2/terminator`) instead of building from source, an `env.example` for a
server, and a [walkthrough](docs/deploy/README.md): HTTPS, the first superuser, upgrades and
backups.

## Using the API

```bash
API=http://localhost:8847/api/v1

# Register and log in (OAuth2 password flow; username is the email)
curl -X POST $API/auth/register -H 'content-type: application/json' \
  -d '{"email":"me@example.com","password":"a-long-password"}'
TOKEN=$(curl -s -X POST $API/auth/login -d 'username=me@example.com&password=a-long-password' | jq -r .access_token)
# Locally, `TOKEN=$(make token)` does the same without a password (see "Access tokens" below).

# Link Strava: open the returned URL in a browser and approve.
curl -H "Authorization: Bearer $TOKEN" $API/strava/connect
# Strava redirects to /strava/callback, which stores the tokens and queues a full sync.

# Read what's been synced (local database only; never calls Strava)
curl -H "Authorization: Bearer $TOKEN" "$API/activities?limit=20"
curl -H "Authorization: Bearer $TOKEN" "$API/activities?sport_type=Run&after=2026-01-01&before=2026-02-01"
curl -H "Authorization: Bearer $TOKEN" $API/activities/<activity_id>         # one, with raw payload
curl -H "Authorization: Bearer $TOKEN" "$API/activities/count?after=2026-01-01"  # how many, per sport
curl -H "Authorization: Bearer $TOKEN" "$API/activities/count?sport_type=Ride&sport_type=VirtualRide&commute=true"
curl -H "Authorization: Bearer $TOKEN" "$API/activities/totals?period=week&sport_type=Run&after=2026-01-01"
curl -H "Authorization: Bearer $TOKEN" "$API/gear?kind=shoe"                 # shoes, with usage
curl -H "Authorization: Bearer $TOKEN" "$API/activities/count?gear_id=g28416614" # runs in one pair

curl -X POST -H "Authorization: Bearer $TOKEN" "$API/strava/sync"            # incremental
curl -X POST -H "Authorization: Bearer $TOKEN" "$API/strava/sync?full=true"  # everything
curl -H "Authorization: Bearer $TOKEN" $API/jobs/<job_id>                    # job status
curl -H "Authorization: Bearer $TOKEN" "$API/jobs?source=strava&status=failed" # job counts + recent
```

| Endpoint | What it does |
| --- | --- |
| `POST /auth/register`, `/auth/login`, `/auth/refresh` | Users and JWTs (access 30 min, refresh 14 days) |
| `GET /users/me` | Current user |
| `GET /strava/connect` | Strava consent URL (state is a signed 10-minute JWT) |
| `GET /strava/callback` | OAuth redirect target; links athlete, queues full sync |
| `GET/DELETE /strava/account` | Linked athlete; unlink revokes access at Strava |
| `POST /strava/sync` | Queue a sync job (`full=true` for a backfill); one per user at a time |
| `GET /activities` | Synced activities from the local DB, newest first (`limit`, `offset`, plus the filters below) |
| `GET /activities/count` | How many synced activities match the filters, total and per sport type |
| `GET /activities/totals` | Count, distance, time and elevation per `week`, `month` or `year` (`period`, `by_sport`, plus the filters) |
| `POST /activities/conditions/lookup-missing` | Queue weather and air quality lookups for your recent activities that lack them, without calling Strava (see [Looking up missing](#looking-up-missing-weather-and-air-quality)); one per user at a time |
| `GET /activities/{id}` | One synced activity, including Strava's full payload (`raw`) |
| `POST /activities/{id}/fetch-details` | Fetch its full details from Strava and store them: `calories_kcal`, `average_temp_c` and `perceived_exertion`, and in `raw` the description, laps, splits, best efforts and more, none of which syncs (summaries) have. Sets `details_fetched_at`; syncs keep it all afterwards |
| `POST /activities/{id}/details-job` | The same as a background job: returns at once (`202`, poll `GET /jobs/{job_id}`), and waits its turn, within `STRAVA_DETAILS_PER_DAY` and Strava's rate limit (`429` when nothing is free for two days; see [Full details](#full-details)) |
| `POST /activities/details/backfill` `{"count": 100}` | Full details for your newest `count` (1 to 100) activities without them, as spaced-out jobs (see [Full details](#full-details)); one per user at a time |
| `GET /gear` | Your Strava gear (shoes, bikes) with usage from your synced activities (`kind`) |
| `GET /gear/{gear_id}` | One item of gear by its Strava id, e.g. `g28416614` |
| `GET /rotation` | Your workout rotation: yesterday, today and tomorrow (see [Workout rotation](#workout-rotation)) |
| `GET/PUT/DELETE /rotation/rules` | The days you rotate through, each with its workouts; `DELETE` clears them |
| `GET /strava/activities` | Same listing as `/activities`, filtering only by one `sport_type` (kept for compatibility) |
| `GET /jobs` | Your jobs counted by status, source and kind, plus the most recent (`source`, `kind`, `status`, `since`, `limit`; superusers: `all_users`) |
| `GET /jobs/{id}` | Status of your job |
| `GET /admin/jobs`, `POST /admin/jobs/cleanup`, `POST /admin/jobs/{kind}/retry-failed`, `POST /admin/jobs/{kind}/clear-failed` | Superusers: every job kind's counts, a check for stuck jobs, retrying or clearing a kind's failed jobs (see [Jobs](#jobs)) |
| `POST /admin/conditions/lookup-missing` | Superusers: look up missing weather and air quality for everyone |
| `POST /admin/details/backfill` `{"count": 100}` | Superusers: full details for the newest `count` activities without them, whoever they belong to |
| `GET/PATCH /admin/details-trickle` `{"per_night": 50}` | Superusers: full details for this many older activities every night, users taking turns (`0`, the default, is off; see [Full details](#full-details)) |
| `GET /health/live`, `/health/ready` | Liveness; readiness checks DB and Redis |
| `GET /version` | Running version, e.g. `{"version": "0.1.0"}` (no auth) |
| `GET /metrics` | Prometheus metrics; needs an API key with the `metrics` scope (see [Metrics](#metrics)) |
| `POST/GET /api-keys`, `DELETE /api-keys/{id}` | Create, list and revoke API keys (superusers only) |

### Access tokens

Access tokens expire after `ACCESS_TOKEN_EXPIRE_MINUTES` (default 30). After that every call
returns `401 {"detail":"Could not validate credentials"}`. You can get a new one three ways:

- **`make token`** (local; stack must be up) prints a fresh token without a password. With a
  single user it needs no arguments:

  ```bash
  TOKEN=$(make token)
  TOKEN=$(make token email=me@example.com)              # when there are several users
  TOKEN=$(make token email=me@example.com minutes=600)  # custom lifetime
  ```

  It signs the token with `SECRET_KEY` inside the api container, so it only works for someone
  who can already run commands there.
- **Log in again** with `POST /auth/login`, as above.
- **Refresh**: `POST /auth/refresh` with `{"refresh_token": "..."}` from the login response
  returns a new pair. Refresh tokens last 14 days.

For local development, set a longer lifetime in `.env`, e.g. `ACCESS_TOKEN_EXPIRE_MINUTES=1440`
(a day), then `make up`. Keep it short in production: a leaked access token works until it
expires.

### Syncing

`POST /strava/sync` queues a job that copies your activities from Strava into Postgres. Writes
are upserts keyed on Strava's id, so syncing the same activity twice just updates it.

- **Incremental (default):** fetches activities that started up to **7 days before the last
  completed sync**, not only those after it. The overlap picks up activities uploaded late
  (e.g. a watch that synced days after the workout) and edits to recent ones (a new name, a
  changed sport type or gear). Edits to anything older than that window aren't seen; run a
  full sync, or turn on the webhook, to catch them.
- **Full (`full=true`):** fetches every activity again, newest first. Linking Strava always
  runs one. Until a sync has completed, every sync is a full one, so a backfill that failed
  partway is finished by the next run instead of leaving a gap.
- **Full syncs resume.** A full sync saves its place after each batch (the oldest activity
  it has stored so far, in `strava_accounts.backfill_before`). If it's interrupted (the
  worker restarts, Strava fails) and runs again within a day, by its retry or the next sync,
  it carries on from there instead of paging through years of activities again. A place older
  than that (`RESUME_WITHIN`) is dropped and the full sync starts over, so a `full=true` asked
  for later really re-reads everything. Once it completes, the
  place is cleared, and the next incremental sync starts from when that full sync *began*, so
  activities uploaded meanwhile aren't missed. Relinking to a different athlete clears it.

The look-back is `INCREMENTAL_OVERLAP` in `app/services/strava.py`. A sync also fetches gear
(see [Gear](#gear)). Only one sync per user runs at a time (see [Jobs](#jobs)).

### Reading activities

`/activities` only returns what's already in Postgres. It never calls Strava, so it's
fast and doesn't use Strava's rate limit. To pull new data, `POST /strava/sync` (or turn on
the webhook) and read again once the job finishes.

`GET /activities`, `/activities/count` and `/activities/totals` take the same filters,
combined with AND:

| Filter | Example | Matches |
| --- | --- | --- |
| `sport_type` | `sport_type=Run&sport_type=TrailRun` | Any of the listed types (exact, case-sensitive Strava names; `unknown` matches activities with no sport type) |
| `gear_id` | `gear_id=g28416614&gear_id=none` | Any of the listed Strava gear ids (`none` matches activities with no gear) |
| `after` | `after=2026-01-01` | Started at or after this time |
| `before` | `before=2026-02-01` | Started before this time |
| `commute`, `trainer`, `manual`, `private` | `trainer=true` | Strava's flag is set (`true`) or not set (`false`) |
| `preset` | `preset=Leg Day` | Renamed with that name preset, or named like it (case and spacing don't count); repeat for several |
| `generic_name` | `generic_name=true` | Still named as Strava names new activities, such as "Morning Run" (`true`: not renamed yet), or renamed (`false`) |

- `after` and `before` take ISO 8601 dates or datetimes. Values without an offset are read in
  the server's `TIMEZONE` (see below); add one (`Z`, `-05:00`) to be explicit.
- A flag filter skips activities where Strava didn't report that flag at all.
- The count response looks like `{"count": 412, "by_sport_type": {"Run": 300, "Ride": 112}}`,
  largest first. Activities with no sport type are counted under `unknown`. The sport type
  names in it are the values `sport_type` accepts.
- Units are SI, with the unit in the field name: `distance_m`, `moving_time_s`,
  `average_speed_mps`. `start_date_local` is the wall-clock time where the activity happened.
- The list leaves out `raw`; `GET /activities/{id}` includes it.

### Totals

`GET /activities/totals` adds up matching activities per period, for charts and training logs:

```json
{"period": "month", "timezone": "America/Los_Angeles", "by_sport": false, "by_preset": false,
 "buckets": [{"start": "2026-01-01", "sport_type": null, "preset": null, "count": 30, "distance_m": 307012.4,
              "moving_time_s": 101520, "elapsed_time_s": 108300, "total_elevation_gain_m": 1820.0}],
 "total": {"count": 30, "distance_m": 307012.4, "moving_time_s": 101520, ...}}
```

- `period` is `week` (starting Monday), `month` (default) or `year`. `start` is the first day of
  each period in the server's `TIMEZONE`, so an activity counts in the week, month or year it
  started in there.
- `by_sport=true` gives one bucket per period and sport type (`unknown` when Strava gave none).
- `by_preset=true` gives one bucket per period and name preset, in `preset`, spelled as in your
  presets and in their order within a period. An activity counts as a preset when it was
  renamed with one (`preset_name`), or else when its name is one, ignoring case and spacing (so
  activities named on Strava count too); the workout rotation uses the same rule. Activities
  that aren't a preset are left out, totals included. Not with `by_sport` (422).
- Buckets are oldest first. Periods with no activities are left out, so fill gaps with zeros
  when charting.
- It takes the same filters as `/activities`. Activities with no start time are left out, since
  they can't be placed in a period (`/activities/count` still includes them).
- Missing values count as zero in the sums; units are metres and seconds.

### Workout rotation

For workouts you cycle through, such as "Back & Bis" and "Planks & Abs" one day, then
"Chest & Tris" and "Leg Day" the next. The workouts are your name presets: on the Rotation
page each preset gets a day (or none), or with the API:

```sh
curl -X PUT -H "Authorization: Bearer $TOKEN" -H 'Content-Type: application/json' $API/rotation/rules \
  -d '{"days": [["Back & Bis", "Planks & Abs"], ["Chest & Tris", "Leg Day"]], "show_on_home": true}'
curl -H "Authorization: Bearer $TOKEN" $API/rotation   # yesterday, today and tomorrow
```

- What's next follows what you did, not the calendar. An activity counts as the workout it's
  linked to by renaming it with that preset. One without a link (renamed before links existed,
  or on Strava) counts when its name (a local rename if it has one) matches, ignoring case and
  spacing. So `PUT` accepts only your presets (of any sport type) and workouts already in the
  rotation, which stay if you remove the preset later. The day after the last one you did is
  next, so a missed day shifts the rotation instead of skipping workouts. With nothing done in
  the last 60 days, it starts again from the first day.
- Activities that count as no workout are listed under "Also"; those still named generically
  ("Morning Activity") get a rename link, to pick the preset.
- A date counts as a rotation day when any of that day's workouts was done on it. `today` lists
  its workouts as `done` and `remaining`; until you start one, `today` is the next day and
  `tomorrow` the one after (assuming you do today's). If you do another day's workouts today,
  today becomes that day and tomorrow follows it.
- Two to 7 days, at most 10 workouts a day, and each workout in only one day.
  `DELETE /rotation/rules` (or Clear rotation on the page, which asks first) removes the
  rotation. Dates are in `TIMEZONE`, as for weekly totals.

### Gear

Each activity carries Strava's `gear_id`: `g…` for shoes, `b…` for bikes, `null` for none.
The sync job fetches each item's details from Strava into `strava_gear`: every bike and pair
of shoes on your Strava profile, used on a synced activity or not. `GET /gear` reads them
from there:

```json
[{"strava_id": "g28416614", "kind": "shoe", "name": "Altra Escalante 3 White Green 2nd",
  "brand_name": "Altra", "model_name": "Escalante 3", "description": null, "primary": false,
  "retired": null, "distance_m": 719053.0, "fetched_at": "2026-12-07T18:02:11Z",
  "deleted_in_strava": false, "is_active": null, "is_running": null, "local_default": false,
  "activity_count": 96, "activity_distance_m": 702113.4,
  "first_used_at": "2025-03-02T14:10:00Z", "last_used_at": "2026-12-05T15:31:00Z",
  "default": false, "active": true, "running": true}]
```

- `distance_m` is Strava's own total for the gear. It includes distance added by hand in
  Strava, so it can differ from `activity_distance_m`, the sum of your synced activities
  that use the gear. The `activity_*` and `*_used_at` fields are computed from your activities.
- The list is most recently used first; gear never used on a synced activity comes last.
  `kind` filters it to `shoe`, `bike` or `other`; `active`, `running` and `default` (true or
  false) filter on the fields below.
- Filter activities, counts and totals by gear with `gear_id` (see the filter table above).
- `deleted_in_strava` is `true` when Strava last said the gear doesn't exist (you deleted it
  there). It stays listed, with whatever details were fetched before (`null` if none), because
  activities still reference it.
- `retired` is Strava's flag when its gear JSON has one (its API docs don't list it, so it may
  stay `null`).

**Your own fields.** These live here only, set in the GUI or with the API, and syncs never
change them:

| Field | Meaning | Effective value |
| --- | --- | --- |
| `is_active` | `false` for gear you no longer use | `active`: `is_active` if set, otherwise active unless Strava says `retired` |
| `is_running` | gear for runs | `running`: `is_running` if set, otherwise true for shoes |
| `local_default` | your default of its kind, here only | `default`: the local default if one of that kind is set, otherwise Strava's `primary` |

- `PATCH /gear/{gear_id}` sets them (`null` resets `is_active` or `is_running` to the
  effective value's rule); `PATCH /gear` with `{"gear_ids": [...], "is_active": false}`
  changes several at once, such as a pile of old shoes.
- **Local default**: Strava's API can't change your default gear on Strava, so
  `local_default: true` sets one for this app only, replacing any other local default of the
  same kind; Strava's `primary` stays as it is. `GET /gear/default` returns the default bike
  and shoes (`{"bike": {...}, "shoe": {...}}`, `null` for none).
- The GUI's activity edit dialog lists only active gear (plus the activity's current gear),
  defaults first, and running gear first for runs.

**When gear is fetched.** Strava's distance for a pair of shoes changes every time you use
them. So after each sync, the job fetches any gear an activity was written for since that
gear was last fetched, plus gear your activities reference that hasn't been fetched yet. An
incremental sync rewrites the last 7 days of activities (see [Syncing](#syncing)), so it
refreshes the gear you've used lately; a webhook update refreshes that activity's gear; a full
sync (`POST /strava/sync?full=true`) rewrites every activity, so it refreshes all gear.
Every sync also reads your Strava profile (one request), which lists all your gear briefly: it
updates each item's name, Strava default, distance and `retired`, and fetches any gear not
stored yet in full. `fetched_at` says when each item was last fetched in full.

Gear fetches never fail a sync. If a fetch fails, the error is logged and the gear keeps its
old details, and since it's still behind its activities, the next sync tries again. A webhook
update fetches only its own activity's gear, and leaves other retries to syncs. Gear Strava
no longer has is marked `deleted_in_strava` and not asked for again until one of its
activities changes. If Strava says the app's rate limit is reached, or rejects the token, the
sync stops fetching gear (the rest would fail too) and leaves it for the next sync. Fetching
gear needs no extra Strava permission beyond what linking asks for.

### Timezone

Set `TIMEZONE` in `.env` to an IANA name such as `America/New_York` (default `UTC`). Query
times without an offset are read in that zone, with daylight saving applied, so
`after=2026-01-01` means midnight there. A name that doesn't exist stops the app at startup.
Storage and responses stay in UTC. Each activity also carries Strava's own `start_date_local`
and `timezone`.

### Jobs

Syncs and webhook events run as background jobs.

**One sync per user at a time.** Strava's rate limit is shared by everyone using the app, so
`POST /strava/sync` won't queue a second sync while one is queued or running for you. It
returns that job instead, with `"already_queued": true`:

```json
{"job_id": "3f2a…", "status": "started", "already_queued": true}
```

Poll `GET /jobs/{job_id}`, and once it has finished, sync again. A `full=true` request made
while an incremental sync is in progress also gets the running job, so repeat it afterwards.
Linking (or relinking) Strava always queues its full backfill. If the new link is a different
athlete, an older sync still running stops by itself; for the same athlete both finish, which
is harmless because writes update activities in place.

For API clients:

- A `202` from `POST /strava/sync` doesn't mean a new job was created. With
  `"already_queued": true` you get whichever sync is already in progress for the user, which
  may have come from another device, an earlier request or the link backfill. Two calls can
  return the same `job_id`, so treat it as one sync, not two.
- The returned `status` can already be `started`, not just `queued`.
- The job may not be the kind you asked for. Asking for `full=true` while an incremental
  sync runs gets the incremental job, and no full sync happens. (The reverse is harmless:
  you get a full sync, which covers more.) The response doesn't say which kind the existing
  job is. Once it finishes, its result (`GET /jobs/{job_id}`) does: `"full": true` or
  `false`. A sync stopped by a relink or unlink reports `"aborted"` instead.
- To make sure a full resync happens:

  ```text
  r = POST /strava/sync?full=true
  if r.already_queued:
      poll GET /jobs/{r.job_id} until status is "finished" or "failed"
      if its result isn't {"full": true, ...}: POST /strava/sync?full=true again
  ```

- If two requests arrive within a split second, the second can get a `job_id` that the first
  is still queueing, and `GET /jobs/{job_id}` may return `404` for a moment. Retry the poll
  after a second.
- Webhook events aren't limited this way, and clients that ignore `already_queued` keep
  working. Their only risk is assuming a `full=true` request ran when it didn't.

**A limited number of syncs across the whole app.** On top of one per user, at most
`STRAVA_SYNC_CONCURRENCY` syncs (default `1`) are queued to run or running at once, across all
users, so one person's big backfill doesn't compete with another's for Strava's shared rate
limit. Syncs beyond that wait with status `rate_limited` and start in the order they were
requested as earlier ones finish or fail. A waiting sync still counts as that user's sync:
asking again returns it with `"already_queued": true` and `"status": "rate_limited"`. It
covers link backfills and `POST /strava/sync`; webhook events aren't held back. The limit is
kept in Redis by RQ, so it holds however many workers run. Raising it lets more syncs run at
once (each needs a free worker), at the cost of more Strava requests at the same time.

`GET /jobs` returns totals plus the latest jobs, newest first:

```json
{"total": 3, "by_status": {"finished": 2, "failed": 1}, "by_source": {"strava": 3},
 "by_kind": {"strava_sync": 2, "strava_webhook": 1}, "retention_s": 604800, "items": [...]}
```

- `source` is where the work comes from (`strava`); `kind` is what it does (`strava_sync`,
  `strava_webhook`). Filter on either, on `status` (`queued`, `rate_limited`, `scheduled` (waiting for a retry, or a backfill's details job waiting for its time), `deferred` (a webhook delivery waiting for its activity's details and lookups), `ready_to_enqueue` (on its way to the queue once they've ended), `started`, `finished`, `failed`, ...)
  and on `since` (enqueued at or after; `TIMEZONE` if no offset). `limit` (0-100, default 20) caps `items`.
- Counts cover only jobs Redis still holds: finished jobs for `JOB_RESULT_TTL_S` (default 7 days;
  each listing scans all of them, and full details jobs can add about 2,100 at the default
  `STRAVA_DETAILS_PER_DAY`, so lower it if job pages get slow),
  failed jobs for a year.
- Strava webhook events belong to no user, so only superusers see them, with
  `all_users=true` (see [Superusers](#superusers)). Outbound webhook deliveries (`source`
  `webhooks`) belong to the webhook's owner, like syncs.

**Retries.** Syncs and webhook events are retried after 1 minute, 15 minutes and 1 hour when
they fail or are interrupted (weather and air quality after 1 minute, 10 minutes and 1 hour;
full details after 15 minutes, 30 minutes and 1 hour).
Running one again is safe: writes are upserts, and full syncs resume (see
[Syncing](#syncing)). A sync waiting for its retry shows as `scheduled` and still counts as
the user's one sync, so asking again returns it; the account page says it will try again. A
webhook event for an activity Strava no longer has (deleted or made private since) isn't a
failure, so it isn't retried.

**Admin › Jobs** (superusers; `GET /admin/jobs` in the API) shows every kind of job with how
many are waiting (queued, rate limited, scheduled for a retry), running, failed and finished,
across all users:

- **Retry failed** (`POST /admin/jobs/{kind}/retry-failed`) runs a kind's failed jobs again.
  Syncs, missing-lookups and details backfills go back through the one-per-user rule, so
  retrying never starts a second sync for a user who already has one; their failed copies are
  removed. Details jobs go back spaced out (see [Full details](#full-details)). Only kinds
  this release knows can be retried.
- **Clear failed** (`POST /admin/jobs/{kind}/clear-failed`, `{"cleared": 3}`) deletes a
  kind's failed jobs and their errors, which are otherwise kept for a year: for failures
  you've looked at and won't retry, or an old release's jobs (a renamed or removed job
  function), which can't be retried.
- **Check for stuck jobs now** (`POST /admin/jobs/cleanup`) runs RQ's cleanup straight away:
  jobs whose worker died are retried (or marked failed when out of retries), and their
  `STRAVA_SYNC_CONCURRENCY` slots are freed. The worker does this by itself every minute, so
  the button only saves waiting.
- **Look up missing for everyone**, on the missing-lookups card (see
  [Looking up missing](#looking-up-missing-weather-and-air-quality)).
- **Get full details for everyone** (10, 50 or 100), on the "Full details for the last N"
  card (see [Full details](#full-details)). The nightly trickle's runs show on their own
  card ("Full details overnight"); it's set on the Users and invites page.

### How jobs run, and what happens when something fails

Three services do the work, and each keeps a different part of it:

- **API** (`api`): answers requests and **queues** jobs (a sync after linking Strava or the
  Sync button, a webhook event). It never runs them, and it holds nothing a job needs.
- **Worker** (`worker`, `python -m app.worker`): **runs** jobs, one at a time per worker
  process: Strava syncs (a backfill pages through years of activities), webhook events, and
  the follow-ups for new activities (full details, weather, air quality, outbound webhooks),
  which it queues itself from inside a sync, and full details backfills, and starts the
  nightly full details trickle from its maintenance. It also runs RQ's
  scheduler, which queues jobs whose time has come: retries, and backfills' spaced-out
  details jobs. It's RQ's worker with shorter timings (`app/worker/worker.py`): while a job runs it
  renews a 90-second heartbeat every 30 seconds, and every minute, busy or idle, it looks for
  jobs whose heartbeat has expired (their worker died).
- **Redis** (`redis`): **holds** the jobs: the queue, each job's status and result, the "one
  sync per user" claims, the `RateLimit` slots, jobs scheduled for later, and when the next
  backfill details job may start and how many each day has (losing these only means the next
  backfill starts now, with the day's count from zero). It saves to disk (`--appendonly yes`, on
  the `redisdata` volume), so it survives restarts.
- **Postgres** holds what jobs produce. Syncs write activities in batches, each committed as
  it goes, and every write is an upsert keyed on Strava's id, so running a job again is safe.
  An incremental sync starts from the last sync that *completed*; until one has, every sync
  is full. A full sync also stores its place, so a retry resumes rather than starting over.

Before the API and worker start, the `migrate` service brings the database up to date, so new
code never runs against an old schema.

| Event | What happens |
| --- | --- |
| API dies or updates, worker keeps going | Running jobs aren't affected; the API only queues jobs and reads results. The Jobs page and Sync button come back with the API. |
| Worker updates during a sync | Docker asks RQ to stop and waits 60 seconds (`stop_grace_period` in both compose files), so the batch in progress usually finishes and is saved. A job still running after that is killed, and treated like the next row. |
| Worker dies during a sync (killed, out of memory, the machine stops) | Batches already saved stay saved. The job looks "started" until its heartbeat expires (at most 90 seconds) and a worker's next check (every minute) finds it, so within about 2½ minutes; **Admin › Jobs › Check for stuck jobs now** does it at once. Then its `STRAVA_SYNC_CONCURRENCY` slot is freed and it's retried (1 minute, 15 minutes, 1 hour); a full sync resumes where it stopped. While it waits for its retry it still holds the user's one-sync claim, so the Sync button returns it rather than starting another. Out of retries, it's failed, the claim is freed and the next sync carries on; **Retry failed** runs it again. Webhook events, weather and air quality jobs are retried the same way, and outbound webhook deliveries too (1 minute, 10 minutes, 1 hour, 6 hours). |
| Strava fails during a sync (5xx, network, rate limit) | The job fails and is retried as above; a full sync resumes. A rate limit fails it at once: stravalib's own limiter, which would sleep in the worker until Strava's 15-minute window or day is over, is turned off. |
| Strava rate-limits a details job | It fails and is retried after 15 minutes, 30, then an hour, and for 15 minutes other details jobs fail without asking Strava (and are retried the same way), so a backfill doesn't spend requests on refusals. Out of retries it's failed; **Retry failed** (spaced out like a backfill) or another backfill gets it later. |
| No worker running when backfill jobs were due | They wait in Redis, and the scheduler queues them all once a worker is back, so they run one after another (one at a time, not spaced out). |
| No worker running at 3am (the overnight trickle) | The first maintenance run once a worker is back queues that day's trickle, any time until midnight; a day with no worker at all is skipped, not made up. If Redis loses the day's key, the trickle can run twice that day, still within `STRAVA_DETAILS_PER_DAY`. If queueing it fails, the next maintenance run (a minute later) tries again; if the trickle job itself fails, it's retried like a follow-up (after 1, 10 and 60 minutes). Each run claims its share of the night's number in Redis before queueing (atomically) and gives back what it didn't queue, so a retry, or a second run that night, only queues what's left; a worker killed partway leaves that night short, never over. |
| Redis restarts, API and worker keep going | Queued jobs survive, though up to about the last second of changes can be lost. A job running at that moment may lose its connection and fail; it's then retried, or found by the check above if its state was lost. A lost claim only means the next request queues a fresh sync. The counts for `/metrics` (in Redis) lose the same second at most; a count that can't be written is skipped, never failing the job it counts. Counting calls to Strava gives up on Redis within about a second (half a second to connect, half to answer), so a hung Redis doesn't hold up renames and edits either. The containers restart on their own (`unless-stopped`). |
| API and worker update, Redis doesn't | Fine. One catch: a job queued by the old version runs on the new one, so it fails if its function was renamed or removed. Keep job functions' names, or keep the old name working for a release. |
| Redis updates, API and worker don't | Fine; the image is pinned to `redis:8-alpine`. |
| Database changes | The `migrate` service runs before the API and worker start. |

**Jobs aren't lost.** They live in Redis, not in the API or worker containers, and an
interrupted one is found within minutes and retried; a full sync picks up where it stopped.
`tests/test_job_recovery.py` covers it with a real (fake-Redis) worker: a job abandoned
mid-run is retried or failed, its rate-limit slot and claim are freed or held as described,
and a lost claim or job doesn't block the next sync. `tests/test_sync_resume.py` covers
resuming. Checked once by hand against a real Redis too (not in the suite: it takes
minutes): a worker killed mid-job while the only other worker ran a long job was found and
retried after about 2 minutes. A real Redis restart isn't tested.

### Why RQ

We stayed on [RQ](https://python-rq.org/) and added a small layer of our own (the worker
timings, `enqueue_once` claims, retries, resumable syncs, the admin Jobs page and the
`terminator_jobs` metric) rather than move. Considered:

- **[Procrastinate](https://procrastinate.readthedocs.io/)** (Postgres): would drop Redis
  for jobs and get transactional enqueueing, but means rewriting every job, the claims, the
  rate limits and `GET /jobs`.
- **[BullMQ](https://docs.bullmq.io/)** (Redis, used by Immich, which inspired the Jobs page):
  its Python port is labelled alpha and asyncio-only, while our jobs are sync (stravalib).
- **[Dramatiq](https://dramatiq.io/)**: no way to list jobs, which `GET /jobs` and the Jobs
  page need.

RQ already had what was missing underneath (heartbeats, abandoned-job cleanup, `Retry`,
`RateLimit`); it needed shorter timings, retries on our jobs and a way to see and act on them.

### Superusers

A superuser is an ordinary user with the `is_superuser` flag set. It allows:

- `GET /jobs?all_users=true`, which counts and lists every user's jobs plus system jobs such as
  Strava webhook events. Everyone else gets `403` for `all_users=true`.
- Managing [API keys](#api-keys), and owning keys with the `metrics` scope.
- The Admin page and `/admin` API: accounts (deactivate, log out everywhere), invites, and
  background jobs (see [Jobs](#jobs)).

Superusers have no other extra access.

Granting it has no API or page, on purpose: only someone who can run commands on the server can grant
it. With the stack up:

```bash
make superuser email=me@example.com            # grant
make superuser email=me@example.com remove=1   # take it away
```

- The email must belong to an existing user; register first. It's case-insensitive.
- Inactive users can't be made superusers, but the flag can be removed from them.
- It takes effect on the next request; no new token is needed, because the flag is read from the
  database each time.
- To see who has it: `make psql`, then `SELECT email FROM users WHERE is_superuser;`.

### API keys

API keys are for machines, such as Prometheus. They're long-lived, labelled, and work only
where their scope is accepted; they never stand in for a user's login. The only scope today is
`metrics` (scrape `GET /metrics`), and only a superuser can own a key with it.

```bash
make api-key email=me@example.com name=prometheus            # prints the key, once
make api-key email=me@example.com name=prometheus days=365   # one that expires
make api-keys                                                 # list (add all=1 for revoked)
make revoke-api-key prefix=3f9a1c0b7e42                       # stop one
```

Superusers can do the same over HTTP, with their login token:

```bash
TOKEN=$(make -s token email=me@example.com)   # a superuser's login token

# Create: the response is the only time the key is shown. It's owned by you.
curl -X POST -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" \
  -d '{"name": "prometheus", "scopes": ["metrics"], "expires_in_days": 365}' \
  localhost:8847/api/v1/api-keys

# List every user's keys, newest first (add ?include_revoked=true for revoked ones)
curl -H "Authorization: Bearer $TOKEN" localhost:8847/api/v1/api-keys

# Only keys whose name contains "prom", in any case
curl -H "Authorization: Bearer $TOKEN" "localhost:8847/api/v1/api-keys?name=prom"

# Revoke one, by the id from the list
curl -X DELETE -H "Authorization: Bearer $TOKEN" localhost:8847/api/v1/api-keys/<id>
```

The list never includes the key or its hash. Each entry has:

| Field | What it is |
| --- | --- |
| `id` | The key's id; revoke with `DELETE /api-keys/{id}` |
| `name` | Its label, e.g. `"prometheus"` |
| `prefix` | The visible middle part of the key (`tk_<prefix>_…`), to tell keys apart |
| `scopes` | e.g. `["metrics"]` |
| `user_id` | The owner |
| `owner_email` | The owner's email |
| `created_at` | When it was created |
| `last_used_at` | Last successful use (updated at most once a minute); `null` if never used |
| `expires_at` | When it stops working; `null` if it never expires |
| `revoked_at` | When it was revoked; `null` if it wasn't |

Revoking takes effect on the key's next request. The key stays in the database, so it still
shows in the list with `include_revoked=true`. Revoking it again is harmless; an unknown id gets
`404`. `make api-keys` shows the same information, and
`make revoke-api-key prefix=...` revokes by prefix.

- A key looks like `tk_3f9a1c0b7e42_…`. The middle part is its prefix: it identifies the key in
  listings and isn't secret. The whole key is shown only when it's created; the database keeps
  only its SHA-256 hash. If it's lost, revoke it and make a new one.
- Send it as `Authorization: Bearer <key>`.
- A key stops working when it's revoked, when it expires, or when its owner is deactivated,
  deleted, or (for `metrics`) is no longer a superuser.
- `last_used_at` is updated at most once a minute, so frequent scrapes don't write to the
  database on every request.
- Web and mobile apps shouldn't use API keys: anything shipped inside a browser page or an app
  can be extracted from it. They log in as the user (access token plus refresh token, see
  [Access tokens](#access-tokens)).

### Metrics

The API serves Prometheus metrics at `GET /metrics` (not under `/api/v1`, and not in `/docs`).
It needs an API key with the `metrics` scope; anything else gets `401`. Turn metrics off with
`METRICS_ENABLED=false`.

**Setting up Prometheus**, with the stack up:

```bash
# 1. Only a superuser can own a metrics key (skip if you already are one).
make superuser email=me@example.com

# 2. Create the key straight into a file only you can read. It's shown only this once, and
#    this keeps it out of your terminal and shell history.
(umask 077 && make api-key email=me@example.com name=prometheus > terminator-api-key)

# 3. Check it works: this should print metrics, not {"detail": ...}.
curl -s -H "Authorization: Bearer $(cat terminator-api-key)" localhost:8847/metrics | head

# 4. Give the file to Prometheus (e.g. /etc/prometheus/terminator-api-key, readable by the
#    prometheus user) and add the scrape config below.
```

On a server without the Makefile, run the same commands inside the API container:
`python -m app.cli superuser me@example.com`, then
`python -m app.cli api-key me@example.com --name prometheus` (add `--days N` for a key that
expires). For example `docker compose exec -T api python -m app.cli api-key ...`. Use a
separate key per Prometheus server, so each can be revoked on its own (`make api-keys`,
`make revoke-api-key prefix=...`).

**Names.** terminator's own metrics start with `terminator_`, then what they're about
(`terminator_strava_syncs_total`, `terminator_users`), as Prometheus's naming guide
recommends, so typing `terminator_` in Grafana or Prometheus finds them all. Each has a
`component` label saying which process counted or measured it: `worker` for the counts jobs
keep in Redis, `api` for everything the API counts itself or reads from the database or Redis
at each scrape. Counts of calls to Strava come from both, each with the process that made the
call. (Everything is served by the API's `/metrics`, so the scrape target alone can't tell.) The HTTP metrics keep the standard names of
[prometheus-fastapi-instrumentator](https://github.com/trallnag/prometheus-fastapi-instrumentator),
and `process_*` and `python_*` prometheus_client's, so ready-made dashboards for those work.

**Renamed in 0.20.0** (update dashboards and alerts): `users` is now `terminator_users`,
`jobs` `terminator_jobs`, `app_info` `terminator_build_info`, and `auth_logins_total`,
`auth_signups_total` and `auth_logouts_everywhere_total` gained the `terminator_` prefix;
all of them gained the `component` label.

**Renamed in 0.21.0**: `terminator_followups_total{kind, result}` is split into
`terminator_details_fetches_total{result}`, `terminator_conditions_lookups_total{kind, result}`
(weather and air quality) and `terminator_webhook_deliveries_total{result}`, so each has one
set of results. Gauges keep a `state` label only where the states don't overlap:
`terminator_users{state="superuser"}` is now `terminator_superusers`, `state="strava_linked"`
`terminator_strava_accounts`, and `terminator_activities{state}` is
`terminator_activities` (stored) and `terminator_activities_missing_details`.

- `http_requests_total{method, handler, status}` and
  `http_request_duration_seconds{method, handler}`: `handler` is the route template, such as
  `/api/v1/activities/{activity_id}`, never the real id, so the number of time series stays
  bounded. Requests that match no route share `handler="none"`, and methods other than the
  standard ones share `method="other"`. A trailing-slash redirect (`/x/` answered with `307`
  to `/x`) is labelled with the template it redirects to. `status` is the exact code (`200`, `401`). Scrapes of
  `/metrics` itself aren't counted.
- `terminator_jobs{source, kind, state}`: background jobs across all users, counted in Redis at each
  scrape. `state` is `waiting` (queued, rate limited or scheduled for a retry), `running`,
  `failed` (kept for a year, so it only grows until retried or cleared) or `finished` (kept for
  `JOB_RESULT_TTL_S`). Every known kind is always reported, so alerts work from the start:
  new failures with `delta(terminator_jobs{state="failed"}[15m]) > 0` (not `> 0` on the gauge itself,
  which would keep firing for a year), a backlog with `terminator_jobs{kind="strava_sync",
  state="waiting"} > 5`. If Redis can't be reached, the scrape still succeeds without it
  (alert on `absent(terminator_jobs)`).
- **What the worker did**, counted in Redis by the worker (which has no `/metrics` of its own)
  and served here at each scrape. They're counters, so use `rate()` or `increase()`; if Redis
  loses them they start again from 0, which Prometheus treats as a reset. Every known series
  is reported from the start, at 0.
  - Follow-up jobs, each run counted, retries included. `error` is anything that raised
    that isn't listed.
    - `terminator_details_fetches_total{result}`: full details jobs. `fetched`,
      `had_details`, `gone` (Strava no longer has it), `inactive`, `not_linked`, `revoked`,
      `rate_limited` (Strava refused: details jobs pause for 15 minutes), `paused` (waited
      out such a pause) or `error`.
    - `terminator_conditions_lookups_total{kind, result}`: weather (`kind="weather"`) and air
      quality (`kind="air_quality"`) lookups. `stored`, `none` (nothing found), `skipped` or
      `error`.
    - `terminator_webhook_deliveries_total{result}`: users' outbound webhook deliveries.
      `sent`, `failed` (the receiver answered with an error), `gone`, `inactive`, `off`,
      `paused` or `error`.
  - `terminator_details_queued_total{by}` and `terminator_details_no_slot_total{by}`: full details jobs queued by
    backfills (`by="backfill"`) and the nightly trickle (`by="trickle"`), and activities they
    chose but couldn't queue because `STRAVA_DETAILS_PER_DAY` is used up for the days ahead.
  - `terminator_details_trickle_started_total`: nightly trickles queued (one a night while it's on).
  - `terminator_strava_syncs_total{kind, result}`: sync job runs, `kind` `full` or `incremental`,
    `result` `done`, `aborted` (the account was relinked or unlinked meanwhile) or `error`
    (raised; retried).
  - `terminator_strava_events_total{object_type, aspect, result}`: Strava webhook events processed
    (`activity` `create`/`update`/`delete`, `athlete` `update`; anything else is `other`),
    `result` `handled` or `error`.
  - `terminator_activities_new_total`: new activities stored, from syncs and Strava webhook events.
  - `terminator_counters_unreadable`: fields of the Redis hash holding these counts (`metrics:counters`)
    that couldn't be read at this scrape. It should always be 0. Only this app writes there, so
    anything else means the hash was damaged (edited by hand, or a bug): the bad field is
    skipped, so every other count is still served, and logged as `counters.unreadable` with
    its name. Remove it with `redis-cli HDEL metrics:counters '<field>'` (in the Redis
    container: `docker compose exec redis redis-cli ...`).
- **Calls to Strava**, from the API and the worker alike (a response hook on every Strava
  client from `strava.new_client`, `app/services/strava_metrics.py`), counted in Redis and
  served at each scrape. (Not the webhook subscription commands, `app.strava_webhook_cli`,
  which run by hand.)
  - `terminator_strava_responses_total{status, endpoint, caller}`: every answer from Strava's
    API. `status` is the code (`200`, `404`, `429`, `500`, ...); `endpoint` the path with ids
    replaced (`/athlete/activities`, `/activities/{id}`, `/gear/{id}`, `/oauth/token`, ...;
    anything else is `other`); `caller` what made the call: in the worker `sync`, `event`
    (a Strava webhook event) or `details`, in the API `link`, `unlink`, `rename`, `edit` or
    `on_demand` (full details fetched while you wait), and `other` for anything else (such as a
    token refresh on its own). Series appear as calls happen, not at 0.
  - `terminator_strava_rate_limited_total{caller}`: Strava's 429 answers (a rate limit used
    up), also in the counter above, but reported at 0 from the start for every caller of each
    process, for alerts.
  - `terminator_strava_rate_limit{scope, window}` and `terminator_strava_rate_limit_used{scope,
    window}`: Strava's rate limits and how much of them is used, from the headers of its last
    answer that had them, each scope on its own (`X-RateLimit-*` is `scope="all"`,
    `X-ReadRateLimit-*` `scope="read"`; `window` `15m` or `daily`). Usage reads as 0 once its window has reset (Strava's 15 minutes start
    on the quarter hour, its days at midnight UTC). Shared by every user. Absent until Strava
    has answered once (kept in Redis, so a restart keeps them). Divide them in PromQL:
    `terminator_strava_rate_limit_used / terminator_strava_rate_limit > 0.9`.
- **Where full details stand**, read at each scrape: `terminator_details_paused` (1 while details jobs
  wait out a Strava rate limit), `terminator_details_slots_used` of `terminator_details_slots_per_day` (start times
  given out for today, UTC, of `STRAVA_DETAILS_PER_DAY`), and `terminator_details_trickle_claimed` of
  `terminator_details_trickle_per_night` (tonight's trickle, of the server setting; 0 = off).
- `terminator_webhooks{state}`: users' outbound webhooks, `active` or `paused` (after repeated failed
  deliveries), counted at each scrape.
- `terminator_activities` (stored Strava activities) and
  `terminator_activities_missing_details` (how many of them backfills and the trickle would
  still fetch full details for: none yet, or from an older details version), counted at each
  scrape. Watch the second fall as a backfill or the trickle catches up. Both count across
  `strava_activities`, so a scrape takes longer as it grows; at tens of thousands of activities
  it's milliseconds, but scrape no more often than you need (every 30 to 60 seconds is plenty).
- Without Redis, the scrape still succeeds, without `terminator_jobs` and everything read from Redis
  above (alert on `absent(terminator_counters_unreadable)`, which is there whenever Redis
  could be read).
- `terminator_build_info{version}`, and the standard `process_*` (Linux only) and `python_*` metrics.
- prometheus_client also writes a `*_created` series beside each counter the API keeps (such
  as `terminator_auth_logins_created`): when that series began, as a Unix timestamp. Nothing
  here uses them. To leave them out, set `PROMETHEUS_DISABLE_CREATED_SERIES=true` in the API
  container's environment. prometheus_client reads it, so it isn't one of terminator's
  settings or in the env examples.

Some alerts these make easy (ready-made rules for all of them, and more, are in
[docs/prometheus](docs/prometheus/README.md), as a file Prometheus can load, along with a
Grafana dashboard):

```promql
# Strava answered 429 (a rate limit is used up), by what made the call
sum by (caller) (increase(terminator_strava_rate_limited_total[15m])) > 0
# Over 90% of one of Strava's rate limits used, before it refuses anything
terminator_strava_rate_limit_used / terminator_strava_rate_limit > 0.9
# Weather or air quality lookups failing (retried, but something's wrong)
sum by (kind) (increase(terminator_conditions_lookups_total{result="error"}[1h])) > 5
# Backfills and the trickle running out of the day's start times
increase(terminator_details_no_slot_total[1d]) > 0
# The counts in Redis were damaged (a field is being skipped)
terminator_counters_unreadable > 0
# Syncs failing
increase(terminator_strava_syncs_total{result="error"}[1h]) > 3
# A webhook got paused
delta(terminator_webhooks{state="paused"}[1h]) > 0
# The trickle has been on all day but didn't start in the last day and a bit (both series
# current, so a scrape or Redis outage doesn't look like this; see docs/prometheus)
terminator_details_trickle_per_night > 0
  and on() min_over_time(terminator_details_trickle_per_night[26h]) > 0
  and on() terminator_details_trickle_per_night offset 26h > 0
  and on() terminator_details_trickle_started_total
  and on() increase(terminator_details_trickle_started_total[26h]) == 0
```

The requests are instrumented by
[prometheus-fastapi-instrumentator](https://github.com/trallnag/prometheus-fastapi-instrumentator),
recording into the app's own metrics (see `app/core/metrics.py`). Its in-progress gauge is off,
because it always registers on prometheus_client's global registry.

Only the API container has metrics. The worker and the migrate container never load them,
whatever `METRICS_ENABLED` says. The API runs as a single process, so its numbers are complete; if
it's ever run with several uvicorn workers, each would report only its own counts.

A scrape config for Prometheus:

```yaml
scrape_configs:
  - job_name: terminator
    metrics_path: /metrics
    authorization:
      type: Bearer
      credentials_file: /etc/prometheus/terminator-api-key   # the key from `make api-key`
    static_configs:
      - targets: ["api.example.com:8847"]
```

## Activity follow-ups

Follow-ups are work that starts by itself when a **new** activity arrives (from a sync or a
Strava webhook event), as background jobs of their own. Full details are always fetched (one
Strava call each). The rest are optional. Weather and air
quality: every user turns on the ones they want, a superuser can turn either off for everyone,
and the server has to be set up for it. Outbound webhooks: a user adds them for their own
activities, and a superuser can turn them all off for everyone.

| Follow-up | What it adds | Server setup | Status |
| --- | --- | --- | --- |
| [Full details](#full-details) | Calories, temperature, perceived exertion, the description, and in `raw` laps, splits, best efforts and more | none | built |
| [Weather](#weather-national-weather-service) | The weather at the start: conditions, temperature, humidity, dew point, wind | `NWS_USER_AGENT` | built |
| [Air quality](#air-quality-epa-airnow) | The AQI at the start, its category and pollutant | `AIRNOW_API_KEY` | built |
| [Outbound webhooks](#outbound-webhooks-for-new-activities) | POSTs each new activity (with its weather and air quality) to URLs you choose, signed | none (`WEBHOOKS_ALLOW_PRIVATE` optional) | built |

Results show on the activity page under "Conditions at the start", and in the API:

```bash
curl -s localhost:8847/api/v1/activities/<id>/conditions -H "Authorization: Bearer $TOKEN"
# {"weather": {"station_id": "KNYC", "temperature_c": 5.0, "wind_speed_mps": 5.0, ...,
#   "source": "National Weather Service"},
#  "air_quality": {"aqi": 57, "category": "Moderate", "pollutant": "PM2.5", ...}}
```

Either is `null` when nothing was found (or that follow-up was off).

### Turning follow-ups on and off

Full details have no switches (they're always fetched, within Strava's rate limit). Every
other follow-up runs only when all three of its switches are on:

| Switch | Who | Default |
| --- | --- | --- |
| Set up on the server (its setting, below) | whoever runs the server | off until set |
| On for everyone: Admin › Weather and air quality, or `PATCH /admin/conditions` `{"weather": false}` (`GET /admin/conditions` shows each one's state) | superusers | on |
| On for you: Settings › Weather and air quality, or `PATCH /users/me/preferences` `{"look_up_weather": true, "look_up_air_quality": true}` | each user, per follow-up | **off**, because it sends the activity's start location to that service |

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
| `NWS_USER_AGENT` | unset (weather off) | Turns weather on. See [Weather](#weather-national-weather-service). |
| `AIRNOW_API_KEY` | unset (air quality off) | Turns air quality on. See [Air quality](#air-quality-epa-airnow). |
| `FOLLOWUP_MAX_AGE_DAYS` | `3` (1 to 6) | Only activities that started within this many days get follow-ups. |
| `STRAVA_DETAILS_PER_DAY` | `300` | At most this many background details jobs for older activities start in a UTC day (backfills, the API's `details-job`, retries). See [Full details](#full-details). |
| `WEBHOOKS_ALLOW_PRIVATE` | `false` | Lets outbound webhooks reach private addresses (and use plain `http://` there). See [Outbound webhooks](#outbound-webhooks-for-new-activities). |

Settings are read when the API and worker start, so after changing `.env` run
`docker compose up -d` on a server (or `make up` locally) to recreate both. A blank value
(`AIRNOW_API_KEY=`) counts as unset.

### How follow-ups run

Syncs and webhook events report activities stored for the first time to
`app/worker/followups.py` (`new_activities`), after they're committed. Each new activity
that's outdoors (not on a trainer, has a start location, an outdoor sport type such as Run,
Ride, Hike or Swim) and recent (`FOLLOWUP_MAX_AGE_DAYS`) gets one job per follow-up that's on
for its owner: `fetch_weather` and `fetch_air_quality`. Each job re-checks the switches, looks
its data up and stores it in its own table (`activity_weather`, `activity_air_quality`: the
values in SI columns, the full response in `raw`); running one again just updates the row.

- **Only new, recent activities.** A full sync of years of activities doesn't send thousands
  of requests. Gaps among recent ones can be filled without Strava (see
  [Looking up missing](#looking-up-missing-weather-and-air-quality)).
- **One at a time per service.** Each follow-up's jobs run one at a time across all users (an
  RQ `RateLimit`), which is polite to free services and keeps well inside AirNow's hourly
  limit.
- **Retries for outages.** When a service fails (down, 5xx), the job is retried after 1
  minute, 10 minutes and 1 hour, then shows as failed in `GET /jobs`
  (`source` `nws` or `airnow`, `kind` `weather` or `air_quality`). Nothing found (outside the
  US, no station or reporting area nearby) isn't a failure: nothing is stored and nothing is
  retried.
- **US only**, for both services so far.

### Looking up missing weather and air quality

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
and lookups: `{"activities": 4, "queued": 6}`. Older activities are out of reach: NWS keeps
only about a week of observations. A lookup that found nothing (outside the US, no station
nearby) stores nothing, so those activities count as missing and are looked up again each
time, until they're older than `FOLLOWUP_MAX_AGE_DAYS`.

### Full details

Syncs page through Strava's activity *summaries*, which lack calories, temperature, perceived
exertion and the description, and in `raw` the laps, splits, best efforts, segment efforts
and photos. Those come only from an activity's full details: one Strava call per activity.
Strava's read limit (about 100 every 15 minutes and 1,000 a day, shared by everyone using the
app) is what shapes how they're fetched:

- **New activities get them by themselves.** Each new activity that started within
  `FOLLOWUP_MAX_AGE_DAYS` gets a details job (`fetch_details`, job id
  `details-<activity id>`), so a full sync of years of activities doesn't spend thousands of
  calls. One from a [Strava webhook event](#strava-webhook-optional-off-by-default) was
  fetched in full already, so it gets none. [Outbound webhooks](#outbound-webhooks-for-new-activities)
  wait for it, so they include calories and the description. A deactivated user's get none
  (Strava's limits are shared), and backfills skip their activities.
- **One at a time.** Details jobs run one at a time across all users (an RQ `RateLimit`).
  When Strava's rate limit is used up, the job is retried after 15 minutes, 30 minutes and
  1 hour, and for the next 15 minutes other details jobs fail without asking Strava (they're
  retried the same way). Other failures (Strava down) are retried the same way too. An
  activity Strava no longer has, one whose athlete was unlinked, or one whose athlete took
  back the app's access on Strava (`revoked`: link Strava again) isn't a failure, so it isn't
  retried. **Retry failed** in Admin › Jobs puts failed details jobs back spaced out like a
  backfill's, not all at once (any it finds no start time for stay failed).
- **On one activity:** the activity page's "Get full details from Strava" (or "Refresh
  details") fetches them at once; if Strava's rate limit is used up it queues a details job
  instead and says so, and the page says when one is queued. In the API,
  `POST /activities/{id}/fetch-details` waits for them, and
  `POST /activities/{id}/details-job` queues the job (`202`; poll `GET /jobs/{job_id}`,
  whose result is `fetched`, `had_details`, `gone`, `inactive`, `not_linked` or `revoked`).
  The job takes a start time like a backfill's (below), so asking for many one by one can't
  use up Strava's limits either: it may be `scheduled`, and when every start time for the
  next two days is taken the answer is `429`.
- **The last N (a backfill):** Settings › Full details (10, 50 or 100; it says how many of
  yours have none), or `POST /activities/details/backfill` `{"count": 100}`. Superusers:
  Admin › Jobs › Get full details for everyone, or `POST /admin/details/backfill`, which
  takes the newest activities without them whoever they belong to. Either queues one
  `backfill_details` job (one per user, or one for everyone, at a time; asking again returns
  it with `"already_queued": true`), which chooses the newest activities without full details,
  or with outdated ones (below), **from what's stored, without calling Strava** (only those of
  a linked athlete), passing over ones with a details job pending (however many an earlier backfill
  still has scheduled), so asking again takes the next ones. At most 100 a run. An activity
  Strava no longer has (deleted since it synced) is marked (`details_gone_at`, not in the
  API) and never chosen again, so it can't keep spending Strava calls; fetching its details
  on its page clears the mark.
- **Every night, by themselves (off by default).** Admin › Full details overnight, or
  `PATCH /admin/details-trickle` `{"per_night": 50}` (0 to 1,000; `0` is off). From 3am in
  the server's `TIMEZONE`, the first worker maintenance run (every minute, busy or idle) queues
  one `trickle_details` job, once a day however many workers there are (a key per date in
  Redis). It's a backfill for everyone that takes users in turn: each user's newest activity
  without full details, then each one's next, and so on, so one big account can't take the
  night. It reads the setting when it runs, so turning it off stops one not started yet;
  turned on after 3am, today's starts within a minute. Its jobs are spaced and capped like any
  backfill's (below), so `STRAVA_DETAILS_PER_DAY` limits what a night can do, people's own
  backfills included; what doesn't fit is left for the next night.
- **Backfills are spaced out, and capped by the day.** Their details jobs (and the API's
  `details-job`, and failed ones put back by **Retry failed**) get start times 20 seconds
  apart (45 every 15 minutes), one after another across every backfill and user, so syncs
  keep more than half of Strava's 15-minute allowance: 100 take about 35 minutes. At most
  `STRAVA_DETAILS_PER_DAY` (default 300) start in a UTC day, the day Strava's daily limit
  counts; once a day's are given out, the next start at midnight UTC. None is given more than
  two days ahead: activities a backfill chose that get no start time are left for a later
  run (its result counts them, `no_slot`). The jobs wait as `scheduled` until their time.
  Full details for new activities and the button's own fetch don't wait for these or count
  towards the day's.

Once stored, full details stay: later syncs (summaries) never clear them, and
`details_fetched_at` says when they were fetched.

**Details versions.** `details_version` says which version of what we take from full details
stored them (`DETAILS_VERSION` in `app/services/strava.py`, now 1). When a release starts
taking more from them (a new column, say), it bumps that number, and every activity whose
details are older counts as missing again: Settings' count includes them, the activity page
says they'll be fetched again, and backfills and the nightly trickle fetch them like ones that
never had any (newest first), at the same spaced, capped pace. Nothing is fetched just because
of the upgrade: turn on the trickle, or run a backfill, to catch up. Details fetched before
versions existed are version 1.

**Known limits:**

- **Retries aren't counted** in `STRAVA_DETAILS_PER_DAY`, only the start times given out. A
  job that keeps failing for reasons other than Strava's rate limit (which pauses details
  jobs instead) makes up to 4 calls: its try and 3 retries.
- **A start time counts even if no call is made.** A backfill's job for an activity that got
  its details another way meanwhile (the button, say) ends as `had_details` without asking
  Strava, but its start time still counts towards the day.
- **Settings' count includes activities already queued.** "N of yours have none yet" drops
  only as their jobs run, not when a backfill is pressed.
- **No worker, then a burst.** Jobs that fell due while no worker was running all run back to
  back once one starts (see the failure modes table in
  [How jobs run](#how-jobs-run-and-what-happens-when-something-fails)).
- **Lost Redis data resets the day's count.** If Redis loses its data, the day's count starts
  again from zero, so that day can go over the cap.
- **A revoked athlete is chosen again.** An athlete who took back the app's access on Strava
  stays linked here unless the [Strava webhook](#strava-webhook-optional-off-by-default)
  tells us (it unlinks them). Until then, backfills keep choosing their activities. Each job
  ends as `revoked` after one refused token refresh, but still takes a start time.
- **A webhook can wait on a backfill.** If a backfill runs in the moment a sync stores a new
  activity, it can book that activity's details for later. The activity's outbound webhooks
  then wait for that time. This is rare.
- **The oldest rows are left out.** Activities stored before `athlete_id` existed (it's
  empty for them) are never chosen by backfills. The button still fetches their details.
- **Account › Recent jobs fills up.** After a backfill, the list (the last 10) is mostly
  details jobs.
- **The overnight trickle shares the day's start times.** It counts towards
  `STRAVA_DETAILS_PER_DAY` like everyone's backfills, so a large `per_night` can leave
  people's own backfills waiting for the next day; nothing is set aside for them.
- **A night can come up short, never over.** Each trickle run claims its share of the night's
  number before queueing and gives back what it didn't queue. If it can't give it back (the
  worker killed partway, or Redis failing at that moment), the rest of that night's number
  stays claimed and isn't queued; the next night starts afresh.

### Weather (National Weather Service)

`api.weather.gov` needs no key or account, but asks every request to say what the app is and
how to reach whoever runs it. To turn weather on:

1. Set `NWS_USER_AGENT` in `.env` to the app's name and a contact, e.g.
   `NWS_USER_AGENT=terminator (you@example.com)` (an email or a URL).
2. Recreate the API and worker (`docker compose up -d`, or `make up`).
3. Users turn on "Look up the weather" in Settings.

What it finds: the observation nearest the activity's start, from the nearest of up to three
observation stations (`/points/{lat},{lon}`, then `/stations/{id}/observations` within an hour
of the start). Which stations serve a point is kept in Redis for 30 days.

### Air quality (EPA AirNow)

AirNow needs a free API key. To turn air quality on:

1. Request an account at https://docs.airnowapi.org/ (Log In › Request an AirNow API Account),
   then log in: your key is on your account page.
2. Set `AIRNOW_API_KEY` in `.env` (it's a secret: keep `.env` private).
3. Recreate the API and worker (`docker compose up -d`, or `make up`).
4. Users turn on "Look up the air quality" in Settings.

What it finds: AirNow's worst reading near the start (AirNow calls its data preliminary). For
an activity that started in the last two hours that's the current hour's, from AirNow's 2026
API (`/aq/observation/current/ziplatlong`, which replaced `/aq/observation/latLong/current/`;
AirNow picks the closest reading per pollutant within 25 miles). Otherwise it's that day's,
from `/aq/observation/latLong/historical/` (within 25 miles). AirNow's 2026 change didn't
mention that endpoint; if it's been retired, those activities just get no air quality (a 404
or 410 there counts as nothing found, not as an outage to retry). The key travels in the
request URL, so request URLs are never logged and AirNow's errors never include them.

### Outbound webhooks for new activities

Each user can add up to 10 webhooks (Settings › Webhooks, or the API below). Every new activity
of theirs that started within `FOLLOWUP_MAX_AGE_DAYS` (any sport, indoors too) is POSTed to
each one as JSON, once its [full details](#full-details) and weather and air quality lookups
are done, so it includes them (or goes without: `null` if a lookup is off, found nothing or
failed).

| Endpoint | What it does |
| --- | --- |
| `GET /webhooks` | Your webhooks, with how each one's last delivery went (`last_status`, `last_error`, `last_success_at`), its `failed_deliveries` in a row, and `paused_at` |
| `POST /webhooks` `{"url": "https://...", "description": "..."}` | Add one. The response holds its `secret`, shown only this once |
| `POST /webhooks/{id}/test` | Send a `ping` event, signed like the rest (even while it's paused) |
| `POST /webhooks/{id}/resume` | Unpause one (see [Pausing](#pausing-a-webhook-that-keeps-failing)) |
| `DELETE /webhooks/{id}` | Remove one; deliveries still queued for it are dropped |

#### What a delivery looks like

The activity is as `GET /activities` lists it (SI units, without Strava's `raw` payload); the
weather and air quality as `GET /activities/{id}/conditions` gives them:

```http
POST /hooks/terminator HTTP/1.1
Content-Type: application/json
User-Agent: terminator/0.17.0
Terminator-Event: activity.created
Terminator-Delivery: 7f7a8f4c344745339fa5ac16fd745f88
Terminator-Signature: t=1765262400,v1=5d41402abc4b2a76b9719d911017c592...

{"version": 1, "id": "7f7a8f4c...", "event": "activity.created",
 "created_at": "2026-12-09T06:40:00+00:00", "webhook_id": "...",
 "activity": {"id": "...", "name": "Morning Run", "distance_m": 5000.0, ...},
 "weather": {"temperature_c": 5.0, ...}, "air_quality": {"aqi": 57, ...}}
```

- `event` is `activity.created` (an activity stored here for the first time, not
  necessarily just created on Strava) or `ping` (a test, with no activity).
- `version` is the payload's shape. It goes up only for a change that could break a receiver
  (a field removed, renamed or retyped); new fields can appear without it, so ignore ones you
  don't know.
- `id` (also `Terminator-Delivery`) is the same on every retry of a delivery, so a receiver
  can ignore one it has already handled.
- `created_at` is when that attempt was sent (new on each retry, like `t` below).
- What's sent is read when it's sent, so it's the activity as stored then.

#### Checking the signature

`v1` is the HMAC-SHA256, keyed with the webhook's secret, of `<t>.` followed by the raw body.
Check it on the bytes you received (before parsing the JSON), compare in constant time, and
refuse a `t` more than a few minutes old so a captured request can't be replayed:

```python
import hashlib, hmac, time


def valid(secret: str, header: str, body: bytes) -> bool:
    parts = dict(p.split("=", 1) for p in header.split(","))
    expected = hmac.new(secret.encode(), f"{parts['t']}.".encode() + body, hashlib.sha256)
    fresh = abs(time.time() - int(parts["t"])) < 300
    return fresh and hmac.compare_digest(expected.hexdigest(), parts["v1"])
```

`t` is when that attempt was sent, so it's new on each retry.

#### Delivery and retries

- **Success** is any 2xx. Connecting and each read get 10 seconds, and the whole attempt 60
  (RQ's job timeout), so a receiver can't hold the worker by answering a byte at a time.
  Anything else (a timeout, a 4xx or 5xx, or a redirect, which is never followed) is a failed
  attempt: it's recorded on the webhook
  (Settings shows it, in the server's time zone) and retried after 1 minute, 10 minutes, 1
  hour and 6 hours. After the last, the job shows as failed in Admin › Jobs (`source`
  `webhooks`, `kind` `webhook`).
- **It waits for the details and lookups.** A delivery is an RQ job that depends on its
  activity's details job and weather and air quality jobs, with failures allowed: it goes
  once each has finished or failed for good. One waiting for a retry holds it back, so
  Strava's rate limit or a weather outage can delay it by up to about 2 hours. Retrying a
  failed one by hand doesn't send it again.
- **At most 4 deliveries run at once** across all users (an RQ `RateLimit`). They share the
  worker with Strava syncs; a slow or silent receiver holds it for at most 60 seconds an
  attempt.
- **Nothing is sent** for a deactivated user, a webhook removed meanwhile, a paused one
  (tests aside), or while a superuser has [turned webhooks off](#turning-webhooks-off-for-everyone).

#### Pausing a webhook that keeps failing

When 3 deliveries in a row fail every attempt (each about 7 hours of retries), the webhook is
paused (`paused_at`), so a receiver that's gone for good stops getting tries and filling the
failed jobs. Attempts with retries left and tests don't count; any success resets the count.
While it's paused, new activities aren't queued for it and deliveries already queued are
skipped. Settings shows it as paused, with the last error. Fix the receiver, send a test (tests
still go), then resume it (Resume, or `POST /webhooks/{id}/resume`). Activities that arrived
while it was paused aren't sent afterwards.

#### Turning webhooks off for everyone

A superuser can stop every user's deliveries at once (say, while a receiver misbehaves):
**Admin › Users and invites › Webhooks**, or `PATCH /admin/webhooks` `{"enabled": false}`
(`GET /admin/webhooks` shows it). It's on by default and kept in `server_settings`, like the
weather and air quality switches. While it's off, new activities queue no deliveries, and those
already queued, tests included, are skipped when they run (no failure, nothing counted towards
pausing); they aren't sent once it's back on. Users keep their webhooks, and Settings tells them
it's off.

#### Addresses, https and secrets

- **Private addresses are refused.** A webhook's host must resolve only to public addresses,
  not localhost, 10.x, 172.16-31.x, 192.168.x, 100.64.x (Tailscale), link-local or cloud
  metadata addresses, or the Compose services, so a user can't use one to reach the server's
  own network. IPv6 forms that carry an IPv4 address (mapped, compatible, NAT64, 6to4, Teredo)
  are judged by that address. Every address the host has must be public, not just one.
- **Checked twice, then pinned.** It's checked when the webhook is added and again for each
  delivery, and the request goes to an address that was checked (keeping the host name for TLS
  and the `Host` header, in ASCII for an international name), so a DNS answer that changes in
  between can't redirect it. If an address can't be connected to (an IPv6 one in a container
  without IPv6, say), the next is tried, up to 3; a request is never sent twice.
- **https on the internet.** A public address needs `https://`, so the activity, its start
  location included, never crosses the internet unencrypted. Plain `http://` is accepted only
  for a private address.
- **`WEBHOOKS_ALLOW_PRIVATE=true`** lifts the private-address rule, on a server where every
  user is trusted (say, to post to Home Assistant on your network, where `http://` is fine).
- **Proxy settings are ignored** (`HTTPS_PROXY` and the like), since the request must go to
  the checked address. A server that can reach the internet only through a proxy can't deliver
  webhooks.
- **Secrets** are stored encrypted (like Strava tokens) and never shown again. There's no
  editing or rotating yet: to change a URL or secret, add the webhook again and remove the old
  one (its id changes). Webhook URLs are never logged, since some carry a token.

### Adding a follow-up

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

### Why our own clients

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


## Accounts and sign-ups

**Who can sign up** is the `SIGNUPS` setting:

| `SIGNUPS` | Sign-up (GUI and `POST /auth/register`) |
| --- | --- |
| `open` (default) | Anyone who can reach the site |
| `invite` | Only with a one-time invite code, made by a superuser on the Admin page or with `POST /admin/invites`. Codes expire (7 days by default) and are stored only as hashes |
| `closed` | No one. Superusers add accounts with `make create-user email=…` |

With `invite` or `closed`, make the first account on the server:
`make create-user email=me@example.com superuser=1` (it asks for the password).

**Admin page (superusers).** Lists every account with its Strava link and activity count, and
can deactivate or reactivate one, or end all of its logins. A deactivated user can't log in and
their current logins stop working at once; their data is kept. The API is the same:
`GET /admin/users`, `PATCH /admin/users/{id}` with `{"is_active": false}`,
`POST /admin/users/{id}/logout-all`, and `GET`/`POST`/`DELETE /admin/invites`. Superuser rights
still come only from the server (`make superuser`), never from the page or the API.

**Log out everywhere.** Settings › Logins ends every login you have: other browsers, API
access and refresh tokens, and this browser. `POST /auth/logout-all` does the same from the API.
Changing your password ends your other logins but keeps the browser you changed it in. API keys
aren't affected (revoke them separately). Phone app devices are removed too (see below). How it works: each user has a counter that every token
records when it's issued; bumping it invalidates all older tokens. Tokens from before 0.7.0
count as 0, so upgrading logs no one out.

**Rate limits.** Failed logins are counted per email and per client address, in Redis:

| Setting | Default | |
| --- | --- | --- |
| `LOGIN_MAX_FAILURES_PER_EMAIL` | 10 | then that email's logins get `429` (even with the right password) until the window ends |
| `LOGIN_MAX_FAILURES_PER_IP` | 50 | the same, per client address |
| `LOGIN_WINDOW_S` | 900 | the window, in seconds |
| `SIGNUPS_PER_IP_PER_HOUR` | 20 | sign-up attempts per address per hour |

A successful login clears that email's count. Responses carry `Retry-After`. Behind a reverse
proxy every request seems to come from the proxy, so per-address limits would lump everyone
together: set `FORWARDED_ALLOW_IPS` to the proxy's address (uvicorn then trusts its
`X-Forwarded-For`). Per-email limits work either way.

**Metrics.** With metrics on, `/metrics` also has `terminator_auth_logins_total{via,result}` (`via`: web,
api, device, refresh; `result`: success, failure, inactive, rate_limited), `terminator_auth_signups_total{result}`,
`terminator_auth_logouts_everywhere_total{by}`, and gauges counted at each scrape:
`terminator_users{state}` (active, inactive), `terminator_superusers` and
`terminator_strava_accounts` (linked). There's no count of active sessions: logins aren't
stored, so there's nothing to count.

Logins and sign-ups refused by the limits above count as `result="rate_limited"`, so they're
easy to alert on:

```promql
sum by (via) (increase(terminator_auth_logins_total{result="rate_limited"}[15m])) > 0  # a login limit was hit
sum(rate(terminator_auth_logins_total{result="failure"}[5m]))                          # wrong passwords per second
increase(terminator_auth_signups_total{result="rate_limited"}[1h]) > 0                 # the sign-up limit was hit
```

## Phone app devices

Groundwork for an iOS app with push notifications. Nothing sends notifications yet; this keeps
track of where they'd go, tied to each phone's login.

- The app logs in with `POST /auth/device-login`:
  `{"email": ..., "password": ..., "device": {"name": "Ada's iPhone", "platform": "ios",
  "app_version": "1.0", "push_token": "<APNs token>", "push_sandbox": false}}`. It gets the
  usual access and refresh tokens plus a `device_id`, with the same rate limits as `/auth/login`.
  `push_token` can wait: send it later with `PATCH /devices/current`.
- Those tokens carry the device's id and work only while the device exists. Removing it logs
  that phone out at once, and its push token goes with it. Refreshing records when it was
  last seen.
- `GET /devices` lists yours (push tokens are never shown, only whether there is one);
  `PATCH /devices/current` sets the app's push token, name or version (`push_token: null`
  stops notifications); `DELETE /devices/current` logs the phone out from the app; and
  `DELETE /devices/{id}` removes one from any login (a lost phone). Settings › Logins lists
  them with a Remove button.
- Log out everywhere, and changing your password, remove every device.
- A push token belongs to one app install, so if it turns up on another device (a reinstall,
  or someone else logging in on that phone) it moves there, and nobody gets another person's
  notifications.
- Devices log in with the user's password, never with API keys, which stay machine-only.

## To do

Bigger features, roughly in order:

- [ ] **Apple Health** as a second data source: its own `apple_health_*` tables, service, routes
  and jobs, mirroring Strava (see AGENTS.md), and a decision on how `/activities`, `/count` and
  `/totals` combine sources.
- [x] **Totals split by sport** (0.10.0): with all sports shown, the Totals page stacks each bar by
  sport, with a legend and the same numbers as a table.
- [x] **Activity list columns** (0.10.0): pick which columns the activity lists show, and their
  order ("Columns" on the Activities page, or `activity_columns` in
  `PATCH /users/me/preferences`), starting from date, sport, distance, time, pace and elevation.
- [ ] **Activity breakdowns**: laps, splits (per km and per mile) and best efforts, from an
  activity's full details. They're stored in `raw` today ("Get full details from Strava") but
  not shown or queryable. Likely tables of their own (`strava_activity_laps`,
  `strava_activity_splits`, `strava_activity_best_efforts`), keyed to the activity and
  replaced whole whenever full details are stored, filled from `raw` in the migration; then
  tables on the activity page, and best efforts across activities (fastest 5k this year).
  Segment efforts could follow the same way.
- [x] **Local gear fields** (0.11.0): `is_active`, `is_running` and a local default on
  `strava_gear`, set in the GUI (one at a time or several at once) or with `PATCH /gear`;
  filters on the Gear page and `GET /gear`; `GET /gear/default`; the edit dialog lists only
  active gear, defaults first; every bike and pair of shoes from the athlete profile, and
  Strava's `retired` flag if it sends one. The Gear page's columns are customizable too.
- [x] **Icons by type** (0.13.0): our own line icons (`app/web/static/icons.svg`) beside each
  activity's sport type and each gear's kind, in the activity lists, the activity page, the
  home page's sport cards, the Totals legend, the rotation cards and the Gear pages. Sport
  types without their own icon get a generic one. The default name presets have icons too
  (beside activities renamed with one or named like one, in the rename dialog and the
  rotation); presets you add don't.
- [x] **Totals by preset** (0.14.0): the Totals page and `GET /activities/totals` split by name
  preset as well as by sport, and a `preset` filter on the activity endpoints. See
  [Totals](#totals). Activities that aren't a preset are left out of preset totals.
- [ ] **Push notifications**: send them (APNs) to the devices above, for example when a sync
  finishes or a new activity arrives.
- [x] **Installable app (PWA)** (0.12.0): a manifest with Android (maskable) and iOS icons, and
  a service worker that shows an offline page and caches scripts and styles. See
  [Installing it as an app](#installing-it-as-an-app).
- [ ] **Web push**: notifications from the service worker (the Push API, with VAPID keys), for
  the same events as the phone app's. iOS allows it only for an app added to the home screen.
- [ ] **Strava webhook in production**: it's built (see below) but needs a public HTTPS address,
  so it waits on HTTPS for the deployment.
- [x] **Worker metrics** (0.20.0): follow-up results, syncs, Strava webhook events, new
  activities, details jobs queued and refused by backfills and the trickle, the trickle's
  start, where details jobs stand (paused, the day's start times, tonight's trickle), paused
  webhooks, and activities stored and still missing full details, served by `/metrics`. See
  [Metrics](#metrics).
- [x] **Strava response metrics** (0.21.0): every answer from Strava counted by status,
  endpoint and caller, from the API and the worker (`terminator_strava_responses_total`), 429s
  on their own (`terminator_strava_rate_limited_total`), and Strava's rate-limit headers as
  gauges (`terminator_strava_rate_limit`, `terminator_strava_rate_limit_used`), with alerts on
  both. See [Metrics](#metrics).
- [x] **Tidy up the metrics, alerts and dashboards** (0.21.0): a Grafana dashboard
  ([docs/prometheus/grafana-dashboard.json](docs/prometheus/grafana-dashboard.json)),
  `promtool test rules` tests that fire, and keep quiet, every alert, and more distinct
  metrics: `terminator_followups_total` split by what each follow-up does, and gauges whose
  states overlapped (superusers among active users, activities missing details among stored
  ones) split so every `state` label sums to something meaningful (see "Renamed in 0.21.0" in
  [Metrics](#metrics)). Alerts reviewed: `TerminatorDetailsRateLimited` became
  `TerminatorStravaRateLimited` (any caller), `TerminatorFollowupsFailing` one alert per
  follow-up (webhook deliveries alert only on our own errors, not receivers'), and two Strava
  alerts were added. No metric measures a time or size, so none needed a unit; the details
  gauges stay a number beside its own limit (`terminator_details_slots_used` and
  `terminator_details_slots_per_day`), as Prometheus recommends.
- [x] **Interrupted jobs** (0.16.0): syncs and webhook events retry, the worker notices a
  dead job within minutes, full syncs resume, and the worker gets 60 seconds to stop (see
  [How jobs run](#how-jobs-run-and-what-happens-when-something-fails)).
- [x] **Look up missing weather and air quality, without Strava** (0.16.0): see
  [Looking up missing](#looking-up-missing-weather-and-air-quality). Still open: AirNow's
  daily historical endpoint could reach past `FOLLOWUP_MAX_AGE_DAYS` (if it survived the 2026
  change; check with a real key), which would need its own age limit.
- [x] **Job queue overhaul** (0.16.0): stayed on RQ with a layer of our own (see
  [Why RQ](#why-rq)): the Admin › Jobs page, retrying failed jobs through the one-per-user
  claims, a stuck-jobs check, the `terminator_jobs` metric and failure-mode tests. Still open:
  re-fetching one activity's gear as a job of its own (its details have one since 0.18.0),
  and testing a real Redis restart.
- [x] **Outbound webhooks for new activities** (0.17.0): see
  [Outbound webhooks](#outbound-webhooks-for-new-activities).
- [x] **Full details as jobs, for new activities and as a backfill** (0.18.0): see
  [Full details](#full-details). The plan it followed:
  Syncs store Strava's
  summaries; full details (calories, temperature, perceived exertion, the description, laps,
  splits, best efforts) come only from "Get full details from Strava" (one call, inline in the
  request) and from Strava webhook events. Strava's read limit (about 1,000 a day, shared by
  every user) is what shapes this:
  1. **A details job** per activity (`enqueue_unless_active`, id `details-<activity id>`):
     one at a time across all users (a `RateLimit`), retried after 15 minutes when Strava
     rate-limits it, and the existing button and `POST /activities/{id}/fetch-details` able
     to queue it rather than wait.
  2. **A follow-up for new activities**: each new one gets a details job from
     `followups.new_activities`, skipped when a Strava webhook event already fetched them.
     Outbound webhook deliveries wait for it too (`after=`), so they include calories and the
     description.
  3. **A backfill of the last N**: "Get full details for the last N activities" (say 10 or
     100) in Settings and the API, and for everyone on Admin › Jobs, choosing activities
     without `details_fetched_at` from what's stored (no Strava calls to choose), then one
     details job each. Capped per run, so one press can't use up the day's quota.
- [x] **An automatic full details trickle** (0.19.0): Admin › Full details overnight, see
  [Full details](#full-details). Still open: reading what's really left of Strava's quota
  (`X-ReadRateLimit-Usage`) rather than trusting our own count, and keeping some of each day's
  start times for people's own backfills.
- [x] **Details versions** (0.19.0): `details_version` and `DETAILS_VERSION`, so a release that
  takes more from full details gets them fetched again by backfills and the trickle, see
  [Full details](#full-details).
- [ ] **A dedicated docs site, on GitHub Pages.** This README has outgrown one page. Build a
  docs site from the repo, published by a GitHub Actions workflow on each release. Options to
  compare: [Docusaurus](https://docusaurus.io) (React and MDX, versioned docs, but a Node
  toolchain beside our Python one) and [MkDocs](https://www.mkdocs.org) with Material (Python,
  so `uv` installs it like everything else, and versioned docs with `mike`); look for others
  too. The deciding question is how much of it can come from the code itself, so it can't
  drift:
  - **The API reference** from FastAPI's OpenAPI schema (`create_app().openapi()`, written at
    build time), shown with Redoc, Scalar or Swagger UI.
  - **The settings table** from `Settings` in `app/core/config.py` (names, defaults, the
    comments above each), like `tests/test_env_examples.py` already checks the env examples.
  - **Code reference** from docstrings (MkDocs has `mkdocstrings`; Docusaurus has nothing as
    direct for Python).
  - **Job kinds, messages and limits** (`JOB_KINDS`, `JOB_TITLES`, `STRAVA_DETAILS_PER_DAY`,
    ...) from the modules that define them.
  - A CI check that the site builds, with no broken links, so a change that breaks the docs
    fails like a failing test. Keep the README as a short start, linking to the site.
- [ ] **Hosting on Google Cloud, with a guide and deploy scripts.** Today's guide
  ([docs/deploy](docs/deploy/README.md)) runs the compose stack on one machine. Work out and
  document the GCP options, then pick one to support end to end:
  - **A Compute Engine VM running the compose stack** (closest to today: Postgres and Redis in
    containers, persistent disk, the same `.env`). Cheapest to start, nothing to change in the
    app.
  - **Managed services**: the API on Cloud Run, Postgres on Cloud SQL, Redis on Memorystore,
    secrets in Secret Manager. The worker doesn't fit Cloud Run's request model (it runs
    continuously, holds a scheduler and runs maintenance every minute): it needs a small VM,
    GKE, or Cloud Run with always-on CPU and one instance. Migrations would run as a Cloud
    Run job before each deploy instead of at startup.
  - **App changes it may need**: connecting to Cloud SQL (the Cloud SQL connector, or a unix
    socket in `DATABASE_URL`); Redis with TLS and AUTH for Memorystore; reading secrets from
    Secret Manager or env vars it fills in; logs as JSON that Cloud Logging reads with the
    right severity (structlog already writes JSON); health checks for the load balancer;
    `FORWARDED_ALLOW_IPS` for Google's load balancer; and checking nothing assumes one
    long-lived API process (the API keeps nothing per process now, but confirm).
  - **Helper scripts** (say `scripts/gcp/`, or `make gcp-*` targets): create the project's
    resources (`gcloud`, or Terraform/OpenTofu if it grows), push the image to Artifact
    Registry (or use ghcr.io's), deploy a release, run migrations, create the first superuser,
    and tear it all down. They take names and regions as arguments and never hold secrets.
  - **The docs**: costs at small scale, backups (Cloud SQL's, or `pg_dump` to a bucket),
    upgrades, and setting `STRAVA_REDIRECT_URI` and the Strava webhook URL to the public
    address.
- [ ] **Running behind a reverse proxy, properly documented.** The deploy guide has a short
  Caddy example; give it its own section, with working configs for **Caddy** (automatic
  HTTPS), **nginx** (with certbot) and **Nginx Proxy Manager** (its GUI, for people who'd
  rather not write config), each covering: HTTPS, forwarding `X-Forwarded-For` and
  `X-Forwarded-Proto` (and setting `FORWARDED_ALLOW_IPS` to the proxy's address so the app
  trusts them), `SECURE_COOKIES=true`, request size and timeouts, keeping `/metrics` private,
  and the compose changes for running the proxy beside the stack (a shared network, the app's
  port no longer published). Check whether the app needs anything for it (a root path setting
  for serving under a sub-path such as `/terminator/`, say), and test each config once for
  real before documenting it.

## Strava webhook (optional, off by default)

Polling with `/strava/sync` works without it. To get pushes from Strava when
activities are created, edited or deleted, or when a user revokes access:

1. Expose the API on public HTTPS (e.g. a tunnel in dev).
2. In `.env`: `STRAVA_WEBHOOK_ENABLED=true` and `STRAVA_WEBHOOK_VERIFY_TOKEN=<random>`, then `make up`.
3. `make strava-subscribe url=https://<host>/api/v1/strava/webhook`
4. Put the printed id in `.env` as `STRAVA_WEBHOOK_SUBSCRIPTION_ID` and restart, so events
   for any other subscription are refused.

Events are queued and handled by the worker, so the endpoint answers Strava fast.
Strava doesn't sign webhook events, so the worker never trusts one on its own: it
re-fetches created or updated activities with the athlete's token, and only deletes an
activity or unlinks an athlete after the Strava API confirms it.

## Development

```bash
make install   # uv sync, and the git hooks (no commits to or pushes to master; use a branch)
make check     # lint + tests (tests need Docker for testcontainers)
make alerts-check   # check docs/prometheus/alerts.yml and run its tests with promtool (Docker; CI runs it)
make watch     # stack with live code sync into containers
make migration m="add something"   # autogenerate a migration (stack must be up)
```

See [AGENTS.md](AGENTS.md) for layout and conventions.

### Upgrading from 0.4.x: the Compose project is now `terminator`

Before 0.5.0 the Compose project was called `strava-app`. Docker names volumes after the
project, so after upgrading the stack would start with new, empty `terminator_pgdata` and
`terminator_redisdata` volumes. Your data is still in the `strava-app_*` ones; copy it across
once, with the stack stopped:

```bash
docker compose -p strava-app down            # stop the old stack; keeps its volumes
docker compose up --no-start db redis        # create the new, empty volumes
for v in pgdata redisdata; do
  docker run --rm --entrypoint sh -v strava-app_$v:/from:ro -v terminator_$v:/to \
    postgres:17-alpine -c 'cp -a /from/. /to/'
done
make up
```

Check your data is there (e.g. `GET /activities/count`), then remove the old volumes and image:
`docker volume rm strava-app_pgdata strava-app_redisdata` and `docker image rm strava-app:local`.

## CI / images

- `.github/workflows/ci.yml`: `make lint`, `make test-cov`, and an `alembic check` that
  fails if models changed without a migration.
- `.github/workflows/docker.yml`: builds the image on PRs; on `master` and `v*` tags pushes
  multi-arch images to `ghcr.io/<owner>/<repo>` (`latest`, `sha-…`, semver). It also attaches a
  build provenance attestation, but only when the repo is public: GitHub doesn't offer them for
  private repos on personal accounts.
- `.github/workflows/release.yml`: when `VERSION` changes on `master`, creates the GitHub
  release (see below) and starts the Docker build for its tag.
- Dependabot keeps Actions, Python deps and the base image current.

## Versioning and releases

The version lives in [`VERSION`](VERSION), as plain `MAJOR.MINOR.PATCH` (semver without
pre-release suffixes). `pyproject.toml` holds the same number; a test fails if they differ.
The running app reports it at `GET /version` and in `/docs`.

To release:

```bash
make bump part=patch    # 0.1.0 -> 0.1.1: fixes
make bump part=minor    # 0.1.0 -> 0.2.0: new features, nothing breaks
make bump part=major    # 0.1.0 -> 1.0.0: breaking API changes
make bump version=1.4.0 # or set it exactly
make version            # print the current version
```

`make bump` updates `VERSION`, `pyproject.toml` and `uv.lock`. Commit those three and merge to
`master`. The Release workflow then:

1. Checks `VERSION` is valid, matches `pyproject.toml`, and is higher than the last release.
   If that version is already released it stops there, so merging other changes never
   re-releases.
2. Creates tag `v<VERSION>` and a GitHub release. The notes start with a summary (version,
   number of commits, Docker image) and every commit since the previous release, followed by
   GitHub's generated list of merged pull requests and new contributors.
3. Starts the Docker workflow for the tag, which pushes `ghcr.io/<owner>/<repo>:<version>` and
   `:<major>.<minor>`.

**If something failed** (for example the release exists but its Docker image never built),
run it by hand: Actions → Release → Run workflow, on `master`. For the current version it
creates the release if it's missing, and always rebuilds the Docker image for its tag. An
existing tag isn't moved, and its notes cover only the commits in that tag.

The first release was `v0.1.0`, created when `VERSION` first landed on `master`. To preview the
notes locally: `GITHUB_OUTPUT=/dev/stdout .github/scripts/prepare-release.sh`, then read
`release-notes.md` (it's gitignored).

## Security notes

- Strava access and refresh tokens are Fernet-encrypted at rest (`TOKEN_ENCRYPTION_KEY`).
  Rotating that key makes stored tokens unreadable, so users would need to reconnect.
- Change `SECRET_KEY` and the Postgres password for any non-local deployment.
- Failed logins and sign-ups are rate limited (see [Accounts and sign-ups](#accounts-and-sign-ups));
  behind a proxy, set `FORWARDED_ALLOW_IPS` so per-address limits see real addresses. On a public
  server, consider `SIGNUPS=invite` or `closed`.
- Logging out ends the session in that browser. If a login may have leaked (a lost phone, a
  shared computer), use "Log out everywhere", or a superuser can do it for any account.
- API keys are stored only as SHA-256 hashes and shown once. `/metrics` accepts only an API
  key with the `metrics` scope, never a login token. Revoke a key that may have leaked with
  `make revoke-api-key`.
