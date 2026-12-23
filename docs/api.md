# Using the API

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
curl -X POST -H "Authorization: Bearer $TOKEN" "$API/strava/sync?full=true"  # everything (superusers)
curl -H "Authorization: Bearer $TOKEN" $API/jobs/<job_id>                    # job status
curl -H "Authorization: Bearer $TOKEN" "$API/jobs?source=strava&status=failed" # job counts + recent
```

| Endpoint | What it does |
| --- | --- |
| `POST /auth/register`, `/auth/login`, `/auth/refresh` | Users and JWTs (access 30 min, refresh 14 days) |
| `GET /auth/signups` | Who may sign up here (`open`, `invite` or `closed`), without a login (see [Signing up in the app](accounts.md#signing-up-in-the-app)) |
| `POST /auth/device-login`, `POST /auth/device-pair` | The phone app's login, with a password or a QR code's pairing code: tokens tied to a device (see [Phone app devices](accounts.md#phone-app-devices) and [Logging in with a QR code](accounts.md#logging-in-with-a-qr-code)) |
| `GET /users/me` | Current user, with `is_superuser` (only superusers may ask for a full Strava sync) |
| `PATCH /users/me/preferences` | Your preferences: units, week start, clock, [your time zone](accounts.md#your-time-zone) (`time_zone`, `""` for the server's), list columns, weather and air quality lookups, the daily step goal (`daily_step_goal`, 0 removes it), goals per measurement kind (`measurement_goals`, merged into yours, `null` removes one; see [Goals](apple-health.md#goals)), steps on the GUI's home page (`show_steps_on_home`), and [push notifications](push-notifications.md#turning-them-on) (`notify_new_activities`, `notify_always`, `notify_run_always`, and each kind on its own: `notify_run_shoes`, `notify_run_rename`, `notify_workout`, `notify_yoga`), and the [post-run stretch](post-run-stretch.md) (`stretch_reminders`, `stretch_window_h`) |
| `GET /devices`, `PATCH/DELETE /devices/current`, `DELETE /devices/{id}`, `POST /devices/current/test-push` | Phone app devices, their push tokens, and a test notification, or with `{"kind": "run"}` (`workout`, `yoga`) a [sample](push-notifications.md#samples) of your newest such activity (see [Phone app devices](accounts.md#phone-app-devices)) |
| `POST /users/me/password` | Change your password (the current one and the new one in the body): ends your other logins and answers with new tokens for this one; see [Accounts](accounts.md#accounts-and-sign-ups) |
| `DELETE /users/me` | Delete your account and everything of yours (your password in the body); see [Deleting an account](accounts.md#deleting-an-account) |
| `GET /strava/connect` | Strava consent URL (state is a signed 10-minute JWT) |
| `GET /strava/callback` | OAuth redirect target; links athlete, queues full sync |
| `GET/DELETE /strava/account` | Linked athlete, and when the server last heard from Strava about you: the last completed sync (`last_synced_at`), the last webhook event (`last_event_at`, with `webhook` saying whether this server gets them); unlink revokes access at Strava and deletes what was synced from it |
| `POST /strava/sync` | Queue a sync job (`full=true` for a backfill, superusers only); one per user at a time |
| `GET /changes?since=` | What changed since the last pull, for the phone app: activities, measurements, days, exercises and workouts changed or deleted, gear, injuries and routines whole if they changed, and a `cursor` for next time (see [Changes since a time](changes.md)) |
| `GET /home` | The phone app's Home tab in one request: today's steps, this week's totals and activities, what needs doing, Strava's freshness, current injuries and the rotation, in your time zone (`tz`; see [Home](#home)) |
| `GET /activities` | Synced activities from the local DB, newest first (`limit`, then `cursor` or `offset`, plus the filters below; see [Paging](#paging)) |
| `GET /activities/count` | How many synced activities match the filters, total and per sport type |
| `GET /activities/totals` | Count, distance, time and elevation per `week`, `month` or `year` (`period`, `by_sport`, plus the filters) |
| `POST /activities/conditions/lookup-missing` | Queue weather and air quality lookups for your recent activities that lack them, without calling Strava (see [Looking up missing](follow-ups.md#looking-up-missing-weather-and-air-quality)); one per user at a time |
| `GET /activities/conditions/lookup-missing` | Where the lookups your last "Look up missing" queued have got to: `waiting`, `running`, `finished`, `failed`, how many `found` a reading (and `by_kind`), and `done` once nothing's left to wait for; 404 if you haven't asked (see [Following the lookups](follow-ups.md#following-the-lookups)) |
| `GET /activities/{id}` | One synced activity, including Strava's full payload (`raw`) |
| `POST /activities/{id}/notify` | Send its push notifications to your phones again, as a new activity's (any age, everything offered): `202` with a job (see [Sending an activity's notifications again](push-notifications.md#sending-an-activitys-notifications-again)) |
| `POST /activities/{id}/rename`, `PATCH /activities/{id}` | Rename it, or change its sport type, gear, description, commute or trainer flags, on Strava (see [Renaming](web-gui.md)). With `?dry_run=true` every check runs and the answer is the activity as it would be (or the same error), but nothing is stored or sent to Strava: for trying a [sample](push-notifications.md#samples) notification's buttons |
| `POST /activities/{id}/fetch-details` | Fetch its full details from Strava and store them: `calories_kcal`, `average_temp_c` and `perceived_exertion`, and in `raw` the description, laps, splits, best efforts and more, none of which syncs (summaries) have. Sets `details_fetched_at`; syncs keep it all afterwards |
| `POST /activities/{id}/details-job` | The same as a background job: returns at once (`202`, poll `GET /jobs/{job_id}`), and waits its turn, within `STRAVA_DETAILS_PER_DAY` and Strava's rate limit (`429` when nothing is free for two days; see [Full details](full-details.md)). Its result is `deferred` if it moved to after midnight UTC because Strava's daily reads were nearly used up: asking again returns the job it moved to |
| `POST /activities/details/backfill` `{"count": 100}` | Full details for your newest `count` (1 to 100) activities without them, as spaced-out jobs (see [Full details](full-details.md)); one per user at a time |
| `GET /gear` | Your Strava gear (shoes, bikes) with usage from your synced activities (`kind`) |
| `GET /gear/{gear_id}` | One item of gear by its Strava id, e.g. `g28416614` |
| `POST /gear/refresh`, `POST /gear/{gear_id}/refresh` | Fetch all your gear, or one item, from Strava again now (202): a gear job each, one Strava call each; gear with one waiting to run isn't asked for twice (one running gets another after it, since it may have asked Strava already). 409 without Strava linked |
| `GET /rotation` | Your workout rotation: yesterday, today and tomorrow, in your time zone (`tz`; see [Workout rotation](#workout-rotation)) |
| `GET/PUT/DELETE /rotation/rules` | The days you rotate through, each with its workouts, and those paused for now; `DELETE` clears them |
| `POST /bug-reports` | Send a bug report from the phone app, for superusers to read (an optional `client_id` so a retry can't send one twice; `source`, `user` or `crash_report` for the ones the app sends on its own, with limits of their own; a crash's `signature`, to group repeats; see [Bug reports](bug-reports.md)) |
| `GET/POST /exercises`, `GET/PATCH/DELETE /exercises/{id}` | A library of exercises and yoga poses, searched and filtered, with your own and your changes to the built-in ones (an optional `client_id` so a retry can't add one twice; see [Exercises and yoga poses](exercises.md)) |
| `GET/POST /workouts`, `GET/PATCH/DELETE /workouts/{id}` | Workouts you logged: exercises and poses with their sets, on their own or for an activity (an optional `client_id` so a retry can't add one twice; see [Workouts](workouts.md)) |
| `GET /workouts/totals`, `GET /exercises/{id}/progress` | Volume, sets, reps and time by week, month or year, muscle and exercise; an exercise's best sets, estimated one-rep max and each day ([Totals and progress](workouts.md#totals-and-progress)) |
| `GET/POST /routines`, `GET/PATCH/DELETE /routines/{id}` | Routines: exercises and poses in order with the sets to aim for, built in or your own, to log a workout from (`POST /workouts` with its `routine_id`; [Routines](routines.md)) |
| `GET/POST /injuries`, `GET/PATCH/DELETE /injuries/{id}`, `GET /injuries/{id}/course`, `POST /injuries/{id}/check-ins` | Your injuries and their check-ins (an optional `client_id` so a retry can't add one twice), and each one's course beside your activities (see [Injuries](injuries.md)) |
| `POST /apple-health/samples` | Send samples from Apple Health, with your login or an API key with the `apple_health` scope; a sample sent again replaces itself (see [Apple Health](apple-health.md)) |
| `GET /apple-health/kinds`, `GET/POST /apple-health/measurements`, `DELETE /apple-health/measurements/{id}` | The kinds of measurement kept, with their units and how much counts as kept for a goal (`keep_within`); your measurements, newest first, adding one by hand, deleting one |
| `GET /apple-health/daily/kinds`, `GET /apple-health/daily`, `DELETE /apple-health/daily/{day}` | The daily totals kept (steps, running steps, distance, flights, active energy); your days, newest first, with walking steps worked out; deleting a day (see [Daily totals](apple-health.md#daily-totals)) |
| `GET /strava/activities` | Same listing as `/activities`, filtering only by one `sport_type` (kept for compatibility) |
| `GET /jobs` | Your jobs counted by status, source and kind, plus the most recent (`source`, `kind`, `status`, `since`, `limit`; superusers: `all_users`) |
| `GET /jobs/{id}` | Status of your job (superusers: anyone's) |
| `GET/POST /admin/invites`, `DELETE /admin/invites/{id}` | Superusers: invites to sign up, making one (its `code` and `link` shown only then; an optional `client_id` so a retry gets the same invite and code back within 10 minutes, see [Sending an invite again safely](accounts.md#sending-an-invite-again-safely)), withdrawing one |
| `GET/PATCH /admin/signups` `{"signups": "open"}` | Superusers: who may sign up (`open`, `invite`, `closed`, or `null` for the `SIGNUPS` setting), at once (see [Turning sign-ups on or off](accounts.md#turning-sign-ups-on-or-off)) |
| `GET /admin/jobs`, `POST /admin/jobs/cleanup`, `POST /admin/jobs/{kind}/retry-failed`, `POST /admin/jobs/{kind}/clear-failed` | Superusers: every job kind's counts, a check for stuck jobs, retrying or clearing a kind's failed jobs (see [Jobs](jobs.md)) |
| `GET /admin/bug-reports`, `GET/DELETE /admin/bug-reports/{id}`, `DELETE /admin/bug-reports?signature=` | Superusers: bug reports from the phone app (each with `repeats`, how many share its crash's `signature`; `?signature=` for one crash's), one with its text, deleting one, or every report of one crash (see [Bug reports](bug-reports.md#the-same-crash-again)) |
| `POST /admin/conditions/lookup-missing` | Superusers: look up missing weather and air quality for everyone |
| `GET/PATCH /admin/client-config` `{"health_sync": false}` | Superusers: the phone app's features for everyone (`health_sync`, `background_refresh`, `notification_actions` on by default, `verbose_logging` off); fields left out stay as they are |
| `GET/PATCH /admin/push` `{"enabled": false}` | Superusers: push notifications for everyone (on by default), and whether APNs is set up (see [Push notifications](push-notifications.md)) |
| `POST /admin/push/check` `{"sandbox": false}` | Superusers: whether Apple takes the APNs key, for production or the sandbox, without a phone; a job, whose result is `accepted`, `auth_failed`, `refused` or `off`, failed if APNs couldn't be reached (`503` if APNs isn't set up) |
| `POST /admin/push/test` `{"device_id": ..., "kind": ...}` | Superusers: a test notification to one device, anyone's, or (`{}`) to every device that can get one, or with a `kind` a [sample](push-notifications.md#samples) of each owner's newest such activity; a job each (see [The switch and test notifications](push-notifications.md#the-switch-and-test-notifications)) |
| `POST /admin/details/backfill` `{"count": 100}` | Superusers: full details for the newest `count` activities without them, whoever they belong to |
| `GET/PATCH /admin/details-trickle` `{"per_night": 50}` | Superusers: full details for this many older activities every night, users taking turns (`0`, the default, is off; see [Full details](full-details.md)) |
| `GET /health/live`, `/health/ready` | Liveness; readiness checks DB and Redis |
| `GET /version` | Running version, e.g. `{"version": "0.1.0"}` (no auth) |
| `GET /client-config` | The phone app's configuration, read at launch: `features`, each on or off for everyone, `web_app`, whether the server has its web app, and `conditions`, which weather and air quality sources it offers and how far back each reaches (see [The server's feature switches](ios-app.md#the-servers-feature-switches)) |
| `GET /labels` | The web app's words and icons: sport types, gear kinds (with the sport types done in each), the default presets' icons, kinds of notification, sport groups (Running: every kind of run), and exercises' categories, muscles, equipment and levels, each with its label and icon (see [The web app's words and icons](ios-app.md#the-web-apps-words-and-icons)) |
| `GET /metrics` | Prometheus metrics; needs an API key with the `metrics` scope (see [Metrics](metrics.md)) |
| `POST/GET /api-keys`, `DELETE /api-keys/{id}` | Create, list and revoke API keys (superusers only; everyone makes their own Apple Health keys on Integrations); an optional `client_id` so a retry can't make one twice (see [API keys](admin.md#sending-one-again-safely)) |

## Access tokens

Access tokens expire after `ACCESS_TOKEN_EXPIRE_MINUTES` (default 30). After that every call
returns `401 {"detail":"Could not validate credentials"}`. You can get a new one three ways:

- **`make token`** (local; stack must be up) prints a fresh token without a password (on a
  server: `docker compose exec -T api python -m app.cli token`, see
  [Commands](reference/commands.md#token)). With a single user it needs no arguments:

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

## Syncing

`POST /strava/sync` queues a job that copies your activities from Strava into Postgres. Writes
are upserts keyed on Strava's id, so syncing the same activity twice just updates it.

- **Incremental (default):** fetches activities that started up to **7 days before the last
  completed sync**, not only those after it. The overlap picks up activities uploaded late
  (e.g. a watch that synced days after the workout) and edits to recent ones (a new name, a
  changed sport type or gear). Edits to anything older than that window aren't seen; run a
  full sync, or turn on the webhook, to catch them.
- **Full (`full=true`):** fetches every activity again, newest first. Only superusers may
  ask for one (anyone else gets `403` "Requires a superuser", and nothing is queued): years of
  activities can take hours of Strava's rate limit, which every user of the server shares.
  `GET /users/me`'s `is_superuser` says whether you are one. Linking Strava always runs one,
  for everyone, and until a sync has completed every sync is a full one, so a backfill that
  failed partway is finished by the next run instead of leaving a gap; neither needs
  `full=true`.
- **Full syncs resume.** A full sync saves its place after each batch (the oldest activity
  it has stored so far, in `strava_accounts.backfill_before`). If it's interrupted (the
  worker restarts, Strava fails) and runs again within a day, by its retry or the next sync,
  it carries on from there instead of paging through years of activities again. A place older
  than that (`RESUME_WITHIN`) is dropped and the full sync starts over, so a `full=true` asked
  for later really re-reads everything. Once it completes, the
  place is cleared, and the next incremental sync starts from when that full sync *began*, so
  activities uploaded meanwhile aren't missed. Relinking to a different athlete clears it.

The look-back is `INCREMENTAL_OVERLAP` in `app/services/strava.py`. A sync also fetches gear
(see [Gear](#gear)). Only one sync per user runs at a time (see [Jobs](jobs.md)): while one
is, you get that one back (`already_queued`), and the answer's `full` says whether it gets
everything, whatever you asked for.

## Reading activities

`/activities` only returns what's already in Postgres. It never calls Strava, so it's
fast and doesn't use Strava's rate limit. To pull new data, `POST /strava/sync` (or turn on
the webhook) and read again once the job finishes.

Each activity says what it's missing (`missing`), by the rules of a new activity's
[push notification](push-notifications.md#what-each-sport-gets): a run `shoes` (none, or your
default ones), `name` (still named as Strava names new ones) and `stretch` (no
[post-run stretch](post-run-stretch.md) after it, unless you turned that off), a workout
`preset` (not named with a name preset), yoga `name`, and `[]` for any other sport or once nothing is missing:
`{"sport_type": "Run", "name": "Morning Run", "gear_id": null, "missing": ["shoes", "name"]}`.
`GET /activities`, `GET /activities/{id}` and the answers to renaming and editing have it;
webhooks don't.

`GET /activities`, `/activities/count`, `/activities/totals` and `/activities/records` take
the same filters, combined with AND:

| Filter | Example | Matches |
| --- | --- | --- |
| `sport_type` | `sport_type=Run&sport_type=TrailRun` | Any of the listed types (exact, case-sensitive Strava names; `unknown` matches activities with no sport type) |
| `gear_id` | `gear_id=g28416614&gear_id=none` | Any of the listed Strava gear ids (`none` matches activities with no gear) |
| `after` | `after=2026-01-01` | Started at or after this time |
| `before` | `before=2026-02-01` | Started before this time |
| `commute`, `trainer`, `manual`, `private` | `trainer=true` | Strava's flag is set (`true`) or not set (`false`) |
| `preset` | `preset=Leg Day` | Renamed with that name preset, or named like it (case and spacing don't count); repeat for several |
| `generic_name` | `generic_name=true` | Still named as Strava names new activities, such as "Morning Run" (`true`: not renamed yet), or renamed (`false`) |
| `missing` | `missing=shoes&missing=name` | Missing any of these, as each activity's `missing` says (`shoes`, `name`, `preset`, `stretch`: see [Reading activities](#reading-activities)); repeat for several |
| `details` | `details=false` | Its [full details](full-details.md) are stored (`true`: laps, splits, best efforts, ...), or not, or are outdated so backfills fetch them again (`false`) |

- `after` and `before` take ISO 8601 dates or datetimes. Values without an offset are read in
  your time zone, or the server's `TIMEZONE` until you pick one (see below); add one (`Z`,
  `-05:00`) to be explicit.
- A flag filter skips activities where Strava didn't report that flag at all.
- The count response looks like `{"count": 412, "by_sport_type": {"Run": 300, "Ride": 112}}`,
  largest first. Activities with no sport type are counted under `unknown`. The sport type
  names in it are the values `sport_type` accepts.
- Units are SI, with the unit in the field name: `distance_m`, `moving_time_s`,
  `average_speed_mps`. `start_date_local` is the wall-clock time where the activity happened.
- The list leaves out `raw`; `GET /activities/{id}` includes it.
- `conditions_summary` (since 0.87.0) is a short summary of the activity's weather and air
  quality, for lists:
  `{"temperature_c": 8.3, "description": "Clear", "weather_provider": "nws", "weather_source": "National Weather Service", "aqi": 57, "aqi_category_number": 2, "air_quality_provider": "airnow", "air_quality_source": "AirNow (preliminary data)"}`.
  Each half comes from the first source with a reading, in the order the activity's page shows
  them (NWS and AirNow, which observe, then Open-Meteo), with that source's name to credit
  beside it; a half without a reading is all `null`, and the whole is `null` when nothing was
  found (indoor activities, or none looked up). Every source's full reading is on
  `GET /activities/{id}/conditions`
  ([Weather and air quality](weather-and-air-quality.md#in-the-api)). Webhooks leave it out
  (they carry the full readings).
- `attribution` is "Garmin [device model]" (`"Garmin Forerunner 265"`) for an activity recorded
  on a Garmin device, else `null`. Garmin asks that it's shown with the data wherever it's shown
  or passed on ([Garmin attribution](web-gui.md#garmin-attribution)).

### Paging

`GET /activities` gives at most `limit` activities (50 by default, up to 200). For the next
page, send the answer's `next_cursor` as `cursor`, with the same filters, until
`next_cursor` is `null`:

```bash
curl -H "Authorization: Bearer $TOKEN" "$API/activities?limit=200"
curl -H "Authorization: Bearer $TOKEN" "$API/activities?limit=200&cursor=<next_cursor>"
```

A cursor starts right after the last page's last activity, so activities added or deleted
while you page don't make one come twice or go missing, as they can with `offset` (which still
works; not both at once). `total` counts everything matching the filters. A cursor is opaque:
don't build or change one; one this server didn't give is a `422`. `GET /workouts` and
`GET /exercises` page the same way (since 0.96.0). Measurements and daily
totals page too ([Apple Health](apple-health.md#reading-them)).

One that changes place in the list while you page (a workout moved to another day, an exercise
renamed) may itself come twice, or not at all. So keep what you read by `id`, the later one
winning, and then pull [`GET /changes`](changes.md) with a cursor from before you started: it has
whatever changed meanwhile.

## Text that can't be stored

Postgres can't store a NUL character (`\u0000`), so a request that would store or look for text
with one is a `422`, and nothing is stored. Three kinds of text are accepted without it: names
the server tidies, a bug report's text, and an Apple Health sample's `source_name`. A sample
with one in its `id` is refused alone, in `refused`, and the rest of the upload is stored.

## Totals

`GET /activities/totals` adds up matching activities per period, for charts and training logs:

```js
{"period": "month", "timezone": "America/Los_Angeles", "by_sport": false, "by_preset": false,
 "buckets": [{"start": "2026-01-01", "sport_type": null, "preset": null, "count": 30, "distance_m": 307012.4,
              "moving_time_s": 101520, "elapsed_time_s": 108300, "total_elevation_gain_m": 1820.0}],
 "total": {"count": 30, "distance_m": 307012.4, "moving_time_s": 101520, ...},
 "garmin_devices": ["Garmin Forerunner 265"]}
```

- `garmin_devices`: the Garmin devices that recorded any of the activities summed, which Garmin
  asks totals built from its devices' data to name; empty if none.

- `period` is `week` (starting on your week start: Monday, or Sunday if you pick it), `month` (default) or `year`. `start` is the first day of
  each period in your time zone (`timezone` says which: yours, or the server's `TIMEZONE`
  until you pick one), so an activity counts in the week, month or year it started in there.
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

## Home

`GET /home` is the phone app's Home tab in one request, built from what the other endpoints
and the web app's home page already work out:

| Field | What it is |
| --- | --- |
| `timezone`, `today` | The time zone used and today's date in it |
| `week_start`, `week_end` | This week's first and last days, on your week start (`week_start` preference) |
| `steps` | `day` (today), its `steps` (null until the phone sends them), your `goal` (null: none), and the `week`'s steps so far |
| `total`, `by_sport` | This week's count, distance, time and elevation, all together and per sport type (most activities first; `unknown` without one) |
| `recent_weeks` | The last 8 weeks, oldest first and ending with this one, each with its `week_start`, `week_end`, `total` and `by_sport` as above (a week without activities has zeros and an empty `by_sport`), for comparing this week with last and charting them; combine sport types into groups (all runs) with `GET /labels`' `sport_groups` |
| `recent_garmin_devices` | The Garmin devices that recorded any of `recent_weeks`' activities, to name beside comparisons and charts built from them |
| `garmin_devices` | The Garmin devices that recorded any of this week's activities, to name beside its totals ([Garmin attribution](#reading-activities)) |
| `activities` | This week's activities, newest first (at most 100; `total` counts them all), each with its `missing` |
| `needs_doing` | Activities from the last 7 days still missing something (shoes, a name, a preset), newest first, at most 50 |
| `strava` | The linked account as `GET /strava/account` gives it (`last_synced_at`, `last_event_at`, `webhook`), or null |
| `current_injuries` | Injuries not over yet, as `GET /injuries` gives them |
| `rotation` | The workout rotation as `GET /rotation` gives it for the same `tz`, when one is set up and shown on Home; null otherwise |

Send the phone's time zone as `tz` (an IANA name, such as `Asia/Tokyo`), and today, this
week and the rotation's yesterday, today and tomorrow follow the phone's calendar: on Sunday
evening in New York it's already Monday in Tokyo, a new week there. Without it they're in your
time zone (`time_zone`), as on the web app's home page; until you pick one, in the server's
`TIMEZONE`, and today's steps are then the phone's today as near as the server can tell
(tomorrow's, once the phone has sent them). A client that labels
dates from its own calendar (Today, Yesterday) should always send `tz`: near midnight, or in
another zone, the server's today can be the phone's yesterday or tomorrow. An unknown time
zone is `422`.

## Records

`GET /activities/records` gives your fastest best efforts per distance (Strava's 400m, 1K,
mile, 5K, ...: the fastest stretch of each inside a run, from its
[full details](full-details.md#best-efforts-and-records)), among the activities matching the
filters above, such as `after=2026-01-01&before=2027-01-01` for a year:

```js
{"distances": [{"name": "5K", "distance_m": 5000.0,
                "efforts": [{"name": "5K", "distance_m": 5000.0, "elapsed_time_s": 1450,
                             "moving_time_s": 1450, "pr_rank": 1,
                             "activity_id": "<uuid>", "activity_name": "Tempo",
                             "start_date": "2026-11-02T14:05:00Z", "sport_type": "Run",
                             "attribution": "Garmin Forerunner 265"}]}],
 "runs_without_details": 12,
 "garmin_devices": ["Garmin Forerunner 265"],
 "years": [2026, 2025, 2023]}
```

- `top` (1 to 10, default 3): how many efforts per distance, fastest first; a tie goes to the
  earlier run. Distances are shortest first.
- `runs_without_details`: runs among the filtered ones without full details, or with outdated
  ones, whose best efforts may be missing or out of date;
  `GET /activities?details=false&sport_type=Run&sport_type=TrailRun&sport_type=VirtualRun`
  lists them.
- `attribution` and `garmin_devices` name the Garmin devices that recorded them, as on totals.
- `years` (since 0.78.0): the years with best efforts, newest first, in your time zone, whatever
  the filters, so they can be offered as periods (the Records page's), each asked for as
  `after=YYYY-01-01&before=YYYY+1-01-01`.
- An activity's own best efforts, laps and splits are in `GET /activities/{id}`'s `raw`
  (`best_efforts`, `laps`, `splits_metric`, `splits_standard`), as Strava sent them.

## Workout rotation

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
- Each day's activities carry `attribution` like any activity, and each day `garmin_devices`
  like totals ([Garmin attribution](web-gui.md#garmin-attribution)).
- A date counts as a rotation day when any of that day's workouts was done on it. `today` lists
  its workouts as `done` and `remaining`; until you start one, `today` is the next day and
  `tomorrow` the one after (assuming you do today's). If you do another day's workouts today,
  today becomes that day and tomorrow follows it.
- **Pausing a workout** leaves it out for a while (an injury, a break from one kind of
  workout) without taking it out of its day or changing its totals: tick Paused beside it on
  the Rotation page, or list it in `paused` (`"paused": ["Leg Day"]` with `PUT`; names not in
  `days` are dropped). Paused workouts aren't planned: a day shows only its others, and a day
  whose workouts are all paused is skipped when picking today and tomorrow (with everything
  paused, nothing is planned). Dates already done still count as the days they were, so doing
  a paused workout anyway still moves the rotation on; it's listed under "Also". `PUT`
  replaces the rules whole, so leaving `paused` out turns every workout back on.
- **A workout's routine**: pick one of your [routines](routines.md) for any of your name presets,
  in a day or not, on the Rotation page or with `routines` (`"routines": {"Leg Day": "<routine
  id>"}` with `PUT`). The Rotation page and Home then offer to start today's, and logging
  exercises for an activity that counts as that workout has the routine picked. In `GET
  /rotation` and Home, each day has its workouts' `routines` (`workout`, `routine_id`, `name`).
  The link goes by the preset's name: rename a preset and pick its routine again; remove one and
  its link is kept, unused, until the name is back. Deleting a routine takes it off its workouts.
  `routines` replaces them all; leave it out and they stay as they are, as they do when the
  rotation is removed.
- Two to 7 days, at most 10 workouts a day, and each workout in only one day.
  `DELETE /rotation/rules` (or Clear rotation on the page, which asks first) removes the
  rotation.
- Dates (which day is today, and which day each activity falls on) are in the time zone you
  send as `tz` (`GET /rotation?tz=Asia/Tokyo`), as on [Home](#home); without it, in your time
  zone (or the server's `TIMEZONE`), as for weekly totals and on the web app's pages. Send it if you label
  the days from your own calendar. An unknown time zone is `422`.

## Gear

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
  that use the gear. Syncs update it; so does a Strava webhook event for an activity, and an
  edit here that moves an activity to other gear (both pairs), each by a gear job a moment
  later (see [Jobs](jobs.md)), and `POST /gear/refresh` (or "Refresh from Strava" on the Gear
  pages, "Refresh gear" on Integrations) asks for it at once. The `activity_*` and
  `*_used_at` fields are computed from your activities.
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
- The GUI's activity edit dialog lists only active gear (plus the activity's current gear):
  running gear first for runs, then the kind the sport is done in (shoes for a walk, bikes for
  a ride: each gear kind's `sport_types` in `GET /labels`), then the defaults. It still offers
  every kind, since the sport type can change in the same form.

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

## Timezone

Each user can pick their own time zone (`time_zone` in `PATCH /users/me/preferences`, an IANA
name such as `America/New_York`; `""` goes back to the server's), and until they do, the
server's `TIMEZONE` (in `.env`, default `UTC`) is used. Query times without an offset are read
in it, with daylight saving applied, so `after=2026-01-01` means midnight there; today, this
week, totals' periods and the days things fell on are worked out in it too
([Your time zone](accounts.md#your-time-zone)). A `TIMEZONE` that doesn't exist stops the app
at startup; a `time_zone` the server or its database doesn't know is `422`. Storage and
responses stay in UTC. Each activity also carries Strava's own `start_date_local` and
`timezone`. `GET /jobs`' `since` stays in the server's `TIMEZONE`.
