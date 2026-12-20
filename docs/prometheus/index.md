# Prometheus alerts and a Grafana dashboard for terminator

[`alerts.yml`](alerts.yml) holds suggested alerting rules for terminator's `/metrics`, and
[`grafana-dashboard.json`](grafana-dashboard.json) a dashboard for them. They're a starting
point: keep the alerts you want, and tune thresholds and severities to your server.
How to scrape terminator (the metrics API key, the scrape config) is in
[Metrics](../metrics.md), along with what every metric means.

## Using them

1. Copy `alerts.yml` next to your Prometheus config, e.g. `/etc/prometheus/terminator-alerts.yml`.
2. Check it: `promtool check rules /etc/prometheus/terminator-alerts.yml`. (In this repo,
   `make alerts-check` does that with Prometheus's Docker image, and also runs the rule tests
   in [`alerts.test.yml`](alerts.test.yml) with `promtool test rules`; CI runs both on every
   pull request.)
3. Load it from `prometheus.yml`, and reload Prometheus:

   ```yaml
   rule_files:
     - /etc/prometheus/terminator-alerts.yml
   ```

4. Route the alerts with Alertmanager (email, Slack, ntfy, ...) on their labels: `component`
   (`api`, `worker` or `infra`: what needs looking at) and `severity` (`critical`,
   `warning`, `info`).

The rules assume the scrape job is called `terminator` (`up{job="terminator"}`); change it if
yours isn't.

**One API instance.** The alerts and the dashboard assume one API process behind the scrape
target, as in the compose stack. With more than one (Cloud Run with more than one instance,
several replicas behind a load balancer, or several uvicorn workers), each scrape reaches one
of them, and the numbers each counts in its own process jump between their totals:
`http_requests_total` and the request durations, `terminator_auth_logins_total`,
`terminator_auth_signups_total`, `terminator_auth_logouts_everywhere_total`,
`terminator_apple_health_samples_total`, `terminator_bug_reports_total` and
`terminator_changes_requests_total`, and `process_*` and `python_*`. Then these need changing before they can be trusted:

- the alerts `TerminatorServerErrors`, `TerminatorLoginRateLimited`,
  `TerminatorSignupRateLimited`, `TerminatorBugReportReceived`,
  `TerminatorCrashReportReceived` and `TerminatorStravaWebhookRefused`;
- the dashboard's panels "Requests by status", "Logins", "Sign-ups", "Apple Health samples",
  "Bug reports" and "Changes since a time"
  (API row), and the
  refused requests in "Strava webhook events" (Jobs row).

Possible changes then: scrape each instance on its own, where the platform gives each one an
address (each is then a series with its own `instance` label, and `sum()` adds them up; Cloud
Run gives none), or take requests and errors from the platform's own metrics (Cloud
Monitoring on Cloud Run). Everything else, kept in Redis or the database,
is right whichever instance answers. See
[Hosting on Google Cloud](../deploy/google-cloud.md#logs-and-metrics).

On Cloud Run, run exactly one: `SCALING=1` in `scripts/gcp/local.env` (every deploy sets
it), or `scripts/gcp/deploy.sh ... --scaling 1` once (later deploys keep it); see
[Scraping? Run one API instance](../deploy/google-cloud.md#scraping-run-one-api-instance). It
matters most with the Strava webhook on: its events come in bursts, which
can start a second instance while the maximum is above 1 (the guide's
[logs and metrics](../deploy/google-cloud.md#logs-and-metrics) has the details).

## What's in it

The rules come in three groups, one per `component`:

| Group | Alert | Fires when |
| --- | --- | --- |
| api | `TerminatorDown` | Prometheus can't scrape the API (down, or the API key was revoked or expired) |
| api | `TerminatorServerErrors` | A steady stream of 5xx responses |
| api | `TerminatorLoginRateLimited` / `TerminatorSignupRateLimited` | The login or sign-up rate limits were hit |
| api | `TerminatorBugReportReceived` | A bug report a person wrote arrived from the phone app (info: read it on Admin) |
| api | `TerminatorCrashReportReceived` | The phone app sent a crash report on its own, for a user who turned on "Send crash reports" (info: read it on Admin) |
| api | `TerminatorStravaWebhookRefused` | The Strava webhook refused requests: a wrong token or another subscription (Strava's, after a change without subscribing again, or someone guessing) |
| worker | `TerminatorJobsFailing` | Jobs ran out of retries (Admin › Jobs can retry them) |
| worker | `TerminatorSyncBacklog` | Strava syncs have been piling up for 30 minutes |
| worker | `TerminatorSyncsFailing` / `TerminatorStravaEventsFailing` | Syncs or Strava webhook events keep raising |
| worker | `TerminatorDetailsFetchesFailing` | Full details jobs keep raising |
| worker | `TerminatorGearFetchesFailing` | Gear jobs keep raising |
| worker | `TerminatorConditionsLookupsFailing` | Weather or air quality lookups keep raising |
| worker | `TerminatorWebhookDeliveriesFailing` | Webhook deliveries keep failing on terminator's side (not receivers' errors) |
| worker | `TerminatorPushKeyRefused` | Apple refused the APNs key (a notification, a stretch reminder, a sync finishing or a check-in reminder found it), so no push notification reaches anyone (`make apns-check`) |
| worker | `TerminatorStravaRateLimited` | Strava answered 429 (one of its rate limits is used up), by caller |
| worker | `TerminatorStravaRateLimitNear` | Over 90% of one of Strava's rate limits (15 minutes or daily) is used |
| worker | `TerminatorStravaErrors` | Strava's API keeps answering with 5xx |
| worker | `TerminatorDetailsOutOfSlots` | Backfills or the trickle used up `STRAVA_DETAILS_PER_DAY` for the days ahead |
| worker | `TerminatorDetailsWaitingForStrava` | Strava's own count of the day's reads came within `STRAVA_DETAILS_READ_MARGIN` of its limit, so details jobs waited for midnight UTC |
| worker | `TerminatorTrickleNotStarting` | The nightly trickle has been on for over a day but hasn't started in it |
| worker | `TerminatorUnlistedNotChecked` | Activities a sync didn't list have waited over a day for their deletion check (`STRAVA_FORGET_UNLISTED`): the checks keep failing on them, or aren't running |
| worker | `TerminatorNightlySyncsNotStarting` | The nightly syncs (`STRAVA_NIGHTLY_SYNCS`, with the Strava webhook off) have been on for over a day, but haven't started in it (they're how activities deleted on Strava are found) |
| worker | `TerminatorWebhookPaused` | A user's webhook was paused after repeated failed deliveries |
| infra | `TerminatorRedisUnavailable` | The API answers but can't read Redis, so jobs can't run |
| infra | `TerminatorCountersUnreadable` | A field of the counts in Redis is damaged and being skipped |

The Strava alerts are in the worker group, where most calls to Strava are made, but count the
API's calls too (`link`, `rename`, `edit`, ...: the `caller` label says which). Strava's rate
limits are shared by every user of the server.

Every alert has tests in [`alerts.test.yml`](alerts.test.yml) that make it fire and keep it
quiet; `tests/test_prometheus_alerts.py` fails when one is missing. In 0.21.0
`TerminatorDetailsRateLimited` became `TerminatorStravaRateLimited`, for any caller, and
`TerminatorFollowupsFailing` one alert per kind of follow-up.

`TerminatorCountersUnreadable` should never fire: only terminator writes the
`metrics:counters` hash. If it does, the API's logs name the bad field
(`counters.unreadable`); remove it with `redis-cli HDEL metrics:counters '<field>'` (in the
Redis container: `docker compose exec redis redis-cli HDEL ...`). Every other count is still
served meanwhile.

## The kinds of metrics

terminator's own metrics are named `terminator_` plus what they're about, and carry a
`component` label: `worker` for what jobs count (in Redis), `api` for what the API counts or
reads at each scrape. Calls to Strava are counted by both, each with its own `component`. Everything is served by the API's `/metrics`, so that label, not the
scrape target, says where a number came from: filter on it in Grafana
(`{component="worker"}`). The HTTP metrics keep the instrumentator's standard names, and
`process_*` and `python_*` prometheus_client's, without the label.

A sample, one or two of each kind, as `/metrics` shows them (labels in alphabetical order, as
the exposition writes them). The full list is in the [metrics reference](../reference/metrics.md).

| Kind | Example | Use it with |
| --- | --- | --- |
| Counter, counted by the API as things happen | `http_requests_total{handler="/api/v1/activities",method="GET",status="200"} 42`<br>`terminator_auth_logins_total{component="api",result="failure",via="web"} 3` | `rate()`, `increase()` |
| Counter, counted by the worker in Redis, read at each scrape | `terminator_details_fetches_total{component="worker",result="fetched"} 120`<br>`terminator_strava_syncs_total{component="worker",kind="incremental",result="done"} 31` | `rate()`, `increase()` (a Redis loss is a reset, which both handle) |
| Counter, counted in Redis by whichever process did it | `terminator_strava_responses_total{caller="sync",component="worker",endpoint="/athlete/activities",status="200"} 87`<br>`terminator_strava_responses_total{caller="rename",component="api",endpoint="/activities/{id}",status="200"} 2` | `rate()`, `increase()`; `sum by (component)` for each process |
| Histogram | `http_request_duration_seconds_bucket{handler="/api/v1/activities",le="0.1",method="GET"} 40` | `histogram_quantile()` |
| Gauge, counted from the database at each scrape | `terminator_users{component="api",state="active"} 4`<br>`terminator_activities_missing_details{component="api"} 950` | compare directly, `delta()` |
| Gauge, read from Redis at each scrape | `terminator_jobs{component="api",kind="strava_sync",source="strava",state="waiting"} 0`<br>`terminator_details_paused{component="api"} 0`, `terminator_details_slots_used{component="api"} 120` | compare directly, or against its limit (`terminator_details_slots_per_day`) |
| Gauge, a limit and its use beside it | `terminator_strava_rate_limit{component="api",scope="read",window="daily"} 1000`<br>`terminator_strava_rate_limit_used{component="api",scope="read",window="daily"} 312` | divide: `..._used / terminator_strava_rate_limit` |
| Info | `terminator_build_info{component="api",version="0.21.0"} 1` | joining the version onto other series |

Every series of a counter or gauge is reported from the start, at 0, so an alert on
`increase(...) > 0` works before the first event. Labels only ever come from small fixed sets
(results, kinds, states), never ids or names.

## The Grafana dashboard

[`grafana-dashboard.json`](grafana-dashboard.json) has rows for an overview (up, version,
users, activities), the API (requests by status, the slowest routes, logins, sign-ups and
Apple Health samples received),
jobs (by state, failures, syncs, Strava webhook events, weather and air quality lookups,
webhook deliveries, push notifications), Strava's API (answers by status, caller and endpoint, rate limits used,
429s), full details (today's quota, the nightly trickle, what was queued or refused, details
jobs' results, pauses and activities still missing details), and webhooks and Redis.

Import it in Grafana (Dashboards › New › Import, upload the file), then pick your Prometheus
data source at the top. The `job` box is the scrape job's name (`terminator`, as in the
scrape config in [Metrics](../metrics.md)). Its uid is `terminator`, so importing a newer copy
replaces it.
`tests/test_prometheus_alerts.py` checks that every panel uses only metrics `/metrics` serves
and that panels don't overlap.
