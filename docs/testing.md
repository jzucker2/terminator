# Testing

How the tests run, how long they take, the rules that keep them fast and reliable, and a log of
what's been tried to change them, whether it helped or not. Running them is in
[Development](development.md); the rules for writing them are in
[AGENTS.md](https://github.com/jzucker2/terminator/blob/master/AGENTS.md) ("Tests").

## How they run

| Command | What it runs |
| --- | --- |
| `make test` | The database tests in parallel, then the tests needing no database in parallel |
| `make test-cov` | The database tests in parallel, with coverage of `app/` (CI's test job) |
| `make test-scripts` | Only the tests needing no database (CI's script tests job) |
| `make check` | Lint, formatting, types, then `make test` |

- **Database tests** run against a real Postgres with the migrations applied. Tests empty the
  tables after each one, so parallel workers can't share a database: each
  [pytest-xdist](https://pytest-xdist.readthedocs.io/) worker starts a Postgres of its own
  (testcontainers). With `TEST_DATABASE_URL` set, every worker uses that server instead, with a
  database of its own made fresh (its name plus `_gw0`, `_gw1`, ...). There's one worker per
  CPU, at most 8 (`DB_WORKERS` in the Makefile): 8 on a 10-core laptop, 4 on GitHub's runners.
- **Tests needing no database** are marked `no_database`: the Google Cloud script tests and
  the name tidying cases. They start no Postgres and run in a parallel run of their own.
- Redis is fakeredis, with an inline RQ queue, so queued jobs run at once (a scheduled job
  too). Strava, Apple, NWS, AirNow and Google Cloud are always fakes.
- To run tests one at a time (to read a failure's output in order, say), call pytest without
  `-n`: `uv run pytest -m "not no_database" tests/test_push.py`.

## How long they take

As of 0.87.0, on a 10-core laptop and on GitHub's runners (4 CPUs):

| What | Tests | Laptop | CI |
| --- | --- | --- | --- |
| Database tests (8 workers here, 4 in CI) | 1,747 | 1¼ min | |
| The same, with coverage (`make test-cov`, CI's test job) | 1,747 | 1½ min | 3½ to 5¼ min (the job: GitHub's runners vary) |
| Tests needing no database (CI's script tests job) | 270 | 1¼ min | 2 min |
| `make test` | 2,017 | 2½ min | |

From 0.57.0's 1,714 tests in 2¼ minutes, as features were added; no change to how they run.

Update this table when the numbers change noticeably, and add an entry to the log when a
change is meant to change them.

## Keeping them fast and reliable

The rules are in AGENTS.md ("Tests"). In short:

- **Nothing waits for real time.** Patch the timing (a lease, a retry interval, a clock) rather
  than sleeping; pin the day with the `clock` fixture.
- **No flaky tests.** A test that sometimes fails is a bug, in the test or the code: fix it, or
  raise it. Never retry until it passes, and never skip it to get a check through.
- **Every test stands alone**, in any order and on any worker: no shared files, ports or data
  between tests.
- **A pull request doesn't make the tests noticeably slower** without a reason it says, and
  without raising it for discussion first.
- **Every change to how tests run** (speed-ups, parallelism, CI jobs, caching) gets an entry in
  the log below, with numbers, including the ones that didn't help.

## What we've tried

Newest first. Each says what was tried, the numbers, and what was kept.

### The database tests in parallel (0.57.0)

pytest-xdist for the database tests, each worker with a Postgres of its own (testcontainers),
or a database of its own on `TEST_DATABASE_URL`'s server. Before, they ran one at a time:
about 3 minutes locally (4 with coverage), and 4¼ to 5 minutes for CI's test job.

| Workers (laptop, 10 cores) | Database tests |
| --- | --- |
| 1 | 175 s (244 s with coverage) |
| 2 | 107 s |
| 4 | 70 s |
| 8 | 59 to 63 s (73 s with coverage) |
| 10 (`-n auto`) | 70 s |

- **Kept**: one worker per CPU, at most 8 (`-n auto --maxprocesses 8`). Beyond 8, starting
  more Postgres containers costs more than it saves. CI's runners have 4 CPUs, so 4 workers
  there.
- **In CI it helps less**: the test job (with coverage) went from 4¼ to 5 minutes to 3 (pytest
  itself from 238 to 388 seconds, varying from run to run, to 172). Four slower CPUs, each
  worker starting its own Postgres, and coverage's own cost: about 1½ to 2 times faster, not
  3½. The script tests job (2 minutes) now takes about as long, so splitting the database tests
  further in CI would save little until the suite grows.
- **Every test passed in parallel the first time**, and in three runs in a row: they already
  stood alone (fakeredis per test, a queue per test, the tables emptied after each).
- **Coverage is the same** with workers as without (pytest-cov combines them).
- **Tried and dropped**: xdist's `--dist worksteal` (tests moved to idle workers near the end):
  no gain with 8 workers, 3 seconds with 4.
- **Kept as they were**: the tests needing no database, already parallel, in their own run
  and CI job.

### Name tidying cases in a file shared with the iOS app (0.57.0)

`names.tidy`'s cases moved into `tests/name_cases.json`, merged with the cases the app had
copied by hand (50 in all). The app copies the file into its tests, so the two can't drift
apart again (they did once: a flag with a variation selector, fixed in the app's 0.4.0). They
need no database, so they're `no_database` now.

### The Google Cloud script tests in parallel (0.48.0)

The 140 script tests (each runs a bash script against a fake gcloud) were 6 of the suite's
10¾ minutes. Marked `no_database`, they start no Postgres and run with pytest-xdist, in a CI
job of their own beside the rest. Locally they went from 6 minutes to 1, and `make check` from
about 9 to 3½. The slowest of them, the long-refusal test, runs the webhook script 3 times
instead of 20 (the cut just inside the token, in its middle and at its end): 5 seconds instead
of 30, and it still fails if the message were cut before the token is hidden.

### Finding the slowest tests (0.47.0)

A run with `--durations`, changing nothing. All 40 slowest were the Google Cloud script tests,
which is why they came first.

### Considered and left out

- **Caching Trivy's vulnerability database**: a stale one can pass an image with a known
  vulnerability, for 10 to 20 seconds saved.
- **Caching mypy's results or the tool images**: seconds each.
- **Running only the tests a change affects** (pytest-testmon and the like): it can skip a test
  that should have run, in the check that decides merges.
- **Caching dependencies**: uv's downloads are already cached in every job that installs
  them, and the image build uses GitHub's build cache.

## What we've learned

From bugs in the tests themselves:

- **A concurrency test has to fail without the fix.** The first tests of bug reports sent at
  once (0.54.0) passed even without the lock they were meant to prove. They were rewritten
  with two sessions and a commit slowed on purpose, so they fail without it.
- **Patch the timing, don't wait for it.** The tests of `enqueue_unless_active`'s lock (0.53.0)
  would have waited out a 30-second lease; they patch the lease and the wait instead, and take
  milliseconds.
- **Time against the job's own clock, not the wall clock.** The recovery tests (dead jobs, lost
  heartbeats) used to depend on how long a test took; they now run maintenance relative to the
  job's own expiry, with no sleeps and no small margins.
- **Pin the day.** Tests about weeks and today failed on some days of the week; the app has one
  clock (`app.core.time.now`), and tests set it with the `clock` fixture. Code that reads
  `datetime.now` itself escapes it: the made-up data (`services/seed.py`) did, so its count of
  activities over 60 days changed with the date, and on 20 December 2026 came out at 71
  against a bound of 70 (0.85.0). It reads the app's clock now, the test pins the day, and the
  bound fits the plan (about seven a week).
- **Make up secrets at run time.** Made-up tokens written out in tests set off the secret
  scanner; tests build them from parts instead.
- **Inline jobs aren't scheduled jobs.** The test queue runs a job with a time (`at=`) at once;
  to check scheduling, use a real RQ queue and its `ScheduledJobRegistry`, as the stretch
  reminder's test does.
- **A test nobody runs stops working unnoticed.** The check of every gcloud command and flag
  against gcloud's help runs only with `GCLOUD_HELP_CHECK=1` and gcloud installed, so CI skips
  it. From 0.45.0 to 0.81.0 it failed before checking anything: it removed the APNs key, then
  ran `apns.sh --check`, which needs it. Run it whenever a Google Cloud script changes
  (AGENTS.md), and when a scenario needs earlier state, put it before whatever undoes that.

From the checks around the tests:

- **A cached step can hide a fix.** 0.57.0's image scan found a Debian vulnerability that
  Debian had fixed, and a rebuild wouldn't have helped: the image's `apt-get upgrade` came from
  the build cache. It now runs on every build (`APT_REFRESH`), and `tests/test_image_build.py`
  fails if the step or either build that passes it (CI's, `make image-scan`) loses it.
