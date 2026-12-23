# AGENTS.md

Guidance for AI coding agents (and humans) working in this repo. `CLAUDE.md` points here.

## What this is

A FastAPI service that links users' Strava accounts (OAuth via
[stravalib](https://github.com/stravalib/stravalib)) and syncs their activities into
Postgres using background jobs on a Redis queue (RQ), with a JSON API and a server-rendered
web GUI. Strava is the first data source; Apple Health (body measurements, sent from the
iPhone) the second, as a sibling module. New activities can notify the phone app (APNs).
The phone app is [terminator-iOS](https://github.com/jzucker2/terminator-iOS)
(docs/ios-app.md): the server is built to work with it.

## Commands

Use the Makefile. Run `make help` for the full list.

| Task | Command |
| --- | --- |
| Install deps | `make install` (uses `uv sync --locked`, and turns on the git hooks) |
| Lint + types | `make lint` (ruff check, ruff format --check, mypy strict, import cycles: pylint's `cyclic-import` only) |
| Auto-fix | `make fmt` |
| Tests | `make test` (needs Docker: testcontainers starts a Postgres per worker; both halves run in parallel), `make test-scripts` (the tests needing no database only) |
| Lint + tests | `make check` |
| Alert rules | `make alerts-check` (promtool via Docker; CI runs it too) |
| Shell scripts | `make scripts-check` (shellcheck via Docker; CI runs it too) |
| Docs site | `make docs` (strict build), `make docs-serve` (http://localhost:8848), `make docs-linkcheck` |
| Secrets | `make secrets-check` (every commit), `make docs-secrets-check` (the built site); gitleaks via Docker, CI runs both |
| Image vulnerabilities | `make image-scan` (Trivy via Docker, pinned by digest; CI runs it, and on each release's published image and weekly) |
| Run stack | `make up`, then http://localhost:8847/ (GUI) or /docs (API) |
| New migration | `make up`, edit models, then `make migration m="describe change"` |

Before you finish a change, and before every commit and push, run `make check` and make sure
it passes. CI runs the same steps, so code that fails it locally fails CI. Decide "passed" only
from `make check` itself, never from filtered output:

- Run it unfiltered, or check its exit status (`make check; echo "exit $?"`, where 0 means
  passed). Don't pipe it through `grep`, `tail` or `head` and read the leftovers: `make` stops
  at the first failing step, so whatever lines you kept may come from a step that passed.
- "All checks passed!" is only `ruff check`, the first step. `make check` then runs
  `ruff format --check`, mypy and the tests, and has passed only when the tests' summary
  (`N passed`) is at the end with no failure after it.
- Run `make fmt` (or `uv run ruff format .`) after editing, so formatting never fails the check.
- After any fix, run all of `make check` again before committing, not just the step that failed.

`master` changes only through pull requests: work on a branch, push the branch, open a PR.
GitHub's branch protection enforces it; locally, git hooks in `.githooks` refuse a commit on
`master` or `main` (`pre-commit`) and a push to them (`pre-push`), so you find out before
GitHub refuses. `make install` turns them on (`git config core.hooksPath .githooks`), and so
does a `SessionStart` hook for Claude Code (`.claude/settings.json`) and Codex (`.codex/hooks.json`),
both running `.claude/hooks/protect-master.sh`. If one refuses,
make a branch (`git switch -c <name>`) and commit there; don't skip the hooks.

The pre-commit hook also scans staged changes for secrets (`.githooks/check-secrets`: gitleaks,
or its Docker image; it warns and lets the commit through if it has neither). See "Sensitive
information" below.

Never use `pip`; add dependencies with `uv add <pkg>` (or `uv add --dev <pkg>`) so `uv.lock`
updates.

## Layout

```
app/
  main.py               create_app(): middleware + routers
  core/config.py        Settings (pydantic-settings, env vars). get_settings() is cached.
  core/db.py            Lazy async engine (API) + sync engine (worker, Alembic). Same psycopg URL.
  core/version.py       get_version() from the VERSION file; served at GET /version
  core/time.py          zone(): a user's time zone (TIMEZONE until they pick one), today(),
                        with_server_tz(): naive query datetimes -> that zone
  core/security.py      JWT (access/refresh/strava_state), argon2 hashing, Fernet encryption
  core/metrics.py       Prometheus metrics via prometheus-fastapi-instrumentator, and /metrics
  core/apple_health_events.py  Counts Apple Health samples received (API metrics, by result)
  core/counters.py      Counters the worker (and API) add to in Redis; /metrics serves them
                        (no prometheus)
  models/               SQLModel tables AND request/response schemas, side by side
  api/deps.py           SessionDep, CurrentUser, QueueDep
  api/errors.py         The 422 for a request that isn't valid, safe to write whatever was sent
                        and for text Postgres can't store (a NUL), for every endpoint
  api/routes/           One router per area. Webhook router only mounts if enabled.
  services/strava.py    All stravalib calls. Sync code: called from worker or via threadpool.
  services/strava_metrics.py  Response hook counting every Strava answer, its rate-limit
                        headers; calls_strava_as labels who called
  services/activities.py  Async reads of stored Strava activities (backs /activities). No API calls.
  services/breakdowns.py  An activity's laps and splits (from `raw`) and best efforts
                        (strava_best_efforts, stored with full details); records
  services/api_keys.py  API keys: create, list, revoke (shared by API, GUI, CLI), authenticate
  services/users.py     Sign-up (Admin's choice, else SIGNUPS; invites), admin (list,
                        deactivate), log out everywhere, deleting an account
  services/devices.py   Phone app devices: register at device login, push tokens, remove
  services/app_links.py  Links into the phone app: "Open in the app" (terminator://open) from the
                        web app's pages, and invite links (terminator://signup) on Admin
  services/rate_limit.py  Login and sign-up limits in Redis (fixed windows)
  services/locks.py     hold_user(): the user's row, FOR NO KEY UPDATE (password changes, removing
                        a device), never FOR UPDATE, which deadlocks with a device login
  services/presets.py   Per-user name presets for renaming (DEFAULT_PRESETS until edited)
  services/names.py     tidy(): how typed names (renames, presets) are cleaned up
  services/rotation.py  Workout rotation (users.workout_rotation): yesterday, today, tomorrow;
                        paused workouts; each name preset's routine (users.preset_routines)
  services/injuries.py  Injuries and check-ins (health data: only for their user, never sent
                        on), each one's course beside the activities
  services/exercises.py  Exercises and yoga poses: the built-in library with each user's own, and
                        their versions of its items (backs /exercises)
  services/workouts.py  Workouts logged by hand: exercises with their sets, for an activity or
                        not (backs /workouts)
  services/workout_progress.py  What logged workouts add up to: totals by period, muscle and
                        exercise, and an exercise's bests and days (worked out, never stored)
  services/routines.py  Routines: exercises in order with the sets to aim for, built in and users'
                        own (backs /routines); workouts.create logs from one
  data/routines.json    The built-in routines (ours), by the library's slugs
  services/periods.py   Weeks, months and years in SQL, for activity and workout totals
  services/exercise_library.py  The library, read from data/exercises/ into memory; item ids
  data/exercises/       The library's JSON, its licence and README (scripts/exercises/build.py)
  services/apple_health.py  Body measurements from Apple Health (uploads keyed by sample id)
                        or by hand, and daily totals (steps, ...: a value per kind and day);
                        health data like injuries. Kinds: models/apple_health.py
  services/home.py      GET /home: the app's Home tab in one request, from the other services
                        (steps, the week, needs doing, Strava, injuries, rotation), in `tz`
  services/gear.py      Async reads of stored Strava gear plus usage (backs /gear). No API calls.
  services/gear_sql.py  Gear's active, running and default as SQL (gear and push share them)
  services/labels.py    The web app's words and icons (sport types, gear kinds, presets,
                        notification kinds), for pages and the phone app (GET /labels)
  services/sports.py    Sport types that go together: groups counted as one (runs), and the
                        gear kind each is done in (in GET /labels too); imports only models
  services/jobs.py      RQ jobs for GET /jobs and Admin > Jobs: counts per kind, retry and
                        clear failed (_resubmit), stuck-job cleanup (sync; call via threadpool)
  services/nws.py       Weather from api.weather.gov (httpx, sync; jobs only)
  services/airnow.py    Air quality from AirNow (httpx, sync; jobs only). Key is in the URL.
  services/conditions.py  Which activities get weather/air quality, the lookups, the reads
  services/server_settings.py  Runtime switches superusers change (server_settings table)
  services/config_view.py  Admin > Settings: each setting's value, default and source (never a
                        secret's), and the switches
  services/apns.py      Apple's push service (httpx over HTTP/2, sync; jobs and apns-check):
                        one alert to one device, the provider token kept in Redis
  services/push.py      Push notifications: which new activities get one, what it offers
                        (shoes, presets, a name), sending to each device; the switch
  services/seed.py      Made-up data for a development server (`cli seed`): a new account with
                        activities, gear, measurements, daily totals; never on production
  services/webhooks.py  Users' outbound webhooks: add/list/remove (async), signed delivery
                        (sync; jobs only), and the private-address check
  web/                  The GUI (mounted when WEB_ENABLED): routes.py, session.py (cookie login,
                        CSRF), charts.py (formatting, SVG bars and routes), templates/, static/
  cli.py                Admin commands: token, superuser, api-key(s), revoke-api-key,
                        create-user, set-password, delete-user, seed, signups (make targets)
  envgen.py             Server settings with fresh secrets as JSON or .env lines (stdlib only)
  worker/               RQ queue, job functions, `python -m app.worker` entrypoint;
                        worker.py is our Worker (short heartbeat, maintenance every minute);
                        followups.py hears about new activities (follow-up jobs start there),
                        has lookup_missing (fills gaps without Strava) and the full details
                        jobs (fetch_details, backfill_details)
alembic/versions/       Migrations (autogenerated, then reviewed)
docs/                   The docs site (Sphinx + MyST, Furo): one page per topic (*.md),
                        docs/index.md holds the table of contents; conf.py
docs/_ext/              Sphinx extension; generate.py writes docs/reference/ (API, settings,
                        metrics, jobs, commands, code) from the code at build time. Never
                        edit those.
docs/deploy/            The deploy guide (index.md), compose.yaml + env.example for running
                        the ghcr.io image on a server (.env.example is the development one;
                        keep both in step with Settings); reverse-proxy.md and proxy/: a
                        compose file each for Caddy, nginx + certbot, Nginx Proxy Manager
docs/deploy/google-cloud.md  Hosting on Google Cloud (Cloud Run, Cloud SQL, Memorystore)
scripts/gcp/            Its scripts: setup, deploy, superuser, set-password, seed, signups,
                        settings, apns (settings.sh for the APNs key), strava-webhook, teardown
                        (lib.sh shared)
docs/prometheus/        Suggested alerting rules (alerts.yml) and their promtool tests
                        (alerts.test.yml), a Grafana dashboard, and index.md with a metrics
                        sample
tests/                  pytest; fakes.py replaces stravalib's Client
```

## Conventions

- **Ask before anything big that runs on its own.** Work that the app would start by itself and
  that is expensive (a scheduled job paging through a third party for every user, such as the
  nightly full syncs, or anything else spending a shared quota), or that rewrites or deletes
  users' stored data without them asking (such as syncs deleting what Strava no longer lists),
  is a planning question: ask the user before building it, saying what it costs or deletes.
  Once agreed, it goes behind a setting in the environment, off by default (in `Settings` and
  both env examples), with docs saying what it does, what it costs or deletes, and why someone
  would turn it on (the `STRAVA_NIGHTLY_SYNCS`, `STRAVA_FORGET_UNLISTED` and
  `STRAVA_UNLINK_IF_REVOKED` settings are examples). That holds even when a policy seems to
  require it: say so in the docs, and leave turning it on to whoever runs the server.
- **Use a tool that exists before building your own.** Before writing something general that a
  maintained tool or library may already do (a checker or lint step, a parser, retries, a
  scheduler, a file format), look for one, starting with what the repo already uses (`uv.lock`,
  the Makefile). If one fits reasonably, use it. If you'd still build your own (nothing fits,
  or what does is heavy, unmaintained or far more than the job needs), ask the user first, with
  the alternatives: what each is good and bad at (fit, new dependencies, time added to
  `make check`, upkeep), which you recommend and why. Keep working on whatever doesn't depend on
  the answer meanwhile. This isn't for the app's own logic, helpers of a few lines, the tests'
  fakes and fixtures, or throwaway scripts in the scratchpad to investigate something (never
  committed): just write those.
- **No import cycles.** `make lint` fails on one (pylint, with only its `cyclic-import` check
  on). Break a cycle by moving what both sides need into a module that imports less, as
  `services/gear_sql.py` and `services/sports.py` do, never by importing inside a function or
  turning the check off: a cycle that only works because of load order breaks the first time
  something imports the modules in another order. (Imports inside a function for another
  reason stay: `create_app` loads metrics only when they're on, the worker stays light.)
- **Models**: table models use `table=True`; API schemas are separate SQLModel classes
  (`UserCreate`, `UserPublic`, ...). Never return a table model that holds secrets.
  Import every new table in `app/models/__init__.py` or Alembic will not see it.
- **Migrations**: every model change needs a migration. Review autogenerated files.
  CI runs `alembic check`, which fails when models and migrations differ.
- **Async vs sync**: API routes are `async` and use `AsyncSession`. stravalib is sync
  (requests), so call it with `run_in_threadpool` from routes, or do the work in a job.
  Anything slow or that pages through Strava belongs in a job, not a request.
- **Jobs** (`app/worker/jobs.py`): take primitive args (ids as `str`), open their own
  session with `sync_session()`, and are idempotent (upserts keyed on `strava_id`).
  Enqueue with `app.worker.queue.enqueue(queue, func, *args, user_id=...)`, never
  `queue.enqueue` directly: it records the owner (so `/jobs` can check it) and keeps results for
  `JOB_RESULT_TTL_S`. Register each new job function in `JOB_KINDS` (`app/worker/jobs.py`)
  so `GET /jobs` reports its source and kind.
  For work a user can trigger repeatedly and that is expensive (anything paging through a
  third-party API), use `enqueue_once(queue, key, ...)` with a per-user key, so only one such
  job is queued or running at a time (see `strava_sync_key`). To cap such jobs across all
  users too, pass `rate_limit=` an RQ `RateLimit` (see `strava_sync_limit`); waiting jobs have
  status `rate_limited`, which `enqueue_once` treats as active.
  Work keyed by one item rather than one user (an activity's lookups) uses
  `enqueue_unless_active(queue, job_id, ...)` with a deterministic id instead. Never reuse a
  job id with plain `enqueue`: RQ keeps the old key's expiry, so the new job can vanish
  before it runs (`enqueue_unless_active` deletes the old job first).
  Give jobs a `Retry` (syncs `SYNC_RETRY`, webhook events `WEBHOOK_RETRY`, follow-ups their
  own) so an interrupted or failed one runs again; that's only safe because jobs are
  idempotent, so keep them so. A scheduled retry still holds its `enqueue_once` claim.
  Retrying failed jobs by hand (`services/jobs.py` `retry_failed`) must go back through the
  claim for one-per-user kinds (`_resubmit`); add a branch there for a new `enqueue_once` kind.
  A new kind also needs a title in `JOB_TITLES` (`app/web/routes.py`) for Admin > Jobs.
  Jobs run in `TerminatorWorker` (`app/worker/worker.py`), whose short heartbeat and
  maintenance every minute, idle or busy (`maintain_heartbeats`), make RQ notice dead jobs
  within about 2½ minutes even while the only worker runs a long sync; don't swap in RQ's
  `Worker`. It overrides RQ methods (`run_maintenance_tasks`, `maintain_heartbeats`);
  `tests/test_worker_hooks.py` runs RQ's own loops to check they still call them, so an RQ
  upgrade that renames or stops calling one fails there instead of silently.
- **Resumable full syncs**: a full sync stores its place (`backfill_before`, the oldest start
  date stored, and `backfill_started_at`) in `strava_accounts` after each batch, via
  `write_if_still_linked(..., backfill_from=...)`, and resumes from it; completing clears it
  and sets `last_synced_at` to when it began. It resumes only within `RESUME_WITHIN` of when
  it began; an older place is cleared first (a place only ever moves earlier). Anything else
  that pages through Strava newest first can do the same; tests use `FakeStrava`, which lists like Strava (oldest first with
  `after`, else newest first honouring `before`).
- **New activities**: `upsert_activity` returns the row's id only when it inserted it, and
  syncs and webhook events pass those ids, after commit, to `followups.new_activities`.
  Start follow-up work for new activities there, by enqueueing jobs (never by calling a third
  party inline: it runs inside the sync job). Follow-up jobs use `enqueue_unless_active` with a
  deterministic `job_id` (`weather-<activity id>`), not `enqueue_once`, whose claims would stay
  in Redis per activity; each re-checks eligibility when it runs (all three switches below),
  a `RateLimit` per source, and `Retry` for outages. Anything that sends a user's location to
  a third party is opt-in per user, off by default.
- **Full details jobs** (`followups.fetch_details`, id `details-<activity id>`): one Strava
  call each, under `DETAILS_LIMIT` (one at a time) and `DETAILS_RETRY`. New recent activities
  without full details (`strava.needs_details`) get one, and their webhook deliveries wait
  for it (`after=`). Not for deactivated users (`is_active`), at queue time or run time.
  Strava's read quota is shared by every user, so anything that queues many of them goes
  through `reserve_slots` (`at=`, scheduled jobs): 20 s apart, at most
  `STRAVA_DETAILS_PER_DAY` a UTC day, no more than two days ahead; never queue many at once.
  Such a job (`spaced`) checks Strava's own count of the day's reads first
  (`strava_reads_low`, `STRAVA_DETAILS_READ_MARGIN`) and, near the limit, moves to after
  midnight UTC under its other id (`details_job_ids`: the two take turns), so anything asking
  whether an activity's details job is pending, or waiting for it (`after=`), checks both ids,
  and `queue_details` checks and queues under one lock per activity (`DETAILS_LOCK`). The trickle books only within
  its UTC day and its share (`trickle_per_day`), since start times are handed out in order.
  Backfills are also capped (`BACKFILL_MAX`) and chosen from the database (never Strava). A
  rate-limited answer sets `DETAILS_PAUSE_KEY`, and details jobs don't call Strava while it's
  set. `retry_failed` re-spaces failed details jobs the same way (`_respace_details`), and
  leaves a failed one in place until its new job is queued (that deletes it). A slot whose
  job wasn't queued (one appeared meanwhile) goes back with `release_slots`. The nightly
  trickle (`trickle_details`, server setting `details_per_night`, 0 = off) is started by
  `TerminatorWorker.run_maintenance_tasks` via `maybe_start_trickle` (once per local date, a
  Redis key, removed again if queueing fails; the job has `RETRY`); it's a backfill for
  everyone with users in turn (`missing_details(in_turn=True)`). Each run claims its share of
  `details_per_night` first (`trickle_tally_key`, INCRBY) and gives back what it didn't queue,
  so retries and overlapping runs stay within it.
  The nightly syncs (`jobs.maybe_start_nightly_syncs`, only while `STRAVA_NIGHTLY_SYNCS` is on
  and the Strava webhook off) start the same way: a full sync of every linked account, under each user's sync claim.
  Injury check-in reminders (`followups.maybe_start_check_in_reminders`, only with APNs set
  up) start the same way, once per UTC hour (each user's hour and day are their own time
  zone's), with a claim per user and their day.
  Nothing else in the app runs on a clock: add timed work there, guarded the same way.
  Maintenance runs in the worker's own process, which forks a work horse per job: anything it
  does with the database relies on `core/db.py`'s `_after_fork`, which makes a horse drop the
  pools it inherited (`tests/test_db_fork.py`). Keep it that way; never share connections
  across a fork.
- **Outbound webhooks** (`services/webhooks.py`): users' own URLs, so every address is
  untrusted. Every request goes through `target()` (refuses non-public addresses unless
  `WEBHOOKS_ALLOW_PRIVATE`, and http to public ones) and `_post`, which connects to a checked
  IP, never follows redirects and ignores proxy env vars; don't add another way to send. A
  payload change that could break receivers bumps `PAYLOAD_VERSION`. Paused webhooks
  (`paused_at`) get nothing but tests: `ids_for` skips them and `deliver` refuses them. The
  superusers' switch (`webhooks.enabled`, server setting `webhooks_enabled`) is checked both
  when queuing (`followups.new_activities`) and when sending (`deliver`), like the conditions
  switches. Never log a webhook's
  URL or put httpx's error text (which holds it) in `last_error`. Deliveries are queued per
  webhook and activity by `followups.queue_webhook`, after the activity's lookups (`after=`,
  RQ dependencies with failures allowed); the payload is built when it's sent, so it has
  whatever weather and air quality were stored by then.
- **Push notifications** (`services/push.py`, `services/apns.py`): a follow-up job per new
  activity (`push-<activity id>`, `PUSH_LIMIT`, `PUSH_RETRY`) for users who turned on
  `notify_new_activities`, checked again when it runs (APNs set up, the `push_enabled` switch,
  the user's choices, `missing` unless `notify_always`). One kind of action per notification
  (a text field swallows buttons beside it): a run gets two, shoes and rename, each with its
  own category and collapse id (`<activity id>:shoes`). Every request goes through
  `apns.send`; never log a device token or the URL (it holds the token), and never pass on
  httpx's errors. The provider token is one per `WINDOW_S` (40 minutes), stored in Redis with
  SET NX, encrypted, and used by every process (the worker forks per job, and Apple refuses
  one renewed more often than every 20 minutes): never make one on the spot to retry. A new
  activity's job waits for its details job (`after=`), for Garmin's attribution. A device token Apple doesn't know
  is dropped (`unregistered`); a refused key (`auth_failed`) isn't retried, and stops the job
  sending anything more (the next send would make a new provider token on the spot). The payload
  (`terminator`, `PAYLOAD_VERSION`) is the iOS app's contract, specified in
  docs/push-notifications.md: bump the version for a change that could break the app, and keep
  the page in step. The page has an example payload of every kind of push (each `Category`,
  and a sample), exactly as it's sent: `tests/test_push_examples.py` builds each and compares
  it whole, and fails while a kind has none. The app copies them into its tests, so keep them
  up to date: a new kind of push adds its example, a payload change updates them, both in the
  same change, and either gets an issue on the app to copy them again. The server is also the
  source of truth for notifications' words: each kind's name (`KIND_LABELS`, on Settings and
  in `GET /labels`), titles and bodies (`BODIES`, `hello_payload`), listed in the page's
  "Wording" table (`tests/test_push_examples.py` checks it against the code). The app uses
  them as they are (its `ServerWordingTests` holds a copy of the table); a change to them is made
  here first, then in the app (an issue there, to copy the table again). Actions call the usual
  edit endpoints; there are no notification-only ones. Tests use a fake APNs (`httpx.MockTransport`) and a key generated in the test; never
  call Apple.
- **The iOS app** ([terminator-iOS](https://github.com/jzucker2/terminator-iOS), docs/ios-app.md):
  it uses the public API only. `tests/test_mobile_app.py` sends each request it makes as it
  encodes them and checks each answer against its DTOs (written out there from its
  `TerminatorKit`): a field it requires present and not null, with the JSON type Swift reads.
  Adding fields is fine; removing, renaming or retyping one it decodes breaks the app, so a
  failure there means the app changes too. When the app uses something new, add it there and to
  the table in docs/ios-app.md, and keep the page's notes on what the app supports true. The app
  tidies names as `names.tidy` does (its `ActivityName`) before sending them, and sends the
  payload version it reads (`APP_PAYLOAD_VERSION` in the test): a change to either needs the app
  changed too. How names are tidied is written down case by case in `tests/name_cases.json`,
  which `tests/test_rename.py` checks the server against and the app copies into its tests: a
  change to `names.tidy` adds its cases there (never only in a test), and an issue on the app to
  copy the file again.
  The web app's "Open in the app" links (`services/app_links.py`, `terminator://open`, shown
  only to users with a device) are written down the same way in `tests/app_link_cases.json`:
  a new page with a screen in the app adds its `Page`, its link on the page and its cases; a
  change to the format bumps `LINK_VERSION` if it could break the app.
- **Every change the app could use or has to follow gets an issue on the app**
  ([terminator-iOS](https://github.com/jzucker2/terminator-iOS/issues)), without being asked: a
  new or changed endpoint, field, label, link, notification or shared case file, or a rule the
  app applies too. Open it as soon as the server's pull request exists, and link it from there.
  Look for an open one to add to first. It names the server's release (in its title) and pull
  request, and says to wait for that release; what's sent, with an example from the code, what
  can be `null` or missing, and what an older server answers; what to change in the app; and
  what's left to do here once the app has it. If the server's change is altered before it
  merges, update the issue. Say in the pull request when a change needs none (only the web app,
  the worker, the docs). Only the issue: never change the app's code unless told to. The app's
  repo is public too, so "Sensitive information" below applies.
- **What the app keeps goes in `GET /changes`** (`services/changes.py`, docs/changes.md): deletions
  are recorded by triggers, in the migration, never by the code that deletes. A row also counts as
  changed when something else changes what its public form says (an exercise's name in a workout,
  an activity going): list those for each kind, with a test each. A new part of the cursor has a
  default for cursors from before it, so an update never makes every phone start again.
  Whatever it pulls a page at a time needs a `cursor` (`services/paging.py`): an `offset` skips a row
  when another goes, and no later answer brings it. A hash in the cursor misses what changes and
  changes back while the app is pulling: test that too.
- **Safe to send again (`client_id`)**: the app queues changes offline and retries any whose
  answer was lost (a timeout, a dropped connection), so an endpoint the app uses to add
  something must not add it twice. Uploads with their own natural key use it (Apple Health
  samples by `sample_id`); any other `POST` that adds a row and that the app sends (or will)
  takes an optional `client_id`, as `POST /apple-health/measurements`, `POST /injuries`,
  `POST /injuries/{id}/check-ins`, `POST /exercises`, `POST /workouts`, `POST /routines` and the device at `POST /auth/device-login` do (sign-up,
  `POST /auth/register`, is keyed by its email instead: a retry gets `409`, and the app logs in
  with the same email and password, docs/accounts.md "Signing up in the app"):
  - optional (left out, each request adds one, as before), 1 to 100 characters, on the same
    endpoint, never a new one;
  - unique per owner (a `UniqueConstraint` on the owner's id and `client_id`, in a
    migration), and returned in the public model;
  - one already stored comes back as it is with `200` (`201` when new), whatever the rest of
    the request says; look it up before the checks and again before refusing at a limit, so a
    retry always gets its answer;
  - two copies at once store one (`insert ... on_conflict_do_nothing(constraint=...)`, then
    find the stored one, as `services/injuries.py` does; or an advisory lock, as
    `devices.register` does);
  - tests for a retry, two copies at once (also at the limit), and ids being each owner's own;
    the contract test (`tests/test_mobile_app.py`) and a "Sending one again safely" section on
    the feature's docs page.
  - something with a secret shown once (`POST /webhooks`, `POST /api-keys`,
    `POST /admin/invites`) gives a retry the secret for `SHOWN_AGAIN_FOR` (10 minutes) only,
    then `409`; a secret stored only as a hash (an API key, an invite code) is kept for that
    long encrypted in Redis, never in the database. Two copies at once wait on the owner's row
    lock and look again after it. Their web forms send a fresh
    `client_id` (`new_client_id()`), so a double click adds one.
- **Weather / air quality switches**: a source runs only if it's configured (env), a superuser
  hasn't turned it off (`server_settings`, via `conditions.switches`/`aswitches`), and the
  user turned it on (`look_up_weather` / `look_up_air_quality`). Check all three in one place
  (`services/conditions.py`), at queue time and at run time; `test_every_combination_of_switches`
  covers every combination, so extend it when adding a source or a switch.
- **Server settings** (`services/server_settings.py`): runtime switches superusers change (a
  key in `DEFAULTS`, no migration needed), as opposed to `Settings` from the environment. Read
  them in the request or job that needs them; never cache them in a process. A new one gets a
  line in `DESCRIPTIONS`, for Admin > Settings.
- **Job failure modes**: docs/jobs.md ("How jobs run, and what happens when something fails") says
  which service holds what and what happens when the API, worker or Redis dies, restarts or
  updates. Keep it true: update its text and table whenever you change how jobs are queued or
  run, retries, rate limits, claims, the compose services (restart policies, grace periods,
  Redis persistence) or migrations at startup.
- **Third-party HTTP** (NWS, AirNow): httpx, sync, from jobs only. Tests give the clients an
  `httpx.MockTransport` (`tests/test_conditions.py`); never call the real services. Never log
  request URLs (AirNow's key is a query parameter; `core/logging.py` keeps httpx at WARNING),
  and never let httpx's errors escape a client that sends a key in the URL: their messages hold
  it (`airnow._get` raises `AirNowError` `from None` instead).
- **Auth**: OAuth2 password flow. Access token 30 min, refresh token 14 days. Tokens
  carry a `type` claim, and `decode_token` checks it, so a refresh token can't be used
  as an access token (or as the Strava OAuth `state`).
- **Incremental syncs** re-fetch from 7 days before the last completed sync
  (`INCREMENTAL_OVERLAP`), so late uploads and recent edits are picked up. Anything a sync
  derives from the activities it sees (such as which gear to re-fetch) inherits that window.
- **Strava tokens**: only `authed_client` refreshes them, under a row lock, and stores the new
  refresh token (Strava issues a new one on every refresh and the old one stops working). Get
  every client from `new_client`, which turns off stravalib's own auto-refresh, and never give
  stravalib the refresh token: it would refresh without storing the new one. `new_client`
  also turns off stravalib's rate limiter, which sleeps inside the request (up to the end of
  Strava's day) once a limit is reached; a 429 must raise so the job can retry later (as
  `exc.Fault` with status 429, not `RateLimitExceeded`, with the limiter off). It also adds
  `strava_metrics.record_response`, which counts every answer; a new function that calls
  Strava gets `@calls_strava_as("<caller>")`, with the caller in `counters.STRAVA_CALLERS`
  for the process that runs it (a test checks it's a known caller), or its calls count as
  `other`. The hook runs inside every Strava call, renames and edits in the API included:
  keep it to one Redis round trip (a pipeline) on its own client with short timeouts
  (`REDIS_TIMEOUT_S`), never raising.
- **Deleted on Strava**: every row from Strava records when Strava last showed it to us
  (`seen_at`, set by `upsert_activity`, which also clears `unlisted_at`). Only while
  `STRAVA_FORGET_UNLISTED` is on, a sync that has listed everything it covers marks what it
  didn't see (`mark_unlisted`: a full sync, anything; an incremental one, what started in its
  window) and queues `check_unlisted_activities` (`enqueue_once`, per user), which asks Strava
  about each marked one and deletes what Strava confirms is gone (`check_unlisted`; never on
  not being listed alone, since a moved start or a page shifted by a deletion mid-sync hides
  one too). The sync never asks or deletes inline, and never fails over it; and a sync refused as if revoked asks Strava and unlinks if
  it's confirmed (`forget_if_revoked`) only while `STRAVA_UNLINK_IF_REVOKED` is on; both are off
  by default. Anything new that lists activities from Strava completely can do the same; anything that stores one must go through `upsert_activity`, or it would look unseen.
- **Garmin attribution**: data recorded on a Garmin device carries "Garmin [device model]"
  (`models.strava.garmin_attribution`, from `device_name`) wherever it's shown or sent: beside
  an activity's title and its name in lists (`templates/_garmin.html`'s `garmin_tag`), on totals
  and charts built from it (`garmin_note`, from `activities.garmin_devices`), and in the API and
  webhooks (`ActivityPublic.attribution`). A new view of activities, or of figures built from
  them, adds it, above the fold and never in a tooltip.
- **Deleting Strava data**: Strava's API Policy requires deleting a user's Strava data, and
  anything derived from it, when they unlink, revoke from Strava's side, or delete their
  account. All three go through `strava.unlink_and_forget` (deleting the account is
  `users.delete_user`, which revokes first and then deletes the user's row). A new table holding
  Strava data or anything derived from it gets a foreign key to `strava_activities` or `users`
  with `ondelete="CASCADE"`, or a delete of its own in `unlink_and_forget`, and a line in
  `tests/test_delete_account.py`'s counts.
- **Privacy page** (`/privacy`, `templates/privacy.html`, docs/privacy.md): it says what the
  app keeps, who sees it and what it sends elsewhere. Anything that changes those (a new kind
  of data stored, a new third party, a new place data goes) updates the page in the same
  change.
- **Writing to Strava**: only with `activity:write` (`WRITE_SCOPE`), which users grant on
  request (`authorization_url(state, write=True)`), never by default. Check `can_write` first,
  change Strava, then store what Strava returns (every edit goes through `_write`, as
  `rename_activity` and `edit_activity` do), so a refused
  change leaves our copy untouched. Local-only overrides (`local_name`, and `preset_name`, the
  preset an activity was renamed with) live in columns that `activity_values` never sets, so
  syncs can't overwrite them; `_write(..., local={...})` sets them after a Strava edit.
- **Logins**: every login token carries the user's `session_epoch` (`create_token(...,
  epoch)`); check it with `decode_claims(...).current_for(user.session_epoch)` wherever a token
  logs someone in (API, refresh, web session). `log_out_everywhere` bumps it. Count logins,
  sign-ups and log-outs with `app.core.auth_events`, never prometheus_client directly. Granting
  superuser stays CLI-only. A password asked for again from someone logged in (changing it,
  deleting the account) goes through `rate_limit.password_again`, which counts wrong ones
  against the login limits, never a bare `verify_password`. Phone app logins carry a device id too (`create_token(...,
  device=...)`); `get_current_login` and `/auth/refresh` accept them only while that `Device`
  exists, so removing one logs the phone out. Never tie devices to API keys.
- **API keys** (`services/api_keys.py`): for machines only. Protect a route with
  `Depends(require_api_key(ApiKeyScope.<scope>))`; routes for users keep `CurrentUser`. A new
  scope goes in `ApiKeyScope`, and in `SUPERUSER_SCOPES` if only superusers may hold it. The
  one exception: a route a machine calls on its owner's behalf (`POST /apple-health/samples`)
  takes `Depends(login_or_api_key(ApiKeyScope.<scope>))`, a login or the key's owner; keep such
  scopes to one narrow write, never reads. Users make their own keys of such a scope
  (`api_keys.create_own`, `OWN_MAX` each, on Integrations); never a superuser scope.
- **Metrics**: only `create_app` imports `app.core.metrics`, and only when `METRICS_ENABLED`, so
  the worker, migrations and CLI never load prometheus_client (tests check this in separate
  processes). Each app gets its own `CollectorRegistry`; never use prometheus_client's global
  one (so no instrumentator feature that registers there, such as its in-progress gauge).
  Add HTTP metrics as functions passed to `Instrumentator.add`. Label routes by template,
  never by raw path or ids.
- **Metric names and labels** follow Prometheus's best practices
  ([naming](https://prometheus.io/docs/practices/naming/),
  [instrumentation](https://prometheus.io/docs/practices/instrumentation/)); when unsure,
  check them rather than copying what's here. In this repo:
  - Our own metrics are `terminator_` (`NAMESPACE` in `app/core/metrics.py`) plus what they're
    about, never the process that counts them: `terminator_strava_syncs_total`,
    `terminator_details_slots_used`. Pass `namespace=NAMESPACE` to prometheus_client; Redis
    counters (`app/core/counters.py`) are declared without it and get it when served.
  - Don't rename metrics with standard names: the HTTP metrics (the instrumentator's
    `http_requests_total`, `http_request_duration_seconds`) and prometheus_client's
    `process_*` and `python_*`, so ready-made dashboards keep working.
  - Every metric of ours has a `component` label, first: `API` (`"api"`) for what the API
    counts or reads at scrape time, and for Redis counters the process that counted:
    `counters.add` stores it with each count (`WORKER`, `"worker"`, once the worker's entry
    point calls `counters.set_component`; `"api"` otherwise). Everything is served by the
    API's `/metrics`, so this label is what says where a number came from. In tests, counts
    are the API's unless a test uses the `in_worker` fixture.
  - Counters only go up and end in `_total` (prometheus_client adds it: name the `Counter`
    without it); gauges are current values and never end in `_total`. Base units in the name
    when there's a unit (`_seconds`, `_bytes`), never milliseconds or minutes. Help text says
    what's counted and, for a gauge, against what. No ratios or percentages: export both
    numbers and divide in PromQL. Summing a metric over any label must mean something: a
    `state` label only for states that don't overlap (a subset, such as superusers among
    active users, is a metric of its own), and one set of `result`s per counter (different
    things get different counters, not a `kind` with its own results). Every series starts at
    0 (`KNOWN`, with `component`, or `.labels(...)` in `Metrics.__init__`), except where the
    label combinations are too many to list (`strava_responses`, by status and endpoint):
    then a pre-seeded counter beside it holds what alerts need (`strava_rate_limited`).
  - Renaming or removing a metric breaks dashboards and alerts: do it only when it's worth
    it, list the old and new names in docs/metrics.md ("Renamed in ..."), and fix
    `docs/prometheus/alerts.yml` and `grafana-dashboard.json` in the same change.
- **New features come with metrics.** When you add or change something that runs on its own
  or can fail, be limited or run out (jobs, follow-ups, third-party calls, quotas, rate
  limits, scheduled work, claims), add the metrics an operator would alert on, in the same
  change: what happened (a counter by result, including failures and refusals), and how close
  a limit is (a gauge of used against the limit). Skip what the HTTP metrics or the
  `terminator_jobs`
  gauge already show. Name them as above. Where to count:
  - In the API process: a metric on `Metrics` (`app/core/metrics.py`), recorded through a
    module that doesn't import prometheus_client (as `app.core.auth_events` does).
  - In the worker or anything else without `/metrics`: `counters.add(redis, COUNTER, ...)`
    (`app/core/counters.py`), which `/metrics` serves as a counter at each scrape. Declare the
    `Counter` there, list it in `COUNTERS` and its expected labels in `KNOWN` (so it's 0 from
    the start). Jobs get their Redis from `followups.counter_redis()`. Follow-up jobs count
    their results through `followups._counted`, each kind in its own counter: a new kind adds
    its results to `FOLLOWUP_RESULTS` and its counter to `FOLLOWUP_COUNTERS` (a new
    `Counter`, unless it does the same thing as one there, as air quality does weather's).
  - State that already lives in Redis or the database (a pause, a day's usage, a setting): read
    it at scrape time in `get_metrics` (Redis reads go in `_read_redis`, so they go missing
    together when Redis is down), never kept in a process.
  Labels come from small fixed sets (kinds, results), never ids, names, URLs or error text;
  map anything outside the set to `"other"` (as `handle_strava_event` does).
  Add ordinary metrics like these without asking, keeping to what an operator would act on (a
  few series per feature, not one per code path). **Ask the user first** about an exceptional
  one, saying what it costs:
  - a scrape-time query over a large table (`strava_activities`, anything per activity), or
    any third-party call at scrape time;
  - instrumentation on a hot path (every request, every Strava call) or a new dependency,
    exporter, process or port (a worker `/metrics`, a pushgateway);
  - many new series (dozens or more), or labels whose values could grow;
  - anything that could expose personal data or secrets, or changes who can read `/metrics`.
  Document every new metric in docs/metrics.md, and test it: that it counts
  (`tests/test_counters.py`'s `count`) and that `/metrics` serves it (`tests/test_metrics.py`).
  Keep `docs/prometheus/` in step too: add an alert to `alerts.yml` for one worth alerting on,
  in the group for what needs looking at (`terminator-api`, `terminator-worker` or
  `terminator-infra`, with the matching `component` label; the test checks it), and to the
  table in `docs/prometheus/index.md`; and update its sample of each kind of metric when you add a new
  kind or rename one it shows. Add a panel to `grafana-dashboard.json` for a new metric an
  operator would watch (in the row for its area; keep `{job=~"$job"}` in every query).
  `tests/test_prometheus_alerts.py` fails if an alert or a panel uses a metric `/metrics`
  doesn't serve, so renaming or removing a metric means fixing its alerts and panels in the
  same change. After changing `alerts.yml`, run `make alerts-check` (promtool:
  is the PromQL valid, and do the rule tests in `alerts.test.yml` pass?) as well as `make
  check`. Every alert gets tests in `alerts.test.yml` that fire it and keep it quiet (the
  test checks there's at least one of each). A rule that joins series (`and`, `unless`, `on`)
  needs them most:
  series from different components never share labels, so join with `on()` (or `on (...)`
  the labels they do share), or the alert silently never fires. Don't aggregate `by
  (component)` in a rule: the rule's own `component` label replaces it.
- **Web GUI** (`app/web/`): pages call the same services as the API, never duplicate queries
  in routes (move shared logic into `services/` first, as for API keys). Pages use `WebUser`
  (cookie login) and `render()`; every POST has `dependencies=[CSRFChecked]` and answers with
  a redirect carrying a `msg` code from `MESSAGES` (codes, never free text). HTMX fragment
  requests (`_is_htmx`) get a `_partial.html` template. Link the docs site with
  `docs_url("page", "anchor")` (a test checks the page and heading exist), never a fixed URL. No inline scripts or styles: the CSP
  forbids them, and htmx runs with `allowEval: false`. Only `safe_next` decides redirect
  targets from user input. Keep the GUI working without JavaScript where it's cheap.
- **Icons**: sport types, gear kinds and the default name presets show an icon through the
  `sport_icon(...)`, `gear_icon(...)` and `preset_icon(...)` template globals (`app/web/icons.py`).
  Which symbol each gets, and the words for sport types, gear kinds and kinds of notification,
  are in `services/labels.py` (and `push.KIND_LABELS`), which `GET /labels` gives the phone app:
  pages read them from there, never their own copies. The symbols are in `static/icons.svg` (24
  grid, `currentColor` strokes), and a test checks the two match. Icons are decorative
  (`aria-hidden`): always write the sport or kind beside one.
- **Service worker** (`/sw.js`, from `templates/sw.js`): never cache pages or anything
  per-user in it; pages are network-only with `/offline` as the fallback. Reference static
  files through `static_url` (content-hashed), and list a new file every page needs in
  `PRECACHE_STATIC`.
- **Settings and the env examples**: every config change (a new, renamed or removed field in
  `app/core/config.py`, or a changed default) updates **both** env examples in the same
  change: `.env.example` (development, `make env`) and `docs/deploy/env.example` (servers,
  `app.envgen`), as a commented-out line with its default and a short comment saying what it
  does (uncommented only if it must be set). Update the docs page where the feature is described
  too (e.g. the settings table in docs/follow-ups.md). `tests/test_env_examples.py` fails
  when an example misses a setting, names one that doesn't exist, or shows a default that
  isn't the real one; a setting operators shouldn't change goes in its `INTERNAL` set, and
  one an example leaves out on purpose in `NOT_IN`, each with the reason. Admin > Settings
  (`services/config_view.py`) shows every setting's value to superusers: a new one is a
  `SecretStr` (shown only as set or not), in `config_view.HIDDEN` (holds a password without
  being a secret, as `DATABASE_URL` does), or in `SHOWN` in `tests/test_admin_settings.py`,
  which fails until it's one of the three.
- **Reverse proxies** (`docs/deploy/proxy/`, `docs/deploy/reverse-proxy.md`): the three setups
  do the same things (HTTPS, `FORWARDED_ALLOW_IPS` set to exactly the proxy network's subnet,
  `SECURE_COOKIES=true`, the API's port unpublished, `/metrics` blocked, 1 MB requests);
  change them together, and `tests/test_reverse_proxy.py` with them. Anything new the app
  needs from a proxy (a header, a long request, a path to keep private) goes in all three and
  the guide. A change to how they work gets tested with the stack again, as they were: in a
  separate compose project with its own name, ports and volumes, a self-signed certificate in
  place of Let's Encrypt's.
- **Google Cloud scripts** (`scripts/gcp/`, `docs/deploy/google-cloud.md`): bash 3.2 or later
  (macOS's own: no `${x,,}`, no associative arrays, empty arrays as `${a[@]+"${a[@]}"}`),
  clean under `make scripts-check`. Never put a secret on a command line (`ps` and gcloud's
  logs see it): secrets go to `gcloud ... --data-file=-` on stdin, or in a request body to the
  API (as `setup.sh` sets the database password). `setup.sh` stays safe to run again and never
  makes new app secrets once they exist. Check whether something exists only with `lib.sh`'s
  `exists`, which takes nothing but gcloud's "not found" for no and stops on any other error (a
  passing error taken for "missing" would make a new `TOKEN_ENCRYPTION_KEY`, losing every stored
  Strava token); never throw away a describe's error (a test checks). A new kind of resource checked with
  `exists` gets its not-found wording, from gcloud's own source, in `not_found` in
  `tests/fake_gcloud.py`, so the first-run tests check `exists` matches it. Read a secret's value strictly
  too (`secret_value`, `secret_differs`). They never change gcloud's configuration, and take the
  project and region as arguments or from the gitignored `scripts/gcp/local.env` (read, never
  sourced; arguments win), or another deployment's file named with `--env-file` (a development
  one's: `deploy.sh --tag`, `ENVIRONMENT=development`). Test changes in `tests/test_gcp_scripts.py`, against
  `tests/fake_gcloud.py` (extend the fake for new commands; never call Google Cloud), and with
  gcloud installed run `GCLOUD_HELP_CHECK=1 uv run pytest tests/test_gcp_scripts.py`, which
  checks every command and flag against gcloud's own help. A new setting that's a secret the app
  needs goes in `SECRET_SETTINGS` (`lib.sh`) and `setup.sh`; an optional one (an API key) needs
  nothing: operators add it with `settings.sh --secret` (labelled, so `teardown.sh` deletes it);
  something new the app needs from its platform (a header, a volume, a port) goes in `deploy.sh`
  and the guide. Cloud Run reads
  secrets only when an instance starts: anything that changes a secret the app reads calls
  `note_restart` first, and only a restart of both the API and the worker (or a deploy)
  clears it (`restart_done`). `teardown.sh --keep-database` keeps what the data needs
  (`DATABASE_URL`, `TOKEN_ENCRYPTION_KEY`).
- **Strava webhook** (`api/routes/strava_webhook.py`): Strava doesn't sign events, so its
  address ends in `STRAVA_WEBHOOK_VERIFY_TOKEN` (checked by the router's `check_token`
  dependency, before the body, in constant time; anything else is a 404), and Settings refuses
  a short or URL-unsafe token while the webhook is on. The token is a secret in a URL: never log
  or print it. uvicorn's access log hides it (`HideWebhookToken`, `core/logging.py`), and the CLI
  and `scripts/gcp/strava-webhook.sh` show addresses through `shown`.
- **Secrets**: third-party tokens are Fernet-encrypted (`encrypt`/`decrypt`) before they
  hit the DB. Settings secrets are `SecretStr`. Never log tokens.
- **Time**: store and return aware UTC datetimes. Every calendar question asked for a user
  (today, this week, a period, which day something fell on, times shown or read) is answered
  in their zone, `app.core.time.zone(user.time_zone)` (`today(user.time_zone)`), which is the
  `TIMEZONE` setting until they pick one; never `TIMEZONE` directly for them (server-wide
  things, such as the nightly jobs, keep it). Datetimes from query params go through
  `app.core.time.with_server_tz(value, zone)`, so values without an offset are read in it. A
  zone name never reaches SQL unchecked: `users.set_preferences` refuses one the database
  doesn't know, and per-user zones in a query over many users are worked out in Python (as
  `push.check_in_due` does).
- **Units**: store SI units with the unit in the column name (`distance_m`,
  `moving_time_s`, `average_speed_mps`). Keep Strava's full payload in `raw` (JSONB).
  The API always returns SI. The user's `units` preference (metric or imperial) is display
  only: GUI templates format with the `distance` and `elevation` filters and `pace_or_speed`,
  which read it from the page context, never with fixed km or m. Times likewise go through
  the `local` and `when` filters, which follow the `time_format` preference (24h or 12h).
- **Detail-only columns**: some values come only in an activity's full details
  (`get_activity`, edits, webhook events), never in the summaries syncs page through:
  `description`, `calories_kcal`, `average_temp_c`, `perceived_exertion`,
  `details_fetched_at` (and `device_name`, which `activity_values` sets only when a summary
  has it). Set them in `detail_values`, not `activity_values`, so `upsert_activity` updates
  them only from full details and a sync can't clear them. Likewise a summary is merged into `raw` (keeping the
  description, laps, splits, ...) while full details replace it. `detail_values` also stores
  `details_version` (`DETAILS_VERSION`): when you change what's taken from full details, bump
  it, so stored details older than it count as missing (`needs_details`, and
  `needs_details_clause` in SQL, kept in step) and backfills and the trickle fetch them again.
  `tests/test_details_version.py` trips when `detail_values` changes, as a reminder.
- **Apple Health measurements** (`services/apple_health.py`): a kind is a plain string from
  `MeasurementKind`, described in `KINDS` (`models/apple_health.py`: label, quantity, HealthKit
  identifier, sensible range in SI, `keep_within` for a `keep` goal), so a new kind is an entry
  there and a row in the table in docs/apple-health.md, never a migration. Users' goals per kind
  (`users.measurement_goals`) are judged by `apple_health.verdict`, which the phone app applies
  too: a change to it updates docs/apple-health.md's "Goals" (and an issue on the app). A
  measurement's change over a week and a month (`apple_health.change_over`, `LOOKBACKS`) is
  worked out by the app from its cache too, by the rule written down case by case in
  `tests/measurement_change_cases.json` (the app copies it): a change to the rule adds its cases
  there and updates "Against a week and a month ago" (and an issue on the app to copy the file
  again). Values are stored in SI (kg, m, fractions 0 to 1);
  uploads say their unit (`UNITS`) and the GUI shows and takes the user's (`measurement_unit`).
  An upload replaces samples by `(user_id, sample_id)`; one added by hand with a `client_id` is
  found again by `(user_id, client_id)` (a retry gets it back, `200`). An upload refuses bad samples one by one, and is
  counted by `apple_health_events` (counts by result only, never values or kinds). Health data,
  like injuries: only for their user, never in webhooks. Step counts and other per-day totals
  are a different shape: `apple_health_daily` (a value per user, `DailyKind` and day, kinds in
  `DAILY_KINDS`, replaced on `(user_id, kind, day)`), sent in the same upload's `daily`; never
  in the measurements table. Walking steps are worked out (steps less running steps), never
  stored.
- **Exercises and poses** (`services/exercises.py`, docs/exercises.md): the library is JSON in
  `app/data/exercises`, the same for everyone, never in the database; the `exercises` table holds
  only what users added and their versions of library items (`library_id`). An item's public id is
  the library's (`exercise_library.item_id`, from its slug) whether or not it's changed: refer to
  exercises by it (no foreign key, so keep the name beside it), and never change or drop a
  released slug or `NAMESPACE`. The JSON is written by `scripts/exercises/build.py`, never by
  hand. Poses are CC BY-SA 4.0 (`LICENSE-poses`), not MIT: every page showing the library's
  includes `_pose_credit.html`, and the API sends `attribution`. Never add free-exercise-db's
  pictures or instructions, or anything else whose licence hasn't been checked at its source.
- **Workouts** (`services/workouts.py`, docs/workouts.md): what the user typed is theirs, not
  Strava's, so a workout stays when its activity goes (`ondelete="SET NULL"`), and is never
  deleted by `unlink_and_forget`. That holds only while it copies nothing of the activity's but
  its day: show the activity's name or heart rate from the activity, never store it here.
  Entries refer to exercises by public id with the name and kind kept beside it. Every change
  holds the user's row. Weights are kg (`weight_kg`); pages show and take the user's unit
  (`charts.load`, `stored_load`), and a weight sent back as it was shown keeps its exact value.
- **Routines** (`services/routines.py`, docs/routines.md): entries have a workout's shape
  (`WorkoutEntryIn`, `WorkoutEntryPublic`): keep it so, since one is copied into the other and
  the pages share their templates (`_entries.html`, `_workout_pick.html`). A workout logged from
  one is a copy and keeps no link to it. Built-in ones are never stored or changed; never change
  a released one's slug or `NAMESPACE`, which make its id. A name preset's routine
  (`users.preset_routines`, by `presets.key`) goes only through `services/rotation.py`, which
  leaves out links whose preset or routine is gone; `PUT /rotation/rules` without `routines`
  keeps them, since the app sends the rules whole.
- **Released exercise ids** (`tests/released_exercise_ids.txt`): workouts refer to them, so one
  in it must never go or change. A new library item adds its line.
- **Gear**: `strava_gear` mixes Strava's fields (set by `gear_values` and
  `apply_gear_summaries`) with ours (`is_active`, `is_running`, `local_default`), which only
  `services/gear.py` changes, so syncs never touch them. Gear JSON comes whole from
  `client.protocol.get` (`fetch_gear_json`, `athlete_gear`), because stravalib's models drop
  fields they don't declare (such as `retired`). Effective values (`active`, `running`,
  `default`) are computed in `GearPublic` and, for filters, as SQL in `services/gear.py`; keep
  the two in step.
- **What's missing**: an activity's `missing` (shoes, name, preset) is `push.gaps`, and
  `?missing=` filters by the same rules in SQL (`activities.missing_clause`); change the two
  together (`tests/test_activity_missing.py` checks they agree on every case listed there).
- **Presets**: whether two names are the same preset is `presets.key` (spacing and case don't
  count); in SQL, `activities.workout_key()` applies the same rule to an activity (its
  `preset_name`, else its name). The rotation and preset totals both rely on it: change the two
  together.
- **New columns from `raw`**: when a new column's value is already in `raw`, fill it in the
  migration (`UPDATE ... SET col = raw->>'field'`, as for `gear_id`) and set it in
  `activity_values`, rather than re-syncing from Strava.
- **Logging**: `structlog.get_logger(__name__)`, event names like `strava.sync_done`
  with key/value context.
- **Style**: ruff (line length 100) and strict mypy. Type everything in `app/`.
- **Versions**: `VERSION` is the source of truth, plain `MAJOR.MINOR.PATCH`. Change it only with
  `make bump part=patch|minor|major`, which also updates `pyproject.toml` and `uv.lock`.
  Merging a new `VERSION` to `master` publishes a release (`.github/workflows/release.yml`).

## Sensitive information

This repo is public, and so is its docs site (GitHub Pages). Treat everything
committed, and everything the site shows, as published: git keeps a secret in the history even
after a later commit removes it.

- Never commit secrets or personal data: `.env` and other env files with real values, API keys
  (`terminator-api-key`, `tk_...`), Strava tokens or client secrets, Fernet keys, passwords,
  database dumps, real users' emails, names, activities or locations, or anything from a real
  server's logs. Keep local-only files gitignored before they exist (as `.env`,
  `terminator-api-key` and `.claude/settings.local.json` are).
- Examples and samples are obviously fake: `example.com` addresses and hosts, documentation IPs
  (`192.0.2.x`, `198.51.100.x`, `203.0.113.x`) or private ones, placeholders like `<prefix>`,
  `change-me`, and keys made up for the sample, never pasted from a real one. Tests use made-up
  values too (`tests/conftest.py`).
- No machine-specific paths (a home folder) or private hostnames in code, docs or comments.
- The docs build reads nothing of this machine: `docs/_ext/terminator_docs.py` runs the
  generator with fixed settings in an empty folder (`generator_env`), so a local `.env` or shell
  can't reach the pages; `tests/test_docs.py` checks both. Generated pages show settings'
  defaults from the code, never a running server's values; keep it so.
- Secret scanning (gitleaks, `.gitleaks.toml`, which adds rules for this app's API keys and
  Fernet keys): the pre-commit hook scans staged changes; CI scans every commit (`make
  secrets-check`) and the built docs site (`make docs-secrets-check`), and the Pages workflow
  scans the site again before publishing. When the app gets a new kind of secret, add a rule
  for it to `.gitleaks.toml`, with a test in `tests/test_secret_rules.py` that it catches made-up
  ones however they end and wherever they sit (gitleaks' regexes are RE2: no lookahead, so a
  trailing `\b` misses a secret ending in `-`). gitleaks reads `git diff`, so the hook and
  `make secrets-check` turn git's colour off for it (colour codes make it pass silently).
- A finding that isn't a secret (a test key, a sample) goes in `.gitleaksignore` by fingerprint,
  with a comment saying why, only after checking it. Never weaken the rules to get a commit
  through.
- If a real secret is committed or pushed: stop, tell the user, and rotate it (a new
  `SECRET_KEY`, revoke the API key, a new Strava client secret); removing it from the history
  comes after, and isn't enough on its own.

## Docs

The site (https://jzucker2.github.io/terminator/) is built from `docs/` with Sphinx and MyST
Markdown, and published to GitHub Pages for each release (`.github/workflows/docs.yml`, started
by `release.yml`). README.md is a short start that links to it; documentation goes in the
pages, not the README.

- **The roadmap** (`docs/roadmap.md`) has two sections. **Planned** holds what's still to do, as
  `- [ ]` items under a `###` heading for their area (Apple Health, Notifications, ...), roughly
  in order of priority; loose ends of finished work go under "Smaller follow-ups", never as
  "still open" inside a done item. **Done** holds what shipped, as `- [x]` items naming the
  release they shipped in (`(0.39.0)`), newest release first. When a change finishes a planned
  item, move it to the top of Done with its release, in the same change; new ideas go into
  Planned under their area (a new area gets a heading). `tests/test_docs.py` checks the layout.
- Change the page about what you changed, in the same change: a feature's page
  (`docs/webhooks.md`, `docs/full-details.md`, ...), `docs/jobs.md` for jobs,
  `docs/metrics.md` for metrics. A new page goes in a toctree in `docs/index.md`.
- `docs/reference/` (API, settings, metrics, jobs and messages, commands, code) and `docs/_extra/`
  (openapi.json) are written from the code at build time by `docs/_ext/generate.py`, and
  gitignored: never edit them; change the code (its docstrings, the comments above `Settings`
  fields) or the generator. Every `Settings` field needs a comment above it in
  `app/core/config.py` (a field right below another, without its own, shares it); a one- or
  two-word comment line starts a section. `tests/test_docs.py` checks this.
- Command lines (`python -m app.cli`, `app.envgen`, `app.strava_webhook_cli`) build their
  argparse parser in a `parser()` function, which the Commands page is written from: give
  every subcommand and argument a `help`. A new command line goes in `COMMANDS` in
  `docs/_ext/generate.py` (a test fails until it does). The page reads each command's `make`
  targets from the Makefile (documented ones, `## help`): a target checks its required
  variables with `test -n "$(name)"`, which is how the page tells them from optional ones.
  Task pages (`docs/admin.md`, ...) show a command's server form
  (`docker compose exec api python -m ...`) beside its `make` one, and link to the page.
- Link to another page with its relative `.md` path (`[jobs](jobs.md#retries)`); link to a
  file in the repo with its GitHub URL (`https://github.com/jzucker2/terminator/blob/master/
  <path>`), which `tests/test_docs.py` checks exists. A relative link to a file under
  `docs/` that isn't a page (`[compose.yaml](compose.yaml)`) becomes a download on the site.
- `make docs` builds strict (`-W`): a broken link between pages, a missing anchor or a bad
  code block fails it, and CI runs it. `make docs-linkcheck` checks outside links (CI too).
  `make docs-secrets-check` scans the built site for secrets (CI, and before publishing).
- Previews of unreleased docs: `DOCS_PREVIEW=<branch> make docs` adds a banner (`docs/conf.py`).
  CI uploads one for every run (`docs-preview`), and the Docs workflow's `preview` input
  publishes a branch at `/preview/` beside the release (docs/development.md).

## Tests

docs/testing.md says how the tests run, how long they take, and what's been tried to change
that.

- Real Postgres with migrations applied (testcontainers, or `TEST_DATABASE_URL`). The database
  tests run in parallel (pytest-xdist, `DB_WORKERS` in the Makefile), each worker with a
  Postgres of its own (or a database of its own on `TEST_DATABASE_URL`'s server), since
  tables are truncated after each test.
- Tests that need no database (the Google Cloud script tests, name tidying) are marked
  `no_database`: they start no Postgres and run in a parallel run of their own
  (`make test-scripts`). Mark only tests that never touch the database.
- Redis is fakeredis with a synchronous RQ queue, so enqueued jobs run inline, and a job queued
  for later (`at=`) runs at once; check scheduling against a real RQ queue's
  `ScheduledJobRegistry` (as `tests/test_stretch.py` does).
- Never hit Strava. Monkeypatch `app.services.strava.new_client` with `FakeStrava`.

### Edge cases, bad input and two at once

Before calling a feature done, go through this list for everything it adds, and test each line
that applies. Much of it is from bugs that got past the tests and `make check` (#133 had seven).

- **Text**: empty, only spaces, only invisible characters; exactly at the length limit and one
  past it; a NUL (`\u0000`: Postgres refuses it, so unless validation does first it's a 500), in
  ids such as `client_id` too, not only names. Browsers send a line break as two characters
  (CRLF): normalize before checking a length.
- **Numbers, dates and lists**: zero, negative, the limit and one past it; an empty list, one
  too long, the same thing twice, the same thing in two lists that shouldn't share it; `null`
  against left out in a `PATCH`.
- **Lists of results**: none, exactly one page, the last page, a page or `offset` past the end
  (never "nothing matches" when something does), a filter with an unknown value.
- **Forms**: open the page, send its form back exactly as a browser would (parsed from the page,
  not built by hand in the test), and check that nothing changed. After an error, what was typed
  is still there. A one-line field drops line breaks, so text that may have them gets a
  `textarea`. What a form's values depend on (the user's units) may change while it's open: send
  it with the form. Fields matched up by place (a list each) are
  refused unless the lists are as long as each other, and one that's missing altogether (a page
  open since before an update) changes nothing, also after an error. What the page didn't have
  or couldn't change (something added since it was opened) stays as it is: the form says what it
  offered, and the service keeps the rest, read under the lock, never from before it.
- **Not there, or not theirs**: an id that never existed, one already deleted, another user's.
- **Two at once**: whatever reads and then writes (a limit, "is there one already?", an edit of
  part of a row) needs a lock (`locks.hold_user`) or a constraint, and a test with different
  requests at once, not only copies of one. Read the answer before the commit that lets the next
  one in. A delete can arrive between any two steps, the user's own account included (a row for
  a user who's gone is a `401`, `app/api/errors.py`, and so is `hold_user` finding them gone). Not everything waits for the user's row
  (Strava's deletions don't): read again after writing what those may have changed. A list and
  its count come from one statement.

Bad input is always a `4xx` that says what's wrong, never a `500` and never quietly stored as
something else. When review finds a kind of mistake this list doesn't have, add it here in the
same pull request, and look for the same mistake elsewhere in the app.

### Keeping tests fast and reliable

- **Nothing waits for real time.** No `sleep`, no waiting out a lease, a retry interval or a
  timeout: patch the timing (the constant, `app.core.time.now` through the `clock` fixture, the
  job's own expiry) so a test of a 30-second limit takes milliseconds. Calendar logic pins the
  day with `clock`.
- **Every test stands alone**, whatever runs before it and on whichever worker: no shared files
  (use `tmp_path`), fixed ports, global state left changed (use `monkeypatch`), or data another
  test made. A test that passes alone and fails in the suite (or the other way round) is a bug.
- **No flaky tests.** A test that sometimes fails is a bug in the test or the code: find out
  which and fix it, or raise it with the user if you can't. Never rerun until it passes, add a
  rerun plugin, loosen an assertion until it can't fail, or skip it to get a check through. A
  test of concurrency or a failure path must fail without the fix it proves (check that, by
  undoing the fix once).
- **Watch the time a change adds.** The numbers in docs/testing.md ("How long they take") are
  the budget. Before opening a pull request that adds slow tests (anything over a second or two,
  or many cases), compare `make test` (or `pytest --durations=20`) before and after. A pull
  request that makes the tests noticeably slower (10% or more, or a test over 5 seconds) needs
  a reason worth it, said in the pull request, and is raised with the user as a topic of
  discussion before it's merged: never let the suite grow slower silently. Prefer making the
  test cheaper (fewer cases that still prove the point, a patched timing, no database when none
  is needed: `no_database`).
- **Changing how tests run** (parallelism, workers, CI jobs, caching, plugins, fixtures that
  set up the database) is an experiment: measure before and after, and add an entry to
  docs/testing.md's "What we've tried" with the numbers and whether it was kept, including
  attempts that didn't help, so nobody tries them again blind. Update its "How long they take"
  table when the numbers move, and add to "What we've learned" when a bug in a test teaches
  something.

## Adding a new data source

Mirror Strava: `models/<source>.py`, `services/<source>.py`, `api/routes/<source>.py`,
jobs in `worker/jobs.py`, a migration, and tests with a fake client.

Each source keeps its own tables, named after it (`strava_accounts`, `strava_activities`,
`strava_gear`, `apple_health_measurements`, `apple_health_daily`). There's no shared activities table. Apple Health
has no web API, so it has no account, sync jobs or fake client: the phone sends samples, and
measurements have their own endpoints under `/apple-health`. `/activities`, `/count`
and `/totals` (in `services/activities.py`) currently read only `strava_activities`, so a new
source must decide how it joins them: combine the tables in those queries, or add its own
endpoints under `/<source>`.
