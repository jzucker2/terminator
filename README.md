# terminator

A FastAPI service that links users' Strava accounts and syncs their activities into
Postgres, with background jobs on Redis. It has a JSON API and a web GUI, and can add the
weather, air quality and Strava's full details to each new activity, and send them on to
users' own webhooks.

**Stack:** Python 3.13, FastAPI, SQLModel (SQLAlchemy 2 + Pydantic 2), Alembic,
Postgres 17, Redis 8 + RQ, stravalib, JWT auth (PyJWT, argon2 via pwdlib), Jinja2 + htmx for
the GUI, uv, Docker Compose.

**Documentation: <https://jzucker2.github.io/terminator/>**, for the latest release. Its pages
are the Markdown files in [`docs/`](docs/), so they read on GitHub too; the reference pages
(API, settings, metrics, jobs, code) are generated from the code when the site is built.

## Quick start

1. Create a Strava API app at <https://www.strava.com/settings/api>. Set
   **Authorization Callback Domain** to `localhost`. When you connect, leave the activity
   permission checked; the callback refuses links without it.
2. Set up and run:

   ```bash
   make env          # creates .env with generated SECRET_KEY / TOKEN_ENCRYPTION_KEY
   # edit .env: STRAVA_CLIENT_ID, STRAVA_CLIENT_SECRET
   make up           # db, redis, migrations, api, worker
   ```

3. Open <http://localhost:8847/> for the web GUI (sign up, then link Strava from Account),
   or <http://localhost:8847/docs> for the API.

To run the published image on a server instead, see [Deploying](docs/deploy/index.md).

## The docs

- Getting started: [Quick start](docs/quick-start.md), [Web GUI](docs/web-gui.md),
  [Deploying](docs/deploy/index.md)
- Using it: [the API](docs/api.md), [accounts and devices](docs/accounts.md),
  [activity follow-ups](docs/follow-ups.md), [full details](docs/full-details.md),
  [weather and air quality](docs/weather-and-air-quality.md),
  [outbound webhooks](docs/webhooks.md), [the Strava webhook](docs/strava-webhook.md)
- Running it: [jobs](docs/jobs.md), [superusers and API keys](docs/admin.md),
  [metrics](docs/metrics.md), [Prometheus alerts and dashboard](docs/prometheus/index.md),
  [security](docs/security.md)
- Development: [development and releases](docs/development.md), [to do](docs/roadmap.md),
  and [AGENTS.md](AGENTS.md) for the code's layout and conventions

## Development

```bash
make install        # uv sync, and the git hooks (no commits to or pushes to master; use a branch)
make check          # lint + tests (tests need Docker for testcontainers)
make alerts-check   # check docs/prometheus/alerts.yml and run its tests with promtool (Docker)
make docs           # build the docs site (strict); make docs-serve to read it locally
```
