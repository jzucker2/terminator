# Prometheus alerts for terminator

[`alerts.yml`](alerts.yml) holds suggested alerting rules for terminator's `/metrics`. They're
a starting point: keep the ones you want, and tune thresholds and severities to your server.
How to scrape terminator (the metrics API key, the scrape config) is in the main README's
[Metrics](../../README.md#metrics) section, along with what every metric means.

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

## What's in it

The rules come in three groups, one per `component`:

| Group | Alert | Fires when |
| --- | --- | --- |
| api | `TerminatorDown` | Prometheus can't scrape the API (down, or the API key was revoked or expired) |
| api | `TerminatorServerErrors` | A steady stream of 5xx responses |
| api | `TerminatorLoginRateLimited` / `TerminatorSignupRateLimited` | The login or sign-up rate limits were hit |
| worker | `TerminatorJobsFailing` | Jobs ran out of retries (Admin › Jobs can retry them) |
| worker | `TerminatorSyncBacklog` | Strava syncs have been piling up for 30 minutes |
| worker | `TerminatorSyncsFailing` / `TerminatorStravaEventsFailing` | Syncs or Strava webhook events keep raising |
| worker | `TerminatorFollowupsFailing` | Details, weather, air quality or webhook follow-ups keep failing |
| worker | `TerminatorDetailsRateLimited` | Strava rate-limited full details jobs |
| worker | `TerminatorDetailsOutOfSlots` | Backfills or the trickle used up `STRAVA_DETAILS_PER_DAY` for the days ahead |
| worker | `TerminatorTrickleNotStarting` | The nightly trickle has been on for over a day but hasn't started in it |
| worker | `TerminatorWebhookPaused` | A user's webhook was paused after repeated failed deliveries |
| infra | `TerminatorRedisUnavailable` | The API answers but can't read Redis, so jobs can't run |
| infra | `TerminatorCountersUnreadable` | A field of the worker's counts in Redis is damaged and being skipped |

`TerminatorCountersUnreadable` should never fire: only terminator writes the
`metrics:counters` hash. If it does, the API's logs name the bad field
(`counters.unreadable`); remove it with `redis-cli HDEL metrics:counters '<field>'` (in the
Redis container: `docker compose exec redis redis-cli HDEL ...`). Every other count is still
served meanwhile.

## The kinds of metrics

terminator's own metrics are named `terminator_` plus what they're about, and carry a
`component` label: `worker` for what jobs count (in Redis), `api` for what the API counts or
reads at each scrape. Everything is served by the API's `/metrics`, so that label, not the
scrape target, says where a number came from: filter on it in Grafana
(`{component="worker"}`). The HTTP metrics keep the instrumentator's standard names, and
`process_*` and `python_*` prometheus_client's, without the label.

A sample, one or two of each kind, as `/metrics` shows them (labels in alphabetical order, as
the exposition writes them). The full list is in the main README.

| Kind | Example | Use it with |
| --- | --- | --- |
| Counter, counted by the API as things happen | `http_requests_total{handler="/api/v1/activities",method="GET",status="200"} 42`<br>`terminator_auth_logins_total{component="api",result="failure",via="web"} 3` | `rate()`, `increase()` |
| Counter, counted by the worker in Redis, read at each scrape | `terminator_followups_total{component="worker",kind="details",result="fetched"} 120`<br>`terminator_strava_syncs_total{component="worker",kind="incremental",result="done"} 31` | `rate()`, `increase()` (a Redis loss is a reset, which both handle) |
| Histogram | `http_request_duration_seconds_bucket{handler="/api/v1/activities",le="0.1",method="GET"} 40` | `histogram_quantile()` |
| Gauge, counted from the database at each scrape | `terminator_users{component="api",state="active"} 4`<br>`terminator_activities{component="api",state="missing_details"} 950` | compare directly, `delta()` |
| Gauge, read from Redis at each scrape | `terminator_jobs{component="api",kind="strava_sync",source="strava",state="waiting"} 0`<br>`terminator_details_paused{component="api"} 0`, `terminator_details_slots_used{component="api"} 120` | compare directly, or against its limit (`terminator_details_slots_per_day`) |
| Info | `terminator_build_info{component="api",version="0.20.0"} 1` | joining the version onto other series |

Every series of a counter or gauge is reported from the start, at 0, so an alert on
`increase(...) > 0` works before the first event. Labels only ever come from small fixed sets
(results, kinds, states), never ids or names.
