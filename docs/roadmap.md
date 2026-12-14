# Roadmap

What's planned, then what's done. **Planned** is grouped by area, each roughly in order of
priority; **Done** is newest release first, each with the release it shipped in.

## Planned

### Apple Health

- [ ] **Apple Health from the phone app**: once the iOS app exists, it reads HealthKit with an
  anchored query and sends new samples and deletions with its login, in the background.
- [ ] **Configurable "Today" and "This week" for daily totals**: today they're fixed (Today
  is the phone's day, This week the server's week; see
  [Today and this week](apple-health.md#today-and-this-week)). A preference could pick the
  phone's weeks instead, or a time zone of the user's own for every calendar question (Home's
  weeks, Totals, daily totals). It needs the choice on Settings and in the preferences API,
  `apple_health.StepDays` to follow it, the note under each card to say which is in use, and
  tests for each choice (the parity test, extended). A time zone of the user's own would also
  fix a phone behind the server (the Americas, with the server on UTC), whose evening "Today"
  is the server's day, one the phone hasn't started, since the server can't tell it's behind.
- [ ] **Apple Health workouts** beside Strava's: their own `apple_health_workouts` table, and a
  decision on how `/activities`, `/count` and `/totals` combine sources (see AGENTS.md).

### Activities and workouts

- [ ] **Activity breakdowns**: laps, splits (per km and per mile) and best efforts, from an
  activity's full details. They're stored in `raw` today ("Get full details from Strava") but
  not shown or queryable. Likely tables of their own (`strava_activity_laps`,
  `strava_activity_splits`, `strava_activity_best_efforts`), keyed to the activity and
  replaced whole whenever full details are stored, filled from `raw` in the migration; then
  tables on the activity page, and best efforts across activities (fastest 5k this year).
  Segment efforts could follow the same way.
- [ ] **Exercises, poses and routines** (a project's worth of work, best split into steps):
  - **An exercise library**: start from an open data set rather than writing our own, such as
    [free-exercise-db](https://github.com/yuhonas/free-exercise-db) (an `exercises.json` of
    800-odd exercises, with muscles, equipment, instructions and images); check its licence,
    and the images', before bundling or serving them. Users can add their own and edit
    copies.
  - **Yoga poses** the same way: a library of poses (names, including Sanskrit ones, images,
    cues), customizable per user, with their own images. An open data set with images whose
    licence allows serving them is the first thing to find; user-uploaded images need storage
    (the database or a volume, and Google Cloud's equivalent) and size limits.
  - **Logging what was done**, attached to an activity (a Strava `WeightTraining` or `Yoga`
    one, say) or on its own: for lifts, sets with reps and weight (stored in kg, shown in the
    user's units); for yoga, the poses held and for how long. Then totals and progress over
    time (volume per exercise or muscle, best lifts).
  - **Routines**: preset sequences of exercises or poses (a sun salutation, a push day), from
    a few defaults and the user's own, picked when logging; perhaps tied to name presets, so
    a preset in the rotation brings its routine.
  - New tables of our own (not Strava's), so syncs never touch them; anything attached to a
    Strava activity follows the rules for data derived from it (deleted on unlink).

### Notifications

- [ ] **The iOS app's notifications**: register for them, send the device token, and build the
  actions in a notification content extension, as
  [Push notifications](push-notifications.md#for-the-phone-app) describes.
- [ ] **More notifications**: a sync finishing, an injury check-in reminder.
- [ ] **Web push**: notifications from the service worker (the Push API, with VAPID keys), for
  the same events as the phone app's. iOS allows it only for an app added to the home screen.

### Accounts

- [ ] **Email (SMTP)**: the app sends no email today, so a forgotten password needs someone
  with server access (`set-password`). With SMTP settings (host, port, TLS, user, a password
  as a secret, a From address), off until configured, it could send password-reset links
  (single-use, short-lived), verify addresses at sign-up, and send invites; perhaps
  notifications later. Sending belongs in jobs, with metrics for sent and failed mail, and
  the Google Cloud scripts would need the SMTP password as a secret.
- [ ] **Profile pictures**: let people replace the initials on their avatar with a picture of
  their own. Where it's kept matters: in Postgres (a small `bytea` per user, which every
  deployment already has, Cloud Run included, where the container's disk doesn't last) rather
  than a disk volume or a bucket, which would be a new thing to run and back up. An upload
  can't be trusted, so it needs checking and re-encoding (a new dependency such as Pillow),
  resizing to a small square, a size limit, a route that serves it only to its user (with
  the CSP's `img-src 'self'`), deleting it with the account, and a line on the privacy page.

### Running a server

- [ ] **A development deployment on Google Cloud**, beside production, to try unreleased
  changes on the real platform before a release. What it needs, and what to decide:
  - **Where.** Its own project is the cleanest (separate billing, IAM and quotas, and
    `teardown.sh` can't touch production). The same project works too: every resource the
    scripts make is named from `--name` (`--name terminator-dev`: its service, worker pool,
    jobs, Cloud SQL instance, Redis, secrets, service account and registry), but
    `scripts/gcp/local.env` holds one project, region and name, so a second deployment wants
    a second file (a `--env-file` option) or arguments every time.
  - **Which image.** `deploy.sh` takes only releases (`--version 0.39.0`). A development
    deployment wants master (`latest`, or `sha-<short>`, which the Docker workflow already
    pushes) or a branch, which CI builds but doesn't push today: a `--tag` option, and
    maybe pushing images for branches on request.
  - **Its address.** By default it gets its own `run.app` address, which is simplest: cookies
    are per host (they have no `Domain`), so a login there never mixes with production's.
    A custom domain (`dev.example.com`) works the same way. A sub-path of production's host
    (`example.com/dev/`) needs [serving under a sub-path](#running-a-server) first, and its cookies would
    then need their own names or `Path` (`terminator_session` on the same host collides).
  - **Strava.** A Strava API application has one "Authorization Callback Domain" and one
    webhook subscription, so a deployment at another host needs its own application (its
    own client id and secret, and its own rate limits, which keeps development from spending
    production's shared quota). A new application is limited to one athlete until Strava
    reviews it, which is plenty for development. Without its own application, the webhook
    stays off there (`strava-webhook.sh` would move production's subscription).
  - **Data.** Its own database and Redis, never a copy of production's: production holds
    real people's Strava data, health data and tokens, which a development server mustn't.
    Test with your own account, or made-up data (a seed command could help).
  - **Secrets.** Its own `SECRET_KEY` and `TOKEN_ENCRYPTION_KEY` (`setup.sh` makes them), so
    a token from one is worthless on the other.
  - **Push notifications.** The same APNs key works for both (APNs picks the sandbox per
    device, `push_sandbox`), and development builds of the app register sandbox devices
    there; `APNS_TOPIC` changes only if the development app has its own bundle id.
  - **Automatic work and third parties.** Leave the expensive switches off
    (`STRAVA_NIGHTLY_SYNCS`, the overnight details trickle, `STRAVA_FORGET_UNLISTED`), and
    use its own AirNow key if any (a key's quota is shared by everything using it).
  - **Who can see it.** Sign-ups invite-only (`deploy.sh` starts it so) or closed, and the
    app could say it's a development server: a banner and `X-Robots-Tag: noindex` when
    `ENVIRONMENT` says so (it has no such value today: `local`, `test` or `production`).
  - **Cost.** Cloud SQL and Memorystore bill all the time, used or not, unlike Cloud Run at
    0 instances: `teardown.sh --keep-database` between uses, or smaller tiers.
  - **Metrics.** A Prometheus scrape job of its own, so its alerts stay apart (the Grafana
    dashboard already picks `job`).
- [ ] **Serving under a sub-path** (`example.com/terminator/` rather than a hostname of its
  own). Today every link, redirect and form in the GUI is an absolute path (about 230 of
  them), as are the service worker's scope, the manifest and the cookies' path. It would need
  a `ROOT_PATH` setting, every one of those built from it (`url_for`, or a prefix in
  templates and redirects), and tests that the GUI works under a prefix.

### Smaller follow-ups

Loose ends of features that are done.

- [ ] **AirNow's history for older activities**: AirNow's daily historical endpoint could
  look up air quality past `FOLLOWUP_MAX_AGE_DAYS` (if it survived the 2026 change; check with
  a real key), which would need an age limit of its own (see
  [Looking up missing](follow-ups.md#looking-up-missing-weather-and-air-quality)).
- [ ] **Strava's real quota for full details**: read what's really left of Strava's quota
  (`X-ReadRateLimit-Usage`) rather than trusting our own count, and keep some of each day's
  start times for people's own backfills (see [Full details](full-details.md)).
- [ ] **Testing a real Redis restart**: the failure-mode tests use fakeredis; a test against
  a real Redis that restarts (with and without its persistence) would check what
  [How jobs run](jobs.md#how-jobs-run-and-what-happens-when-something-fails) says.

## Done

- [x] **Gear jobs** (0.39.0): one bike or pair of shoes fetched from Strava in a job of its
  own (one call, one at a time, pausing with details jobs on a rate limit), after a Strava
  webhook event, after an edit moves an activity to other gear (both pairs), and from "Refresh
  gear" on Integrations, "Refresh from Strava" on the Gear pages, or `POST /gear/refresh`;
  counted in `terminator_gear_fetches_total`. See [Jobs](jobs.md).
- [x] **Resetting a password on Google Cloud** (0.39.0): `scripts/gcp/set-password.sh`, like
  `superuser.sh`, the password passing through a temporary secret (see
  [Forgotten passwords](admin.md#forgotten-passwords)).
- [x] **Steps on Home** (0.39.0): today's and the week's steps, the daily average and each
  day's (with the step goal) beside the week's activities, on weeks with any, unless the user
  turns it off (Integrations, or `show_steps_on_home`). Home and Measurements count "Today"
  as the phone's day and "This week" as the server's week, the same way, and say so on the
  card (apple-health.md, "Today and this week").
- [x] **Apple Health daily totals** (0.38.0): steps, running steps (from the phone's running
  workouts) and walking steps (worked out: steps less running steps), walking and running
  distance, flights climbed and active energy, one value per kind and day as Health counts it,
  in `apple_health_daily`; a chart and list on Measurements, with a daily step goal. See
  [Daily totals](apple-health.md#daily-totals).
- [x] **Push notifications** (0.37.0, the server side): new runs, workouts and yoga notify the
  [phone app devices](accounts.md#phone-app-devices) of users who turn them on, through APNs,
  with what to offer as actions (shoes, presets, a new name), always or only when something's
  missing. See [Push notifications](push-notifications.md).
- [x] **Apple Health body measurements** (0.36.0): weight, waist, body fat, lean body mass, BMI
  and height, sent from the iPhone (`POST /apple-health/samples`, with a login or a user's own
  `apple_health` key from Integrations) or added by hand, on the Measurements page with a chart
  per kind. Kinds live in one registry (`app/models/apple_health.py` `KINDS`), so adding one
  needs no migration. See [Apple Health](apple-health.md).
- [x] **The rest of Strava's API Policy** (0.35.0):
  - Activities deleted on Strava go within 48 hours (section 6.3), and a revoke from Strava's
    side within 30 days (7.4), without the webhook too, once a server turns on three settings
    (all off by default, since each deletes data or costs Strava quota on its own): what syncs
    no longer find is checked with Strava and deleted if it's gone (`STRAVA_FORGET_UNLISTED`), a
    sync refused by Strava checks for a revoke (`STRAVA_UNLINK_IF_REVOKED`), and a full sync of
    every account runs each night (`STRAVA_NIGHTLY_SYNCS`). See
    [Without the webhook](strava-webhook.md#without-the-webhook).
  - Garmin's attribution (4.4), as Garmin's API brand guidelines ask: "Garmin [device model]"
    under an activity's title and name in lists, on totals built from Garmin devices' data, and
    in the API and outbound webhooks. See [Garmin attribution](web-gui.md#garmin-attribution).
    Activities without full details don't know their device, so they show none
    until a backfill or the nightly trickle fetches them.
- [x] **A clearer top bar** (0.34.0): the bar keeps the everyday pages (Home, Activities,
  Totals, Gear, Rotation, Injuries); Integrations, Settings, Admin and Log out moved into a
  menu behind a round avatar with your initials at the top right. Account became
  **Integrations**, with Strava as its first section. See [Web GUI](web-gui.md#the-top-bar).
- [x] **Pausing workouts in the rotation** (0.33.0): a Paused switch beside each workout on the
  Rotation page (`paused` in `PUT /rotation/rules`) leaves it out of the
  [workout rotation](api.md#workout-rotation) for a while without taking it out of its day or
  changing its totals; a day with every workout paused is skipped. Kept with the rotation
  (`users.workout_rotation`), so no migration.
- [x] **Injuries, with check-ins** (0.33.0): what, where, when it started and was over, with
  dated check-ins (pain, how it feels, a note) and its course beside that day's activities
  ([Injuries](injuries.md)). Only for its user, deleted with the account, never sent on;
  a current injury's page suggests pausing workouts in the rotation.
- [x] **Scanning the image for vulnerabilities** (0.30.0): `make image-scan` (Trivy, from its
  image pinned by digest) in CI on every change, and weekly on the latest release's image
  (`.github/workflows/image-scan.yml`), failing on fixable high and critical vulnerabilities.
  The first scan found nine in Debian's packages and five in the copies of packages vendored
  inside the base image's `pip`: the Dockerfile now installs Debian's security fixes and
  removes `pip`. See [Development and releases](development.md#ci--images).
- [x] **Deleting an account and its data** (0.29.0): Settings › Delete account,
  `DELETE /users/me` and `delete-user` on the server delete a user and everything of theirs,
  after revoking our access at Strava; unlinking Strava, or a revoke from Strava's side (via the
  webhook), now deletes everything synced from it, as Strava's API Policy requires. See
  [Deleting an account](accounts.md#deleting-an-account), and
  [Deleting a superuser](accounts.md#deleting-a-superuser) for what more goes with one.
- [x] **Strava's brand guidelines** (0.29.0): Strava's own "Connect with Strava" button on the
  Integrations page (Account until 0.34.0), "Powered by Strava" in every page's footer (black, or white in dark mode), and
  "View on Strava" links in Strava's orange (`#FC5200`), as
  [the guidelines](https://developers.strava.com/guidelines/) ask.
- [x] **A privacy policy** (0.29.0): `/privacy` on every server, public and linked from the
  footer and sign-up, written from what the app keeps and sends, with `PRIVACY_CONTACT` for how
  users reach whoever runs it. See [Privacy](privacy.md).
- [x] **Resetting a forgotten password** (0.28.0): the app sends no email, so there's no reset
  link; someone who runs the server sets a new one with `set-password`, which ends all the
  user's logins and removes their phone app devices (see
  [Forgotten passwords](admin.md#forgotten-passwords)). On Google Cloud,
  `scripts/gcp/set-password.sh` since 0.39.0.
- [x] **`setup.sh` reads secrets strictly** (0.27.0): `secret_differs` (scripts/gcp/setup.sh)
  used to count any failure to read a secret as "different", so a passing error (a network
  blip) wrote an identical new version and restarted the API and worker for nothing. Like
  `restart_pending`, only "not found" and a disabled or destroyed latest version count now,
  and anything else stops with gcloud's message. The scripts' `exists` (`lib.sh`) is strict
  the same way: it took any error for "missing", so a passing error could make
  `TOKEN_ENCRYPTION_KEY` (losing every stored Strava token), `SECRET_KEY` or the database
  password again, or have `deploy.sh` treat the service as new and reset `SIGNUPS`. Those
  messages are matched as gcloud words them (`NOT_FOUND`, "not found", "Cannot find", "does
  not exist", `HTTPError 404`, Cloud SQL's "There was no instance found", `is in DISABLED
  state`), checked against gcloud's own source; a first real setup and deploy (0.31.0) got
  through them. If one is ever worded otherwise, the script stops showing it, having changed
  nothing.
- [x] **A reference page for the commands** (0.26.0): [Commands](reference/commands.md),
  written at each build from each command's own parser (`app.cli`, `app.envgen`,
  `app.strava_webhook_cli`), with how to run it on a server and its `make` target (read from
  the Makefile); tests check every subcommand, option and target is on it. Task pages link to
  it, and [Superusers and API keys](admin.md) shows each command's server form beside its
  `make` one.
- [x] **Strava webhook in production** (0.25.0): its address ends in a secret token, so only
  Strava can send events (they aren't signed, and each costs a read from the shared Strava
  quota), hidden in the app's logs; steps for the compose stack behind a reverse proxy, and
  `scripts/gcp/strava-webhook.sh` for Google Cloud (subscribes, keeps an API instance
  running, unsubscribes on teardown). See [Strava webhook](strava-webhook.md).
- [x] **Hosting on Google Cloud, with a guide and deploy scripts** (0.24.0):
  [the guide](deploy/google-cloud.md) and `scripts/gcp/` (set up, deploy, first superuser,
  settings, tear down) for managed services: the API on Cloud Run, the worker on a Cloud Run
  worker pool, migrations as a Cloud Run job, Cloud SQL, Memorystore with AUTH and TLS, Secret
  Manager, the image through Artifact Registry. The only app change: JSON logs carry a
  `severity` for Cloud Logging. A VM needs no scripts of its own: the compose stack and a
  reverse proxy cover it, as on any server. First run against a real project for 0.31.0, which
  found that worker pools can't mount secrets as files (the Redis CA now goes in `REDIS_URL`).
  Since 0.32.0, `settings.sh --secret` adds secret settings such as `AIRNOW_API_KEY`.
- [x] **Running behind a reverse proxy, properly documented** (0.23.0): [its own
  page](deploy/reverse-proxy.md), with a compose file each for Caddy, nginx with certbot, and
  Nginx Proxy Manager (HTTPS, forwarded headers trusted from the proxy's network only,
  `SECURE_COOKIES`, a 1 MB request limit, `/metrics` kept private, the API's port no longer
  published), each tested with the stack. The app needed nothing for it.
- [x] **A docs site, on GitHub Pages** (0.22.0): this site, built with
  [Sphinx](https://www.sphinx-doc.org) and [MyST](https://myst-parser.readthedocs.io) Markdown
  (Furo theme), and published for each release (see
  [Development and releases](development.md#ci--images)). Chosen over MkDocs with Material, the
  other Python option, because MkDocs 1.x is no longer maintained, MkDocs 2.0 drops plugins,
  and Material is in maintenance mode; and over Docusaurus, to keep one Python toolchain. The
  reference pages (API from the OpenAPI schema, settings from the comments in `Settings`,
  metrics, job kinds, limits and messages, and the code from its docstrings) are written from
  the code at each build, so they can't drift, and CI fails on a broken link. Versioned docs
  (one site per release) could follow if older releases need them.
- [x] **Strava response metrics** (0.21.0): every answer from Strava counted by status,
  endpoint and caller, from the API and the worker (`terminator_strava_responses_total`), 429s
  on their own (`terminator_strava_rate_limited_total`), and Strava's rate-limit headers as
  gauges (`terminator_strava_rate_limit`, `terminator_strava_rate_limit_used`), with alerts on
  both. See [Metrics](metrics.md).
- [x] **Tidy up the metrics, alerts and dashboards** (0.21.0): a Grafana dashboard
  ([docs/prometheus/grafana-dashboard.json](prometheus/grafana-dashboard.json)),
  `promtool test rules` tests that fire, and keep quiet, every alert, and more distinct
  metrics: `terminator_followups_total` split by what each follow-up does, and gauges whose
  states overlapped (superusers among active users, activities missing details among stored
  ones) split so every `state` label sums to something meaningful (see "Renamed in 0.21.0" in
  [Metrics](metrics.md)). Alerts reviewed: `TerminatorDetailsRateLimited` became
  `TerminatorStravaRateLimited` (any caller), `TerminatorFollowupsFailing` one alert per
  follow-up (webhook deliveries alert only on our own errors, not receivers'), and two Strava
  alerts were added. No metric measures a time or size, so none needed a unit; the details
  gauges stay a number beside its own limit (`terminator_details_slots_used` and
  `terminator_details_slots_per_day`), as Prometheus recommends.
- [x] **Worker metrics** (0.20.0): follow-up results, syncs, Strava webhook events, new
  activities, details jobs queued and refused by backfills and the trickle, the trickle's
  start, where details jobs stand (paused, the day's start times, tonight's trickle), paused
  webhooks, and activities stored and still missing full details, served by `/metrics`. See
  [Metrics](metrics.md).
- [x] **An automatic full details trickle** (0.19.0): Admin › Full details overnight, see
  [Full details](full-details.md).
- [x] **Details versions** (0.19.0): `details_version` and `DETAILS_VERSION`, so a release that
  takes more from full details gets them fetched again by backfills and the trickle, see
  [Full details](full-details.md).
- [x] **Full details as jobs, for new activities and as a backfill** (0.18.0): see
  [Full details](full-details.md). The plan it followed:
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
- [x] **Outbound webhooks for new activities** (0.17.0): see
  [Outbound webhooks](webhooks.md).
- [x] **Interrupted jobs** (0.16.0): syncs and webhook events retry, the worker notices a
  dead job within minutes, full syncs resume, and the worker gets 60 seconds to stop (see
  [How jobs run](jobs.md#how-jobs-run-and-what-happens-when-something-fails)).
- [x] **Look up missing weather and air quality, without Strava** (0.16.0): see
  [Looking up missing](follow-ups.md#looking-up-missing-weather-and-air-quality).
- [x] **Job queue overhaul** (0.16.0): stayed on RQ with a layer of our own (see
  [Why RQ](jobs.md#why-rq)): the Admin › Jobs page, retrying failed jobs through the one-per-user
  claims, a stuck-jobs check, the `terminator_jobs` metric and failure-mode tests.
- [x] **Totals by preset** (0.14.0): the Totals page and `GET /activities/totals` split by name
  preset as well as by sport, and a `preset` filter on the activity endpoints. See
  [Totals](api.md#totals). Activities that aren't a preset are left out of preset totals.
- [x] **Icons by type** (0.13.0): our own line icons (`app/web/static/icons.svg`) beside each
  activity's sport type and each gear's kind, in the activity lists, the activity page, the
  home page's sport cards, the Totals legend, the rotation cards and the Gear pages. Sport
  types without their own icon get a generic one. The default name presets have icons too
  (beside activities renamed with one or named like one, in the rename dialog and the
  rotation); presets you add don't.
- [x] **Installable app (PWA)** (0.12.0): a manifest with Android (maskable) and iOS icons, and
  a service worker that shows an offline page and caches scripts and styles. See
  [Installing it as an app](web-gui.md#installing-it-as-an-app).
- [x] **Local gear fields** (0.11.0): `is_active`, `is_running` and a local default on
  `strava_gear`, set in the GUI (one at a time or several at once) or with `PATCH /gear`;
  filters on the Gear page and `GET /gear`; `GET /gear/default`; the edit dialog lists only
  active gear, defaults first; every bike and pair of shoes from the athlete profile, and
  Strava's `retired` flag if it sends one. The Gear page's columns are customizable too.
- [x] **Totals split by sport** (0.10.0): with all sports shown, the Totals page stacks each bar by
  sport, with a legend and the same numbers as a table.
- [x] **Activity list columns** (0.10.0): pick which columns the activity lists show, and their
  order ("Columns" on the Activities page, or `activity_columns` in
  `PATCH /users/me/preferences`), starting from date, sport, distance, time, pace and elevation.
