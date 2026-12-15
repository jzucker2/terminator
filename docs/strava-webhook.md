# Strava webhook (optional, off by default)

Polling with `/strava/sync` works without it. With it, Strava pushes an event when an activity
is created, edited or deleted, or when a user revokes access, and the app picks the change up
within seconds. Without it, Strava's API Policy needs three settings, off by default, that let
syncs notice both and run a full sync of every account each night: see
[Without the webhook](#without-the-webhook).

Strava must reach the app from the internet, over HTTPS, and get an answer within 2 seconds.
Events are queued and handled by the worker, so the endpoint answers fast.

## What Strava sends, and what the app does

Strava's [Webhook Events API](https://developers.strava.com/docs/webhooks/) describes the
events in full. Each is a small JSON POST that says what changed, not the change itself:

| Field | What it is |
| --- | --- |
| `object_type` | `activity` or `athlete` |
| `object_id` | The activity's id, or the athlete's for an athlete event |
| `aspect_type` | `create`, `update` or `delete` |
| `updates` | For an activity update, what changed: `title`, `type` and `private` (`"true"` or `"false"`), one or more of them. For an athlete, `{"authorized": "false"}` |
| `owner_id` | The athlete whose activity, or who, it is |
| `subscription_id` | The subscription it came through (checked against `STRAVA_WEBHOOK_SUBSCRIPTION_ID` when that's set) |
| `event_time` | When it happened (Unix time) |

Strava sends events only for:

- a new activity, and a deleted one;
- an activity's **title, type or visibility** changing. Other edits on Strava (description,
  gear, a cropped route, ...) send nothing: the next sync picks them up. One save on Strava can
  send more than one event, as Strava finishes processing.
- an athlete taking back the app's access (on Strava's side). Nothing else about an athlete.

A visibility change arrives as an `update` because the app asks for `activity:read_all` (its
default `STRAVA_SCOPES`). With only `activity:read`, Strava sends a `delete` when an activity
becomes "Only You", and a `create` when it's shown again.

What the worker does with each (the event's own details are never trusted; see
[its address](#its-address)):

| Event | What happens |
| --- | --- |
| Activity `create` or `update` | Fetches the whole activity from Strava with the athlete's token, which also gives its full details (calories, description, ...), and stores it. A new one gets its [follow-ups](follow-ups.md) (weather, air quality, your webhooks), and its gear is fetched too. One already gone from Strava is skipped |
| Activity `delete` | Deletes our copy, once Strava's API confirms the activity is gone |
| Athlete with `"authorized": "false"` | Unlinks the athlete and deletes everything synced from Strava, once Strava's API confirms access is gone ([Unlinking Strava](accounts.md#unlinking-strava)) |
| Anything else | Acknowledged and counted; nothing changes |

Strava expects a `200` within two seconds and tries an event up to three times in all. The app
answers at once and queues the work (job kind `strava_webhook`, with retries of its own: see
[Jobs](jobs.md)). Each event is counted in `terminator_strava_events_total` by
`object_type`, `aspect` and `result` ([Metrics](metrics.md)). Each one handled sets the
athlete's `last_event_at`, which `GET /strava/account` returns, so the phone app can tell
"nothing recorded today" from "Strava hasn't said yet".

## Without the webhook

Strava's [API Policy](https://www.strava.com/legal/api) asks apps to delete an activity within
48 hours of its deletion on Strava, and what came from Strava within 30 days of an athlete
taking back their access. With the webhook, events do both. Without it, three settings do,
**all off by default**, because each deletes data or costs Strava quota on its own:

| Setting | What it does |
| --- | --- |
| `STRAVA_FORGET_UNLISTED` | What syncs don't list is checked with Strava, and deleted if gone |
| `STRAVA_UNLINK_IF_REVOKED` | A sync refused as if revoked unlinks, once Strava confirms it |
| `STRAVA_NIGHTLY_SYNCS` | A full sync of every linked account each night |

- **`STRAVA_FORGET_UNLISTED=true`: what a sync doesn't list is checked, and deleted if Strava
  says it's gone.** Once a sync has listed everything it covers (a full sync, all of the
  athlete's activities; an incremental one, those that started within its window, since 7 days
  before the last sync), it marks each stored activity it didn't see. Each activity remembers
  when Strava last showed it to us (`seen_at`), and when a sync first didn't (`unlisted_at`).
  Not being listed isn't proof on its own: an incremental sync misses an activity whose start
  was moved on Strava to before its window, and any sync can skip one when the user deletes
  another while it pages through (Strava's pages shift by one). So a job of its own,
  `check_unlisted_activities` ("Strava deletion checks"), queued after the sync, one per user at
  a time, asks Strava about each marked activity (`GET /activities/{id}`, one request each,
  oldest first): what Strava says is gone is deleted, with everything tied to it here (its
  local name and preset rename, its weather and air quality); the rest is stored as Strava has
  it now, which clears the mark. It saves what it learned every 20 activities. If Strava
  rate-limits it or refuses its token, it fails after saving, and its retry carries on with
  what's still marked; an error about one activity leaves that one marked and moves on, and once
  through the job fails so its retries (after 1, 15 and 60 minutes) ask about those again.
  `terminator_activities_unlisted` counts what's waiting ([Metrics](metrics.md)). The sync
  itself never fails over any of this. That's one request per activity deleted on Strava, from
  the shared quota: a mass deletion costs as many.
  Syncing again brings back what Strava still has, but not those. An activity made "Only You"
  on Strava goes too if the app can't see private ones (without `activity:read_all`). A sync
  that fails partway marks nothing, and a full sync that resumes counts what its first attempt
  listed. Deleted activities are counted in `terminator_activities_removed_total`, by what found
  them ([Metrics](metrics.md)). Off, syncs only add and update, and mark nothing.
- **`STRAVA_UNLINK_IF_REVOKED=true`: a sync refused by Strava checks for a revoke**: if listing
  or refreshing the token fails as a revoked grant would, the app asks Strava (`GET /athlete`),
  and if Strava confirms it, unlinks the athlete and deletes everything synced from Strava, as
  the webhook's event and the Unlink button do. Otherwise the sync fails and is retried. Off, the
  sync just fails, and the data stays until the user unlinks.
- **`STRAVA_NIGHTLY_SYNCS=true`: a nightly full sync of every linked account** (ignored while
  the webhook is on): after 2am in the server's `TIMEZONE`, the worker queues `nightly_syncs`,
  which queues a full sync per account (deactivated users' too), one at a time like any sync
  ([Jobs](jobs.md)). With the two settings above, an activity deleted on Strava, however old, is
  gone here by the next morning, and a revoke is noticed within a day. On its own it only keeps
  everyone's activities fresh.

````{important}
**Without the webhook, Strava's API Policy needs all three.** Syncs alone check only what they
cover: an incremental sync looks back a week, and a user who never syncs again keeps whatever
they deleted on Strava. Only a nightly full sync (or the webhook) meets the 48 hours and 30
days. Turn them on in the server's environment and restart the API and the worker:

```bash
STRAVA_FORGET_UNLISTED=true
STRAVA_UNLINK_IF_REVOKED=true
STRAVA_NIGHTLY_SYNCS=true
```

**The nightly syncs cost Strava quota.** Every night, each linked account's full sync pages
through all of its activities: one request per 200 activities, plus one per piece of gear, from
the read quota every user shares (by default 100 requests per 15 minutes and 1,000 a day; see
Strava's [rate limits](https://developers.strava.com/docs/rate-limits/)). A few users with a
few thousand activities each is a few hundred requests a night; many users, or long histories,
can use up the day's quota and hold back syncs and full details until Strava's day resets. If
that's a problem, the webhook does the same job with no polling at all.
````

Admin > Settings shows where a server stands, in its "Strava deletions and revokes" card:
the three settings and the webhook, whether the nightly syncs actually run (turned on, they're
skipped while the webhook is on, and the card says so), what happens to activities deleted and
access taken back on Strava, and whether that meets Strava's API Policy.

The privacy page follows these settings: deletions and revokes on Strava reach the app "within
a day" with the webhook, or with the nightly syncs and the setting that acts on what they find;
with that setting alone, deletions "soon after the next time your activities sync" and revokes
"at the next sync"; and otherwise it says they don't, until the user unlinks.

`terminator_strava_nightly_syncs_enabled` is 1 while the nightly syncs run
([Metrics](metrics.md)), and the suggested alert `TerminatorNightlySyncsNotStarting`
([Prometheus](prometheus/index.md)) fires if they've been on for a day but never started.

## Its address

The webhook's address is the app's public address, then
`/api/v1/strava/webhook/<STRAVA_WEBHOOK_VERIFY_TOKEN>`. Strava doesn't sign its events, so the
token in the address is what keeps anyone else from sending them: a request with any other
token gets a 404. (Every event for a linked athlete costs a read from the app's Strava quota,
which every user shares.) The worker doesn't trust an event either: it re-fetches created or
updated activities with the athlete's token, and only deletes an activity or unlinks an
athlete (deleting everything synced from Strava, see
[Unlinking Strava](accounts.md#unlinking-strava)) after the Strava API confirms it. Setting `STRAVA_WEBHOOK_SUBSCRIPTION_ID` also refuses
events for any other subscription.

This is the only setup supported, from 0.25.0 on. There's no migration from an earlier
version's webhook: set it up as below.

`STRAVA_WEBHOOK_VERIFY_TOKEN` must be at least 16 letters, digits, `-` or `_` while the webhook
is on (the app won't start otherwise). A new `.env` from `make env` or `app.envgen` has one
already. For a `.env` that exists, print a fresh one and paste it in:

```sh
docker compose run --rm --no-deps api python -m app.envgen --secret STRAVA_WEBHOOK_VERIFY_TOKEN
make webhook-token    # in development
```

The first works on a server whether the API is running or not (it reads no settings).
`openssl rand -hex 16` makes one too. Treat it as a secret:

- The subscribe command and the app's own logs hide it: everything after `/strava/webhook/`,
  including the query of Strava's subscription check, which carries it too.
- A reverse proxy's access logs show it: nginx's and Nginx Proxy Manager's log every request's
  address (Caddy's setup here keeps no access log), as do Cloud Run's request logs. Keep those
  logs to people you'd trust with the token.
- If it leaks, change it: see [changing the token](#changing-the-token).

Refused requests (a wrong token, another subscription) count in `http_requests_total` as
`403` and `404` for the handler `/api/v1/strava/webhook/{token}`, and the suggested alert
`TerminatorStravaWebhookRefused` ([Prometheus](prometheus/index.md)) fires on them: after a
token or subscription change without subscribing again, Strava's own events are refused, and
pushes stop until you do.

On Google Cloud, if Prometheus scrapes the API, run it as one instance
(`SCALING=1` in `scripts/gcp/local.env`, or `deploy.sh ... --scaling 1` once: exactly one,
always): bursts of events could otherwise start a second one, and scrapes would reach either. See
[Scraping? Run one API instance](deploy/google-cloud.md#scraping-run-one-api-instance).

## On a server (the compose stack)

With the stack from [Deploying](deploy/index.md) behind a [reverse proxy](deploy/reverse-proxy.md)
that gives it HTTPS:

1. In `.env`: `STRAVA_WEBHOOK_ENABLED=true`, and `STRAVA_WEBHOOK_VERIFY_TOKEN` set: if it's
   missing or `change-me`, paste in what
   `docker compose run --rm --no-deps api python -m app.envgen --secret STRAVA_WEBHOOK_VERIFY_TOKEN`
   prints.
   Then `docker compose up -d`.
2. Subscribe your Strava app, with the app's public address (Strava checks the webhook answers
   while it subscribes):

   ```sh
   docker compose exec api python -m app.strava_webhook_cli subscribe https://terminator.example.com
   ```

3. Put the id it prints in `.env` as `STRAVA_WEBHOOK_SUBSCRIPTION_ID`, and
   `docker compose up -d` again.

`python -m app.strava_webhook_cli list` shows the subscription, and `delete <id>` removes it
(see [Commands](reference/commands.md#appstrava_webhook_cli)).
Strava allows one subscription per Strava app: delete an old one before subscribing another
address.

## Changing the token

If the token leaks, replace it, and the subscription with it (its address holds the token):

1. `docker compose exec api python -m app.strava_webhook_cli list` shows the subscription's
   id; `delete <id>` it.
2. Put a new `STRAVA_WEBHOOK_VERIFY_TOKEN` in `.env` (as above), and `docker compose up -d`.
3. Subscribe again, put the new id in `.env` as `STRAVA_WEBHOOK_SUBSCRIPTION_ID`, and
   `docker compose up -d` again, as in steps 2 and 3 above.

On Google Cloud, see [changing the token there](deploy/google-cloud.md#the-strava-webhook).

## On Google Cloud

`scripts/gcp/strava-webhook.sh` does all of it: see
[Hosting on Google Cloud](deploy/google-cloud.md#the-strava-webhook).

## In development

The same as on a server, with a tunnel (such as `cloudflared tunnel --url http://localhost:8847`)
for the HTTPS address: set the two settings in `.env` (`make webhook-token` prints a token),
`make up`, then
`make strava-subscribe url=https://<the tunnel's host>` (and `make strava-subscriptions` to list).
Delete the subscription when the tunnel goes, or Strava keeps sending to it.
