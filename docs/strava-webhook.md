# Strava webhook (optional, off by default)

Polling with `/strava/sync` works without it. To get pushes from Strava when
activities are created, edited or deleted, or when a user revokes access:

1. Expose the API on public HTTPS (e.g. a tunnel in dev).
2. In `.env`: `STRAVA_WEBHOOK_ENABLED=true` and `STRAVA_WEBHOOK_VERIFY_TOKEN=<random>`, then `make up`.
3. `make strava-subscribe url=https://<host>/api/v1/strava/webhook`
4. Put the printed id in `.env` as `STRAVA_WEBHOOK_SUBSCRIPTION_ID` and restart, so events
   for any other subscription are refused.

Events are queued and handled by the worker, so the endpoint answers Strava fast.
Strava doesn't sign webhook events, so the worker never trusts one on its own: it
re-fetches created or updated activities with the athlete's token, and only deletes an
activity or unlinks an athlete after the Strava API confirms it.
