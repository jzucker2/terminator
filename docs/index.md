# terminator

[![CI](https://github.com/jzucker2/terminator/actions/workflows/ci.yml/badge.svg?branch=master)](https://github.com/jzucker2/terminator/actions/workflows/ci.yml?query=branch%3Amaster)
[![Docs](https://github.com/jzucker2/terminator/actions/workflows/docs.yml/badge.svg)](https://github.com/jzucker2/terminator/actions/workflows/docs.yml)
[![Docker image](https://github.com/jzucker2/terminator/actions/workflows/docker.yml/badge.svg?branch=master)](https://github.com/jzucker2/terminator/pkgs/container/terminator)
[![Latest release](https://img.shields.io/github/v/release/jzucker2/terminator)](https://github.com/jzucker2/terminator/releases/latest)
[![Python](https://img.shields.io/python/required-version-toml?tomlFilePath=https%3A%2F%2Fraw.githubusercontent.com%2Fjzucker2%2Fterminator%2Fmaster%2Fpyproject.toml)](https://github.com/jzucker2/terminator/blob/master/pyproject.toml)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue)](https://github.com/jzucker2/terminator/blob/master/LICENSE)

A FastAPI service that links users' Strava accounts and syncs their activities into
Postgres, with background jobs on Redis. It has a JSON API and a web GUI, and can add the
weather, air quality and Strava's full details to each new activity, and send them on to
users' own webhooks. Body measurements (weight, waist, body fat, ...) come from Apple Health,
sent from the iPhone, and new runs, workouts and yoga can notify the phone app, with actions to
pick their shoes, a preset or a name. It's built to work with an iPhone and iPad app,
[terminator-iOS](ios-app.md).

**Stack:** Python 3.13, FastAPI, SQLModel (SQLAlchemy 2 + Pydantic 2), Alembic,
Postgres 17, Redis 8 + RQ, stravalib, JWT auth (PyJWT, argon2 via pwdlib), Jinja2 + htmx for
the GUI, uv, Docker Compose.

Start with the [Quick start](quick-start.md) to run it on your machine, or
[Deploying](deploy/index.md) to run the published image on a server. The
[Reference](reference/api.md) pages are generated from the code of this release, so they
always match it. The source is on [GitHub](https://github.com/jzucker2/terminator).

```{toctree}
:caption: Getting started
:maxdepth: 2

quick-start
web-gui
deploy/index
deploy/reverse-proxy
deploy/google-cloud
```

```{toctree}
:caption: Using it
:maxdepth: 2

api
changes
ios-app
accounts
follow-ups
full-details
exercises
workouts
routines
injuries
apple-health
weather-and-air-quality
webhooks
push-notifications
post-run-stretch
bug-reports
strava-webhook
```

```{toctree}
:caption: Running it
:maxdepth: 2

jobs
admin
metrics
prometheus/index
security
privacy
```

```{toctree}
:caption: Reference
:maxdepth: 1

reference/api
reference/settings
reference/metrics
reference/jobs
reference/commands
reference/code
```

```{toctree}
:caption: Development
:maxdepth: 2

development
testing
roadmap
```
