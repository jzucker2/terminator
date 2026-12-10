# terminator

A FastAPI service that links users' Strava accounts and syncs their activities into
Postgres, with background jobs on Redis. It has a JSON API and a web GUI, and can add the
weather, air quality and Strava's full details to each new activity, and send them on to
users' own webhooks.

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
```

```{toctree}
:caption: Using it
:maxdepth: 2

api
accounts
follow-ups
full-details
weather-and-air-quality
webhooks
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
```

```{toctree}
:caption: Reference
:maxdepth: 1

reference/api
reference/settings
reference/metrics
reference/jobs
reference/code
```

```{toctree}
:caption: Development
:maxdepth: 2

development
roadmap
```
