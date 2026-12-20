# Metrics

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
  to `/x`) is labelled with the template it redirects to and the slash
  (`/api/v1/activities/{activity_id}/`; since 0.39.0, which updated
  prometheus-fastapi-instrumentator to 8.1.1; the template without the slash before). `status` is the exact code (`200`, `401`). Scrapes of
  `/metrics` itself aren't counted. With the [Strava webhook](strava-webhook.md) on, its
  refusals (`handler="/api/v1/strava/webhook/{token}"`, `GET` and `POST`, `403` and `404`)
  start at 0, so an alert on them sees the first.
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
      out such a pause), `deferred` (one with a start time found Strava's own count of the
      day's reads within `STRAVA_DETAILS_READ_MARGIN` of its limit, and moved to after
      midnight UTC without asking; since 0.58.0) or `error`.
    - `terminator_gear_fetches_total{result}`: gear jobs (one bike or pair of shoes fetched
      from Strava after a Strava webhook event, after an edit moved an activity between
      gear, or when asked for with "Refresh gear" or `POST /gear/refresh`; since 0.39.0). `fetched`, `gone` (Strava no longer has it), `inactive`,
      `not_linked`, `revoked`, `rate_limited` (Strava refused: details and gear jobs pause for
      15 minutes), `paused` (waited out such a pause) or `error`.
    - `terminator_conditions_lookups_total{kind, result}`: weather (`kind="weather"`, NWS) and
      air quality (`kind="air_quality"`, AirNow) lookups, and Open-Meteo's
      (`open_meteo_weather`, `open_meteo_air_quality`, since 0.84.0). `stored`, `none`
      (nothing found), `skipped` or `error`.
    - `terminator_air_quality_history_lookups_total{result}`: older activities' air quality
      lookups that "Look up missing" found while `AIRNOW_HISTORY` is on (since 0.83.0):
      `queued`, or `deferred` (that hour's `AIRNOW_HISTORY_PER_HOUR` used up, left for a later
      press). Deferred ones rising means people are waiting on the hourly number.
    - `terminator_open_meteo_history_lookups_total{result}`: the same for Open-Meteo's
      lookups with `OPEN_METEO_HISTORY` (since 0.84.0), weather and air quality each counted,
      against `OPEN_METEO_HISTORY_PER_HOUR`.
    - `terminator_webhook_deliveries_total{result}`: users' outbound webhook deliveries.
      `sent`, `failed` (the receiver answered with an error), `gone`, `inactive`, `off`,
      `paused` or `error`.
    - `terminator_push_notifications_total{result}`: [push notifications](push-notifications.md)
      to the phone app, for new activities and test notifications (the app's own, and
      superusers' from Admin) and samples (since 0.49.0). `sent` (to at least one
      device), `nothing_missing`, `not_eligible` (a sport without them, or too old),
      `no_device`, `old_app` (every phone's app reads only an older payload version, since
      0.46.0), `off` (APNs not set up, turned off, or the user's off), `inactive`, `gone`,
      `unregistered` (Apple doesn't know the device's token, which is dropped), `refused`
      (Apple refused the payload), `auth_failed` (Apple refused the APNs key: alert on it),
      `unavailable` (APNs couldn't be reached; retried), `no_activity` (a sample whose
      activity is gone, since 0.49.0) or `error`.
    - `terminator_stretch_reminders_total{result}`: [post-run stretch](post-run-stretch.md)
      reminders (since 0.56.0). `sent`, `waiting` (handed over to wait for the run's full
      details), `stretched` (there was a stretch by then), `too_late`
      (its window had passed), `not_eligible`, `no_device`, `old_app`, `off`, `inactive`,
      `gone`, `unregistered`, `refused`, `auth_failed`, `unavailable` or `error`, as for push
      notifications. `auth_failed` fires `TerminatorPushKeyRefused`, as the push notifications'
      does.
    - `terminator_sync_done_notifications_total{result}`: notifications that a Strava sync the
      user started finished ([Push notifications](push-notifications.md#a-sync-finishing-and-check-in-reminders),
      since 0.68.0). `sent`, `no_device`, `old_app`, `off`, `inactive`, `gone` (Strava unlinked
      meanwhile), `unregistered`, `refused`, `auth_failed`, `unavailable` or `error`, as for
      push notifications.
    - `terminator_check_in_reminders_total{result}`: injury check-in reminders (since 0.68.0).
      `sent`, `checked_in` (no current injury without a check-in that day by then),
      `already_sent` (another job sent one that day), `too_late` (the day was over: a retry past midnight),
      `no_device`, `old_app`, `off`, `inactive`, `unregistered`, `refused`, `auth_failed`,
      `unavailable` or `error`. `auth_failed` on either fires `TerminatorPushKeyRefused` too.
    - `terminator_apns_checks_total{result}`: checks that Apple takes the APNs key, asked for
      on Admin › Push notifications or with `POST /admin/push/check` (since 0.45.0).
      `accepted`, `auth_failed` (Apple refused the key), `refused` (Apple refused the
      notification, such as for its topic), `off` (APNs not set up), `unavailable` (APNs
      couldn't be reached; not retried) or `error`.
  - `terminator_details_queued_total{by}` and `terminator_details_no_slot_total{by}`: full details jobs queued by
    backfills (`by="backfill"`) and the nightly trickle (`by="trickle"`), and activities they
    chose but couldn't queue because `STRAVA_DETAILS_PER_DAY` is used up for the days ahead.
  - `terminator_details_trickle_started_total`: nightly trickles queued (one a night while it's on).
  - `terminator_strava_syncs_total{kind, result}`: sync job runs, `kind` `full` or `incremental`,
    `result` `done`, `aborted` (the account was relinked or unlinked meanwhile), `revoked`
    (Strava confirmed our access was taken back, so the account was unlinked and what came from
    Strava deleted; only with `STRAVA_UNLINK_IF_REVOKED`) or `error` (raised; retried).
  - `terminator_strava_nightly_syncs_started_total`: nightly full syncs of every account queued
    (one a night, only while `STRAVA_NIGHTLY_SYNCS` is on and the Strava webhook off; see
    [Without the webhook](strava-webhook.md#without-the-webhook)).
  - `terminator_strava_events_total{object_type, aspect, result}`: Strava webhook events processed
    (`activity` `create`/`update`/`delete`, `athlete` `update`; anything else is `other`),
    `result` `handled` or `error`.
  - `terminator_activities_new_total`: new activities stored, from syncs and Strava webhook events.
  - `terminator_activities_removed_total{by}`: stored activities deleted because Strava no longer
    has them (deleted there, or made private), by what found it: `sync` (the
    check of what a sync didn't list, only with `STRAVA_FORGET_UNLISTED`) or `webhook`.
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
- `terminator_strava_nightly_syncs_enabled`: 1 while the nightly full syncs run
  (`STRAVA_NIGHTLY_SYNCS` on and the Strava webhook off), else 0.
- `terminator_activities_unlisted`: stored activities a sync didn't list, waiting for a deletion
  check to ask Strava about them (only with `STRAVA_FORGET_UNLISTED`; see
  [Without the webhook](strava-webhook.md#without-the-webhook)), counted at each scrape through
  a partial index, so cheap however many activities there are, and 0 while the setting is off.
  A check normally settles them within minutes, and retries any it couldn't ask about within
  the hour; some that stay mean Strava keeps failing on them (each later sync's check asks
  again, one Strava call each), which `TerminatorUnlistedNotChecked` alerts on after a day.
- `terminator_apple_health_samples_total{result}`: Apple Health samples and daily totals
  received (`POST /apple-health/samples`), by what happened to each: `stored` (new), `updated` (sent
  before, changed), `unchanged` (sent before, the same), `deleted` (in an upload's `deleted`)
  or `refused` (an unknown type, a wrong unit, out of range, or the whole upload past the
  limit). Counted by the API as uploads arrive, every result from 0. Counts only: never a
  value, a kind or a user. A run of `refused` means something is sending in a shape the app
  doesn't take (see [Apple Health](apple-health.md)).
- `terminator_changes_requests_total{result}`: `GET /changes` answers, by result: `changes`
  (what changed since the app's cursor) or `reset` (no cursor, one over 30 days old, or too
  much changed: the app pulls everything). Counted by the API, each from 0. A phone that keeps
  getting `reset` pulls everything each time, as before. `terminator_deletions_kept`: deletion
  records kept for it (30 days of deletions), counted at each scrape; and
  `terminator_deletions_purged_total` (`component="worker"`): those the worker cleared once
  over 30 days old. If `terminator_deletions_kept` only grows past 30 days of deletions, the
  worker isn't clearing them (see [Changes since a time](changes.md)).
- `terminator_bug_reports_total{source,result}`: bug reports the phone app sent
  (`POST /bug-reports`), by `source`, `user` (written by a person) or `crash_report` (sent by
  the app on its own, from a crash or hang iOS reported; since 0.85.0, before which every
  report counted without the label), and by result: `stored` (new), `duplicate` (sent again
  with a `client_id` already stored: nothing new), `rate_limited` (over a user's 10 a day of
  that source) or `full` (the user has 20 of that source stored already). Counted by the API,
  every source and result from 0; never who sent one or what it says. And
  `terminator_bug_reports_stored`: reports waiting for a superuser to read and delete them,
  counted at each scrape (a small table: at most 20 of each source a user). See
  [Bug reports](bug-reports.md).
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
[Prometheus alerts and dashboard](prometheus/index.md), as a file Prometheus can load, along with a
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
# Likewise the nightly syncs, while they've been on all day
terminator_strava_nightly_syncs_enabled == 1
  and on() min_over_time(terminator_strava_nightly_syncs_enabled[26h]) == 1
  and on() terminator_strava_nightly_syncs_enabled offset 26h == 1
  and on() terminator_strava_nightly_syncs_started_total
  and on() increase(terminator_strava_nightly_syncs_started_total[26h]) == 0
```

The requests are instrumented by
[prometheus-fastapi-instrumentator](https://github.com/trallnag/prometheus-fastapi-instrumentator),
recording into the app's own metrics (see `app/core/metrics.py`). Its in-progress gauge is off,
because it always registers on prometheus_client's global registry.

Only the API container has metrics. The worker and the migrate container never load them,
whatever `METRICS_ENABLED` says. The API runs as a single process, so its numbers are complete; if
it's ever run with several uvicorn workers, or as several instances behind a load balancer
(Cloud Run with more than one instance), each reports only its own HTTP, login and sign-up
counts and each scrape gets one of them. Counts kept in Redis are shared and stay right. See
[Hosting on Google Cloud](deploy/google-cloud.md#logs-and-metrics).

A scrape config for Prometheus:

```yaml
scrape_configs:
  - job_name: terminator
    metrics_path: /metrics
    scrape_interval: 30s
    scrape_timeout: 10s
    authorization:
      type: Bearer
      credentials_file: /etc/prometheus/terminator-api-key   # the key from `make api-key`
    static_configs:
      - targets: ["api.example.com:8847"]
```

**Every 30 seconds, with a 10-second timeout,** suits this app:

- The [suggested alerts](prometheus/index.md) look back at least 5 minutes, and the
  dashboard's panels use Grafana's `$__rate_interval` (at least four scrapes). Every 30 seconds
  gives each 5-minute window 10 samples. Don't go above 60 seconds: a 5-minute window would have
  too few for `rate()` to be dependable.
- Scraping more often shows nothing new. The counters move only when something happens (a
  sync, a login), and nothing an alert watches changes within seconds.
- Each scrape costs the app work: six Postgres queries (five with `STRAVA_FORGET_UNLISTED` off),
  two of them counts over every stored activity (`terminator_activities`,
  `terminator_activities_missing_details`), which grow with the table, and a few Redis reads. Every 10 seconds is three times the work of every 30 for the
  same picture. Checking the API key is cheap (one hash and a lookup).
- A scrape normally answers in well under a second, so 10 seconds (Prometheus's default) leaves
  plenty of room for a slow database. On Cloud Run scaled to one instance there's no cold start.
  With autoscaling from zero, a scrape that wakes the API may time out, but the next one gets
  the warm instance, and `TerminatorDown` waits 5 minutes.
- On Cloud Run, each scrape is also a billed request (a short one; see
  [Scaling and billing](deploy/google-cloud.md#scaling-and-billing)).
