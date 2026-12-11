# Accounts, sign-ups and devices

## Accounts and sign-ups

**Who can sign up** is the `SIGNUPS` setting:

| `SIGNUPS` | Sign-up (GUI and `POST /auth/register`) |
| --- | --- |
| `open` (default) | Anyone who can reach the site |
| `invite` | Only with a one-time invite code, made by a superuser on the Admin page or with `POST /admin/invites`. Codes expire (7 days by default) and are stored only as hashes |
| `closed` | No one. Superusers add accounts with `make create-user email=…` |

With `invite` or `closed`, make the first account on the server:
`make create-user email=me@example.com superuser=1` (it asks for the password).

**Admin page (superusers).** Lists every account with its Strava link and activity count, and
can deactivate or reactivate one, or end all of its logins. A deactivated user can't log in and
their current logins stop working at once; their data is kept. The API is the same:
`GET /admin/users`, `PATCH /admin/users/{id}` with `{"is_active": false}`,
`POST /admin/users/{id}/logout-all`, and `GET`/`POST`/`DELETE /admin/invites`. Superuser rights
still come only from the server ([`superuser`](reference/commands.md#superuser)), never from the
page or the API.

**Log out everywhere.** Settings › Logins ends every login you have: other browsers, API
access and refresh tokens, and this browser. `POST /auth/logout-all` does the same from the API.
Changing your password ends your other logins but keeps the browser you changed it in. A
forgotten password is reset on the server ([Forgotten passwords](admin.md#forgotten-passwords)). API keys
aren't affected (revoke them separately). Phone app devices are removed too (see below). How it works: each user has a counter that every token
records when it's issued; bumping it invalidates all older tokens. Tokens from before 0.7.0
count as 0, so upgrading logs no one out.

**Rate limits.** Failed logins are counted per email and per client address, in Redis:

| Setting | Default | |
| --- | --- | --- |
| `LOGIN_MAX_FAILURES_PER_EMAIL` | 10 | then that email's logins get `429` (even with the right password) until the window ends |
| `LOGIN_MAX_FAILURES_PER_IP` | 50 | the same, per client address |
| `LOGIN_WINDOW_S` | 900 | the window, in seconds |
| `SIGNUPS_PER_IP_PER_HOUR` | 20 | sign-up attempts per address per hour |

A successful login clears that email's count. Responses carry `Retry-After`. Behind a reverse
proxy every request seems to come from the proxy, so per-address limits would lump everyone
together: set `FORWARDED_ALLOW_IPS` to the proxy's address (uvicorn then trusts its
`X-Forwarded-For`); the setups in [Running behind a reverse proxy](deploy/reverse-proxy.md) do.
Per-email limits work either way.

**Metrics.** With metrics on, `/metrics` also has `terminator_auth_logins_total{via,result}` (`via`: web,
api, device, refresh; `result`: success, failure, inactive, rate_limited), `terminator_auth_signups_total{result}`,
`terminator_auth_logouts_everywhere_total{by}`, and gauges counted at each scrape:
`terminator_users{state}` (active, inactive), `terminator_superusers` and
`terminator_strava_accounts` (linked). There's no count of active sessions: logins aren't
stored, so there's nothing to count.

Logins and sign-ups refused by the limits above count as `result="rate_limited"`, so they're
easy to alert on:

```promql
sum by (via) (increase(terminator_auth_logins_total{result="rate_limited"}[15m])) > 0  # a login limit was hit
sum(rate(terminator_auth_logins_total{result="failure"}[5m]))                          # wrong passwords per second
increase(terminator_auth_signups_total{result="rate_limited"}[1h]) > 0                 # the sign-up limit was hit
```

## Phone app devices

Groundwork for an iOS app with push notifications. Nothing sends notifications yet; this keeps
track of where they'd go, tied to each phone's login.

- The app logs in with `POST /auth/device-login`:
  `{"email": ..., "password": ..., "device": {"name": "Ada's iPhone", "platform": "ios",
  "app_version": "1.0", "push_token": "<APNs token>", "push_sandbox": false}}`. It gets the
  usual access and refresh tokens plus a `device_id`, with the same rate limits as `/auth/login`.
  `push_token` can wait: send it later with `PATCH /devices/current`.
- Those tokens carry the device's id and work only while the device exists. Removing it logs
  that phone out at once, and its push token goes with it. Refreshing records when it was
  last seen.
- `GET /devices` lists yours (push tokens are never shown, only whether there is one);
  `PATCH /devices/current` sets the app's push token, name or version (`push_token: null`
  stops notifications); `DELETE /devices/current` logs the phone out from the app; and
  `DELETE /devices/{id}` removes one from any login (a lost phone). Settings › Logins lists
  them with a Remove button.
- Log out everywhere, and changing your password, remove every device.
- A push token belongs to one app install, so if it turns up on another device (a reinstall,
  or someone else logging in on that phone) it moves there, and nobody gets another person's
  notifications.
- Devices log in with the user's password, never with API keys, which stay machine-only.
