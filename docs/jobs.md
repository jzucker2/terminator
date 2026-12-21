# Jobs


Syncs and webhook events run as background jobs.

**One sync per user at a time.** Strava's rate limit is shared by everyone using the app, so
`POST /strava/sync` won't queue a second sync while one is queued or running for you. It
returns that job instead, with `"already_queued": true`:

```json
{"job_id": "3f2a…", "status": "started", "already_queued": true, "full": false}
```

`full` says whether that job gets everything (since 0.73.0): asked for with `full=true`, or
the account's first sync (linking, or one before any sync has completed). It's about the job
returned, not what was asked, so it's how a client knows whether a full sync is coming. It's
`null` in the split second another request is still queueing that job (see below).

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
  you get a full sync, which covers more.) The answer's `full` says which kind the job is, as
  does `GET /jobs/{job_id}`'s `full` while it's queued or running (as it decided when it
  started, once it has; full if any attempt was, should it be retried) and after; `null` for jobs that aren't syncs. Its result says so
  too once it finishes (`"full": true` or `false`). A sync stopped by a relink or unlink
  reports `"aborted"` instead.
- To make sure a full resync happens (superusers only: `full=true` is a `403` for anyone else):

  ```text
  r = POST /strava/sync?full=true
  if not r.full:
      poll GET /jobs/{r.job_id} until status is "finished" or "failed"
      POST /strava/sync?full=true again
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

```js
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
- Strava webhook events (`strava_webhook`) belong to the user whose athlete they're about, when
  that athlete is linked here, so they show among the user's jobs too (GET /jobs, Integrations ›
  Recent jobs). Events for athletes nobody here has linked, and the nightly syncs' own job (the
  full syncs it queues are each user's), belong to no user: only superusers see them, with
  `all_users=true` (see [Superusers](admin.md#superusers)). Outbound webhook deliveries (`source`
  `webhooks`) belong to the webhook's owner, like syncs. Integrations and Admin › Jobs show each
  kind by its title ("Strava webhook events", "Webhooks", "Strava syncs").

**Retries.** Syncs and webhook events are retried after 1 minute, 15 minutes and 1 hour when
they fail or are interrupted (weather and air quality, from every source, after 1 minute, 10
minutes and 1 hour;
full details and gear after 15 minutes, 30 minutes and 1 hour).
Running one again is safe: writes are upserts, and full syncs resume (see
[Syncing](api.md#syncing)). A sync waiting for its retry shows as `scheduled` and still counts as
the user's one sync, so asking again returns it; the account page says it will try again. A
webhook event for an activity Strava no longer has (deleted or made private since) isn't a
failure, so it isn't retried.

**Admin › Jobs** (superusers; `GET /admin/jobs` in the API) shows every kind of job with how
many are waiting (queued, rate limited, scheduled for a retry), running, failed and finished,
across all users:

- **Retry failed** (`POST /admin/jobs/{kind}/retry-failed`) runs a kind's failed jobs again.
  Syncs, missing-lookups and details backfills go back through the one-per-user rule, so
  retrying never starts a second sync for a user who already has one; their failed copies are
  removed. Details jobs go back spaced out (see [Full details](full-details.md)). Only kinds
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
  [Looking up missing](follow-ups.md#looking-up-missing-weather-and-air-quality)).
- **Get full details for everyone** (10, 50 or 100), on the "Full details for the last N"
  card (see [Full details](full-details.md)). The nightly trickle's runs show on their own
  card ("Full details overnight"); it's set on the Users and invites page.

## How jobs run, and what happens when something fails

Three services do the work, and each keeps a different part of it:

- **API** (`api`): answers requests and **queues** jobs (a sync after linking Strava or the
  Sync button, a webhook event). It never runs them, and it holds nothing a job needs.
- **Worker** (`worker`, `python -m app.worker`): **runs** jobs, one at a time per worker
  process: Strava syncs (a backfill pages through years of activities), webhook events, and
  the follow-ups for new activities (full details, weather, air quality, outbound webhooks,
  push notifications), gear jobs (one bike or pair of shoes fetched from Strava after a
  webhook event, after an edit moved an activity to other gear (both pairs' distances
  change), or asked for with "Refresh gear" or `POST /gear/refresh`),
  which it queues itself from inside a sync, and full details backfills, and starts the
  nightly full details trickle, the nightly syncs (if `STRAVA_NIGHTLY_SYNCS` is on and the Strava webhook off), and
  each hour's look for injury check-in reminders that are due (with APNs set up), from
  its maintenance, which also clears deletion records over 30 days old, at most once an hour
  ([Changes since a time](changes.md#how-long-deletions-are-kept)). It also runs RQ's
  scheduler, which queues jobs whose time has come: retries, backfills' spaced-out
  details jobs, and runs' [post-run stretch](post-run-stretch.md) reminders. It's RQ's worker with shorter timings (`app/worker/worker.py`): while a job runs it
  renews a 90-second heartbeat every 30 seconds, and every minute, busy or idle, it looks for
  jobs whose heartbeat has expired (their worker died).
- **Redis** (`redis`): **holds** the jobs: the queue, each job's status and result, the "one
  sync per user" claims, short locks that make queueing a job with a fixed id (an
  activity's follow-ups) one step, so two requests at once queue it once, the `RateLimit` slots, jobs scheduled for later, and when the next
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
| Strava fails during a deletion check (with `STRAVA_FORGET_UNLISTED`) | The check saves what it learned every 20 activities. A rate limit or a refused token fails it after saving, and it's retried like a sync, carrying on with what's still marked; one run at a time per user (its own claim). An error about one activity leaves just that one marked; the check carries on with the rest, then fails so its retries ask about those again. If they run out, it's a failed job (Admin › Jobs can retry it), and the next sync that marks anything queues a new check. The sync that queued it has already finished and isn't affected. |
| Strava rate-limits a details job | It fails and is retried after 15 minutes, 30, then an hour, and for 15 minutes other details jobs fail without asking Strava (and are retried the same way), so a backfill doesn't spend requests on refusals. Out of retries it's failed; **Retry failed** (spaced out like a backfill) or another backfill gets it later. |
| Strava's own count of the day's reads is near its limit | A details job with a start time (a backfill's, the trickle's, `details-job`, a retried one) reads Strava's count from its last answer to anyone (Redis) before asking; within `STRAVA_DETAILS_READ_MARGIN` of the limit it doesn't call Strava, and queues itself again under its other id (`details-<activity id>-later`, or back to `details-<activity id>`) at a start time after midnight UTC, and ends as `deferred`. If no start time is free for two days, it fails and is retried like a rate-limited one. If Redis loses that count, it reads as 0 until Strava's next answer, and only our own count applies. New activities' details don't check it. |
| Strava rate-limits or fails a gear job | Gear jobs run one at a time (asking again while one waits adds nothing; while one runs, another waits after it) and pause with details jobs: a rate limit pauses both for 15 minutes, and either kind waits out the pause without asking Strava. A failed one is retried after 15 minutes, 30, then an hour; out of retries it's failed (**Retry failed** runs it again), and syncs catch up: the next one fetches the gear an activity moved to (its activities changed since), and a full sync fetches all gear. |
| APNs fails while sending a push notification (5xx, 429, no answer) | The job sends to each of the user's devices (a run's two notifications, shoes and name, each to every device whose app reads the payload's version), then fails if any couldn't be reached, and is retried after 1, 5 and 30 minutes; a device that had one already gets it again, replacing it (same collapse id). Apple refusing the key, the payload or a device's token isn't retried (an unknown token is dropped); a refused key also stops the job sending to anything else. Its provider token (one per 40 minutes) is kept in Redis; if Redis loses it, the next job makes a new one, which Apple may refuse as too soon after the last, so that job is retried like an outage. An activity's notifications asked for again (`push-again-<activity id>`), and a run's stretch reminder (`push-stretch-<activity id>`, handing over to `push-stretch-<activity id>-details` if the run's details job is still pending, since RQ's scheduler ignores a scheduled job's dependencies), are retried the same way; a stretch reminder whose window passes meanwhile isn't sent (`too_late`). A check of the key from Admin (`apns-check-production`, `apns-check-sandbox`) isn't retried: if APNs can't be reached it fails, and the page says so. See [Push notifications](push-notifications.md#when-something-fails). |
| No worker running when backfill jobs were due | They wait in Redis, and the scheduler queues them all once a worker is back, so they run one after another (one at a time, not spaced out). |
| No worker running at 2am (the nightly syncs, if `STRAVA_NIGHTLY_SYNCS` is on and the Strava webhook off) | As for the trickle below: the first maintenance run once a worker is back queues that day's `nightly_syncs` job, any time until midnight, and a day with no worker at all is skipped (deletions on Strava then wait for the next night: still within Strava's 48 hours if the worker is back the next day). If queueing it fails, the next maintenance run tries again; the job itself is retried like a sync. It queues a full sync per linked account through each user's sync claim and the syncs' rate limit, so running it twice queues nothing more, and a user whose sync is already queued or running is left to it. With `STRAVA_FORGET_UNLISTED` on, each full sync that lists everything marks what Strava didn't list, and queues a deletion check, which deletes only what Strava confirms is gone (a sync that fails partway marks nothing; its retry resumes). |
| No worker running when a stretch reminder is due | It stays scheduled in Redis; the scheduler queues it once a worker is back. When it runs it checks the run's window again: one whose window has passed isn't sent (`too_late`), and one whose run has a stretch by then isn't either (`stretched`). |
| No worker running at a user's check-in reminder hour | The first maintenance run once a worker is back queues that hour's look (`queue_check_in_reminders`, a Redis key per UTC hour, removed again if queueing fails), which finds every user whose hour has passed on their day (in their time zone) without a reminder, so theirs goes then, the same day; a day with no worker at all is skipped. Each user gets at most one a day (a Redis claim per user and day, removed again if queueing fails). The reminder job (`push-check-in-<user id>-<day>`) is retried like a push notification, and checks again when it runs: one that runs after midnight (`too_late`), after they've checked in (`checked_in`) or after another job sent one that day (`already_sent`) sends nothing; its own retry, after a phone couldn't be reached, sends to every phone again (the same collapse id replaces it where it arrived), and so does retrying a failed one by hand (Admin › Jobs) the same day. |
| A sync the user started completes, and queueing its notification fails | The sync isn't failed for it (its work is done): it's logged, and nothing is sent. The notification job (`push-sync-done-<sync job id>`, one per sync) is retried like a push notification once queued. Its count is of the new activities every attempt of the sync stored (a running count in Redis for a day; if Redis can't give it, the last attempt's). A sync retried by hand (Admin › Jobs) is a new job, so it counts only what it finds itself. A sync that fails, or is retrying, sends none; a retried one that then completes does. |
| No worker running for a while (clearing deletion records) | Deletion records over 30 days old just wait: the first maintenance run once a worker is back clears them (at most once an hour, a Redis key, removed again if the delete fails so the next run tries again). Nothing depends on them going on time: `GET /changes` never reads past 30 days. |
| No worker running at 3am (the overnight trickle) | The first maintenance run once a worker is back queues that day's trickle, any time until midnight; a day with no worker at all is skipped, not made up. If Redis loses the day's key, the trickle can run twice that day, still within `STRAVA_DETAILS_PER_DAY`. If queueing it fails, the next maintenance run (a minute later) tries again; if the trickle job itself fails, it's retried like a follow-up (after 1, 10 and 60 minutes). Each run claims its share of the night's number in Redis before queueing (atomically) and gives back what it didn't queue, so a retry, or a second run that night, only queues what's left; a worker killed partway leaves that night short, never over. |
| "Look up missing" finds more older activities than the hour allows (`AIRNOW_HISTORY`, `OPEN_METEO_HISTORY`) | Each source on its own (AirNow's and Open-Meteo's numbers never mix): it claims what's left of the hour's `AIRNOW_HISTORY_PER_HOUR` (or `OPEN_METEO_HISTORY_PER_HOUR`) in Redis (atomically) before queueing, newest activities first, and gives back what it didn't queue (a lookup already pending, or an error partway), so presses that overlap never queue more than the hour's number between them. The rest aren't queued anywhere: they're `deferred`, and found again by the next press after the hour (UTC). Each older activity queued is marked in Redis for 30 days (set only if not there yet, so overlapping presses queue it once), and left out of presses meanwhile, so one that finds nothing or fails for good isn't asked about at every press. Its job removes the mark if it skips without asking AirNow; an error while queueing removes it too. If Redis loses the marks, each is asked about once more. If Redis loses the hour's count, that hour can queue up to its number again; the lookups still run one at a time. |
| Redis loses what a "Look up missing" press queued (a restart without persistence) | The lookups still run if their jobs survived; only following them is lost: `GET /activities/conditions/lookup-missing` answers 404 until the next press. |
| Redis restarts, API and worker keep going | Queued jobs survive, though up to about the last second of changes can be lost. A job running at that moment may lose its connection and fail; it's then retried, or found by the check above if its state was lost. A lost claim only means the next request queues a fresh sync. The counts for `/metrics` (in Redis) lose the same second at most; a count that can't be written is skipped, never failing the job it counts. Counting calls to Strava gives up on Redis within about a second (half a second to connect, half to answer), so a hung Redis doesn't hold up renames and edits either. The containers restart on their own (`unless-stopped`). |
| API and worker update, Redis doesn't | Fine. One catch: a job queued by the old version runs on the new one, so it fails if its function was renamed or removed. Keep job functions' names, or keep the old name working for a release. |
| Redis updates, API and worker don't | Fine; the image is pinned to `redis:8-alpine`. |
| Database changes | The `migrate` service runs before the API and worker start. |

**On Google Cloud** ([Hosting on Google Cloud](deploy/google-cloud.md)), three rows differ:

- **Worker updates during a sync**: Cloud Run asks the worker to stop, then stops it after
  about 10 seconds rather than 60, so the batch in progress is more often cut short. The job is
  found and retried like the row after it, and a full sync resumes.
- **Redis**: Memorystore (Basic tier) saves a snapshot every hour, not every second. If it
  fails or is moved (Google's maintenance), up to that hour of changes can be lost: jobs queued
  meanwhile, claims, scheduled details jobs and stretch reminders. Activities already saved aren't affected; a
  lost sync only needs the Sync button again, and a lost backfill another backfill.
- **Database changes**: `deploy.sh` runs the migrations as a Cloud Run job, and deploys the new
  version only once they succeed.

**Jobs aren't lost.** They live in Redis, not in the API or worker containers, and an
interrupted one is found within minutes and retried; a full sync picks up where it stopped.
`tests/test_job_recovery.py` covers it with a real (fake-Redis) worker: a job abandoned
mid-run is retried or failed, its rate-limit slot and claim are freed or held as described,
and a lost claim or job doesn't block the next sync. `tests/test_sync_resume.py` covers
resuming. Checked once by hand against a real Redis too (not in the suite: it takes
minutes): a worker killed mid-job while the only other worker ran a long job was found and
retried after about 2 minutes. A real Redis restart isn't tested.

## Why RQ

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
