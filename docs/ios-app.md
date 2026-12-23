# The iOS app

This server is built to work with an iPhone and iPad app, terminator-iOS
([its docs](https://jzucker2.github.io/terminator-iOS/), [its code](https://github.com/jzucker2/terminator-iOS)). The app logs in as a
[device](accounts.md#phone-app-devices), shows your activities and Apple Health data (and keeps
them for offline use), renames and edits activities, keeps your gear's settings and your
injuries and check-ins (queued offline, since its 0.7.0), your exercises, workouts and routines (likewise,
since its 0.47.0, 0.48.0 and 0.49.0), sends Apple Health measurements and daily
totals in the background, and gets the server's [push notifications](push-notifications.md) for
new activities, with their actions (shoes, presets, a name), and (since its 0.23.0) for a sync
finishing and injury check-in reminders. Its docs' [Getting started](https://jzucker2.github.io/terminator-iOS/getting-started.html) says how to build
it, run it on a phone and point it at a server, a local one included (`make up`, then log in to
`http://localhost:8847`).

The app uses only the public API ([API](api.md)); there are no app-only endpoints. This page
lists what it uses, so a change to any of them can be checked against the app.

## What the app uses

Paths are under `/api/v1` unless they start with `/version`.

| What | Endpoints |
| --- | --- |
| Logging in | `POST /auth/device-login` (with the device's name, `platform: "ios"`, app version, APNs token, `push_sandbox`, `push_payload_version` and, since its 0.7.0, `client_id`: the install's id, `identifierForVendor` as an uppercase UUID, so a retried login gets the same device), or `POST /auth/device-pair` with a [QR code's](accounts.md#logging-in-with-a-qr-code) code and the same device body (with `client_id`, a pairing whose answer was lost can be sent again for 2 minutes); `POST /auth/refresh` after any `401` |
| Signing up (since its 0.32.0) | `GET /auth/signups` (no login) to offer sign-up only where the server takes it, with an invite code field for `invite`; `POST /auth/register`, then `POST /auth/device-login` with the same email and password. A retry whose answer was lost gets `409` and logs in the same way. Invite links (`terminator://signup`, from Admin) open it with the server and code filled in ([Signing up in the app](accounts.md#signing-up-in-the-app)) |
| Logging out | `DELETE /devices/current` (this phone), `POST /auth/logout-all`, `DELETE /users/me` with the password (deleting the account) |
| Changing the password (since its 0.18.0) | `POST /users/me/password` with `current_password` and `new_password` from Settings › Account, online only and never sent again by itself; it stores the answer's tokens in place of its old ones and keeps its device, and every other login ends. A wrong current password is a `403`; it checks the new one's length (8 to 128 characters) first ([Accounts](accounts.md#accounts-and-sign-ups)) |
| About and bug reports | `GET /version`, no login needed; since its 0.12.0, `POST /bug-reports` with the report it makes, logged in only ([Bug reports](bug-reports.md)); since its 0.39.0, the crash reports iOS gives it (MetricKit), sent the same way when the user turns on "Send crash reports", with a `client_id` from the report's digest (`metrickit-...`), and from servers of 0.85.0 on `source: "crash_report"` ([Crash reports from the app](bug-reports.md#crash-reports-from-the-app), [terminator-iOS#70](https://github.com/jzucker2/terminator-iOS/issues/70)); from 0.86.0 the server also takes a crash's `signature`, to group the same crash ([The same crash again](bug-reports.md#the-same-crash-again), [terminator-iOS#71](https://github.com/jzucker2/terminator-iOS/issues/71)) |
| Settings | `GET /users/me`, `PATCH /users/me/preferences` with only what changed (since its 0.22.0, a change made offline is queued and sent a setting at a time, one field per request): units, `week_start` (since its 0.19.0, Settings › Preferences), `daily_step_goal` (`0` removes it), `time_zone` (since its 0.24.0, Settings › Preferences: the server's, sent as `""`, this phone's, or the account's own if it's another; [Your time zone](accounts.md#your-time-zone)), notifications (`notify_new_activities`, `notify_always`, each kind's switch, `notify_run_shoes`, ..., with when each was last sent, `run_shoes_notified_at`, ..., since its 0.8.0; `notify_run_always` since its 0.14.0) and the [post-run stretch](post-run-stretch.md) (`stretch_reminders`, `stretch_window_h`, with `run_stretch_notified_at`, since its 0.13.0); since its 0.23.0, in Settings › Notifications, a sync finishing (`notify_sync_done`, with `sync_done_notified_at`) and the injury check-in reminder and its hour (`check_in_reminders`, `check_in_reminder_hour`, with `check_in_notified_at`); since its 0.27.0, Settings › Measurement goals (`measurement_goals`: a kind's goal, or `null` to remove it, merged into the account's; [Goals](apple-health.md#goals)) |
| Syncing (since its 0.16.0) | Each sync: `GET /users/me`, then `GET /changes?since=` with its last cursor ([Changes since a time](changes.md)), then `GET /rotation/rules` and `GET /home?tz=`. It applies `deleted` first, then stores `activities`, `measurements` and `days` by id; `gear` and `injuries`, when not null, replace its lists; since its 0.19.0 it stores `check_ins` by id under their injury and removes those in `deleted.check_ins` (an injury's go when it leaves the list), where its 0.16.0 to 0.18.0 fetched `GET /injuries/{id}` for each injury with a check-in whenever `injuries` wasn't null; `refetch_activities` pulls activities again; since its 0.49.0 exercises, workouts and routines come with it too: it stores `exercises` and `workouts` by id after removing those in `deleted`, `routines`, when not null, replaces its list, `refetch_exercises` reads the library again (if it has read it at all) and `refetch_workouts` the workouts, as on a `reset`. It keeps the cursor only once everything is stored, and forgets it on log out and whenever the server refuses one of its queued changes. A queued rename or edit of an activity the server answers `404` for (deleted on Strava or the web) drops that activity from the phone, since `/changes` lists a deletion only once. It asks without a cursor (getting `reset`, then pulls everything the usual way) the first time after logging in, with a new cache, after the server refused one of its changes (it has forgotten the cursor), and on pull to refresh |
| Strava sync (since its 0.26.0) | `POST /strava/sync`, with `full=true` for "Get everything from Strava again" (offered only when `GET /users/me`'s `is_superuser` is true since its 0.27.0; anyone else gets a `403`), and `GET /jobs/{id}` for its job's `status` and `error` ([Jobs](jobs.md)); since its 0.29.0, the answer's and the job's `full`: when it's `false` (an update was already under way), the app follows that job, then asks for the full sync again once |
| Home | `GET /home?tz=` with the phone's time zone, for its Home tab (since its 0.10.0, [Home](api.md#home)); since its 0.11.0, its `strava` (`last_synced_at`, `last_event_at`, `webhook`) says why there's no activity today yet |
| Name presets and the rotation | `GET /users/me/name-presets` (the names to rename to); since its 0.19.0, edited in Settings › Preferences, online only: `PUT /users/me/name-presets/{sport_type}` with a sport type's names whole (none removes it), `DELETE /users/me/name-presets/{sport_type}`, `DELETE /users/me/name-presets` (back to the defaults), each keeping the answer, and showing a `422`'s `detail`; `GET` and `PUT /rotation/rules` to set up the workout rotation (since its 0.12.0), and since its 0.49.0 each preset's routine (`routines`, sent only when it was changed: left out, the server keeps its own), which Home's rotation offers to start a workout from |
| Devices | `GET /devices`, `PATCH /devices/current` on each launch (a new APNs token with `push_payload_version`, `null` to stop notifications), `DELETE /devices/{id}`, `POST /devices/current/test-push`, with a `kind` for a [sample](push-notifications.md#samples) of a run's, workout's or yoga session's notifications (since its 0.8.0) |
| Activities | `GET /activities?limit=`, then since its 0.29.0 each next page with `cursor` (the page before's `next_cursor`, until it's null; [Paging](api.md#paging)) rather than `offset`, also as its list scrolls past what the phone keeps, in full only on a `reset` or `refetch_activities` since its 0.16.0 (each with what it's `missing`, for the Home tab's "what needs doing", since its 0.6.0), `POST /activities/{id}/rename` (`strava`, `preset`), `PATCH /activities/{id}` (any of `sport_type`, `gear_id`, `description`, `commute`, `trainer`, and `remove_gear: true` only when taking gear off), both with `?dry_run=true` for a sample's buttons (since its 0.8.0); since its 0.14.0, `POST /activities/{id}/notify` to send its notifications again ([Sending one again](push-notifications.md#sending-an-activitys-notifications-again)); since its 0.20.0, the same rename (with a preset), gear and send-again from a list's context menu; since its 0.21.0, its list filtered by sport type, gear and a date range (on the phone, from its cache), and `GET /activities/totals` for the same filter, online only and not cached: `period`, `by_sport=true` when split by sport, `sport_type` (`unknown`: none) and `gear_id` (`none`: none) each repeated, and `after` with an offset ([Totals](api.md#totals)); since its 0.23.0, "Get its full details from Strava" on an activity without them (no `details_fetched_at`): `POST /activities/{id}/fetch-details`, keeping the activity it answers with, and on a `429` (Strava's limit used up) `POST /activities/{id}/details-job` instead ([Full details](full-details.md)); since its 0.24.0, "Get them again from Strava" (the same call) on one that has them, it keeps `calories_kcal`, `average_temp_c` and `perceived_exertion`, and shows laps, splits and best efforts read from `raw` (Strava's `laps`, `splits_metric`, `splits_standard` and `best_efforts`, leniently: anything missing or of another shape is left out), which only `fetch-details` and `GET /activities/{id}` send, so opening an activity whose cache lacks them reads its `GET /activities/{id}` |
| Gear | `GET /gear` with every field (on a `reset` since its 0.16.0, else from `/changes`), to pick an activity's gear and for its Gear screen; since its 0.7.0, `PATCH /gear/{id}` with one of `is_active`, `is_running` or `local_default` at a time (an explicit `null` follows Strava again) and `POST /gear/{id}/refresh`, queued offline; since its 0.15.0, whose default each pair is, from `default`, `local_default` and `primary`, tagged as the web app tags it |
| Injuries (since its 0.7.0) | `GET /injuries` (on a `reset` since its 0.16.0, else from `/changes`); `GET /injuries/{id}` for the check-ins of current injuries and of any whose latest check-in isn't the one it has, on a `reset` (otherwise they come from `/changes` since its 0.19.0); since its 0.20.0, `GET /injuries/{id}/course` for an injury's course, online only and not cached, with `sport_type` (`unknown`: none) and `preset`, each repeated, to narrow it ([The course](injuries.md#the-course)); `POST /injuries` with every field (explicit nulls) and its local id as `client_id`; `PATCH /injuries/{id}` sent whole; `DELETE /injuries/{id}`; `POST /injuries/{id}/check-ins` with `client_id`; `DELETE /injuries/{id}/check-ins/{check_in_id}`; all queued offline ([Sending one again safely](injuries.md#sending-one-again-safely)) |
| Feature switches | `GET /client-config` on each refresh ([below](#the-servers-feature-switches)); since its 0.31.0 it hides "Open on the server" when `web_app` is false |
| The web app's links (since its 0.31.0) | `terminator://open` links, from the web app's "Open in the app", open the matching screen when they're for the server it's logged in to ([below](#open-in-the-app)) |
| Inviting someone (its 0.38.0, superusers only) | `POST /admin/invites` from Settings › Invite someone, with an empty body for the defaults, showing `code`, `link` and a QR code of the link; offered only when `GET /users/me`'s `is_superuser` is true. Once it sends its own id as `client_id` (the server's 0.82.0), a retry within 10 minutes gets the same code back ([Sending an invite again safely](accounts.md#sending-an-invite-again-safely)) |
| Records (since its 0.33.0) | `GET /activities/records` for all time, or a year as `after=YYYY-01-01&before=YYYY+1-01-01` without an offset (read in the account's time zone), offering the answer's `years` (from a 0.77.0 server, which sends none, each year back to its oldest run); the runs without full details, whose best efforts may be missing, as `GET /activities?limit=50&details=false` with `sport_type` `Run`, `TrailRun` and `VirtualRun` and the same period's `after` and `before`, then `cursor` ([Records](api.md#records)) |
| Weather and air quality (since its 0.40.0) | `GET /activities/{id}/conditions` on an activity's page, reading every source's (`weather_sources`, `air_quality_sources`, each with its `source` to credit) and kept with the cached activity; the three switches in Settings (`look_up_weather`, `look_up_air_quality`, `look_up_open_meteo` in `PATCH /users/me/preferences`), shown only for the sources `GET /client-config`'s `conditions` offers; "Look up missing" (`POST /activities/conditions/lookup-missing`), and since its 0.43.0 what its job queued (`GET /jobs/{id}`'s `result`: `queued`, `deferred`, `tried_before`) and then the lookups themselves, polling `GET /activities/conditions/lookup-missing` every 5 seconds for up to 10 minutes until `done`, also on opening Settings ([Following the lookups](follow-ups.md#following-the-lookups)); since its 0.42.0, each activity's `conditions_summary` on the rows in Activities and in Home's week, credited with its source, kept on the cached activity and refreshed by `/changes` ([In the API](weather-and-air-quality.md#in-the-api)) ([Weather and air quality](weather-and-air-quality.md)) |
| Apple Health | `POST /apple-health/samples` (new samples, deleted ids and the last week's daily totals, at most 1000 of each per upload), `GET /apple-health/measurements`, `DELETE /apple-health/measurements/{id}`, since its 0.46.0 `POST /apple-health/measurements` for one added by hand, in the user's units, with its local id as `client_id` ([Sending one again safely](apple-health.md#sending-one-again-safely)), `GET /apple-health/daily` (the two `GET`s on a `reset` since its 0.16.0, else from `/changes`; since its 0.29.0, paged: measurements with `limit=5000` (and `kind`) following the `Link` header on the same server until an answer has none, days with `limit=5000` and `until` the day before the oldest received until a page comes back short, [Reading them](apple-health.md#reading-them)), `DELETE /apple-health/daily/{day}`; since its 0.27.0, `GET /apple-health/kinds` for each kind's `keep_within`, colouring each measurement's change by its goal ([Goals](apple-health.md#goals)); since its 0.29.0, each measurement's change over about a week and a month, worked out from its cache by the server's rule, checked against its copy of `tests/measurement_change_cases.json` ([Against a week and a month ago](apple-health.md#against-a-week-and-a-month-ago)) |
| Exercises and yoga poses (since its 0.47.0) | The user's own and those they changed come from `/changes` (since its 0.49.0). The whole library is read, and kept on the phone, only once something in the app needs it: `GET /exercises?limit=500` by `next_cursor` (its 0.47.0 and 0.48.0 paged by `offset`), again on `refetch_exercises`, and on a `reset` if `GET /version` changed (otherwise a `reset` reads only `source=own` and `source=customized`); `GET /exercises/{id}` for one whose changes were undone; queued offline: `POST /exercises` with every field and its local id as `client_id`, `PATCH /exercises/{id}` with only the fields edited, `DELETE /exercises/{id}` (one of the user's own, or their changes to a built-in one) ([Exercises](exercises.md)) |
| Workouts (since its 0.48.0) | From `/changes` (since its 0.49.0). On a `reset` or `refetch_workouts`, `GET /workouts?limit=100`, then further back until it has seen each one it keeps: one it doesn't find is asked for with `GET /workouts/{id}`, or the rest of the list is read when more than 20 are missing. Older ones as its screen scrolls, with `last` (the last day it read), and by `next_cursor` within a day (its 0.48.0: by `offset`); `GET /workouts?activity_id=` (`limit=1`) on an activity's page while there are older ones it hasn't read; queued offline: `POST /workouts` with its local id as `client_id`, `PATCH /workouts/{id}` with only what was edited (`entries` whole), `DELETE /workouts/{id}`; `GET /home` without a `tz` for the server's time zone (`timezone`), whose today is the latest day a workout can have when the account has none of its own ([Workouts](workouts.md)) |
| Routines (since its 0.49.0) | From `/changes`, or `GET /routines` on a `reset`; queued offline: `POST /routines` with its local id as `client_id` and its `entries`, `PATCH /routines/{id}` with only what was edited (`entries` whole), `DELETE /routines/{id}`. A workout started from one is sent with its `entries`, as it was logged; only when an exercise in it has been deleted does it send `routine_id` instead, then a `PATCH` with what was logged. Saving a workout as a routine does the same with `workout_id` ([Routines](routines.md)) |
| Workout totals and progress (since its 0.49.0) | `GET /workouts/totals` with `period`, and `first` and `muscle` to narrow it, and `GET /exercises/{id}/progress` on an exercise's page; both online only and not cached ([Totals and progress](workouts.md#totals-and-progress)) |
| Notification actions | `PATCH /activities/{id}` with the picked shoes' `gear_id` (`shoes:<id>`), `POST /activities/{id}/rename` with a preset and `preset: true` (`preset:<index>`) or the typed name (`rename`); the shoes and presets come from a notification content extension ([Actions](push-notifications.md#actions)) |

It also shows the [post-run stretch](post-run-stretch.md) (since its 0.13.0): `stretch` in a
run's `missing` ("Needs a stretch" on Home and in its "needs doing"), and the
`terminator.run.stretch` reminder, which has no actions (a tap opens the run). Since its 0.23.0
it registers the [two notifications that aren't about an
activity](push-notifications.md#a-sync-finishing-and-check-in-reminders), neither with actions:
a sync finishing (`terminator.sync.done`; a tap opens Activities) and the check-in reminder
(`terminator.injury.check_in`; a tap opens the injury in `injury_ids`, or Profile's list of
injuries when it names several). Each release needs a server at least as new as its docs'
["Which server each release needs"](https://jzucker2.github.io/terminator-iOS/getting-started.html#which-server-each-release-needs) says: its 0.18.0 needs 0.65.0 (changing the password), its
0.19.0 to 0.22.0 need 0.66.0 (check-ins from `/changes`), its 0.23.0 0.68.0 (the two
notifications, and an activity's full details), its 0.24.0 to 0.26.0 0.69.0 (the time zone),
its 0.27.0 and 0.28.0 0.71.0 (measurement goals, `is_superuser`), and its 0.29.0 and later
0.73.0 (paging past its cache, a sync's `full`). Its Records (its 0.33.0) needs 0.77.0, and
offers the server's `years` from 0.78.0. Its 0.40.0 needs 0.86.0 (weather and air quality from
every source, and which sources the server offers), and its 0.43.0 0.88.0 (following "Look up
missing"); its 0.42.0 needs nothing newer, as the conditions summary is optional there. Its
0.47.0 needs 0.91.0 (exercises), its 0.48.0 0.92.0 (workouts), and its 0.49.0 0.96.0 (routines,
workout totals, and syncing them).

The server has more the app doesn't use yet: `missing=` on
`GET /activities` for a "needs doing" list beyond the app's cache
([filters](api.md#reading-activities)); `GET /labels`, the web app's words and icons ([below](#the-web-apps-words-and-icons));
since 0.72.0, `recent_weeks` in `GET /home` (the last 8 weeks, ending with this one, and
`recent_garmin_devices` to name beside them): the app's Home (its 0.28.0) works its weeks out
from its cache instead, so they show offline, with runs together by a copy of `GET /labels`'
`sport_groups` that a test checks against the server's.
The app still sends `tz` on Home and the rotation, so those follow the phone wherever it is,
while the rest follows the account's `time_zone`.

How the app reads answers matters as much as the paths:

- Datetimes are ISO 8601 with an offset (Pydantic's, microseconds and all); days are
  `yyyy-MM-dd`.
- Errors are FastAPI's: `{"detail": "..."}`, or for a `422` a list of `{"msg": ...}`. The app
  shows `detail`. A `401` means log in again, after one refresh; `408`, `429` and `5xx` are
  worth retrying; any other refusal (`403` without Strava write permission, `422`) is
  permanent, so a change queued offline that gets one is dropped.
- Fields the app doesn't know are ignored, so the server may add fields at any time. Removing or
  renaming a field, changing its type, or sending null for one the app requires, breaks it.
- A new name (typed, from a preset or typed into a notification) is tidied on the phone as the
  server tidies it (its `ActivityName`, a port of `services/names.py`'s `tidy`) and refused there
  if blank or over 255 characters, so nothing the server would refuse waits in its outbox, and
  the name the phone shows is the one the server keeps. A change to `names.tidy` needs the same
  change in the app. The cases both are checked against are in
  [`tests/name_cases.json`](https://github.com/jzucker2/terminator/blob/master/tests/name_cases.json)
  (each name and what it becomes, `""` for blank, written with escapes only), which the server's
  tests read and the app copies into its own: when the server's tidying changes, the file does
  too, and the app copies it again.

### The server's feature switches

`GET /client-config` (logged in) is what the app reads on each refresh (since its 0.4.0), as
defaults for its feature switches, so a feature can be turned off for everyone without a release:

```json
{"features": {"health_sync": true, "background_refresh": true,
              "notification_actions": true, "verbose_logging": false},
 "web_app": true}
```

Each matches one of the app's switches in Settings › Developer (`FeatureFlag`: `healthSync`,
`backgroundRefresh`, `notificationActions`, `verboseLogging`), with the same defaults, so nothing
changes until a superuser turns one off on **Admin › Phone app** (or with
`PATCH /admin/client-config`). What a phone sets in its Developer settings still wins, and the
app ignores sections and features it doesn't know, so more may be added. If the server can't be
reached, the app keeps what it read last; a `404` (a server older than 0.46.0) clears what it
read. Its Developer settings and bug reports say where each switch's value came from.
`tests/test_mobile_app.py` checks the shape.

Since 0.75.0 it also says whether the server has its web app (`web_app`, the server's
`WEB_ENABLED`). Without one, every web app page answers `404`, so the app hides its "Open on
the server" links (since its 0.31.0).

Since 0.86.0 it says which weather and air quality sources the server offers (`conditions`),
for the choices that turn them on, as the web app's Settings shows them
([Weather and air quality](weather-and-air-quality.md),
[terminator-iOS#67](https://github.com/jzucker2/terminator-iOS/issues/67)):

```json
{"conditions": {
   "weather":     {"configured": true, "enabled": true,  "on": true,  "days_back": 3},
   "air_quality": {"configured": true, "enabled": false, "on": false, "days_back": 365},
   "open_meteo":  {"configured": true, "enabled": true,  "on": true,  "days_back": 730}}}
```

- One entry per choice: `weather` is NWS (`look_up_weather`), `air_quality` AirNow
  (`look_up_air_quality`), `open_meteo` Open-Meteo's of both (`look_up_open_meteo`).
- `configured`: the server has it set up (`NWS_USER_AGENT`, `AIRNOW_API_KEY`, `OPEN_METEO`);
  without it the web app hides that choice. `enabled`: a superuser hasn't turned it off (the
  web app says it's off for now). `on`: both, so lookups happen for users who chose it.
- `days_back`: how old an activity may be for that source's lookups: new outdoor activities
  are looked up within `FOLLOWUP_MAX_AGE_DAYS`, and "Look up missing" reaches this far (further
  with `AIRNOW_HISTORY` or `OPEN_METEO_HISTORY`).
- Never a key or anything else secret.

## Open in the app

Since 0.75.0 the web app's pages that have a screen in the app link to it: **Open in the app**,
beside the page's title. Only users with the app see it (a device logged in with it, listed on
Settings › Logins), and only on an iPhone or iPad (the web app's script shows it there; on a
computer, or without JavaScript, it stays hidden), so nobody gets a link that does nothing.
Each link is

```text
terminator://open?v=1&server=<the server's address>&page=<the page's path>
```

| Page | `page` | Opens |
| --- | --- | --- |
| An activity | `activities/<id>` | The activity, by the server's id |
| An injury | `injuries/<id>` | The injury, by its server id |
| A piece of gear | `gear/<Strava id>` | The gear (`g12345`) |
| Measurements | `measurements` | Health |
| The workout rotation | `rotation` | The rotation |
| Totals | `totals` | Totals |
| Records (since 0.78.0) | `records` | Records |

`page` is the web app page's own path, the one the app's `ServerPage` builds for "Open on the
server", read the other way. `server` is the address the page was reached at, as in the QR
code's login link, so the app can check the link is for the server it's logged in to; a link
for another server, a version it doesn't know (`v`), or a page it has no screen for opens
nothing. A link holds ids and the server's address only, never a token. Safari asks "Open in
Terminator?" before opening one.

The address is the one the browser used, which the app can't tell from another address of the
same server: a server reached at two (a public domain, and its address on a home network) gives
links that open nothing in an app logged in at the other one. Opening the web app at the
address the app logged in to (its Settings › Account › Server) avoids it.

`tests/app_link_cases.json` writes the format down case by case: links the server makes, with
the screen each opens, and links that open nothing, with why (and invite links,
`terminator://signup`: [Signing up in the app](accounts.md#signing-up-in-the-app)). `tests/test_app_links.py` checks
the server against it, and the app copies it into its tests, as it does
`tests/name_cases.json`. A change to the format bumps `v` (`app_links.LINK_VERSION`) if it
could break the app, adds its cases there first, and gets an issue on the app to copy the file
again. The app opens them since its 0.31.0 (Records since its 0.33.0), beside its
`terminator://pair` login links.

### Why a custom scheme, not universal links

Universal links, where the page's own address opens the app, were the other way, and were left
for later (the roadmap's "Universal links"):

| | A custom scheme (`terminator://`) | Universal links (`https://<server>/...`) |
| --- | --- | --- |
| Which servers | Any: one on a home network, behind a VPN, without a public domain | Only those whose domain is in the app's associated domains, fixed when it's built |
| What the server serves | Nothing new | `/.well-known/apple-app-site-association` (the app's team and bundle id), over public HTTPS, since Apple fetches it; every reverse proxy setup letting it through |
| Opening | Safari asks first | Opens straight away, and falls back to the page without the app |
| On the page | A separate link, only for users with the app | The page's own links |

A self-hosted server's domain is its owner's own, so universal links would work only for a
server built into the app, and not at all for one on a home network. They could come later,
beside the custom scheme, for one known server: the links would stay the same.

## The web app's words and icons

`GET /labels` (logged in, the same for everyone) lists what the web app calls things and which
icon it draws, so the app can use the same words without copying them by hand:

```json
{
  "generic_icon": "activity",
  "sports": [{"sport_type": "TrailRun", "label": "Trail Run", "icon": "run"}],
  "gear_kinds": [
    {"kind": "shoe", "label": "Shoes", "icon": "shoe",
     "sport_types": ["Run", "TrailRun", "VirtualRun", "Walk", "Hike"]}
  ],
  "presets": [{"name": "Planks & Abs", "icon": "plank"}],
  "notification_kinds": [
    {"category": "terminator.run.shoes", "label": "A run's shoes", "preference": "notify_run_shoes"}
  ],
  "sport_groups": [
    {"group": "Running", "label": "Running", "icon": "run",
     "sport_types": ["Run", "TrailRun", "VirtualRun"]}
  ],
  "exercises": {
    "kinds": [{"kind": "pose", "label": "Yoga pose", "icon": "yoga",
               "categories": [{"value": "arm_balance", "label": "Arm balance"}]}],
    "muscles": [{"value": "lower_back", "label": "Lower back"}],
    "equipment": [{"value": "ez_curl_bar", "label": "EZ curl bar"}],
    "levels": [{"value": "beginner", "label": "Beginner"}],
    "mechanics": [{"value": "compound", "label": "Compound"}],
    "forces": [{"value": "push", "label": "Push"}]
  }
}
```

(Each list is shortened here.)

- `sports` are the sport types with an icon of their own, by label. Any other gets
  `generic_icon`, and is written with spaces before its capitals ("WeightTraining" as
  "Weight Training"), as the web app writes every sport type.
- `icon` is the name of a symbol in the web app's
  [icons.svg](https://github.com/jzucker2/terminator/blob/master/app/web/static/icons.svg); the
  app keeps its own drawings of them.
- `gear_kinds`' `sport_types` are Strava's sport types done in that kind of gear: shoes for
  runs of every kind, walks and hikes; bikes for every kind of ride, handcycles and velomobiles;
  none for `other`. A sport type is in one kind's at most, and one in none (Yoga, Workout,
  Snowshoe, Wheelchair, ...) is done without gear: offer no gear for it.
- `presets` are the default name presets' icons; a preset of the user's own has none.
- `sport_groups` are sport types the web app counts together: Home's cards and chart show
  one "Running" for runs of every kind, and the Activities and Totals filters offer it.
  A group's name is never a sport type of Strava's.
- `notification_kinds` has every `aps.category` a [payload](push-notifications.md#the-payload)
  can have, its `label` (what Settings calls it, the same words as the app's) and the
  `preference` that turns it on or off
  (`PATCH /users/me/preferences`; `null` for the test notification).
- Measurement and daily total kinds are `GET /apple-health/kinds` and
  `GET /apple-health/daily/kinds` ([Apple Health](apple-health.md)).

New keys and entries may appear: ignore what you don't know.

For notifications, the server is the source of truth for their words: each kind's name, title
and body are in [Wording](push-notifications.md#wording), and the app uses them as they are.
Since its 0.14.0 its `ServerWordingTests` holds that table, copied as it is, and checks the
app's names against it. A change to them is made in the server first, then copied there.

## How the server checks it

`tests/test_mobile_app.py` sends every request the app makes, with its bodies as the app
encodes them. Each answer is checked against what the app decodes: its data types (from the
app's `TerminatorKit/API/DTOs.swift`) are written out in the test, required and optional fields
alike, with the JSON type Swift reads (and those in `API/Home.swift`, `Rotation.swift`,
`NamePresets.swift`, `Exercises.swift`, `Workouts.swift`, `Routines.swift`, `WorkoutTotals.swift`, `BugReports.swift` and `Users.swift`). It also takes each notification action from the payload
a fake APNs received, as the spec says. A server change that fails it would break the app, so
the app changes with it (or the change is rethought). When the app starts using another
endpoint or field, add it there.

## Notifications: payload versions

The notification payload is the app's contract, specified in
[Push notifications](push-notifications.md#the-payload), with a version (`terminator.v`) that
goes up only for changes that could break the app.

The server sends version 2 (since 0.43.0), which split a run's notification into
`terminator.run.shoes` and `terminator.run.rename`. The app reads version 2 since its 0.3.0, and
registers all five categories: `terminator.run.shoes` and `terminator.workout` are shown by its
notification content extension, which builds the shoe and preset buttons from the payload;
`terminator.run.rename` and `terminator.yoga` have the one `rename` text action; and
`terminator.test` has none. It clears a run's other notification by its collapse id
(`<activity id>:shoes`, `<activity id>:rename`). It ignores a payload of any other version, so
the server going to a version 3 needs a new app first. Since its 0.4.0 the app tells the server
which version it reads (`push_payload_version: 2` with its device, at login, pairing and each
launch's `PATCH /devices/current`), so the server holds a newer one back from that phone instead
of sending what it would ignore; phones still on an older app say nothing and get everything
([Payload versions per phone](push-notifications.md#payload-versions-per-phone)).
