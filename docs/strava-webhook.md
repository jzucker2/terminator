# Strava webhook (optional, off by default)

Polling with `/strava/sync` works without it. With it, Strava pushes an event when an activity
is created, edited or deleted, or when a user revokes access, and the app picks the change up
within seconds.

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
`object_type`, `aspect` and `result` ([Metrics](metrics.md)).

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
(`deploy.sh ... --max-instances 1`, kept by later deploys): bursts of events could otherwise
start a second one, and scrapes would reach either. See
[Hosting on Google Cloud](deploy/google-cloud.md#logs-and-metrics).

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
