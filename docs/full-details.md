# Full details

Syncs page through Strava's activity *summaries*, which lack calories, temperature, perceived
exertion and the description, and in `raw` the laps, splits, best efforts, segment efforts
and photos. Those come only from an activity's full details: one Strava call per activity.
Strava's read limit (about 100 every 15 minutes and 1,000 a day, shared by everyone using the
app) is what shapes how they're fetched:

- **New activities get them by themselves.** Each new activity that started within
  `FOLLOWUP_MAX_AGE_DAYS` gets a details job (`fetch_details`, job id
  `details-<activity id>`), so a full sync of years of activities doesn't spend thousands of
  calls. One from a [Strava webhook event](strava-webhook.md) was
  fetched in full already, so it gets none. [Outbound webhooks](webhooks.md)
  wait for it, so they include calories and the description. A deactivated user's get none
  (Strava's limits are shared), and backfills skip their activities.
- **One at a time.** Details jobs run one at a time across all users (an RQ `RateLimit`).
  When Strava's rate limit is used up, the job is retried after 15 minutes, 30 minutes and
  1 hour, and for the next 15 minutes other details jobs fail without asking Strava (they're
  retried the same way). Other failures (Strava down) are retried the same way too. An
  activity Strava no longer has, one whose athlete was unlinked, or one whose athlete took
  back the app's access on Strava (`revoked`: link Strava again) isn't a failure, so it isn't
  retried. **Retry failed** in Admin › Jobs puts failed details jobs back spaced out like a
  backfill's, not all at once (any it finds no start time for stay failed).
- **On one activity:** the activity page's "Get full details from Strava" (or "Refresh
  details") fetches them at once; if Strava's rate limit is used up it queues a details job
  instead and says so, and the page says when one is queued. In the API,
  `POST /activities/{id}/fetch-details` waits for them, and
  `POST /activities/{id}/details-job` queues the job (`202`; poll `GET /jobs/{job_id}`,
  whose result is `fetched`, `had_details`, `gone`, `inactive`, `not_linked` or `revoked`, or
  `deferred` when it moved to after midnight UTC for Strava's daily reads (below): asking
  again returns the job it moved to).
  The job takes a start time like a backfill's (below), so asking for many one by one can't
  use up Strava's limits either: it may be `scheduled`, and when every start time for the
  next two days is taken the answer is `429`.
- **The last N (a backfill):** Settings › Full details (10, 50 or 100; it says how many of
  yours have none), or `POST /activities/details/backfill` `{"count": 100}`. Superusers:
  Admin › Jobs › Get full details for everyone, or `POST /admin/details/backfill`, which
  takes the newest activities without them whoever they belong to. Either queues one
  `backfill_details` job (one per user, or one for everyone, at a time; asking again returns
  it with `"already_queued": true`), which chooses the newest activities without full details,
  or with outdated ones (below), **from what's stored, without calling Strava** (only those of
  a linked athlete), passing over ones with a details job pending (however many an earlier backfill
  still has scheduled), so asking again takes the next ones. At most 100 a run. An activity
  Strava no longer has (deleted since it synced) is marked (`details_gone_at`, not in the
  API) and never chosen again, so it can't keep spending Strava calls; fetching its details
  on its page clears the mark.
- **Every night, by themselves (off by default).** Admin › Full details overnight, or
  `PATCH /admin/details-trickle` `{"per_night": 50}` (0 to 1,000; `0` is off). From 3am in
  the server's `TIMEZONE`, the first worker maintenance run (every minute, busy or idle) queues
  one `trickle_details` job, once a day however many workers there are (a key per date in
  Redis). It's a backfill for everyone that takes users in turn: each user's newest activity
  without full details, then each one's next, and so on, so one big account can't take the
  night. It reads the setting when it runs, so turning it off stops one not started yet;
  turned on after 3am, today's starts within a minute. Its jobs are spaced and capped like any
  backfill's (below), but it takes at most `STRAVA_DETAILS_TRICKLE_PERCENT` (default 67) of
  a day's `STRAVA_DETAILS_PER_DAY`, counting everyone's start times, and only in the UTC day it
  runs in, so the rest of that day is kept for people's own backfills and details requests;
  what doesn't fit is left for the next night. A night's number above that share (201 of 300
  by default) counts as the share. (Start times are handed out one after another,
  so if the trickle booked later days, people's own would queue behind it.)
- **Backfills are spaced out, and capped by the day.** Their details jobs (and the API's
  `details-job`, and failed ones put back by **Retry failed**) get start times 20 seconds
  apart (45 every 15 minutes), one after another across every backfill and user, so syncs
  keep more than half of Strava's 15-minute allowance: 100 take about 35 minutes. At most
  `STRAVA_DETAILS_PER_DAY` (default 300) start in a UTC day, the day Strava's daily limit
  counts; once a day's are given out, the next start at midnight UTC. None is given more than
  two days ahead: activities a backfill chose that get no start time are left for a later
  run (its result counts them, `no_slot`). The jobs wait as `scheduled` until their time.
  Full details for new activities and the button's own fetch don't wait for these or count
  towards the day's.
- **Strava's own count comes first.** Our count of start times sees only details jobs, and
  starts again if Redis loses its data, while Strava's daily read limit counts every call:
  syncs, renames, gear, webhook events. Every Strava answer says how much of it is used
  (`X-ReadRateLimit-Usage`, stored by the [metrics](metrics.md) hook), so a details job with a
  start time reads that before asking: if the day's use is within
  `STRAVA_DETAILS_READ_MARGIN` (default 150) of the limit, it doesn't call Strava, and moves to
  a start time after midnight UTC instead (its result is `deferred`, and while it waits its
  job id ends in `-later`). That keeps the last 150 reads of the day for everything else. Until
  Strava has answered that day, its count reads as 0 and only ours applies. New activities'
  details and the button's own fetch don't check it.

**Settings.**

| Setting | Default | What it does |
| --- | --- | --- |
| `STRAVA_DETAILS_PER_DAY` | `300` | At most this many details jobs with a start time start in a UTC day |
| `STRAVA_DETAILS_READ_MARGIN` | `150` | Those jobs ask Strava only while its count of the day's reads is more than this many short of its daily limit; `0` uses all of it, and one at or above the limit (about 1,000) stops them altogether |
| `STRAVA_DETAILS_TRICKLE_PERCENT` | `67` | The nightly trickle's share of each day's `STRAVA_DETAILS_PER_DAY` (67: 201 of 300); `0` leaves it none, `100` all of it |

They're environment variables: in `.env` (`.env.example`, or the server one,
[env.example](deploy/env.example)), then recreate the API and worker; on Google Cloud,
`scripts/gcp/settings.sh --project ... --region ... STRAVA_DETAILS_READ_MARGIN=200` sets one on
both (see [Google Cloud](deploy/google-cloud.md)). Admin › Settings shows their values.

Once stored, full details stay: later syncs (summaries) never clear them, and
`details_fetched_at` says when they were fetched.

**Details versions.** `details_version` says which version of what we take from full details
stored them (`DETAILS_VERSION` in `app/services/strava.py`, now 1). When a release starts
taking more from them (a new column, say), it bumps that number, and every activity whose
details are older counts as missing again: Settings' count includes them, the activity page
says they'll be fetched again, and backfills and the nightly trickle fetch them like ones that
never had any (newest first), at the same spaced, capped pace. Nothing is fetched just because
of the upgrade: turn on the trickle, or run a backfill, to catch up. Details fetched before
versions existed are version 1.

**Known limits:**

- **Retries aren't counted** in `STRAVA_DETAILS_PER_DAY`, only the start times given out. A
  job that keeps failing for reasons other than Strava's rate limit (which pauses details
  jobs instead) makes up to 4 calls: its try and 3 retries.
- **A start time counts even if no call is made.** A backfill's job for an activity that got
  its details another way meanwhile (the button, say) ends as `had_details` without asking
  Strava, but its start time still counts towards the day.
- **Settings' count includes activities already queued.** "N of yours have none yet" drops
  only as their jobs run, not when a backfill is pressed.
- **No worker, then a burst.** Jobs that fell due while no worker was running all run back to
  back once one starts (see the failure modes table in
  [How jobs run](jobs.md#how-jobs-run-and-what-happens-when-something-fails)).
- **Lost Redis data resets the day's count.** If Redis loses its data, the day's count starts
  again from zero, so that day can go over the cap. Strava's own count still stops details
  jobs at `STRAVA_DETAILS_READ_MARGIN`, once Strava has answered a call that day.
- **Strava's count is only as fresh as its last answer.** A details job reads what Strava
  said at its last answer to anyone; with nothing else calling Strava, each details job's own
  answer updates it, so at most one call goes past the margin.
- **Once one waits for midnight, the rest of the day's do too.** Start times are handed out
  one after another, and a job that moves past midnight UTC takes the next one after it. So
  every details job booked after that, a person's own backfill or details request included,
  also starts after midnight, even if our own count for the day has room left. That's on
  purpose: Strava's reads for the day are nearly gone anyway.
- **A margin as big as Strava's limit stops them.** If `STRAVA_DETAILS_READ_MARGIN` is at or
  above Strava's daily read limit (about 1,000 for most apps), Strava's count is always within
  it, so every details job with a start time waits for midnight, every day, and none ever
  asks Strava. `TerminatorDetailsWaitingForStrava` then fires every day. New activities'
  details and the button's own fetch still work. Keep the margin well below the limit (the
  default, 150, leaves 850).
- **A revoked athlete is chosen again.** An athlete who took back the app's access on Strava
  stays linked here unless the [Strava webhook](strava-webhook.md)
  tells us (it unlinks them). Until then, backfills keep choosing their activities. Each job
  ends as `revoked` after one refused token refresh, but still takes a start time.
- **A webhook can wait on a backfill.** If a backfill runs in the moment a sync stores a new
  activity, it can book that activity's details for later. The activity's outbound webhooks
  then wait for that time; if that job then waits for Strava's daily reads (`deferred`), they
  go without details. This is rare.
- **The oldest rows are left out.** Activities stored before `athlete_id` existed (it's
  empty for them) are never chosen by backfills. The button still fetches their details.
- **Integrations › Recent jobs fills up.** After a backfill, the list (the last 10) is mostly
  details jobs.
- **People's backfills can wait for the trickle.** Start times are handed out in order, so
  a backfill asked for while the trickle's jobs are queued starts after them (at most an hour
  or so at the default share); the share only keeps part of the day's count for it.
- **A night can come up short, never over.** Each trickle run claims its share of the night's
  number before queueing and gives back what it didn't queue. If it can't give it back (the
  worker killed partway, or Redis failing at that moment), the rest of that night's number
  stays claimed and isn't queued; the next night starts afresh.

## Best efforts and records

A run's full details have its **laps**, **splits** (per kilometre, `splits_metric`, and per
mile, `splits_standard`) and **best efforts**: Strava's fastest stretch of each distance inside
it (400m, 1/2 mile, 1K, 1 mile, 5K, 10K, Half-Marathon and so on, up to the run's length,
named as Strava names them), with `pr_rank` when it was among your three fastest at the time.

- **On an activity's page:** its best efforts (with PR, 2nd best and 3rd best as Strava
  ranked them), then its splits in your units (per mile with imperial), then its laps, each
  with distance, time, pace and elevation (and heart rate when recorded). Laps and splits show
  when there are two or more; one is the whole activity. They're read from `raw` as stored,
  so a run has them once its full details are fetched; the phone app reads them from
  `GET /activities/{id}`'s `raw` too.
- **Records** (the profile menu's Records page, and `GET /activities/records`): your fastest
  three best efforts at each distance, all time or one year (in your time zone), each linked
  to its run, with its date and Garmin's attribution for one recorded on a Garmin. A tie goes
  to the earlier run. It counts the runs that have no full details yet, or outdated ones (after
  a details version bump, above), whose best efforts may be missing or out of date, and links
  to them: the Activities page's "Full details" filter, or `details=false` in the API, lists
  them. Fetch them on a run's page, or for many with a backfill (above) or the nightly trickle.

Best efforts are kept in a table of their own (`strava_best_efforts`), so records are one
query rather than a read of every run's `raw`. A run's rows are replaced whole whenever its
full details are stored with best efforts in them (a fetch, a webhook event, an edit's answer),
even none (`[]`). An answer without them at all keeps what's stored, so a rename can't lose them
if Strava's answer to an edit leaves them out. An activity that isn't a run (its sport edited)
has none. Syncs (summaries) leave them alone, and they go with their activity (unlinking Strava
or deleting it deletes them). The migration that made the table filled it from the runs' full
details already stored, without asking Strava. Laps and splits stay in
`raw` only, since nothing queries them across activities.

**Known limits:**

- **Runs only.** Strava's API gives best efforts for runs; other sports have none.
- **As Strava measured them.** A best effort is Strava's own reading of the run, and its
  `pr_rank` is Strava's, as stored when the run's details were last fetched, so it can be out of
  date. Records rank by the stored times, whatever `pr_rank` says.
- **Runs without full details are left out**, older ones especially, until their details are
  fetched (see the count on Records).
