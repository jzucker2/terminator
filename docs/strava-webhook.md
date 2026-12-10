# Strava webhook (optional, off by default)

Polling with `/strava/sync` works without it. With it, Strava pushes an event when an activity
is created, edited or deleted, or when a user revokes access, and the app picks the change up
within seconds.

Strava must reach the app from the internet, over HTTPS, and get an answer within 2 seconds.
Events are queued and handled by the worker, so the endpoint answers fast.

## Its address

The webhook's address is the app's public address, then
`/api/v1/strava/webhook/<STRAVA_WEBHOOK_VERIFY_TOKEN>`. Strava doesn't sign its events, so the
token in the address is what keeps anyone else from sending them: a request with any other
token gets a 404. (Every event for a linked athlete costs a read from the app's Strava quota,
which every user shares.) The worker doesn't trust an event either: it re-fetches created or
updated activities with the athlete's token, and only deletes an activity or unlinks an
athlete after the Strava API confirms it. Setting `STRAVA_WEBHOOK_SUBSCRIPTION_ID` also refuses
events for any other subscription.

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
- If it leaks, set a new one, restart, and subscribe again (delete the old subscription first).

Refused requests (a wrong token, another subscription) count in `http_requests_total` as
`403` and `404` for the handler `/api/v1/strava/webhook/{token}`, and the suggested alert
`TerminatorStravaWebhookRefused` ([Prometheus](prometheus/index.md)) fires on them: after a
token or subscription change without subscribing again, Strava's own events are refused, and
pushes stop until you do.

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

`python -m app.strava_webhook_cli list` shows the subscription, and `delete <id>` removes it.
Strava allows one subscription per Strava app: delete an old one before subscribing another
address.

## On Google Cloud

`scripts/gcp/strava-webhook.sh` does all of it: see
[Hosting on Google Cloud](deploy/google-cloud.md#the-strava-webhook).

## In development

The same as on a server, with a tunnel (such as `cloudflared tunnel --url http://localhost:8847`)
for the HTTPS address: set the two settings in `.env` (`make webhook-token` prints a token),
`make up`, then
`make strava-subscribe url=https://<the tunnel's host>` (and `make strava-subscriptions` to list).
Delete the subscription when the tunnel goes, or Strava keeps sending to it.

## Upgrading from 0.24.0 or earlier

Until 0.25.0 the address was `/api/v1/strava/webhook`, without the token, and anyone could send
events to it. That address is gone: an existing subscription to it stops getting through. With
the webhook on, in this order:

1. Before upgrading, check `STRAVA_WEBHOOK_VERIFY_TOKEN` in `.env` is at least 16 letters,
   digits, `-` or `_`; if not (`change-me`, say), replace it with what
   `docker compose run --rm --no-deps api python -m app.envgen --secret STRAVA_WEBHOOK_VERIFY_TOKEN`
   prints. With a shorter one, 0.25.0's API won't start, and neither will the commands below.
2. Upgrade, as [Deploying](deploy/index.md#5-upgrading) says (the new `TERMINATOR_VERSION`,
   `docker compose pull`, `docker compose up -d`).
3. Replace the subscription: `docker compose exec api python -m app.strava_webhook_cli list`
   shows the old one's id; `delete <id>` it, then `subscribe` as above.
4. Put the new id in `.env` as `STRAVA_WEBHOOK_SUBSCRIPTION_ID` (the old id there would refuse
   the new subscription's events), and `docker compose up -d` again.
