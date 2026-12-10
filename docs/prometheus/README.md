# Prometheus alerts for terminator

[`alerts.yml`](alerts.yml) holds suggested alerting rules for terminator's `/metrics`. They're
a starting point: keep the ones you want, and tune thresholds and severities to your server.
How to scrape terminator (the metrics API key, the scrape config) is in the main README's
[Metrics](../../README.md#metrics) section, along with what every metric means.

## Using them

1. Copy `alerts.yml` next to your Prometheus config, e.g. `/etc/prometheus/terminator-alerts.yml`.
2. Check it: `promtool check rules /etc/prometheus/terminator-alerts.yml`. (In this repo,
   `make alerts-check` does that with Prometheus's Docker image, and CI runs it on every pull
   request.)
3. Load it from `prometheus.yml`, and reload Prometheus:

   ```yaml
   rule_files:
     - /etc/prometheus/terminator-alerts.yml
   ```

4. Route the alerts with Alertmanager (email, Slack, ntfy, ...). Each has a `severity` label
   (`critical`, `warning`, `info`) to route on.

The rules assume the scrape job is called `terminator` (`up{job="terminator"}`); change it if
yours isn't.

## What's in it

| Alert | Fires when |
| --- | --- |
| `TerminatorDown` | Prometheus can't scrape the API (down, or the API key was revoked or expired) |
| `TerminatorRedisUnavailable` | The API answers but can't read Redis, so jobs can't run |
| `TerminatorServerErrors` | A steady stream of 5xx responses |
| `TerminatorCountersUnreadable` | A field of the worker's counts in Redis is damaged and being skipped |
| `TerminatorJobsFailing` | Jobs ran out of retries (Admin › Jobs can retry them) |
| `TerminatorSyncBacklog` | Strava syncs have been piling up for 30 minutes |
| `TerminatorSyncsFailing` / `TerminatorStravaEventsFailing` | Syncs or Strava webhook events keep raising |
| `TerminatorDetailsRateLimited` | Strava rate-limited full details jobs |
| `TerminatorDetailsOutOfSlots` | Backfills or the trickle used up `STRAVA_DETAILS_PER_DAY` for the days ahead |
| `TerminatorTrickleNotStarting` | The nightly trickle is on but hasn't started in over a day |
| `TerminatorFollowupsFailing` | Details, weather, air quality or webhook follow-ups keep failing |
| `TerminatorWebhookPaused` | A user's webhook was paused after repeated failed deliveries |
| `TerminatorLoginRateLimited` / `TerminatorSignupRateLimited` | The login or sign-up rate limits were hit |

`TerminatorCountersUnreadable` should never fire: only terminator writes the
`metrics:counters` hash. If it does, the API's logs name the bad field
(`counters.unreadable`); remove it with `redis-cli HDEL metrics:counters '<field>'` (in the
Redis container: `docker compose exec redis redis-cli HDEL ...`). Every other count is still
served meanwhile.

## The kinds of metrics

A sample, one or two of each kind, as `/metrics` shows them. The full list is in the main
README.

| Kind | Example | Use it with |
| --- | --- | --- |
| Counter, counted by the API as things happen | `http_requests_total{method="GET",handler="/api/v1/activities",status="200"} 42`<br>`auth_logins_total{via="web",result="failure"} 3` | `rate()`, `increase()` |
| Counter, counted by the worker in Redis, read at each scrape | `followups_total{kind="details",result="fetched"} 120`<br>`strava_syncs_total{kind="incremental",result="done"} 31` | `rate()`, `increase()` (a Redis loss is a reset, which both handle) |
| Histogram | `http_request_duration_seconds_bucket{method="GET",handler="/api/v1/activities",le="0.1"} 40` | `histogram_quantile()` |
| Gauge, counted from the database at each scrape | `users{state="active"} 4`<br>`activities{state="missing_details"} 950` | compare directly, `delta()` |
| Gauge, read from Redis at each scrape | `jobs{source="strava",kind="strava_sync",state="waiting"} 0`<br>`details_paused 0`, `details_slots_today 120` | compare directly, or against its limit (`details_slots_per_day`) |
| Info | `app_info{version="0.20.0"} 1` | joining the version onto other series |

Every series of a counter or gauge is reported from the start, at 0, so an alert on
`increase(...) > 0` works before the first event. Labels only ever come from small fixed sets
(results, kinds, states), never ids or names.
