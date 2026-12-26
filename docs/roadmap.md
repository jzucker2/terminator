# Roadmap

What's planned, then what's done. **Planned** is grouped by area, each roughly in order of
priority; **Done** is newest release first, each with the release it shipped in.

## Planned

### Backups and security

First, before new features: workouts, routines, injuries and check-ins are typed in by hand and
exist nowhere else, unlike what can be synced from Strava again.

- [ ] **Backups that are known to restore**: today the [deploy guide](deploy/index.md#6-backups)
  has one `pg_dump` command to run by hand and no steps to restore it, and no test restores
  anything. It would take:
  - **Docker**: a command to back up and one to restore (`make` targets, with their server
    forms), a way to run the backup on a schedule and drop old ones, and a guide to restoring
    onto a new server, with the `.env` that goes with it (`TOKEN_ENCRYPTION_KEY`).
  - **Google Cloud**: `setup.sh` makes daily backups, kept for 7 days, so up to a day can be
    lost, and they go when the instance does. Point-in-time recovery, and a copy outside the
    instance (an export to a bucket), both opt-in since each costs storage, for servers already
    set up too.
  - **A test in CI** that backs up a database with data in it, restores it into an empty one,
    migrates it and checks that everything is there and the stored tokens can still be read.
  - **Knowing when they stop**: when the last backup finished, as a metric with an alert, at
    least for backups the app's own tools make.
  - **What a restore brings back**, to work out and document: accounts and data deleted since
    the backup, and phones whose place in [`GET /changes`](changes.md) is later than the
    restored data.
  - **A practice restore** of a real server's backup into a separate database, once the guide is
    written, following only the guide.
- [ ] **Downloading your data**: a user's own export of everything they've entered (workouts,
  exercises, routines, injuries and check-ins, measurements added by hand, presets and the
  rotation), and what's stored from Strava and Apple Health if its terms and size allow. From
  Settings and the API, in a documented format (JSON, perhaps CSV beside it), only for its user,
  with no secrets in it, and a line on the privacy page.
- [ ] **Changing `TOKEN_ENCRYPTION_KEY`**: a new key today makes the stored Strava tokens and
  the webhooks' signing secrets unreadable, so everyone has to link Strava again and webhooks
  have to be added again. Let the server read with an old key while it writes with the new one
  (`cryptography`'s `MultiFernet` does this), with a command that encrypts what's stored again,
  steps for both kinds of deployment, and a way to tell when the old key can go.
- [ ] **GitHub's own security checks**: settings on the repositories, not code. Turn on secret
  scanning and push protection here (on already for the app's; gitleaks runs either way),
  Dependabot alerts on both (here it already opens weekly updates), and private vulnerability
  reporting on the app's (on already here).

### The iOS app

Work in [terminator-iOS](https://github.com/jzucker2/terminator-iOS), for the server's side to be
used fully ([The iOS app](ios-app.md)).

- [ ] **Home that leads to details**: a tap on the last 8 weeks' chart opens a view with further
  breakdowns (each week's count, distance, time and elevation, by sport, and its activities), and
  one on a sport's row, the week's total or today's steps opens what's behind it. The app's work
  alone: its cache has the 8 weeks, and `GET /activities/totals` goes further back
  ([terminator-iOS#96](https://github.com/jzucker2/terminator-iOS/issues/96)).
- [ ] **Health by day, with details and filters**: a list of days, each with every measurement and
  daily total from that day, beside today's list by type; a page for a measurement with its
  history, its goal (set from there too) and related ones (weight and body fat from the same
  weigh-in); and filters by kind, source and date. The app's work alone, from what it already
  syncs ([terminator-iOS#96](https://github.com/jzucker2/terminator-iOS/issues/96)).
  The web app's version, and targets for goals, are under [Apple Health](#apple-health).
- [ ] **The Home tab's "needs doing" beyond its cache**: `missing=` on `GET /activities`
  (0.50.0) for activities older than the app keeps. Home's "nothing today yet" already says why
  from `GET /home`'s `strava` (the app's 0.11.0).
- [ ] **Gear by sport from the server**: the quick menu's gear (its 0.45.0) read from each gear
  kind's `sport_types` in `GET /labels` (0.90.0) instead of its own table, which a test then
  checks against the server's
  ([terminator-iOS#81](https://github.com/jzucker2/terminator-iOS/issues/81)).

### For the iOS app

Server work that features on the app's roadmap wait for.

- [ ] **Universal links, to revisit**: the page's own address opening the app, without
  Safari asking, beside the `terminator://open` links (0.75.0), which stay as they are. Needs
  `/.well-known/apple-app-site-association` served here (settings for the app's team and bundle
  id), every reverse proxy setup letting it through, public HTTPS (Apple fetches it), and the
  server's domain in the app's associated domains, fixed when it's built: so only for a server
  built into the app, never one on a home network. Left for later for that reason
  ([Why a custom scheme](ios-app.md#why-a-custom-scheme-not-universal-links)).
- [ ] **The app's telemetry, if through the server**: the app plans opt-in OpenTelemetry (logs,
  metrics, traces; no health values, names, tokens or locations) and needs somewhere to send it.
  Either a `POST /client-telemetry` here that checks the login, rate-limits and forwards to an
  OpenTelemetry Collector, or a collector behind an authenticating proxy, with nothing here.
  To decide with the app; never a secret built into it. The app's MetricKit figures are a case
  for it too: iOS's daily report (launch time, hangs, peak memory, crashes, terminations,
  foreground time) goes only into bug reports today. Kept here, they'd be a `POST` of a day's
  figures per device and app version, exported on `/metrics` beside the server's own
  ([#120](https://github.com/jzucker2/terminator/issues/120)).

### Apple Health

- [ ] **Targets for measurement goals, with a date**: a goal today is only a direction (`lose`,
  `gain` or `keep`). Add a number to reach and, optionally, a day to reach it by, with how far
  there is to go and whether you're on pace. The server first, then the app (an issue there, with
  the release):
  - **Server**: a target per kind, stored in SI and checked against the kind's range, with its
    day, and the value and day it started from (pace needs them). In `GET /users/me` and
    `PATCH /users/me/preferences` as new fields: `measurement_goals` keeps its shape, which the
    app decodes. Set in Settings and shown on Measurements, in the user's units, with the target
    on the chart.
  - **App**: set one from a measurement's page or Settings, offline too, and show the same
    progress from its cache.
  - **To decide**: how pace is worked out (a straight line from the start to the target is the
    simplest) and how far off it still counts as on pace; which value it judges, since daily
    weigh-ins wobble; what a target means for `keep`; and what shows once it's reached or its day
    has passed. The rule goes in a cases file both sides test against, as
    `tests/measurement_change_cases.json` is.
- [ ] **Measurements by day on the web app**, after the phone app has it (above, under "The iOS
  app"): the Measurements page grouped by day as well as by kind, a page for a measurement (its
  history, goal and related ones), and filters by kind, source and date. Which measurements belong
  to one weigh-in (the same source, a few minutes apart) then becomes a rule both sides share,
  written down as cases, starting from what the app settled on.
- [ ] **Apple Health workouts** beside Strava's: their own `apple_health_workouts` table, and a
  decision on how `/activities`, `/count` and `/totals` combine sources (see AGENTS.md).

### Activities and workouts

The library (0.91.0, [Exercises and yoga poses](exercises.md)), logging what was done (0.92.0,
[Workouts](workouts.md)), its totals (0.93.0), [routines](routines.md) (0.94.0) and syncing them to the phone app (0.96.0) are
done. Next:

- [ ] **Pictures of exercises and poses**: users' own first. Uploads need storage (the database
  or a volume, and Google Cloud's equivalent), size limits (the reverse proxies allow 1 MB a
  request), checking and re-encoding (photos carry where they were taken), as for a profile
  picture. Built-in ones need a source that's free to use: free-exercise-db's were collected
  from the web, so not those; Open Yoga Poses' 3D poses could be rendered (CC BY-SA 4.0).
- [ ] **Instructions for the built-in exercises**: free-exercise-db's are copied from a
  commercial site, so they were left out. [wger](https://github.com/wger-project/wger)'s are under
  Creative Commons licences, said entry by entry: check each, keep each one's credit, and match
  them by name. Or write our own for the most used ones.

### Weather and air quality

- [ ] **Apple's WeatherKit as a third weather source**: each source's answer is stored and
  shown beside the others (one row per activity and source, since 0.84.0), so WeatherKit
  would be one more `provider` (`weatherkit`), with its own job, switch and user checkbox, as
  Open-Meteo has. Looked into in December 2026; what we found:
  - **API**: `GET https://weatherkit.apple.com/api/v1/weather/{language}/{latitude}/{longitude}`
    with `dataSets` (`currentWeather`, `forecastHourly`, ...), `hourlyStart` and `hourlyEnd`
    (past hours work: that's how history is asked for), `currentAsOf`, `timezone`, and
    `countryCode` (needed only for alerts). Each answer holds at most about 10 days (240
    hours). [REST reference](https://developer.apple.com/documentation/weatherkitrestapi).
  - **How far back**: Apple's documentation says from 1 August 2021; a
    [forum answer](https://developer.apple.com/forums/thread/708727) says 1 August 2022.
    Check with a real key before promising either.
  - **No air quality**: it isn't one of the REST API's data sets (developers have
    [asked](https://developer.apple.com/forums/thread/795642)); weather only.
  - **Key**: a Services ID and a key with WeatherKit enabled, under Certificates, Identifiers &
    Profiles, in the same Apple Developer account (and team id) as the APNs key. Requests carry
    a JWT (ES256, header `kid` and `id` = `<team id>.<services id>`, claims `iss`, `iat`, `exp`,
    `sub`), sent as `Authorization: Bearer`, so the key stays out of URLs. We already sign
    APNs' provider tokens this way (`services/apns.py`): reuse that, and keep the token in
    Redis like APNs' (one shared by every process). The `.p8` goes in Secret Manager on Google
    Cloud, as the APNs key does (`settings.sh`).
  - **Cost**: 500,000 calls a month included with the developer membership; then US$49.99 a
    month for 1 million, up to US$9,999.99 for 200 million
    ([pricing](https://developer.apple.com/weatherkit/get-started/)). Unused calls don't roll
    over. A history setting would need a monthly limit of its own, off by default, as for
    `AIRNOW_HISTORY` and `OPEN_METEO_HISTORY`.
  - **Attribution**: the Apple Weather trademark ("Weather") and a link to
    [Apple's data sources](https://developer.apple.com/weatherkit/data-source-attribution/)
    wherever its weather is shown, websites included, and a notice when values are changed
    (converted units may count); probably in the API and webhooks too. Read Apple's terms on
    storing results before keeping them (we store each lookup).
  - **Client**: [python-weatherkit](https://github.com/tjhorner/python-weatherkit) (MIT, 5
    stars, last change April 2026, made for Home Assistant) is async (aiohttp, with PyJWT and
    its own retries) and our jobs are sync httpx, the same mismatch that ruled out pyairnow.
    Its client is about 150 lines; write our own with httpx (as `services/open_meteo.py` is),
    using its code as the reference for the fields. It does pass `hourlyStart`/`hourlyEnd`.
  - **Fields** to map (from the REST reference, to check against a real answer):
    `temperature`, `temperatureApparent`, `humidity` (0 to 1), `dewPoint`, `windSpeed` and
    `windGust` (km/h), `windDirection`, `conditionCode`, `precipitationIntensity`, `cloudCover`.

- [ ] **Other air quality providers**: AirNow covers only the US (and some border areas), and
  Open-Meteo's is modelled (CAMS, about 45 km apart outside Europe), so readings from monitors
  elsewhere would be worth having. Candidates (compared on coverage, how far back, cost and
  limits, terms, and whether their AQI is on the EPA scale or needs its own colours and words):
  - [OpenAQ](https://openaq.org/) (open data from monitoring stations worldwide, a free key;
    check coverage and its terms).
  - Commercial ones, such as Google's Air Quality API (30 days of hourly history) or IQAir
    (paid, with their own terms on storing results).

  Each would be one more `provider` beside AirNow and Open-Meteo, under the same three
  switches (configured, not turned off by a superuser, the user's choice) and a checkbox of its
  own (it gets activities' start locations: the privacy page names it), with its settings in
  both env examples, a fake client in the tests and metrics; reaching back for older
  activities is big automatic work (ask first, off by default).

### Notifications

- [ ] **When the activity was, in its notifications**: two in a row can look the same ("Morning
  Run", "Which shoes did you wear?"). The body will start with the activity's start: "Today
  7:12 AM · Which shoes did you wear?", in the user's time zone and `time_format`.
  - **Server**: every notification about an activity (a run's shoes, name and stretch reminder, a
    workout's preset, yoga), samples and ones sent again included. An activity from another day
    says which ("Sat 7:12 AM"), with the date once a weekday isn't enough (one of any age can be
    sent again), and one without a start time keeps the words it has now. The start time then
    goes through Apple, so the privacy page says so; the wording table and the examples in
    [Push notifications](push-notifications.md#wording) change with it. Only words change, so the
    payload's version stays 2.
  - **App**: shows the words as they are; it copies the table and the examples into its tests
    again (an issue there, with the release).
- [ ] **Revisit: where that time goes**, once it's been used for a while. Chosen in December 2026:
  the first of these.

  | Option | Example | For and against |
  | --- | --- | --- |
  | **At the start of the body** (chosen) | "Today 7:12 AM · Which shoes did you wear?" | Leaves the title and Garmin's credit (the subtitle) alone, and shows even when the text is cut short. "Today" is wrong if it's read the next day |
  | In the title | "Morning Run · 7:12 AM" | The most prominent, but a long name could cut it off |
  | With the distance or duration | "Today 7:12 AM · 5.2 km · Which shoes did you wear?" | Tells two apart best, but it's longer and sends more about the activity through Apple |

- [ ] **Web push**: notifications from the service worker (the Push API, with VAPID keys), for
  the same events as the phone app's. iOS allows it only for an app added to the home screen.

### Accounts

- [ ] **Email (SMTP)**, on hold for now: the app sends no email today, so a forgotten password needs someone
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

- [ ] **Serving under a sub-path** (`example.com/terminator/` rather than a hostname of its
  own). Today every link, redirect and form in the GUI is an absolute path (about 230 of
  them), as are the service worker's scope, the manifest and the cookies' path. It would need
  a `ROOT_PATH` setting, every one of those built from it (`url_for`, or a prefix in
  templates and redirects), and tests that the GUI works under a prefix.

### CI and tests

Both halves of the tests run in parallel (0.57.0): `make test` takes about 2½ minutes locally
(0.87.0).
How they run, their times and everything tried so far are in [Testing](testing.md); nothing is
planned here until they get slow again.

What's been left out on purpose (caching Trivy's database, mypy's cache, running only the tests
a change affects) is in [Testing](testing.md#considered-and-left-out).

### Smaller follow-ups

Loose ends of features that are done.

- [ ] **Laps and splits in tables of their own**: they're read from `raw` on the activity
  page (0.77.0); tables, like best efforts', would come once something queries them across
  activities (your fastest last mile, say). Segment efforts could follow the same way.
- [ ] **Testing a real Redis restart**: the failure-mode tests use fakeredis; a test against
  a real Redis that restarts (with and without its persistence) would check what
  [How jobs run](jobs.md#how-jobs-run-and-what-happens-when-something-fails) says.
- [ ] **`missing` going stale in the phone app**: change name presets, default gear or the
  post-run stretch and change it back, all while the app is pulling every activity again (after a
  `reset` or `refetch_activities`), and some may keep the wrong `missing` until they next change:
  the cursor's hash of those settings is what it was, so
  [`GET /changes`](changes.md#activities-missing-refetch_activities) doesn't notice. It would
  need a marker that never goes back (when those settings last changed, default gear changed by a
  sync included) in the cursor instead. Sending everything once more, as for gear, injuries and
  routines, would make each `reset` pull all activities twice.

## Done

- [x] **The iOS app caught up with 0.93.0 to 0.96.0** (0.96.2, the app's 0.49.0): routines and the
  rotation's, workout totals and an exercise's progress, and exercises, workouts and routines with
  each sync. [The iOS app](ios-app.md) and the app contract test (`tests/test_mobile_app.py`) now
  cover them, and that an add sent again gets the stored one whatever has changed since.
- [x] **The iOS app caught up with 0.91.0 and 0.92.0** (0.96.1, the app's 0.46.0 to 0.48.0): the
  exercise library and changes to it, logging workouts, and measurements added by hand with a
  `client_id`, all offline too. [The iOS app](ios-app.md) and the app contract test
  (`tests/test_mobile_app.py`) now cover them.
- [x] **Exercises, workouts and routines in `/changes`** (0.96.0): those changed or deleted since
  the last pull, workouts whose exercise was renamed or activity deleted too, and whether an
  update changed the built-in library
  ([Changes since a time](changes.md#exercises-workouts-and-routines)).
- [x] **Routines in the workout rotation** (0.95.0): a routine for each name preset, started from
  the Rotation page and Home, and picked already when logging an activity with that name
  ([Workout rotation](api.md#workout-rotation)).
- [x] **Saving a workout as a routine** (0.95.0, [Routines](routines.md#your-own)).
- [x] **Routines** (0.94.0, [Routines](routines.md)): exercises and poses in order with the sets
  to aim for, five built in and the user's own, to log a workout from.
- [x] **Workout totals and progress** (0.93.0): volume, sets, reps and time from logged workouts
  by week, month or year, per muscle and per exercise, on a page and with `GET /workouts/totals`;
  best sets, an estimated one-rep max and a chart on each exercise's page, and with
  `GET /exercises/{id}/progress` ([Totals and progress](workouts.md#totals-and-progress)).
- [x] **Logging what was done** (0.92.0): workouts of exercises and poses with their sets (reps,
  weight, time), on a page of their own and with `/workouts`, on their own or for an activity.
  They're the user's, so they stay when the activity goes or Strava is unlinked
  ([Workouts](workouts.md)).
- [x] **A library of exercises and yoga poses** (0.91.0): 897 exercises and 290 poses built in,
  searched and filtered on a page of their own and with `GET /exercises`; users change any of
  them (undone at will, and its id stays) and add their own. Data from free-exercise-db (facts
  only: its pictures and instructions aren't free to use) and Open Yoga Poses (CC BY-SA 4.0)
  ([Exercises and yoga poses](exercises.md)).
- [x] **Which sport types each gear kind is for** (0.90.0): `sport_types` on each of
  `GET /labels`' `gear_kinds` (shoes for runs, walks and hikes; bikes for every kind of ride,
  handcycles and velomobiles; none for `other`, and a sport type in none is done without gear),
  for the phone app's quick menu; the web app's edit form lists the sport's kind first
  ([#131](https://github.com/jzucker2/terminator/issues/131)).
- [x] **The iOS app caught up with 0.87.0 and 0.88.0** (0.89.0, the app's 0.42.0 and 0.43.0):
  each activity's `conditions_summary` on the rows in Activities and in Home's week, credited
  with its source and refreshed by `/changes` (its 0.42.0,
  [terminator-iOS#74](https://github.com/jzucker2/terminator-iOS/issues/74)); following "Look
  up missing" in Settings, from what its job queued to what the lookups found, by polling
  `GET /activities/conditions/lookup-missing` until `done` (its 0.43.0, which needs 0.88.0,
  [terminator-iOS#77](https://github.com/jzucker2/terminator-iOS/pull/77)); the contract test
  checks both ([#129](https://github.com/jzucker2/terminator/issues/129)).
- [x] **Following "Look up missing"** (0.88.0): `GET /activities/conditions/lookup-missing`
  says where the lookups a user's last press queued have got to (waiting, running, finished,
  failed, how many found a reading, by kind) and when they're `done`, with those still
  pending from the press before, for the phone app's Settings (the app's 0.43.0)
  ([#127](https://github.com/jzucker2/terminator/issues/127)).
- [x] **A conditions summary on each activity** (0.87.0): `conditions_summary` on every
  activity the API returns (lists, one activity, Home, `GET /changes`), the temperature,
  description, AQI and category from the first source with a reading (NWS and AirNow, then
  Open-Meteo), each with its source's name for the credit; `GET /changes` sends an activity
  again when its readings are stored or replaced, by the conditions rows' own `updated_at`
  (indexed), so syncs don't fetch its gear again
  ([#125](https://github.com/jzucker2/terminator/issues/125)).
- [x] **Weather and air quality in the app** (0.86.0, the app's 0.40.0): an
  activity's page shows every source's reading with its credit, Settings turns each source on
  (only those the server offers), and "Look up missing"; `tests/test_mobile_app.py` holds what
  it decodes ([terminator-iOS#67](https://github.com/jzucker2/terminator-iOS/issues/67)).
- [x] **Which weather and air quality sources the server offers** (0.86.0): `GET /client-config`
  has a `conditions` section, one entry per choice (`weather`, `air_quality`, `open_meteo`),
  each `configured`, `enabled`, `on` and `days_back` (how far "Look up missing" reaches), so
  the phone app shows only the choices the server offers, as the web app's Settings does
  ([The server's feature switches](ios-app.md#the-servers-feature-switches)).
- [x] **Grouping the same crash** (0.86.0): `POST /bug-reports` takes a crash's `signature` (a
  digest of where it happened), and Admin › Bug reports shows the same crash once, its newest,
  with how many times (from any user), and deletes them together
  ([The same crash again](bug-reports.md#the-same-crash-again),
  [#120](https://github.com/jzucker2/terminator/issues/120); the app's side:
  [terminator-iOS#71](https://github.com/jzucker2/terminator-iOS/issues/71)).
- [x] **Crash reports from the iOS app, told apart** (0.85.0): `POST /bug-reports` takes a
  `source`, `user` (the default) or `crash_report`, for the reports the app sends on its own
  with "Send crash reports" on (iOS's MetricKit). Shown as such on Admin and in
  `terminator_bug_reports_total{source}`, with limits of their own (10 a day, 20 stored), so a
  crash loop can't use up the room for a person's report, and their own alert,
  `TerminatorCrashReportReceived` ([Crash reports from the app](bug-reports.md#crash-reports-from-the-app),
  [#120](https://github.com/jzucker2/terminator/issues/120); the app's side:
  [terminator-iOS#70](https://github.com/jzucker2/terminator-iOS/issues/70)).
- [x] **Open-Meteo as a source of weather and air quality** (0.84.0): worldwide, from models,
  stored and shown beside NWS's and AirNow's (a row per activity and source, `provider`), for
  users who tick its own checkbox, on servers with `OPEN_METEO`; no key (its free API is for
  non-commercial use; `OPEN_METEO_API_KEY` for its paid one). `OPEN_METEO_HISTORY` (off by
  default) lets "Look up missing" reach older activities, at most
  `OPEN_METEO_HISTORY_PER_HOUR` an hour, apart from AirNow's
  ([Open-Meteo](weather-and-air-quality.md#open-meteo-worldwide-modelled)). The app's side:
  [terminator-iOS#67](https://github.com/jzucker2/terminator-iOS/issues/67).
- [x] **AirNow's history for older activities** (0.83.0): past days' air quality comes from
  AirNow's daily data by monitoring site (`/aq/dailydata/`), as the historical endpoint we used
  was retired in September 2026 (activities looked up more than two hours after they started
  got none). `AIRNOW_HISTORY` (off by default) lets "Look up missing" look up air quality up to
  a year back, at most `AIRNOW_HISTORY_PER_HOUR` an hour
  ([Air quality for older activities](follow-ups.md#air-quality-for-older-activities)).
- [x] **Invites safe to send again** (0.82.0): `POST /admin/invites` takes a `client_id`, as
  the phone app's Settings › Invite someone (its 0.38.0) will send it; a retry within 10
  minutes gets the same invite and code back, and `409` after that, as for API keys
  ([Sending an invite again safely](accounts.md#sending-an-invite-again-safely)).
- [x] **Turning sign-ups on without a restart** (0.81.0): superusers pick open, by invite or
  closed on Admin › Sign-ups (or `PATCH /admin/signups`, `python -m app.cli signups`,
  `make signups`, `scripts/gcp/signups.sh`), which applies at once and wins over `SIGNUPS`
  until they pick the setting again ([Turning sign-ups on or off](accounts.md#turning-sign-ups-on-or-off)).
- [x] **The iOS app caught up with 0.77.0 and 0.78.0** (0.79.0, the app's 0.33.0): a Records
  screen reading `GET /activities/records`, all time or a year, offering the answer's `years`,
  with the runs without full details for the same period; opened by the Records page's "Open in
  the app"; and an activity's laps, splits and best efforts as the web app shows them, from its
  `raw` ([Records](api.md#records), [The iOS app](ios-app.md)).
- [x] **The iOS app caught up with 0.75.0 and 0.76.0** (0.78.0, the app's 0.31.0 and 0.32.0):
  the web app's `terminator://open` links open the matching screen when they're for the server
  it's logged in to, and "Open on the server" is hidden when `GET /client-config`'s `web_app` is
  false ([Open in the app](ios-app.md#open-in-the-app)); it signs up (`GET /auth/signups`,
  `POST /auth/register`, then the usual device login, a lost answer's retry getting `409` and
  logging in), and invite links (`terminator://signup`) open it with the server and code filled
  in ([Signing up in the app](accounts.md#signing-up-in-the-app)); both checked against its copy
  of `tests/app_link_cases.json`.
- [x] **Records for the app** (0.78.0): `years` in `GET /activities/records` (the years with
  best efforts, newest first, in the account's time zone, whatever the filters), and "Open in
  the app" on the Records page (`page=records`); the app's requests for records and the runs
  without full details are in its contract test.
- [x] **Activity breakdowns** (0.77.0): a run's best efforts, splits (per km or per mile, by
  your units) and laps on its page, from its full details; best efforts in a table of their own
  (`strava_best_efforts`, replaced whenever full details are stored and filled from `raw` by the
  migration), so the new Records page and `GET /activities/records` rank your fastest at each
  distance, all time or by year, and count the runs without full details; a `details` filter on
  Activities and `GET /activities` lists those ([Best efforts and records](full-details.md#best-efforts-and-records)).
- [x] **The iOS app caught up with 0.74.0** (0.76.0, the app's 0.29.0): each measurement's
  change over about a week and a month in Health, worked out from its cache by
  [the rule](apple-health.md#against-a-week-and-a-month-ago) and checked against its copy of
  `tests/measurement_change_cases.json`.
- [x] **Signing up in the app** (0.76.0): `GET /auth/signups` says without a login whether the
  server takes sign-ups (`open`, `invite` or `closed`); two copies of one sign-up at once make
  one account and a `409`, never a `500`, so a retry always gets an answer the app handles; and
  each new invite on Admin comes with a `terminator://signup` link and its QR code, which open
  the app's sign-up with the server and code filled in (`link` from `POST /admin/invites`). The
  contract test signs up as the app will.
- [x] **"Open in the app" on the web app's pages** (0.75.0): an activity's, an injury's, a
  piece of gear's, Measurements, the rotation and Totals link to the same thing in the app
  with a `terminator://open` link, shown only to users with the app on an iPhone or iPad; the
  format is written down case by case in `tests/app_link_cases.json` for the app to copy. A
  custom scheme rather than universal links, so it works with any server
  ([Why](ios-app.md#why-a-custom-scheme-not-universal-links)).
- [x] **Whether the server has its web app** (0.75.0): `web_app` in `GET /client-config`
  (`WEB_ENABLED`), for the app to hide "Open on the server" links that would be a `404`.
- [x] **Measurements over a week and a month** (0.74.0,
  [#99](https://github.com/jzucker2/terminator/issues/99)): beside the change since the one
  before, each measurement's change against the last one on or before the day 7 and 30 days
  back (in your time zone), or after a gap one up to 10 and 45 days back, saying how many days
  it covers; coloured by goal the same way. On the web app's Measurements page; the phone app
  works them out from its cache by the same rule, written down case by case in
  `tests/measurement_change_cases.json`.
- [x] **The iOS app caught up with 0.73.0** (0.74.0, the app's 0.29.0;
  [#101](https://github.com/jzucker2/terminator/issues/101)): it pages activities by
  `next_cursor`, measurements by the `Link` header and daily totals by `until`, and reads a
  sync's `full`. The app contract test (`tests/test_mobile_app.py`) checks each, and its
  `ActivityPage` now decodes only `items`, `total` and `next_cursor`.
- [x] **The iOS app caught up with 0.72.0** (0.74.0; the app's 0.27.0 and 0.28.0): measurement
  changes coloured by goal, with goals in its Settings, and "Get everything from Strava again"
  for admins only (0.27.0); this week against last and the last 8 weeks on Home (0.28.0),
  worked out from its cache rather than `recent_weeks`, so they show offline.
- [x] **Paging for the app's longer syncs** (0.73.0): `GET /activities` (and
  `/strava/activities`) take a `cursor`, from the page before's `next_cursor`, so activities
  added or deleted while paging don't repeat or go missing; `GET /apple-health/measurements`
  takes one too, from its `Link` header, so a page ending among a scale's readings measured at
  the same moment loses none; daily totals page back by `until`, now documented and tested.
- [x] **Whether a Strava sync is a full one** (0.73.0): `POST /strava/sync`'s answer and
  `GET /jobs/{id}` say `full`, whether the sync (perhaps one already under way, returned
  instead of a new one) gets everything; the job records what it decided when it starts.
- [x] **This week against last, and the last 8 weeks** (0.72.0): Home's cards each say how
  this week compares with the whole of last week (▲ or ▼ by how much distance, or time for a
  sport without distance), and a small chart shows your three main sports over the last 8 weeks.
  Runs of every kind count together as "Running", on Home and as a choice in the Activities and
  Totals sport filters. `GET /home` adds `recent_weeks` and `GET /labels` `sport_groups`, for
  the app.
- [x] **A goal per measurement kind** (0.71.0,
  [#95](https://github.com/jzucker2/terminator/issues/95)): `lose`, `gain` or `keep` for each
  kind, in Settings › Measurement goals and `measurement_goals` in `PATCH /users/me/preferences`
  (merged; `null` removes one). Measurements shows each measurement's change since the one
  before, coloured toward or away from the goal and said in words; `keep` counts a change within
  the kind's `keep_within` (in `GET /apple-health/kinds`) as kept
  ([Goals](apple-health.md#goals)).
- [x] **A full Strava sync is the server's admins' only** (0.71.0,
  [#96](https://github.com/jzucker2/terminator/issues/96)): `POST /strava/sync?full=true` is a
  `403` for anyone else, and the Integrations page's "Full sync" box shows only to superusers;
  a first sync after linking, and finishing one that stopped partway, stay full for everyone.
  `GET /users/me` has `is_superuser`, so the phone app knows whether to offer it.
- [x] **The iOS app caught up with 0.69.0** (0.70.0; the app's 0.22.0 to 0.24.0,
  [terminator-iOS#39](https://github.com/jzucker2/terminator-iOS/pull/39),
  [#43](https://github.com/jzucker2/terminator-iOS/pull/43) and
  [#44](https://github.com/jzucker2/terminator-iOS/pull/44)):
  [The iOS app](ios-app.md) and the app contract test (`tests/test_mobile_app.py`) now cover
  what it uses since:
  - a sync finishing and injury check-in reminders: both categories registered (a tap opens
    Activities, or the injury in `injury_ids`, Profile's list for several), their switches and
    hour in Settings › Notifications (`notify_sync_done`, `check_in_reminders`,
    `check_in_reminder_hour`), and every documented payload checked as the app decodes it (its
    `ServerPayloadTests` hold the examples);
  - getting an activity's full details: "Get its full details from Strava" on one without
    `details_fetched_at` calls `POST /activities/{id}/fetch-details`, and on a `429` queues
    `POST /activities/{id}/details-job`; since the app's 0.24.0, "Get them again", the three
    values full details add, and laps, splits and best efforts read from `raw`
    (`GET /activities/{id}` when its cache lacks them);
  - your time zone in Settings › Preferences (`time_zone`, the app's 0.24.0): the server's
    (`""`), the phone's, or the account's own;
  - preferences changed offline, queued and sent a setting at a time (the app's 0.22.0).
- [x] **A time zone of your own** (0.69.0): `time_zone` in Settings › Preferences and
  `PATCH /users/me/preferences` (an IANA name; the server's `TIMEZONE` until picked), for every
  calendar question asked for you: Today and This week on Home and Measurements (no longer
  guessed from uploads, so a phone behind the server sees its own Today), Totals' periods,
  injuries' dates, the times pages show and naive times read, and the check-in reminder's
  hour. The phone app's `tz` still wins for its requests. A zone the database doesn't know is
  refused ([Your time zone](accounts.md#your-time-zone)).
- [x] **More notifications** (0.68.0): a Strava sync the user started finishing (the Sync
  button, `POST /strava/sync`, linking Strava; never the nightly syncs), with how many new
  activities it found, and a daily injury check-in reminder at the hour the user picks, while a
  current injury has no check-in that day, never naming it. Each has its own switch, off by
  default, apart from new activities' ([A sync finishing, and check-in
  reminders](push-notifications.md#a-sync-finishing-and-check-in-reminders)).
- [x] **Adding a webhook or an API key no longer blocks a phone logging in** (0.68.0): both
  locked the user's row `FOR UPDATE`, which a device login waits on; they now take
  `locks.hold_user` (`FOR NO KEY UPDATE`), as a password change does.
- [x] **The iOS app caught up again** (0.67.0; the app's 0.18.0 to 0.21.0,
  [terminator-iOS#34](https://github.com/jzucker2/terminator-iOS/pull/34),
  [#36](https://github.com/jzucker2/terminator-iOS/pull/36),
  [#37](https://github.com/jzucker2/terminator-iOS/pull/37) and
  [#38](https://github.com/jzucker2/terminator-iOS/pull/38)): [The iOS app](ios-app.md) and
  the app contract test (`tests/test_mobile_app.py`) now cover what it uses since:
  - changing the password in Settings (`POST /users/me/password`, the app's 0.18.0): the
    phone keeps its device with the answer's tokens, every other login ends, a wrong current
    password is a `403`;
  - check-ins from `GET /changes` (`check_ins`, `deleted.check_ins`, the app's 0.19.0), no
    longer fetched one injury at a time except on a `reset`;
  - Settings › Preferences (the app's 0.19.0): `week_start`, and editing name presets
    (`PUT` and `DELETE /users/me/name-presets/{sport_type}`, `DELETE /users/me/name-presets`);
  - an injury's course (`GET /injuries/{id}/course` with `sport_type` and `preset`, the app's
    0.20.0);
  - totals for its Activities filter (`GET /activities/totals` with `period`, `by_sport`,
    `sport_type`, `gear_id` and `after`, the app's 0.21.0).
- [x] **Each injury's check-ins in `/changes`** (0.66.0): `check_ins` (those added since, each
  with its `injury_id`) and `deleted.check_ins` (recorded by a trigger, as for activities;
  not those deleted with their injury), so the phone app can keep check-ins without fetching
  each injury again ([Changes since a time](changes.md#the-answer)). The app's roadmap asked
  for it; `injuries` is still sent on any check-in change, for its 0.16.0.
- [x] **Changing the password over the API** (0.65.0): `POST /users/me/password` takes the
  current password (wrong ones count against the login limits, as on the web) and the new
  one, ends every other login as the web's Settings does, and answers with new tokens for this
  one; a phone that changes it keeps its device. The web and the API share
  `users.change_password` ([Accounts](accounts.md#accounts-and-sign-ups)).
- [x] **The iOS app pulls only what changed** (0.64.0; the app's 0.16.0,
  [terminator-iOS#31](https://github.com/jzucker2/terminator-iOS/pull/31) for
  [terminator-iOS#14](https://github.com/jzucker2/terminator-iOS/issues/14),
  [#84](https://github.com/jzucker2/terminator/issues/84)): each sync asks `GET /changes?since=`
  with its last cursor rather than pulling everything: deletions first, then what changed, gear
  and injuries whole when they changed (and each injury's check-ins again), activities again on
  `refetch_activities`, and everything the usual way on a `reset`. A queued rename or edit of
  an activity deleted meanwhile gets `404`, and the app drops it. The app contract test syncs
  as the app does (a reset, then a rename, a deletion and the `404`, a day deleted and sent
  again, gear, a check-in on an ended injury, and new presets or a new default pair), and
  [The iOS app](ios-app.md) says what it asks and when.
- [x] **Webhooks and API keys safe to send again** (0.63.0): `POST /webhooks` and
  `POST /api-keys` take an optional `client_id`, as the phone app's endpoints do, so a request
  sent again after its answer was lost gets the same one back (`200`), with its secret or key
  for 10 minutes, and `409` after that, rather than adding a second. A new key is kept for
  those 10 minutes only, encrypted in Redis, never in the database. The web app's forms (a
  webhook, an Apple Health key, a superuser's key) send one too, so a double click adds one
  ([Sending one again safely](webhooks.md#sending-one-again-safely)).
- [x] **The default pair on the app's Gear screen** (0.63.0; the app's 0.15.0,
  [terminator-iOS#30](https://github.com/jzucker2/terminator-iOS/pull/30)): each pair is
  tagged as the web app tags it ("Default", "Local default", "Strava default"), and under Shoes
  the app says why an old pair keeps turning up on new runs (it's the default on Strava: see
  [What each sport gets](push-notifications.md#what-each-sport-gets)). With the app's 0.14.0's
  "For every run", the app has both halves of the shoe notification controls. Nothing new on
  the server: it reads `default`, `local_default` and `primary`, already in the contract test.
- [x] **The iOS app caught up** (0.62.0; the app's 0.8.0 to 0.14.0,
  [#82](https://github.com/jzucker2/terminator/issues/82)): the app now uses what these
  items on the roadmap planned for it, and [The iOS app](ios-app.md) and the app contract test
  (`tests/test_mobile_app.py`, every one of these endpoints and fields) say so:
  - each kind of notification on its own, with when each was last sent, samples of a run's,
    workout's or yoga session's notifications (`POST /devices/current/test-push` with a
    `kind`), and a sample's buttons as dry runs (`?dry_run=true`) (the app's 0.8.0);
  - Home from `GET /home?tz=` in the phone's time zone (the app's 0.10.0), and why today has
    nothing yet from its `strava` (`last_synced_at`, `last_event_at`, `webhook`; the app's
    0.11.0);
  - its bug report sent to the server (`POST /bug-reports`, the app's 0.12.0);
  - the post-run stretch: `stretch` in a run's `missing`, the `terminator.run.stretch`
    reminder, and its switch, window and last reminder in Settings, and the shared name
    tidying cases (`tests/name_cases.json`) in its tests (the app's 0.13.0);
  - the "For every run" switch (`notify_run_always`) and sending an activity's notifications
    again (`POST /activities/{id}/notify`), and notifications' words taken from the server's
    [Wording](push-notifications.md#wording) table, which its `ServerWordingTests` holds
    (the app's 0.14.0,
    [terminator-iOS#28](https://github.com/jzucker2/terminator-iOS/pull/28) and
    [#29](https://github.com/jzucker2/terminator-iOS/issues/29)), with servers from 0.61.0 on.
- [x] **Went over a run's shoes notification** (0.61.0): an old pair of shoes offered on new
  runs, already set, was Strava's default (primary) pair, which Strava puts on every new
  activity by itself. Nothing was wrong here: changing the default on Strava fixed it, and
  [What each sport gets](push-notifications.md#what-each-sport-gets) now says what to do when
  it happens. And a new switch, `notify_run_always` ("For every run" in Settings ›
  Notifications), sends a run's notifications for every run, even with nothing missing, as
  `notify_always` does for every sport.
- [x] **Its icons and terms** (0.60.0): `GET /labels` lists the web app's sport types, gear
  kinds, default name presets and kinds of notification with their labels and icon names, so
  the phone app can use the same words; the web app reads them from the same place
  (`services/labels.py`). Measurement kinds were already `GET /apple-health/kinds` and
  `GET /apple-health/daily/kinds`. See [The iOS app](ios-app.md#the-web-apps-words-and-icons).
- [x] **An example of every kind of push** (0.60.0): the
  [payload](push-notifications.md#the-payload) section shows each kind exactly as it's sent,
  the post-run stretch reminder included, and a test compares them with what the server sends.

- [x] **Strava's real quota for full details** (0.58.0): details jobs with a start time check
  Strava's own count of the day's reads (from its answers' headers, whoever made the call)
  and wait for midnight UTC when it's within `STRAVA_DETAILS_READ_MARGIN` (150) of the limit,
  and the nightly trickle takes at most `STRAVA_DETAILS_TRICKLE_PERCENT` (67) of each day's
  start times, within its own UTC day, so the rest is kept for people's own backfills. See
  [Full details](full-details.md).
- [x] **The database tests in parallel** (0.57.0): pytest-xdist with a Postgres per worker (a
  database per worker on `TEST_DATABASE_URL`), one worker per CPU up to 8. Locally the
  database tests take 1 minute instead of 3 (1¼ instead of 4 with coverage), and `make test`
  2¼ instead of 4. A new page, [Testing](testing.md), has the timings, the rules that keep the
  tests fast and reliable, and a log of what's been tried, including what didn't help.
- [x] **Name tidying cases shared with the iOS app** (0.57.0): `tests/name_cases.json`, the
  server's cases and the ones the app had copied by hand (50), which `tests/test_rename.py`
  checks and the app copies into its tests, so a change on either side the other misses fails
  a test ([The iOS app](ios-app.md)).
- [x] **A post-run stretch reminder** (0.56.0): a run with no workout named with "stretch"
  (such as the default "Post Run Stretch" preset) starting within the user's window of its end
  (3 hours by default, up to 12) is missing its stretch (`stretch` in `missing`, `?missing=`,
  Home's "Needs doing"), and with notifications on gets a reminder of its own
  (`terminator.run.stretch`), scheduled about an hour after the run ends and sent only if
  there's still no stretch. A per-user switch, on by default, turns both off; `GET /changes`
  sends runs again when a workout near them changes ([Post-run stretch](post-run-stretch.md)).
- [x] **Changes since a time** (0.55.0): `GET /changes?since=` for the phone app: activities,
  measurements and days changed since its cursor and what was deleted (recorded by database
  triggers, kept 30 days, cleared by the worker's maintenance), gear and injuries whole when
  they changed, `refetch_activities` when presets or default gear change, and `reset` to pull
  everything; with `terminator_changes_requests_total`, `terminator_deletions_kept` and
  `terminator_deletions_purged_total` ([Changes since a time](changes.md)).
- [x] **Bug reports sent to the server** (0.54.0): `POST /bug-reports` for the report the phone
  app makes (logged in only, an optional `client_id`, 10 a day and 20 stored a user, secrets
  hidden again), read and deleted on **Admin › Bug reports** (and `/admin/bug-reports`), kept
  until a superuser deletes one or the account goes, on the privacy page, with
  `terminator_bug_reports_total`, `terminator_bug_reports_stored` and an alert
  ([Bug reports](bug-reports.md)).
- [x] **Sending an activity's notifications again** (0.53.0): `POST /activities/{id}/notify` and
  **Send notification** on its page in the web app, for an activity of any age, everything its
  sport gets offered, as a real one
  ([Sending one again](push-notifications.md#sending-an-activitys-notifications-again)).
- [x] **A Home summary in one request** (0.52.0): `GET /home` with today's steps (and the goal
  and the week's), this week's totals and activities, what needs doing (the last 7 days),
  Strava's freshness, current injuries and the rotation, in the phone's time zone (`tz`)
  ([Home](api.md#home)).
- [x] **Each kind of notification on its own** (0.51.0): a switch for a run's shoes, a run's
  name, a workout's preset and yoga's name (all on by default), and when one of each was last
  sent, in Settings › Notifications and the API; Settings says when a run's shoes can't be
  offered for want of Strava's edit permission
  ([Turning them on](push-notifications.md#turning-them-on)).
- [x] **Dry runs for a notification's buttons** (0.51.0): `?dry_run=true` on
  `POST /activities/{id}/rename` and `PATCH /activities/{id}` checks everything and answers
  with the activity as it would be, changing nothing, so a sample's buttons can be tried
  ([Samples](push-notifications.md#samples);
  [#66](https://github.com/jzucker2/terminator/issues/66)).
- [x] **An "Active" column on the Gear page** (0.51.0), beside "Running", each saying when it
  follows Strava ("(auto)").
- [x] **The iOS app's 0.7.0** (0.50.0, the app's 0.7.0,
  [terminator-iOS#9](https://github.com/jzucker2/terminator-iOS/pull/9)): a Profile tab with
  its gear settings (`PATCH /gear/{id}`, `POST /gear/{id}/refresh`), injuries and check-ins,
  queued offline, and `client_id` sent for new injuries, check-ins and with its device at login
  and pairing, so a retry after a lost answer stores one copy (and a pairing can be sent again).
  The app contract test and [The iOS app](ios-app.md) follow it
  ([#62](https://github.com/jzucker2/terminator/issues/62)).
- [x] **A `missing` filter** (0.50.0): `GET /activities?missing=shoes` (`name`, `preset`;
  repeat for any of several), on `/count` and `/totals` too, for a "needs doing" list longer
  than the app's cache. The same rules as each activity's `missing`, in SQL, with a test that
  the two agree ([filters](api.md#reading-activities);
  [#56](https://github.com/jzucker2/terminator/issues/56)).
- [x] **When the server last heard from Strava** (0.50.0): `GET /strava/account` has
  `last_event_at` (the last webhook event handled for you) beside `last_synced_at`, and
  `webhook` (whether this server gets Strava's events), for the app's "nothing today yet: none
  recorded, or Strava hasn't said".
- [x] **A QR code login retried after a lost answer** (0.50.0): the phone that used a code
  (its `client_id`) can send it again for 2 minutes and gets the same device; anyone else gets
  `401`, and logging out everywhere ends it
  ([Logging in with a QR code](accounts.md#logging-in-with-a-qr-code)).
- [x] **Samples can't end `not_eligible` for a run** (0.50.0): the docs said a run without
  permission to write to Strava could; it always offers a rename. A test says so.
- [x] **Logging in again from the same phone** (0.49.0): the device at `POST /auth/device-login`
  (and `/auth/device-pair`) takes the app's id for its install, `client_id`, so a login retried
  after a lost answer gets the same device back rather than a second
  ([Phone app devices](accounts.md#phone-app-devices)).
- [x] **The app's gear settings in the contract test** (0.49.0): `PATCH /gear/{id}` one field at
  a time, with explicit nulls to follow Strava again, and `POST /gear/{id}/refresh`, as the app's
  Profile tab sends them, and every field its `GearDTO` reads.
- [x] **Samples of an activity's notifications** (0.49.0): `POST /devices/current/test-push`
  with `{"kind": "run"}` (`workout`, `yoga`) sends this phone the notifications of the user's
  newest such activity, built as a new one's would be, with everything offered, "Sample: "
  before the title and `sample: true`; its buttons change that activity. Superusers send them
  from Admin › Push notifications too (`POST /admin/push/test` with a `kind`), to one phone or
  all ([Samples](push-notifications.md#samples);
  [#58](https://github.com/jzucker2/terminator/issues/58)).
- [x] **Injuries and check-ins sent again safely** (0.49.0): `POST /injuries` and
  `POST /injuries/{id}/check-ins` take a `client_id`, as measurements do, so the phone app
  retrying after a lost answer gets the same one back (`200`) instead of a second
  ([Injuries](injuries.md#sending-one-again-safely);
  [#60](https://github.com/jzucker2/terminator/issues/60)).
- [x] **The Google Cloud script tests in parallel** (0.48.0): marked `no_database`, they start
  no Postgres and run with pytest-xdist (`make test-scripts`), in a CI job of their own beside
  the rest; `make test` runs both. Locally they take 1 minute instead of 6, and `make check`
  about 3½ instead of 9. The slowest of them, the long-refusal test, runs the webhook script 3
  times instead of 20 (the cut just inside the token, in its middle and at its end), 5 seconds
  instead of 30, and still fails if the message were cut before the token is hidden.
- [x] **Finding the slowest tests** (0.47.0): a run with `--durations`, changing nothing. All
  40 slowest are the Google Cloud script tests (140 tests, 6 of 10¾ minutes), so they come first
  in "CI and tests" above.
- [x] **What each activity is missing** (0.47.0): `missing` on `GET /activities` and
  `GET /activities/{id}` (`shoes`, `name`, `preset`), by the rules of a new activity's
  notification (`push.gaps`), with one query for the user's default gear per page; for the iOS
  app's Home tab ([API](api.md#reading-activities);
  [#56](https://github.com/jzucker2/terminator/issues/56)).
- [x] **The iOS app's 0.4.0** (0.47.0, the app's 0.4.0): the app reads `GET /client-config` on
  each refresh as defaults for its feature switches (a phone's own settings still win), sends
  `push_payload_version` (2) with its device at login, pairing and each launch, and tidies names
  as the server does before sending them. The app contract test sends and checks all three
  ([The iOS app](ios-app.md)).
- [x] **Each phone's payload version** (0.46.0): a phone can say the newest notification
  payload version its app reads (`push_payload_version` with its device, optional), Admin › Push
  notifications shows it, and a phone that reads only an older one is held back (`old_app`)
  rather than sent what it would ignore. A phone that doesn't say gets everything, as before
  ([Payload versions per phone](push-notifications.md#payload-versions-per-phone);
  [#54](https://github.com/jzucker2/terminator/issues/54)).
- [x] **Payload version 2 in the iOS app** (0.46.0, the app's 0.3.0): the app reads version 2
  and registers `terminator.run.shoes` and `terminator.run.rename`, so taps and actions work on
  today's notifications ([Notifications: payload versions](ios-app.md#notifications-payload-versions)).
- [x] **Shoes and presets from a notification** (0.46.0, the app's 0.3.0): the app's
  notification content extension builds the shoe and preset buttons from the payload, as
  [Actions](push-notifications.md#actions) describes.
- [x] **The iOS app logs in with a QR code and edits activities** (0.46.0, the app's 0.3.0):
  `POST /auth/device-pair`, and `PATCH /activities/{id}` with `GET /gear` to pick from; the
  app's contract test sends both as the app does.
- [x] **The phone app's features from the server** (0.46.0): `GET /client-config` gives the app
  its features (Apple Health sync, background refresh, notification actions, verbose logging),
  each on or off for everyone, which superusers change on Admin › Phone app or with
  `PATCH /admin/client-config`, so one can be turned off without a release
  ([The server's feature switches](ios-app.md#the-servers-feature-switches)). The iOS app's
  contract test checks the shape it will read.
- [x] **Tidier names on renames** (0.46.0): control characters are dropped, and invisible
  characters (zero-width spaces, byte-order marks, bidi marks) are trimmed from a name's ends
  with its whitespace, so a name with nothing visible is refused like a blank one, in the API and
  the GUI; emoji joiners and flags are kept. Name presets are tidied the same way, when saved and
  when read, so older ones still match.
- [x] **Checking the APNs key, and each phone's last test** (0.45.0): Admin › Push
  notifications checks Apple takes the key, for production or the sandbox, without a phone (a
  job; also `POST /admin/push/check`), and lists the phones that can get notifications with what
  Apple said to each one's last test. `apns.sh --check` (`--sandbox`) asks Apple from Google
  Cloud, after setting the key up or on its own
  ([Push notifications](deploy/google-cloud.md#push-notifications)). The iOS app's contract test
  sends the QR code's login (`POST /auth/device-pair`) as the app will.
- [x] **Setting up push notifications, and testing them from Admin** (0.44.0): `apns.sh` takes
  Apple's `.p8` file, the team id and the app's bundle id, and sets up all four settings on
  Google Cloud ([Push notifications](deploy/google-cloud.md#push-notifications)). Admin › Push
  notifications sends a test notification to one device, anyone's, or to all (also
  `POST /admin/push/test`), and asks before turning notifications off for everyone; turning
  them off keeps the phones' push tokens, so turning them back on works at once.
- [x] **The iOS app's contract, tested** (0.44.0):
  [terminator-iOS](https://github.com/jzucker2/terminator-iOS) is the server's phone app
  (logging in as a device, activities and renames, Apple Health in the background,
  notifications), and [The iOS app](ios-app.md) lists what it uses. `tests/test_mobile_app.py`
  sends every request the app makes, as it encodes them, checks each answer against what it
  decodes, and takes each notification action as the spec says. The app sends Apple Health
  data, which was planned here as "Apple Health from the phone app".
- [x] **A run's shoes and name in separate notifications** (0.43.0): a new run gets one
  notification to pick its shoes (`terminator.run.shoes`) and another to rename it
  (`terminator.run.rename`), each sent when that's missing, since a text field swallows a
  list of buttons on the same notification. The payload is version 2
  ([Push notifications](push-notifications.md#the-payload)).
- [x] **Made-up data for a development server** (0.42.0): `python -m app.cli seed` (`make
  seed`, `scripts/gcp/seed.sh`) makes a new account full of plausible activities, gear,
  measurements and daily totals, without Strava, so a
  [development deployment](deploy/google-cloud.md#made-up-data) or a fresh local stack has
  something to show. Refused on production ([Admin](admin.md#made-up-data)).
- [x] **Measurements sent again aren't stored twice** (0.41.0): `POST
  /apple-health/measurements` takes a `client_id`, the client's own id for the measurement;
  sent again with it, the first one comes back (`200`) and nothing is stored, so the phone
  app can queue measurements offline and retry them safely
  ([#48](https://github.com/jzucker2/terminator/issues/48), [Sending one again
  safely](apple-health.md#sending-one-again-safely)).
- [x] **Logging the phone app in with a QR code** (0.40.0): Settings › Logins shows a QR code,
  after the password again, holding `terminator://pair?v=1&server=...&code=...`; the app sends
  the code to `POST /auth/device-pair` for device tokens. A code works once, for 5 minutes, is
  kept only as a hash, and ends with "log out everywhere" or a new password
  ([Logging in with a QR code](accounts.md#logging-in-with-a-qr-code)).
- [x] **A development deployment on Google Cloud** (0.40.0): a second deployment beside
  production, from the same scripts: `--env-file` for its own defaults (`scripts/gcp/dev.env`;
  git ignores every `*.env` there), `deploy.sh --tag sha-<commit>` for master's or a branch's
  image, and `ENVIRONMENT=development`, which puts a "Development server" banner and `[dev]` on
  every page and `X-Robots-Tag: noindex` on every response. The guide covers its project,
  address, its own Strava application, data, secrets, push, cost and metrics
  ([A development deployment](deploy/google-cloud.md#a-development-deployment)).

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
