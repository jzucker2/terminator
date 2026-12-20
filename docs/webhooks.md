# Outbound webhooks for new activities

Each user can add up to 10 webhooks (Settings › Webhooks, or the API below). Every new activity
of theirs that started within `FOLLOWUP_MAX_AGE_DAYS` (any sport, indoors too) is POSTed to
each one as JSON, once its [full details](full-details.md) and weather and air quality lookups
are done, so it includes them (or goes without: `null` if a lookup is off, found nothing or
failed).

| Endpoint | What it does |
| --- | --- |
| `GET /webhooks` | Your webhooks, with how each one's last delivery went (`last_status`, `last_error`, `last_success_at`), its `failed_deliveries` in a row, and `paused_at` |
| `POST /webhooks` `{"url": "https://...", "description": "..."}` | Add one. The response holds its `secret`, shown only this once (an optional `client_id` makes it [safe to send again](#sending-one-again-safely)) |
| `POST /webhooks/{id}/test` | Send a `ping` event, signed like the rest (even while it's paused) |
| `POST /webhooks/{id}/resume` | Unpause one (see [Pausing](#pausing-a-webhook-that-keeps-failing)) |
| `DELETE /webhooks/{id}` | Remove one; deliveries still queued for it are dropped |

## What a delivery looks like

The activity is as `GET /activities` lists it (SI units, without Strava's `raw` payload); the
weather and air quality as `GET /activities/{id}/conditions` gives them:

```text
POST /hooks/terminator HTTP/1.1
Content-Type: application/json
User-Agent: terminator/0.17.0
Terminator-Event: activity.created
Terminator-Delivery: 7f7a8f4c344745339fa5ac16fd745f88
Terminator-Signature: t=1765262400,v1=5d41402abc4b2a76b9719d911017c592...

{"version": 1, "id": "7f7a8f4c...", "event": "activity.created",
 "created_at": "2026-12-09T06:40:00+00:00", "webhook_id": "...",
 "activity": {"id": "...", "name": "Morning Run", "distance_m": 5000.0, ...},
 "weather": {"provider": "nws", "temperature_c": 5.0, ...},
 "air_quality": {"provider": "airnow", "aqi": 57, ...},
 "weather_sources": [{"provider": "nws", ...}, {"provider": "open_meteo", ...}],
 "air_quality_sources": [{"provider": "airnow", ...}, {"provider": "open_meteo", ...}]}
```

- `event` is `activity.created` (an activity stored here for the first time, not
  necessarily just created on Strava) or `ping` (a test, with no activity).
- `version` is the payload's shape. It goes up only for a change that could break a receiver
  (a field removed, renamed or retyped); new fields can appear without it, so ignore ones you
  don't know.
- `weather` and `air_quality` are as `GET /activities/{id}/conditions` gives them: every
  source's answer in `weather_sources` and `air_quality_sources` (observations first; each
  with its `provider` and `source`), and NWS's in `weather` and AirNow's in `air_quality`
  (null without one, even when Open-Meteo has an answer), as before Open-Meteo was a source
  (0.84.0), so receivers that read those see the same fields as before.
- `id` (also `Terminator-Delivery`) is the same on every retry of a delivery, so a receiver
  can ignore one it has already handled.
- `created_at` is when that attempt was sent (new on each retry, like `t` below).
- What's sent is read when it's sent, so it's the activity as stored then.
- `activity.attribution` is "Garmin [device model]" (such as `"Garmin Forerunner 265"`) when the
  activity was recorded on a Garmin device, `null` otherwise. Garmin's API brand guidelines ask
  that it stays with the data wherever it goes: if you show or pass on the activity, show or pass
  on its `attribution` too ([Garmin attribution](web-gui.md#garmin-attribution)).

## Checking the signature

`v1` is the HMAC-SHA256, keyed with the webhook's secret, of `<t>.` followed by the raw body.
Check it on the bytes you received (before parsing the JSON), compare in constant time, and
refuse a `t` more than a few minutes old so a captured request can't be replayed:

```python
import hashlib, hmac, time


def valid(secret: str, header: str, body: bytes) -> bool:
    parts = dict(p.split("=", 1) for p in header.split(","))
    expected = hmac.new(secret.encode(), f"{parts['t']}.".encode() + body, hashlib.sha256)
    fresh = abs(time.time() - int(parts["t"])) < 300
    return fresh and hmac.compare_digest(expected.hexdigest(), parts["v1"])
```

`t` is when that attempt was sent, so it's new on each retry.

## Delivery and retries

- **Success** is any 2xx. Connecting and each read get 10 seconds, and the whole attempt 60
  (RQ's job timeout), so a receiver can't hold the worker by answering a byte at a time.
  Anything else (a timeout, a 4xx or 5xx, or a redirect, which is never followed) is a failed
  attempt: it's recorded on the webhook
  (Settings shows it, in your time zone) and retried after 1 minute, 10 minutes, 1
  hour and 6 hours. After the last, the job shows as failed in Admin › Jobs (`source`
  `webhooks`, `kind` `webhook`).
- **It waits for the details and lookups.** A delivery is an RQ job that depends on its
  activity's details job and weather and air quality jobs, with failures allowed: it goes
  once each has finished or failed for good. One waiting for a retry holds it back, so
  Strava's rate limit or a weather outage can delay it by up to about 2 hours. Retrying a
  failed one by hand doesn't send it again.
- **At most 4 deliveries run at once** across all users (an RQ `RateLimit`). They share the
  worker with Strava syncs; a slow or silent receiver holds it for at most 60 seconds an
  attempt.
- **Nothing is sent** for a deactivated user, a webhook removed meanwhile, a paused one
  (tests aside), or while a superuser has [turned webhooks off](#turning-webhooks-off-for-everyone).

## Pausing a webhook that keeps failing

When 3 deliveries in a row fail every attempt (each about 7 hours of retries), the webhook is
paused (`paused_at`), so a receiver that's gone for good stops getting tries and filling the
failed jobs. Attempts with retries left and tests don't count; any success resets the count.
While it's paused, new activities aren't queued for it and deliveries already queued are
skipped. Settings shows it as paused, with the last error. Fix the receiver, send a test (tests
still go), then resume it (Resume, or `POST /webhooks/{id}/resume`). Activities that arrived
while it was paused aren't sent afterwards.

## Turning webhooks off for everyone

A superuser can stop every user's deliveries at once (say, while a receiver misbehaves):
**Admin › Users and invites › Webhooks**, or `PATCH /admin/webhooks` `{"enabled": false}`
(`GET /admin/webhooks` shows it). It's on by default and kept in `server_settings`, like the
weather and air quality switches. While it's off, new activities queue no deliveries, and those
already queued, tests included, are skipped when they run (no failure, nothing counted towards
pausing); they aren't sent once it's back on. Users keep their webhooks, and Settings tells them
it's off.

## Addresses, https and secrets

- **Private addresses are refused.** A webhook's host must resolve only to public addresses,
  not localhost, 10.x, 172.16-31.x, 192.168.x, 100.64.x (Tailscale), link-local or cloud
  metadata addresses, or the Compose services, so a user can't use one to reach the server's
  own network. IPv6 forms that carry an IPv4 address (mapped, compatible, NAT64, 6to4, Teredo)
  are judged by that address. Every address the host has must be public, not just one.
- **Checked twice, then pinned.** It's checked when the webhook is added and again for each
  delivery, and the request goes to an address that was checked (keeping the host name for TLS
  and the `Host` header, in ASCII for an international name), so a DNS answer that changes in
  between can't redirect it. If an address can't be connected to (an IPv6 one in a container
  without IPv6, say), the next is tried, up to 3; a request is never sent twice.
- **https on the internet.** A public address needs `https://`, so the activity, its start
  location included, never crosses the internet unencrypted. Plain `http://` is accepted only
  for a private address.
- **`WEBHOOKS_ALLOW_PRIVATE=true`** lifts the private-address rule, on a server where every
  user is trusted (say, to post to Home Assistant on your network, where `http://` is fine).
- **Proxy settings are ignored** (`HTTPS_PROXY` and the like), since the request must go to
  the checked address. A server that can reach the internet only through a proxy can't deliver
  webhooks.
- **Secrets** are stored encrypted (like Strava tokens) and never shown again, except to a
  request sent again with the same `client_id` within 10 minutes (below). There's no
  editing or rotating yet: to change a URL or secret, add the webhook again and remove the old
  one (its id changes). Webhook URLs are never logged, since some carry a token.

## Sending one again safely

A client can't always tell whether a webhook was added: the answer can be lost after the server
added it (a timeout, a dropped connection, a proxy's `502`). So `POST /webhooks` takes a
`client_id`: your own id for the webhook, up to 100 characters (a UUID, say), the same on every
retry.

```json
{"url": "https://hooks.example.com/terminator", "client_id": "8d0c2f4e-1b7a-4c39-9e55-3f6a2d8b1c07"}
```

- **New**: added as usual, `201`, with its `secret`.
- **Sent again within 10 minutes** of the first: that webhook comes back as it is, with its
  `secret`, and `200`; nothing is added, whatever the rest of the request says. Not even the
  limit of 10 is checked again, so a retry always gets its answer. Two copies sent at the same
  moment add one.
- **Sent again later**: `409`. The webhook is there (in `GET /webhooks`, with its `client_id`),
  but its secret isn't shown again: remove it and add another if you need the secret.
- Ids are each user's own. Removing a webhook frees its id: sent again after that, it's added
  again.
- Without `client_id`, nothing changes: each request adds one.

The form on Settings sends one of its own, so a double click or a reload adds one webhook.

