# terminator

[![CI](https://github.com/jzucker2/terminator/actions/workflows/ci.yml/badge.svg?branch=master)](https://github.com/jzucker2/terminator/actions/workflows/ci.yml?query=branch%3Amaster)
[![Docs](https://github.com/jzucker2/terminator/actions/workflows/docs.yml/badge.svg)](https://github.com/jzucker2/terminator/actions/workflows/docs.yml)
[![Docker image](https://github.com/jzucker2/terminator/actions/workflows/docker.yml/badge.svg?branch=master)](https://github.com/jzucker2/terminator/pkgs/container/terminator)
[![Latest release](https://img.shields.io/github/v/release/jzucker2/terminator)](https://github.com/jzucker2/terminator/releases/latest)
[![Python](https://img.shields.io/python/required-version-toml?tomlFilePath=https%3A%2F%2Fraw.githubusercontent.com%2Fjzucker2%2Fterminator%2Fmaster%2Fpyproject.toml)](https://github.com/jzucker2/terminator/blob/master/pyproject.toml)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue)](LICENSE)

A FastAPI service that links users' Strava accounts and syncs their activities into
Postgres, with background jobs on Redis. It has a JSON API and a web GUI, and can add the
weather, air quality and Strava's full details to each new activity, and send them on to
users' own webhooks.

It's built to work with an iPhone and iPad app,
[terminator-iOS](https://github.com/jzucker2/terminator-iOS) ([docs](https://jzucker2.github.io/terminator-iOS/)): it logs in as a device, shows your
activities, sends Apple Health data from the phone, and gets push notifications for new
activities ([The iOS app](docs/ios-app.md)).

**Stack:** Python 3.13, FastAPI, SQLModel (SQLAlchemy 2 + Pydantic 2), Alembic,
Postgres 17, Redis 8 + RQ, stravalib, JWT auth (PyJWT, argon2 via pwdlib), Jinja2 + htmx for
the GUI, uv, Docker Compose.

**Documentation: <https://jzucker2.github.io/terminator/>**, for the latest release. Its pages
are the Markdown files in [`docs/`](docs/), so they read on GitHub too; the reference pages
(API, settings, metrics, jobs, code) are generated from the code when the site is built, so
they're only on the site.

## Quick start

You need Docker (with Compose), [uv](https://docs.astral.sh/uv/) and `make`.

1. Get the code: `git clone https://github.com/jzucker2/terminator.git && cd terminator`
2. Create a Strava API app at <https://www.strava.com/settings/api>. Set
   **Authorization Callback Domain** to `localhost`. When you connect, leave the activity
   permission checked; the callback refuses links without it.
3. Set up and run:

   ```bash
   make env          # creates .env with generated SECRET_KEY / TOKEN_ENCRYPTION_KEY
   # edit .env: STRAVA_CLIENT_ID, STRAVA_CLIENT_SECRET
   make up           # db, redis, migrations, api, worker
   ```

4. Open <http://localhost:8847/> for the web GUI (sign up, then link Strava from Integrations),
   or <http://localhost:8847/docs> for the API.

To run the published image on a server instead, see [Deploying](docs/deploy/index.md).

## The docs

- Getting started: [Quick start](docs/quick-start.md), [Web GUI](docs/web-gui.md),
  [Deploying](docs/deploy/index.md)
- Using it: [the API](docs/api.md), [the iOS app](docs/ios-app.md),
  [accounts and devices](docs/accounts.md), [Apple Health](docs/apple-health.md),
  [push notifications](docs/push-notifications.md),
  [activity follow-ups](docs/follow-ups.md), [full details](docs/full-details.md),
  [weather and air quality](docs/weather-and-air-quality.md),
  [outbound webhooks](docs/webhooks.md), [the Strava webhook](docs/strava-webhook.md)
- Running it: [jobs](docs/jobs.md), [superusers and API keys](docs/admin.md),
  [metrics](docs/metrics.md), [Prometheus alerts and dashboard](docs/prometheus/index.md),
  [security](docs/security.md) (and [reporting a vulnerability](SECURITY.md))
- Development: [development and releases](docs/development.md), [to do](docs/roadmap.md),
  and [AGENTS.md](AGENTS.md) for the code's layout and conventions

## Development

```bash
make install        # uv sync, and the git hooks (no commits to or pushes to master; use a branch)
make check          # lint + tests (tests need Docker for testcontainers)
make alerts-check   # check docs/prometheus/alerts.yml and run its tests with promtool (Docker)
make docs           # build the docs site (strict); make docs-serve to read it locally
```

## License

[MIT](LICENSE), except the yoga poses' data (`app/data/exercises/poses.json`), which is from
[Open Yoga Poses](https://github.com/syntithenai/open-yoga-poses) under
[CC BY-SA 4.0](app/data/exercises/LICENSE-poses).
