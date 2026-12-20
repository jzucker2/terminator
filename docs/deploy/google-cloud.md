# Hosting on Google Cloud

This runs terminator on Google Cloud's managed services, with scripts that set it up, deploy
each release, and tear it down again:

| Part | On Google Cloud |
| --- | --- |
| API and web GUI | a [Cloud Run](https://cloud.google.com/run) service, with HTTPS on its own `run.app` address |
| Worker | a Cloud Run worker pool: one instance, always running |
| Migrations | a Cloud Run job, run by each deploy before the new version starts |
| Postgres | [Cloud SQL](https://cloud.google.com/sql) for PostgreSQL 17, backed up daily |
| Redis | [Memorystore](https://cloud.google.com/memorystore) for Redis, with a password (AUTH) and TLS, saved hourly |
| Settings that are secrets | [Secret Manager](https://cloud.google.com/secret-manager) |
| The image | pulled from `ghcr.io/jzucker2/terminator` through an Artifact Registry repository |

It costs more than one server running the compose stack ([Deploying](index.md), with HTTPS
from [a reverse proxy](reverse-proxy.md)), which is the cheaper way if you'd rather look after
a machine yourself; on Google Cloud, that server is a Compute Engine VM with Docker, set up as
those pages say (these scripts aren't for it). Here Google runs the database, Redis, backups and upgrades of the
machines.

## What it costs

Roughly, in `us-central1`, from Google's list prices at the time of writing (check the
[pricing calculator](https://cloud.google.com/products/calculator) for your region):

| Part | Each month |
| --- | --- |
| Cloud SQL, `db-g1-small` (the default), 10 GB of disk, backups | about $30 (`db-f1-micro`: about $12) |
| Memorystore, Basic tier, 1 GB | about $36 |
| Worker pool, 1 vCPU and 1 GiB, always on | about $28 (after Cloud Run's monthly free allowance) |
| API service, sleeping when idle | a few dollars at most; more with one instance always running (the [Strava webhook](#the-strava-webhook), or `--scaling 1` for Prometheus: billed at Cloud Run's idle rate between requests, see [Scaling and billing](#scaling-and-billing)) |
| Secret Manager, Artifact Registry, logs | cents |

So about $70–100 a month. Memorystore and the worker pool cost the same whether anyone uses
the site or not.

## What you need

- A Google Cloud project with billing turned on, and the
  [gcloud CLI](https://cloud.google.com/sdk/docs/install), logged in (`gcloud auth login`)
  as someone who can create resources in it (Owner or Editor).
- `bash`, `curl` and `openssl` (macOS and Linux have them), and a checkout of this repository
  for `scripts/gcp/`.
- A Strava app's client ID and secret ([Strava's API settings](https://www.strava.com/settings/api)).
- A region with Cloud Run, Cloud SQL and Memorystore, such as `us-central1`. Keep to one
  region: the scripts put everything in it.

Every script takes `--project` and `--region`, and `--name` (default `terminator`), the prefix
of everything it creates, so two copies can share a project. Each prints the gcloud commands
it runs, and `--help` lists its options. They never change gcloud's own configuration, and
never put a secret on a command line, where `ps` and gcloud's logs would see it.

### Saving the project and region

To skip typing them, copy
[`scripts/gcp/local.env.example`](https://github.com/jzucker2/terminator/blob/master/scripts/gcp/local.env.example)
to `scripts/gcp/local.env` (git ignores it) and fill it in:

```sh
PROJECT=my-project
REGION=us-central1
# NAME=terminator
# PUBLIC_URL=https://terminator.example.com
# SCALING=1
```

Then `scripts/gcp/deploy.sh --version 0.25.0` is enough. Arguments still win over the file, and
a script that uses a value from it says so first (`Using project, region from ...`). The file
is read, never run: it takes `PROJECT`, `REGION`, `NAME`, `PUBLIC_URL`, `SCALING` and
`ENVIRONMENT` lines, comments on
lines of their own and blank lines, and anything else stops the script. `teardown.sh` still
asks you to confirm the project by name. `SCALING` is `deploy.sh`'s default for
`--scaling`, set on every deploy: `1` if Prometheus scrapes the app (see
[Scaling and billing](#scaling-and-billing)). `ENVIRONMENT` is `deploy.sh`'s default for
`--environment` (`production`, or `development`: see
[A development deployment](#a-development-deployment)). Every script takes `--env-file FILE`
to read another file instead, such as a development deployment's `scripts/gcp/dev.env` (git
ignores every `*.env` there); a file named that way must exist.
The examples below give `--project` and `--region` in full.

## 1. Set up, once

```sh
scripts/gcp/setup.sh --project my-project --region us-central1
```

It asks for the Strava app's client ID and secret, then creates (about 15 minutes, most of it
waiting for Cloud SQL and Memorystore):

- Cloud SQL: an instance (`terminator-db`), its database, and a user whose password it
  makes up. Daily backups at 03:00 UTC, kept for 7 days, and deletion protection.
- Memorystore: `terminator-redis`, reachable only from the project's `default` network, with
  AUTH, TLS, and a snapshot every hour.
- Secret Manager: `SECRET_KEY`, `TOKEN_ENCRYPTION_KEY` and `STRAVA_WEBHOOK_VERIFY_TOKEN`
  (made up), the Strava values, and `DATABASE_URL` and `REDIS_URL` (with the passwords in
  them; `REDIS_URL` holds Memorystore's CA certificate too, as `ssl_ca_data`, since Cloud Run
  worker pools can't mount secrets as files).
- A service account, `terminator-run`, that the app runs as: it can read those secrets and
  connect to Cloud SQL, nothing else.
- The Artifact Registry repository that pulls the image from ghcr.io.

Running it again is safe: it skips what exists, and never makes new secrets (a new
`TOKEN_ENCRYPTION_KEY` would make the stored Strava tokens unreadable). To change the Strava
secret later: `setup.sh ... --replace-strava-secret`. It also picks up a changed Memorystore
(a new address, AUTH string or certificate). Cloud Run reads secrets only when an instance
starts, so when a secret changes, `setup.sh` restarts the API and the worker on a new revision
(made by setting `SECRETS_UPDATED_AT`, which the app ignores, to when it happened). Until both
have restarted, the secret `terminator-restart-pending` says one is due: if a restart fails,
the next `setup.sh` or `deploy.sh` makes it.

## 2. Deploy a release

```sh
scripts/gcp/deploy.sh --project my-project --region us-central1 --version 0.25.0
```

It runs the release's migrations (the job `terminator-migrate`), and only if they succeed
deploys the API (the service `terminator`) and the worker (the worker pool
`terminator-worker`). At the end it prints the address, such as
`https://terminator-123456789012.us-central1.run.app`.

The first time, in [Strava's API settings](https://www.strava.com/settings/api), set
"Authorization Callback Domain" to that address's host (without `https://`). Sign-ups start
as invite-only, since the address is public from the start.

## 3. Your account

```sh
scripts/gcp/superuser.sh --project my-project --region us-central1 --email you@example.com
```

It asks for a password, and creates your account as a superuser in a one-off job
(`terminator-admin`). The password reaches the job through a temporary secret, deleted as soon
as the job ends. Then log in, and invite others from the Admin page.

A user who forgot their password gets a new one the same way, with `set-password.sh` (see
[Forgotten passwords](../admin.md#forgotten-passwords)):

```sh
scripts/gcp/set-password.sh --project my-project --region us-central1 --email ada@example.com
```

To let anyone sign up rather than only the people you invite, pick **Open** on **Admin ›
Sign-ups**, or from your computer:

```sh
scripts/gcp/signups.sh --project my-project --region us-central1 open     # or invite, closed
scripts/gcp/signups.sh --project my-project --region us-central1 setting  # back to SIGNUPS
scripts/gcp/signups.sh --project my-project --region us-central1          # only show it
```

It runs `python -m app.cli signups` in the same one-off job, so the answer is in the job's logs
(Cloud Run › Jobs › `terminator-admin`). It applies at once, with no restart or deploy, and
stays chosen through deploys ([Turning sign-ups on or off](../accounts.md#turning-sign-ups-on-or-off)).

## Upgrading

Run `deploy.sh` with the new `--version`. If the migrations fail, nothing else changes: the
old version keeps running. Read the release notes before skipping several versions.
`--scaling`, `--min-instances` and `--max-instances` stay as they were unless you give them,
or `SCALING` in `local.env` (before 0.34.0, every deploy set `--max-instances` back to 2). Before
0.35.0, `--min-instances` and `--max-instances` (and `strava-webhook.sh`) set each revision's
limits; now they set the service's, and giving one clears the revision's
([Scaling and billing](#scaling-and-billing)).

From scripts older than 0.31.0, run `setup.sh` once more before deploying: it moves
Memorystore's CA certificate into `REDIS_URL` (the worker pool can't mount it as a file), and
`deploy.sh` stops until it has. The deploy then removes the old CA file from the API service,
after which the `terminator-redis-ca` secret is no longer used: delete it if you like (`gcloud
secrets delete terminator-redis-ca --project my-project`), or leave it for `teardown.sh`.

## Settings

`deploy.sh` sets the settings it's responsible for (`ENVIRONMENT`, `SECURE_COOKIES`,
`FORWARDED_ALLOW_IPS`, `STRAVA_REDIRECT_URI`, and the secrets) and leaves the rest alone, as
`strava-webhook.sh` does the `STRAVA_WEBHOOK_` ones. Set
others, on the API and the worker together, with `settings.sh` (the settings are in the
[reference](../reference/settings.md)):

```sh
scripts/gcp/settings.sh --project my-project --region us-central1 LOG_LEVEL=debug TIMEZONE=Europe/Paris
scripts/gcp/settings.sh --project my-project --region us-central1 --remove LOG_LEVEL
```

A setting that's a secret (such as `AIRNOW_API_KEY`) goes in Secret Manager instead, with
`--secret`, which asks for the value without showing it (or reads a line of stdin for each, in
order), never from the command line:

```sh
scripts/gcp/settings.sh --project my-project --region us-central1 --secret AIRNOW_API_KEY
scripts/gcp/settings.sh --project my-project --region us-central1 --remove-secret AIRNOW_API_KEY
```

It stores the value as a secret named after the setting (`terminator-airnow-api-key`), lets the
app's service account read it, and gives it to the API and the worker, restarting both when the
value changed (they read secrets only when they start). The same value again stores no new
version and restarts nothing.
`--remove-secret` takes it off both and deletes the secret. These secrets are labelled
`settings_for=terminator`, so `teardown.sh` deletes them too. The secrets `setup.sh` makes
(`SECRET_KEY`, `DATABASE_URL`, ...) aren't changed this way: run `setup.sh` again for those.

So for weather and air quality (each user still turns them on in their own Settings):

```sh
scripts/gcp/settings.sh --project my-project --region us-central1 \
  'NWS_USER_AGENT=(terminator, you@example.com)' --secret AIRNOW_API_KEY
```

And to let "Look up missing" find air quality for activities up to a year old (off by default:
it spends the AirNow key's hourly requests, at most 200 an hour;
[Air quality for older activities](../follow-ups.md#air-quality-for-older-activities)):

```sh
scripts/gcp/settings.sh --project my-project --region us-central1 AIRNOW_HISTORY=true
```

Open-Meteo's weather and air quality (worldwide, no key; users still tick its own checkbox),
and its lookups for older activities (off by default, at most 200 an hour;
[Open-Meteo for older activities](../follow-ups.md#open-meteo-for-older-activities)):

```sh
scripts/gcp/settings.sh --project my-project --region us-central1 OPEN_METEO=true
scripts/gcp/settings.sh --project my-project --region us-central1 OPEN_METEO_HISTORY=true
```

Its free API is for non-commercial use; a server used commercially sets a paid plan's key as
a secret: `scripts/gcp/settings.sh --project my-project --region us-central1 --secret
OPEN_METEO_API_KEY`.

### Push notifications

Notifications to the [phone app](../ios-app.md) need a key from Apple (how to make one:
[Setting it up](../push-notifications.md#setting-it-up)). `apns.sh` takes the downloaded `.p8`
file, your team id and the app's bundle id:

```sh
scripts/gcp/apns.sh --project my-project --region us-central1 \
  --key-file ~/Downloads/AuthKey_ABC123DEFG.p8 \
  --team-id TEAM123456 --topic com.example.terminator
```

It checks the file is an APNs key, stores it as the secret `APNS_KEY` (on one line, each line
break written `\n`, as the app reads it), sets `APNS_KEY_ID` (from the file's name, or
`--key-id ABC123DEFG`), `APNS_TEAM_ID` and `APNS_TOPIC`, and starts the API and worker again
with them. It's `settings.sh` underneath: the key goes on stdin, never a command line; the same
key again stores nothing new; `deploy.sh` keeps the settings; and `teardown.sh` deletes the
secret.

Add `--check` to ask Apple whether it takes the key once it's set, without a phone, or run it on
its own later to check the key already set up (`--sandbox` asks the sandbox, which development
builds from Xcode use):

```sh
scripts/gcp/apns.sh --project my-project --region us-central1 --check
scripts/gcp/apns.sh --project my-project --region us-central1 --check --sandbox
```

It runs `python -m app.cli apns-check` in the one-off admin job (`terminator-admin`), with the
service's image, the APNs key and ids, and the VPC (the check uses the provider token the worker
keeps in Redis), and says whether Apple accepted the key. If not, it prints the
`gcloud logging read` command that shows Apple's answer: `InvalidProviderToken` means the key,
key id or team id doesn't match Apple's. Admin › Push notifications has the same check, and
sends a phone a test notification. To take them off again:

```sh
scripts/gcp/apns.sh --project my-project --region us-central1 --remove
```

A [development deployment](#a-development-deployment) can use the same key, with `--env-file
scripts/gcp/dev.env` (and its own `--topic` if its app has its own bundle id).

## A domain of your own

To use `terminator.example.com` instead of the `run.app` address, point it at the service
(Cloud Run's [domain mappings](https://cloud.google.com/run/docs/mapping-custom-domains), or a
load balancer, which costs more), then deploy with the new address, so Strava sends people back
to it, and update Strava's callback domain:

```sh
scripts/gcp/deploy.sh ... --public-url https://terminator.example.com
```

Every later deploy needs it again: without it, the redirect goes back to the `run.app` address
and linking Strava from your domain breaks. Put `PUBLIC_URL=https://terminator.example.com` in
[`local.env`](#saving-the-project-and-region) instead, and `deploy.sh` and `strava-webhook.sh`
use it whenever `--public-url` isn't given (saying so).

With the Strava webhook on, run `strava-webhook.sh` with the same `--public-url` too (or with
`PUBLIC_URL` in `local.env`): it moves the subscription to the new address.

## The Strava webhook

The [Strava webhook](../strava-webhook.md) has Strava push new, changed and deleted
activities as they happen, instead of waiting for a sync. Turn it on, after a deploy:

```sh
scripts/gcp/strava-webhook.sh --project my-project --region us-central1
```

It keeps one API instance running (Strava wants an answer within 2 seconds, faster than one
starts, so this costs more: see [What it costs](#what-it-costs)): a minimum of 1 with
autoscaling, nothing to change with `--scaling 1` ([Scaling and billing](#scaling-and-billing)).
It turns the webhook on in the
API and worker, subscribes your Strava app to it, and sets `STRAVA_WEBHOOK_SUBSCRIPTION_ID` so
events for anything else are refused. Later deploys keep all of that. Add `--public-url` if
you deployed with one.

The webhook's address ends in `STRAVA_WEBHOOK_VERIFY_TOKEN` (a secret `setup.sh` made), since
Strava doesn't sign its events: only Strava has the address. The scripts never print it, and
the app's own logs hide it, but Cloud Run's request logs show each request's full address:
keep the project's logs to people you'd trust with it.

Strava allows one subscription per app: if your Strava app already has one (another
deployment's), the script stops and says so. To turn the webhook off again:

```sh
scripts/gcp/strava-webhook.sh --project my-project --region us-central1 --off
scripts/gcp/deploy.sh ... --min-instances 0    # with auto scaling: let the API sleep again
```

To change the token (if it leaked), turn the webhook off first: the script knows the
subscription is this deployment's by the token at the end of its address, so after a change it
would take it for another's. Then store a new token and turn the webhook on again, which
restarts the API and worker with it and subscribes the new address:

```sh
scripts/gcp/strava-webhook.sh --project my-project --region us-central1 --off
openssl rand -hex 16 | tr -d '\n' | gcloud secrets versions add \
  terminator-strava-webhook-verify-token --project my-project --data-file=-
scripts/gcp/strava-webhook.sh --project my-project --region us-central1
```

If you changed it without turning the webhook off first, the script stops at the old
subscription. Make the old token the latest again (Secret Manager keeps every version;
`gcloud secrets versions list terminator-strava-webhook-verify-token --project my-project`
shows them), then go through the steps above:

```sh
gcloud secrets versions access <old version> --secret=terminator-strava-webhook-verify-token \
  --project my-project | gcloud secrets versions add terminator-strava-webhook-verify-token \
  --project my-project --data-file=-
```

## Backups

Cloud SQL backs up the database every day and keeps 7 backups. To take one now, or restore:

```sh
gcloud sql backups create --instance=terminator-db --project my-project
gcloud sql backups list --instance=terminator-db --project my-project
gcloud sql backups restore <backup id> --restore-instance=terminator-db --project my-project
```

They go when the instance does. For a copy that outlives it, export to a Cloud Storage bucket
(`gcloud sql export sql terminator-db gs://<bucket>/terminator.sql.gz --database=terminator`;
the instance's service account needs write access to the bucket). Redis holds only jobs: see
[how jobs run on Google Cloud](../jobs.md#how-jobs-run-and-what-happens-when-something-fails).

## Logs and metrics

The app's logs are JSON with a `severity`, so Cloud Logging shows warnings and errors as such:
the service's are in the Cloud Run console, or
`gcloud run services logs read terminator --project my-project --region us-central1`; the
worker pool's and jobs' are in the console too.

Check once, after the first deploy, that the API sees your address rather than Cloud Run's:
open the site, then find the app's own line for that request in the service's logs
(`INFO:     <address>:0 - "GET / HTTP/1.1" 303`). Your address there is right; one starting
`169.254.` means the login rate limits would count everyone together: please
[open an issue](https://github.com/jzucker2/terminator/issues).

`/metrics` is on the public address, and needs an API key with the metrics scope (create one
under Settings). In the scrape config from [Metrics](../metrics.md), use `scheme: https` and
the service's host as the target (no port), and keep `job_name: terminator`, which the
[suggested alerts and dashboard](../prometheus/index.md) expect. Cloud Run needs nothing else
for it: Prometheus pulls, as it does from the compose stack.

### Scraping? Run one API instance

Run exactly one, with manual scaling ([Scaling and billing](#scaling-and-billing)): put it in
[`local.env`](#saving-the-project-and-region), so every deploy sets it, the first one included,

```sh
SCALING=1
```

or give it once (later deploys keep it; `--scaling auto` goes back):

```sh
scripts/gcp/deploy.sh ... --version <the release it runs> --scaling 1
```

Why: each scrape reaches whichever instance Cloud Run picks, and some numbers are counted inside each
instance: the HTTP metrics (`http_requests_total`, request durations), the login and sign-up
counters, and `process_*` and `python_*`. With two instances running, those jump between the
two instances' totals, so `rate()` and `increase()` over them, and the alerts and panels built
on them, mean nothing. Everything kept in Redis or the database (the worker's counters, jobs,
the full details quota) is right whichever instance answers. One instance is plenty for this
app; if you want more, watch requests and errors in Cloud Run's own metrics (Cloud Monitoring,
counted across instances) instead of the HTTP alerts.

One instance, always, also means no scrape waits for a cold start, and the counters kept inside
the instance aren't started afresh each time it would have slept. With autoscaling instead,
even a maximum of 1 lets it sleep (a scrape that lands on a cold start may time out;
`TerminatorDown` waits 5 minutes, so that alone doesn't fire it), and Strava's webhook events,
which come in bursts (an upload from a watch that saved up several activities, or Strava sending
again after a slow answer), can start a second instance whenever the maximum is above 1. One
instance copes with a burst: it answers many requests at once (80 by default), and each event
takes milliseconds, since its work is queued for the worker. The events count in
`http_requests_total` like any request, and in the dashboard's "Strava webhook events".

Whatever the settings, a deploy runs the old and the new revision side by side for a moment,
so a scrape or two around it may reach the old one, and the new one's counters start from
zero: `rate()` and `increase()` take that as a reset, and nothing fires.

## Scaling and billing

The API service scales one of two ways (Cloud Run's
[manual scaling](https://cloud.google.com/run/docs/configuring/services/manual-scaling)), set
with `deploy.sh --scaling` or `SCALING` in `local.env`, and kept by later deploys:

| `--scaling` | Instances | Suits |
| --- | --- | --- |
| `auto` (a new service's) | Cloud Run starts them as requests come, between `--min-instances` (0 for a new service: it sleeps when idle) and `--max-instances` (2 for a new service) | No Prometheus, no webhook: the cheapest, asleep most of the time |
| a number, such as `1` | exactly that many, always, whatever the traffic | Prometheus scraping it, and the [Strava webhook](#the-strava-webhook) |

`--min-instances` and `--max-instances` are the service's limits (gcloud's `--min` and
`--max`), for autoscaling only: `deploy.sh` refuses them with a number, which Cloud Run would
ignore. Deploys before 0.35.0 set each revision's limits instead (the console's "Customize
autoscaling factors"); those stay until you give `--min-instances` or `--max-instances` again
(which clears them) or switch to a number (which ignores them). The Strava webhook needs an
instance running all the time: `strava-webhook.sh` sets a minimum of 1 with autoscaling, and
leaves a number alone (its instances run all the time already).

**Billing: keep request-based (Cloud Run's default).** Cloud Run bills a service one of two
ways ([billing settings](https://cloud.google.com/run/docs/configuring/billing-settings)):
request-based charges an instance's CPU and memory only while it handles requests (plus a small
charge per request), and an instance kept running but idle, a minimum or a manually scaled one,
at a lower idle rate, with its CPU throttled between requests; instance-based charges the
instance's whole life at the full rate, with its CPU always on, at a lower price per second and
no charge per request. This API answers a few short requests a minute (pages, scrapes, Strava's
events) and does nothing between them, since all its background work runs in the worker pool,
so the CPU kept on would buy nothing: request-based is the cheaper one, with or without manual
scaling. That holds with Prometheus scraping it too. Each scrape is busy for a fraction of a
second (Cloud Run rounds each request up to 100 ms), so even every 15 seconds the instance is
busy well under 1% of the time, and idle the rest, at the idle rate. Instance-based would bill
all of it at the full rate: it pays off only for an instance busy most of the time. The charge
per request is small (a scrape every 30 seconds is under 90,000 a month). The
[scrape config](../metrics.md) suggests every 30 seconds. The scripts leave billing as Cloud Run's default; the console's Billing setting
changes it, and Cloud Run's recommender suggests a switch if instance-based would cost you less.
(The worker pool is billed as always on: it runs all the time.)

## A development deployment

A second deployment, beside production, tries unreleased changes on the real platform before a
release. It's the same scripts with a name and settings of its own, and three things production
doesn't use: `--env-file`, `deploy.sh --tag` and `--environment development`.

**Where.** A project of its own is the cleanest: separate billing, permissions and quotas, and
nothing a script does there can reach production. The same project works too, under another
`--name` (`terminator-dev`): every resource is named from it, and `teardown.sh` deletes only
names it made, so tearing one down leaves the other alone. Either way, keep its defaults in a
file of its own:

```sh
# scripts/gcp/dev.env (git ignores it)
PROJECT=my-dev-project
REGION=us-central1
NAME=terminator-dev
ENVIRONMENT=development
```

Then set it up as in [1. Set up, once](#1-set-up-once), with `--env-file scripts/gcp/dev.env`
on every script:

```sh
scripts/gcp/setup.sh --env-file scripts/gcp/dev.env --strava-client-id 67890 --sql-tier db-f1-micro
```

**Which image.** `--version` takes only releases. `--tag` takes a commit's image instead,
`sha-<first 7 characters of the commit>`: the Docker workflow pushes one for every commit to
master, and for a branch when you start it on the branch (GitHub's Actions tab, "Docker image",
"Run workflow"; or `gh workflow run docker.yml --ref my-branch`). Only commit tags: `latest`
moves, so the same deploy could run different code.

```sh
scripts/gcp/deploy.sh --env-file scripts/gcp/dev.env --tag sha-1a2b3c4
```

Only commits from 0.40.0 on can run as a development deployment: older images don't know
`ENVIRONMENT=development`, so their migration job fails on its settings and `deploy.sh` stops
before anything else changes. A branch started before 0.40.0 needs master merged into it (or
rebasing onto it) first.

`deploy.sh` warns when `--tag` deploys as production. A commit's migrations run like a
release's, and stay: an older commit's migration job then fails (its code doesn't know the
newer revision) and `deploy.sh` stops before anything else changes. After trying a branch with
migrations that won't be merged as they are, set the database up again (`teardown.sh`, then
`setup.sh`).

**It says what it is.** With `ENVIRONMENT=development` (`--environment development`, or the
file's `ENVIRONMENT=`), every page has a "Development server" banner and `[dev]` in its title,
and every response carries `X-Robots-Tag: noindex, nofollow`, so search engines leave it out.
Logs are JSON, as in production. `deploy.sh` sets it on every deploy, like the other settings it
owns.

**Its address.** Its own `run.app` address by default, or a domain of its own
(`dev.example.com`, [as above](#a-domain-of-your-own)). Logins never mix with production's:
cookies belong to one host. A sub-path of production's address (`example.com/dev/`) isn't
possible yet ([roadmap](../roadmap.md#running-a-server)).

**Strava: an application of its own.** A Strava API application has one callback domain and one
webhook subscription, so a development deployment needs its own application (its client ID
for `setup.sh`, its secret when asked), never production's: it would take production's
callback domain and webhook. That also gives it its own rate limits, so testing never spends
production's. A new application is limited to one athlete until Strava reviews it, which is
plenty for trying things. Leave its [webhook](#the-strava-webhook) off unless you're testing
it (it keeps an API instance running, which costs more).

**Data.** Its own database and Redis, never a copy of production's: production's holds other
people's Strava data, health data and tokens. Test with your own account (`superuser.sh
--env-file scripts/gcp/dev.env`), and invite others only to try something.

**Settings.** `setup.sh` makes its own `SECRET_KEY` and `TOKEN_ENCRYPTION_KEY`, so nothing
signed or encrypted by one works on the other. Leave the expensive switches off, as they are
by default: `STRAVA_NIGHTLY_SYNCS`, `STRAVA_FORGET_UNLISTED`, and the overnight details trickle
(Admin › Settings). Weather and air quality: AirNow's key is shared by everything using it, so
give it its own key, or none. Push notifications: the same APNs key works for both (Apple picks
the sandbox for each device, so development builds of the phone app register there);
`APNS_TOPIC` changes only if the development app has its own bundle ID.

**Who can see it.** Sign-ups start invite-only (`SIGNUPS=invite`, set by the first deploy);
`signups.sh --env-file scripts/gcp/dev.env closed` closes them.

**Cost.** As much as production (see [What it costs](#what-it-costs)), mostly Cloud SQL and
Memorystore, which bill whether it's used or not. Between uses, `teardown.sh --keep-database`
keeps only the database (about $12 a month at `db-f1-micro`), and `setup.sh` then `deploy.sh`
bring it back; or tear it all down.

**Metrics.** Give it a Prometheus scrape job of its own (`job="terminator-dev"`), so its alerts
stay apart from production's: the [Grafana dashboard](../prometheus/index.md) picks the `job`.

### Made-up data

A new development deployment has nothing to show until someone links Strava. `seed.sh` makes
a new account full of made-up data instead: about five activities a week (runs with routes,
rides, swims, strength), shoes and a bike, body measurements, and daily steps and other totals,
for the last 90 days (`--days`, up to 730), up to now in the deployment's time zone (its
`TIMEZONE`, which the job is given). It runs `python -m app.cli seed` in the one-off admin job,
and asks for the new account's password, which reaches the job through a temporary secret as
for `superuser.sh`:

```sh
scripts/gcp/seed.sh --env-file scripts/gcp/dev.env --email demo@example.com
```

It runs only on a development deployment: `deploy.sh` labels the API's service with its
environment (from 0.42.0 on), and `seed.sh` refuses any other, as the command itself does with
`ENVIRONMENT=production`. It refuses an email that's registered already, so it never adds to a
real account. Nothing in it comes from Strava, and the account has no Strava link, so it never
syncs or calls Strava; "View on Strava" is left off its activities. Don't link Strava to it (use
your own account for that): the made-up activities would stay beside the real ones until it's
unlinked. Log in as it to look around,
and delete it (its Settings › Delete account) when you're done. See
[Admin](../admin.md#made-up-data) for running it in the compose stack.

## Tearing it down

```sh
scripts/gcp/teardown.sh --project my-project --region us-central1
```

It asks you to type the project ID, then unsubscribes your Strava app from the webhook (if
`strava-webhook.sh` subscribed it) and deletes everything the scripts made: including the
database and its automatic backups (export first, as above), unless you pass
`--keep-database`, which keeps the Cloud SQL instance and the two secrets its data needs: its
`DATABASE_URL`, and the `TOKEN_ENCRYPTION_KEY` its Strava tokens are encrypted with (`setup.sh`
reuses both when you set it up again; with a new key, every user would have to link Strava
again). It leaves the project and its enabled APIs, and secrets you added yourself (such as
`terminator-airnow-api-key`, above): delete those with `gcloud secrets delete`.

## How it differs from the compose stack

- The app is the same image, with no changes for Google Cloud. Postgres is reached through
  the Cloud SQL connector's socket (`DATABASE_URL` with `?host=/cloudsql/...`): the instance
  allows no networks, so only the connector gets in, with the service account's permission.
  Redis is reached over the project's network, with TLS (`rediss://`, Memorystore's CA).
- Migrations run as a job before each deploy, not as a service at startup.
- The API can run several instances (it keeps nothing per process); the worker is one.
- Shutdowns are quicker and Redis saves less often: see
  [how jobs run on Google Cloud](../jobs.md#how-jobs-run-and-what-happens-when-something-fails).

The scripts are tested against a stand-in for gcloud (`tests/test_gcp_scripts.py`), and every
command and flag in them is checked against gcloud's own help; the app's connections (a
Postgres socket, Redis with TLS and a password) were tested with containers. They haven't yet
been run against a real Google Cloud project: if a step fails for you, please
[open an issue](https://github.com/jzucker2/terminator/issues) with its output.
