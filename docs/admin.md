# Superusers and API keys

## Superusers

A superuser is an ordinary user with the `is_superuser` flag set. It allows:

- `GET /jobs?all_users=true`, which counts and lists every user's jobs plus system jobs such as
  the nightly syncs, and Strava webhook events for athletes nobody here has linked. Everyone
  else gets `403` for `all_users=true`.
- Managing [API keys](#api-keys), and owning keys with the `metrics` scope.
- The Admin page and `/admin` API: accounts (deactivate, log out everywhere), invites,
  background jobs (see [Jobs](jobs.md)), and bug reports from the phone app (Admin › Bug
  reports: read and delete them, the app's crash reports marked, and the same crash shown once
  with how many times; see [Bug reports](bug-reports.md)).
- Admin › Settings, which shows how the server is set up (see
  [the server's settings](#the-servers-settings)).

Superusers have no other extra access.

Granting it has no API or page, on purpose: only someone who can run commands on the server can grant
it. On a server running the published image, from the folder with `compose.yaml`:

```bash
docker compose exec api python -m app.cli superuser me@example.com            # grant
docker compose exec api python -m app.cli superuser me@example.com --remove   # take it away
```

In development, with the stack up:

```bash
make superuser email=me@example.com            # grant
make superuser email=me@example.com remove=1   # take it away
```

- The email must belong to an existing user; register first. It's case-insensitive.
- Inactive users can't be made superusers, but the flag can be removed from them.
- It takes effect on the next request; no new token is needed, because the flag is read from the
  database each time.
- To see who has it: `make psql` (on a server:
  `docker compose exec db sh -c 'psql -U "$POSTGRES_USER" "$POSTGRES_DB"'`), then
  `SELECT email FROM users WHERE is_superuser;`.

To make a new account that's a superuser from the start (the first one, when sign-ups are
closed), `create-user` asks for its password:

```bash
docker compose exec api python -m app.cli create-user me@example.com --superuser
make create-user email=me@example.com superuser=1   # in development
```

On Google Cloud, `scripts/gcp/superuser.sh` does that in a one-off job
([Hosting on Google Cloud](deploy/google-cloud.md)). Every command and option is in
[Commands](reference/commands.md).

To let other people sign up (or stop them), pick open, by invite or closed on **Admin ›
Sign-ups**, or run `python -m app.cli signups open` (`make signups mode=open` in development,
`scripts/gcp/signups.sh ... open` on Google Cloud): it applies at once, with no restart. See
[Turning sign-ups on or off](accounts.md#turning-sign-ups-on-or-off).

### The server's settings

Admin › Settings lists every [setting](reference/settings.md) with its value, its default, and
where the value came from: the default, an environment variable, or the `.env` file (on Google
Cloud, Secret Manager's settings arrive as environment variables too), with a "Changed" tag on
the ones that differ from their default. Settings are changed where the server runs, not on the
page: in `.env` or the compose file's environment, or with `scripts/gcp/settings.sh` on Google
Cloud, and the server reads them when it starts.

Secrets (`SECRET_KEY`, `TOKEN_ENCRYPTION_KEY`, the Strava client secret, `AIRNOW_API_KEY`, the
webhook token) and the database and Redis addresses, which hold passwords, show only whether
they're set, never their values.

Its "Strava deletions and revokes" card says, from the settings, whether the nightly full syncs
actually run (`STRAVA_NIGHTLY_SYNCS` is skipped while the Strava webhook is on), what happens to
activities deleted and access taken back on Strava, and whether the server meets Strava's API
Policy: see [Without the webhook](strava-webhook.md#without-the-webhook).

Below them are the switches superusers change on the Admin page (weather, air quality,
webhooks, push notifications, full details overnight), stored in the database: each with its value, its default,
and when and by whom it was last set.

## Forgotten passwords

The app sends no email, so there's no reset link. A user who forgot their password asks someone
who runs the server, who sets a new one with `set-password` (it asks for the password, or reads
it from stdin when piped, so it never lands in the shell history):

```bash
docker compose exec api python -m app.cli set-password ada@example.com
make set-password email=ada@example.com   # in development
```

It ends all of that user's logins: every browser, access and refresh tokens, and phone app
devices. Their API keys keep working. Tell the user
their new password some private way, and have them change it in Settings. On Google Cloud,
`scripts/gcp/set-password.sh` does it in a one-off job, the password passing through a
temporary secret as for `superuser.sh` ([Hosting on Google Cloud](deploy/google-cloud.md)):

```sh
scripts/gcp/set-password.sh --project my-project --region us-central1 --email ada@example.com
```

## Deleting accounts

`delete-user` deletes an account and everything of theirs, for a user who asks and can't do it
themselves (Settings › Delete account); see [Deleting an account](accounts.md#deleting-an-account),
and [Deleting a superuser](accounts.md#deleting-a-superuser) for what more goes with a
superuser:

```bash
docker compose exec api python -m app.cli delete-user ada@example.com --yes
make delete-user email=ada@example.com yes=1   # in development
```

## Made-up data

`seed` makes a new account full of made-up activities, gear, body measurements and daily totals
(the last 90 days up to now, in the server's `TIMEZONE`, or `--days N`), so a development server, or a fresh local stack, has
something to show without linking Strava. It asks for the new account's password, as
`create-user` does, and refuses on production (`ENVIRONMENT=production`) and an email that's
registered already:

```bash
docker compose exec api python -m app.cli seed demo@example.com --days 90
make seed email=demo@example.com   # in development
```

The account has no Strava link, so nothing syncs or calls Strava for it, and its activities
have made-up (negative) ids, so they never clash with real ones. Don't link Strava to it: the
made-up activities would stay beside the real ones until it's unlinked. Remove it with `delete-user`,
or Settings › Delete account. On Google Cloud, `scripts/gcp/seed.sh` runs it on a development
deployment ([Made-up data](deploy/google-cloud.md#made-up-data)).

## API keys

API keys are for machines, such as Prometheus. They're long-lived, labelled, and work only
where their scope is accepted; they never stand in for a user's login, except that an
`apple_health` key sends samples as its owner (below). There are two scopes:

- `metrics` (scrape `GET /metrics`): only a superuser can own a key with it. These are the
  keys this section is about.
- `apple_health` (send samples to `POST /apple-health/samples` as the key's owner, and nothing
  else): every user makes and revokes their own, up to five, on Integrations (see
  [Apple Health](apple-health.md#sending-from-your-iphone)). They're listed here too, with
  everyone's keys.

On a server running the published image, from the folder with `compose.yaml` (`-T` lets
`KEY=$(...)` capture the key):

```bash
docker compose exec -T api python -m app.cli api-key me@example.com --name prometheus   # prints the key, once
docker compose exec -T api python -m app.cli api-key me@example.com --name prometheus --days 365
docker compose exec api python -m app.cli api-keys                  # list (add --all for revoked)
docker compose exec api python -m app.cli revoke-api-key <prefix>   # stop one (the prefix from api-keys)
```

In development, with the stack up:

```bash
make api-key email=me@example.com name=prometheus            # prints the key, once
make api-key email=me@example.com name=prometheus days=365   # one that expires
make api-keys                                                 # list (add all=1 for revoked)
make revoke-api-key prefix=<prefix>                           # stop one (the prefix from api-keys)
```

Superusers can also make and revoke keys in the GUI (Settings), or over HTTP with their login
token:

```bash
# a superuser's login token (in development: TOKEN=$(make -s token email=me@example.com))
TOKEN=$(docker compose exec -T api python -m app.cli token me@example.com)
BASE=https://terminator.example.com   # the app's address (in development: localhost:8847)

# Create: the response is the only time the key is shown. It's owned by you.
curl -X POST -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" \
  -d '{"name": "prometheus", "scopes": ["metrics"], "expires_in_days": 365}' \
  $BASE/api/v1/api-keys

# List every user's keys, newest first (add ?include_revoked=true for revoked ones)
curl -H "Authorization: Bearer $TOKEN" $BASE/api/v1/api-keys

# Only keys whose name contains "prom", in any case
curl -H "Authorization: Bearer $TOKEN" "$BASE/api/v1/api-keys?name=prom"

# Revoke one, by the id from the list
curl -X DELETE -H "Authorization: Bearer $TOKEN" $BASE/api/v1/api-keys/<id>
```

The list never includes the key or its hash. Each entry has:

| Field | What it is |
| --- | --- |
| `id` | The key's id; revoke with `DELETE /api-keys/{id}` |
| `name` | Its label, e.g. `"prometheus"` |
| `prefix` | The visible middle part of the key (`tk_<prefix>_…`), to tell keys apart |
| `scopes` | e.g. `["metrics"]` |
| `user_id` | The owner |
| `owner_email` | The owner's email |
| `created_at` | When it was created |
| `last_used_at` | Last successful use (updated at most once a minute); `null` if never used |
| `expires_at` | When it stops working; `null` if it never expires |
| `revoked_at` | When it was revoked; `null` if it wasn't |
| `client_id` | The id it was made with ([below](#sending-one-again-safely)); `null` without one |

Revoking takes effect on the key's next request. The key stays in the database, so it still
shows in the list with `include_revoked=true`. Revoking it again is harmless; an unknown id gets
`404`. The `api-keys` command shows the same information, and `revoke-api-key` revokes by
prefix.

- A key looks like `tk_<prefix>_<secret>`. The middle part is its prefix: it identifies the key in
  listings and isn't secret. The whole key is shown only when it's created (or to the same
  request sent again soon after: [below](#sending-one-again-safely)); the database keeps only its
  SHA-256 hash. If it's lost, revoke it and make a new one.
- Send it as `Authorization: Bearer <key>`.
- A key stops working when it's revoked, when it expires, or when its owner is deactivated,
  deleted, or (for `metrics`) is no longer a superuser.
- `last_used_at` is updated at most once a minute, so frequent scrapes don't write to the
  database on every request.
- Web and mobile apps shouldn't use API keys: anything shipped inside a browser page or an app
  can be extracted from it. They log in as the user (access token plus refresh token, see
  [Access tokens](api.md#access-tokens)).

### Sending one again safely

A machine making a key can lose the answer after the server made it (a timeout, a dropped
connection). So `POST /api-keys` takes a `client_id`: its own id for the key, up to 100
characters (a UUID, say), the same on every retry.

- **New**: made as usual, `201`, with the `key`.
- **Sent again within 10 minutes**: that key comes back as it is, with the `key`, and `200`;
  nothing is made, whatever the rest of the request says. Two copies sent at the same moment
  make one. For those 10 minutes the new key is also kept encrypted in Redis (never in the
  database), so a retry can be given it; then Redis forgets it.
- **Sent again later**: `409`. The key exists (listed, with its `client_id`) but isn't shown
  again: revoke it and make another.
- Ids are each owner's own. Without `client_id`, each request makes a key, as before.

The forms that make keys (Settings, and Integrations for Apple Health keys) send one of their
own, so a double click or a reload makes one key. If Redis can't be reached, the key is still
made, but a retry gets `409`.
