# Deploying terminator on another machine

These two files run terminator from the published image, `ghcr.io/jzucker2/terminator`.
The server needs only Docker with the Compose plugin: no source checkout, no `uv`, no build.

| File | What it is |
| --- | --- |
| [`compose.yaml`](compose.yaml) | Postgres, Redis, a one-off migration, the API (with the web GUI) and the worker |
| [`env.example`](env.example) | Settings for a server: copy it to `.env` and fill it in |

The [`compose.yaml` at the repo root](https://github.com/jzucker2/terminator/blob/master/compose.yaml) is for development: it builds the
image from source and publishes the Postgres and Redis ports. This one does neither.

## 1. Set up

```sh
mkdir terminator && cd terminator
curl -fsSLO https://raw.githubusercontent.com/jzucker2/terminator/master/docs/deploy/compose.yaml
curl -fsSL -o .env https://raw.githubusercontent.com/jzucker2/terminator/master/docs/deploy/env.example
chmod 600 .env
```

(Or copy the two files over by hand.) If the image on ghcr.io isn't public (its visibility is
set on the package, apart from the repository's), `docker` needs a login to pull it:
`docker login ghcr.io` with a GitHub token that has `read:packages`.

Fill in `.env`:

- `TERMINATOR_VERSION`: a release, such as `0.6.0`. Releases are listed on the repository's
  Releases page. `latest` follows `master`, so it changes under you.
- `SECRET_KEY`, `TOKEN_ENCRYPTION_KEY` and `POSTGRES_PASSWORD`: generate them with the
  commands in the file. Back up `TOKEN_ENCRYPTION_KEY`: without it the stored Strava tokens
  can't be read, and everyone has to link Strava again.
- `STRAVA_CLIENT_ID`, `STRAVA_CLIENT_SECRET` and `STRAVA_REDIRECT_URI`: from your Strava API
  application. Its "Authorization Callback Domain" must be the host in `STRAVA_REDIRECT_URI`.
- `TIMEZONE`: your zone, so weekly and monthly totals split where you expect. Each user can
  pick their own in Settings; this is the one used until they do.

### Without a `.env` file

If the settings go somewhere else, such as a container platform's environment form or a
secrets manager, the image can print them for you, with fresh secrets and
`TERMINATOR_VERSION` set to that release:

```sh
docker run --rm ghcr.io/jzucker2/terminator:<version> python -m app.envgen > settings.json
docker run --rm ghcr.io/jzucker2/terminator:<version> python -m app.envgen --format env
```

It prints the settings in `env.example` as JSON (or, with `--format env`, a filled-in copy
of `env.example`).
`SECRET_KEY`, `TOKEN_ENCRYPTION_KEY`, `POSTGRES_PASSWORD` and `STRAVA_WEBHOOK_VERIFY_TOKEN`
are filled in, and the Strava values are left for you. From a checkout, `make env-json` does
the same. Every run makes new secrets, so generate them once and keep the output safe, as you
would `.env`. For one setting an existing `.env` lacks, `--secret NAME`
prints just a fresh value for it:
`python -m app.envgen --secret STRAVA_WEBHOOK_VERIFY_TOKEN` (all its options:
[Commands](../reference/commands.md#appenvgen)).

## 2. Start

```sh
docker compose up -d
docker compose ps          # migrate exits 0; db, redis, api, worker are up
docker compose logs -f api worker
```

Then open `http://<server>:8847/` (the GUI) or `/docs` (the API).

## 3. HTTPS (optional)

Everything works over plain `http://<server>:8847`: signing up, the GUI, the API, linking
Strava and syncing. Set `STRAVA_REDIRECT_URI` to `http://<server>:8847/api/v1/strava/callback`
and the Strava app's "Authorization Callback Domain" to `<server>` (no port).

Without HTTPS, passwords and the login cookie cross the network unencrypted, so keep it to
a network you trust. The only feature that needs more is the Strava webhook (push updates),
because Strava must reach the server from the internet. Without it, syncs run when you
start them.

To run it on Google Cloud's managed services instead (Cloud Run, Cloud SQL, Memorystore), see
[Hosting on Google Cloud](google-cloud.md).

For HTTPS, put a reverse proxy in front: [Running behind a reverse proxy](reverse-proxy.md)
has tested setups for Caddy, nginx with certbot, and Nginx Proxy Manager, each a file to add
beside `compose.yaml`. You can add one any time.

## 4. First user and admin commands

Create your account on the server, as a superuser (it asks for the password):

```sh
docker compose exec api python -m app.cli create-user you@example.com --superuser
```

`env.example` sets `SIGNUPS=invite`: other people sign up with a one-time code from the Admin
page in the GUI. To let anyone who can reach the site sign up, pick **Open** on **Admin ›
Sign-ups** (or **Closed** to add every account with `create-user`), or run
`docker compose exec api python -m app.cli signups open`; it applies at once, with no restart
([Turning sign-ups on or off](../accounts.md#turning-sign-ups-on-or-off)). The other admin commands work the same way: see
[Commands](../reference/commands.md) for each, and [Superusers and API keys](../admin.md).
Superusers manage API keys (for Prometheus) under Settings, and
accounts and invites under Admin.

## 5. Upgrading

```sh
# set TERMINATOR_VERSION in .env to the new release, then:
docker compose pull
docker compose up -d
```

`migrate` runs first and the API and worker start only once it succeeds. Read the release
notes before skipping several versions.

## 6. Backups

Everything worth keeping is in Postgres (Redis holds only jobs, which are safe to lose):

```sh
docker compose exec -T db sh -c 'pg_dump -U "$POSTGRES_USER" "$POSTGRES_DB"' | gzip > terminator-$(date +%F).sql.gz
```

Keep a copy of `.env` with the backups; `TOKEN_ENCRYPTION_KEY` and `SECRET_KEY` are in it.

## Check the image

Images from 0.22.0 on have a signed build provenance attestation: a record, signed through
GitHub, that this repository's Docker workflow built that exact image, and from which commit
(older ones were built while the repository was private, and have none). To check one before
you run it, with the [GitHub CLI](https://cli.github.com/) (logged in):

```sh
gh attestation verify oci://ghcr.io/jzucker2/terminator:0.22.0 --owner jzucker2
```
