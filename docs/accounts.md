# Accounts, sign-ups and devices

## Accounts and sign-ups

**Who can sign up** is one of three modes, for the web app, the phone app and
`POST /auth/register` alike:

| Mode | Who can make an account |
| --- | --- |
| `open` | Anyone who can reach the site |
| `invite` | Only with a one-time invite code, made by a superuser on the Admin page or with `POST /admin/invites` (each with a link and QR code for the phone app: [Invite links](#signing-up-in-the-app)). Codes expire (7 days by default) and are stored only as hashes |
| `closed` | No one. Superusers add accounts with `make create-user email=…` |

The mode is a superuser's choice on **Admin › Sign-ups**, if one was made, else the `SIGNUPS`
setting. `SIGNUPS` is `open` on a development server (`make up`), and `invite` on one set up
from the [deploy guide](deploy/index.md) or [on Google Cloud](deploy/google-cloud.md): there,
sign-ups are on, but only for people you invite.

With `invite` or `closed`, make the first account on the server:
`make create-user email=me@example.com superuser=1` (it asks for the password).

### Turning sign-ups on or off

Log in as a superuser and open **Admin › Sign-ups**. Pick **Open** to let anyone sign up, **By
invite** for invite codes only, **Closed** to stop sign-ups, or **The server's SIGNUPS
setting** to go back to it, then **Save**. It applies at once, on the web app and in the
phone app, with no restart, and stays chosen through restarts and upgrades. While a mode is
chosen there, changing `SIGNUPS` has no effect: pick the setting again first.

There's no email check, so on a server anyone can reach, **Open** lets anyone in who finds it.
To let in only people you know, keep **By invite** and send each one an invite from
**Admin › Invites** (a code, a link, and a QR code for the phone app).

The same choice, for a script or from the server:

| Where | Show it | Choose it (`open`, `invite`, `closed`, or `setting` to go back to `SIGNUPS`) |
| --- | --- | --- |
| Development (`make up`) | `make signups` | `make signups mode=open` |
| Docker Compose ([deploy guide](deploy/index.md)) | `docker compose exec api python -m app.cli signups` | `docker compose exec api python -m app.cli signups open` |
| Google Cloud | `scripts/gcp/signups.sh --project my-project --region us-central1` | `scripts/gcp/signups.sh --project my-project --region us-central1 open` |
| The API (a superuser's token) | `GET /admin/signups` | `PATCH /admin/signups` with `{"signups": "open"}` (`null` for the setting) |

`GET /admin/signups` answers `{"signups": "open", "source": "admin", "setting": "invite"}`:
the mode now, whether a superuser chose it (`admin`) or it's the setting (`setting`), and
`SIGNUPS` itself. On Google Cloud, the script runs the command in the one-off admin job, so
what it says is in the job's logs ([Hosting on Google Cloud](deploy/google-cloud.md#settings)).
Who chose it, and when, is on **Admin › Settings** (the `signups` switch).

Changing `SIGNUPS` itself still works (in `.env`, then `docker compose up -d`, or with
`settings.sh` on Google Cloud), but needs a restart and counts only while no mode is chosen on
Admin; it's the server's starting point.

**Admin page (superusers).** Lists every account with its Strava link and activity count, and
can deactivate or reactivate one, or end all of its logins. A deactivated user can't log in and
their current logins stop working at once; their data is kept. The API is the same:
`GET /admin/users`, `PATCH /admin/users/{id}` with `{"is_active": false}`,
`POST /admin/users/{id}/logout-all`, and `GET`/`POST`/`DELETE /admin/invites`. A full Strava sync
(`POST /strava/sync?full=true`, or the Integrations page's "Full sync") is theirs only too, and
`GET /users/me`'s `is_superuser` says whether you're one (the phone app reads it). Superuser rights
still come only from the server ([`superuser`](reference/commands.md#superuser)), never from the
page or the API.

**Log out everywhere.** Settings › Logins ends every login you have: other browsers, API
access and refresh tokens, and this browser. `POST /auth/logout-all` does the same from the API.
Changing your password ends your other logins but keeps the one you changed it in:
the browser, on Settings, or over the API, `POST /users/me/password` with
`{"current_password": "...", "new_password": "..."}` (8 to 128 characters), whose answer is new
access and refresh tokens for that login (the ones sent stop working); a wrong current password
gets `403`. The new password and the end of the other logins are saved together, never one
without the other, and of two changes at once only the first goes through: the second's login
has ended, so it gets `401` and changes nothing. A forgotten password is reset on the server ([Forgotten passwords](admin.md#forgotten-passwords)). API keys
aren't affected (revoke them separately). Phone app devices are removed too (see below). How it works: each user has a counter that every token
records when it's issued; bumping it invalidates all older tokens. Tokens from before 0.7.0
count as 0, so upgrading logs no one out.

**Rate limits.** Failed logins are counted per email and per client address, in Redis. So
are wrong passwords given while logged in (changing your password, deleting your account), so
a stolen login can't be used to guess the password:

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

## Your time zone

Each account can have a time zone of its own: Settings › Preferences, or `time_zone` in
`PATCH /users/me/preferences` (an IANA name, such as `America/New_York`; `""` goes back to the
server's). Until you pick one, the server's `TIMEZONE` is used, as before. It's where every
calendar question is answered for you:

- what's today and this week: Home, Totals, and the daily totals on Measurements
  ([Today and this week](apple-health.md#today-and-this-week));
- which week, month or year an activity counts in (Totals, `GET /activities/totals`);
- injuries: what's today (none can start, end or have a check-in after it) and which day an
  activity fell on in an injury's course;
- the times the web app shows, and a time typed without an offset (a measurement, the API's
  `after` and `before`);
- the [check-in reminder](push-notifications.md#a-sync-finishing-and-check-in-reminders)'s
  hour, and its "once a day".

The phone app's Home tab and rotation send the phone's own time zone with each request
(`tz`), which wins for that request, so travelling with the phone follows it there. A zone the
server's database doesn't know is refused (`422`, or a message on Settings), since totals are
worked out there. It's stored with the account and deleted with it.

## Deleting an account

**Delete account** in Settings (or `DELETE /users/me` with `{"password": "..."}` in the body)
deletes your account and everything of yours, for good. It asks for your password again, so a
login left open somewhere isn't enough to do it (wrong ones count against the
[login limits](#accounts-and-sign-ups)). In order:

1. Our access at Strava is revoked, as unlinking does. If Strava can't be reached, nothing is
   deleted (the GUI says so, the API answers `502`): try again later.
2. Everything from Strava is deleted: your activities, with the weather and air quality looked
   up for them, and your gear, including what was ours alone (local names, presets an activity
   was renamed with, gear marked retired or running, local defaults).
3. Your account goes, and with it your phone app devices (logged out, no more notifications),
   outbound webhooks, API keys, injuries and their check-ins, body measurements, exercises and yoga poses, logged workouts, routines, name presets,
   workout rotation
   and preferences. Every login
   ends: the GUI sends you to the login page saying it's done, and the API answers `204`.

Your activities on Strava itself aren't touched. Webhook deliveries already sent stay with
whoever received them, and the server's logs keep what they logged (ids, not activities).
Jobs already queued for your activities find them gone and stop. The email address is free
again afterwards, for a new sign-up.

Someone who runs the server can delete any account, for a user who asks and can't log in
(a forgotten password, a deactivated account):

```bash
docker compose exec api python -m app.cli delete-user ada@example.com --yes
make delete-user email=ada@example.com yes=1   # in development
```

Deactivating an account (Admin) is different: it stops the logins and keeps everything, and
can be undone.

**Why.** Strava's [API Policy](https://www.strava.com/legal/api_policy) requires an app to delete
a user's Strava data, and anything derived from it, when the user asks or takes back the
app's access, and to confirm it was done. So unlinking Strava deletes it too (see below).

### Unlinking Strava

**Unlink Strava** on the Integrations page (or `DELETE /strava/account`) revokes our access at
Strava and deletes everything synced from it: your activities (with their weather and air
quality), gear, and when a notification about one was last sent. Your account, settings
(notification choices included) and presets stay. Linking again syncs your
activities afresh, as the first time; local names and preset renames don't come back.

Taking the app's access back on Strava's side does the same once we hear of it: the
[Strava webhook](strava-webhook.md) tells us (after checking with Strava). Without the
webhook, nothing deletes it unless the server turns on `STRAVA_UNLINK_IF_REVOKED` (the next
sync then checks with Strava when its token is refused) and, for within a day,
`STRAVA_NIGHTLY_SYNCS` (at a cost in Strava quota); both are off by default, and Strava's API
Policy needs them without the webhook: see
[Without the webhook](strava-webhook.md#without-the-webhook).

### Deleting a superuser

A superuser deletes their account the same way, with more effects, which the Delete account
card points out:

- **Their API keys go too**, including any that Prometheus (or anything else) uses to scrape
  `/metrics`. Scrapes start failing with `401` (`up == 0`) until another superuser makes a
  new key and the scrape config uses it. Make the new key first.
- **The last superuser.** With nobody left, nobody can use Admin: users, invites, jobs, the
  full details trickle and the server switches. Nothing stops running, but nobody can change
  any of it until someone who runs the server makes a superuser again
  ([`superuser`](reference/commands.md#superuser), see
  [Superusers](admin.md#superusers)). Grant it to someone else first.
- **What stays.** Invites they made keep working (they no longer show who made them), and
  server settings they changed keep their values (without who changed them last).

## Phone app devices

For the [iOS app](ios-app.md): each phone's login, and where its [push notifications](push-notifications.md)
go.

- The app logs in with `POST /auth/device-login`:
  `{"email": ..., "password": ..., "device": {"name": "Ada's iPhone", "platform": "ios",
  "app_version": "1.0", "push_token": "<APNs token>", "push_sandbox": false}}`. It gets the
  usual access and refresh tokens plus a `device_id`, with the same rate limits as `/auth/login`.
  `push_token` can wait: send it later with `PATCH /devices/current`. The device can also say
  the newest notification payload version its app reads (`push_payload_version`, optional:
  see [Payload versions per phone](push-notifications.md#payload-versions-per-phone)).
- The device can carry the app's own id for its install, `client_id` (up to 100 characters: a
  UUID the app keeps), optional. A login whose answer was lost (a timeout, a dropped
  connection) can then be sent again safely: if you already have a device with that
  `client_id`, that device comes back (the same `device_id`, `201` as ever) rather than a
  second one, updated with only the fields the request sends: one left out keeps its value (a
  push token set since with `PATCH /devices/current`), an explicit `null` clears it. Its earlier login keeps working. Logging in
  with a QR code does the same. Ids are each user's own; a removed device frees its id, so the
  next login from that install makes a new one. Without `client_id`, each login is a new
  device. `GET /devices` shows each one's `client_id`.
- Those tokens carry the device's id and work only while the device exists. Removing it logs
  that phone out at once, and its push token goes with it. Refreshing records when it was
  last seen.
- `GET /devices` lists yours (push tokens are never shown, only whether there is one);
  `PATCH /devices/current` sets the app's push token, name, version or
  `push_payload_version` (`push_token: null` stops notifications); `DELETE /devices/current` logs the phone out from the app; and
  `DELETE /devices/{id}` removes one from any login (a lost phone). Settings › Logins lists
  them with a Remove button.
- Log out everywhere, and changing your password, remove every device, except a phone that
  changed the password itself: it keeps its device (and its notifications), with new tokens.
- A push token belongs to one app install, so if it turns up on another device (a reinstall,
  or someone else logging in on that phone) it moves there, and nobody gets another person's
  notifications.
- Devices log in with the user's password, or a QR code's pairing code (below), never with
  API keys, which stay machine-only.
- `POST /devices/current/test-push` sends the phone a test notification, or a
  [sample](push-notifications.md#samples) of a real activity's (see
  [Push notifications](push-notifications.md#registering)). A push token Apple says it doesn't
  know is dropped, so the app sends its token again on each launch.

### Logging in with a QR code

Instead of typing the server's address, an email and a password on the phone, show a QR code in
the browser and scan it with the app: **Settings › Logins › Log in the phone app with a QR
code**. It asks for your password first (wrong ones count against the login limits, like a
failed login), then shows the QR code and the same code as text, to type in if the camera won't
do. The code:

- works **once**, for **5 minutes**, and only for you: whoever uses it first is logged in as you,
  so don't share it or leave it on screen;
- stops working when you log out everywhere or change your password, and when you show a new
  one (one at a time);
- is kept only as a hash, in Redis, until it's used or runs out (once used by a phone that
  sent its `client_id`, 2 minutes more, with a hash of that id, for a retry: below); the page
  showing it isn't cached.

The QR code sends the phone to the address you opened Settings at, so open it at one the phone
can reach too: on a development stack, the computer's address on your network
(`http://192.168.1.20:8847`), not `localhost`, which on the phone is the phone itself.

**For the app** (this is its contract with the server). The QR code holds a link:

```text
terminator://pair?v=1&server=https%3A%2F%2Fterminator.example.com&code=K7Q2-M9XD-4TPA
```

- `v`: the link's version, `1`. A change that could break the app gets a new one; the app
  should refuse a version it doesn't know, asking for an update.
- `server`: the address the browser reached the server at (behind a proxy, the address it
  forwards), with no trailing slash. The API is under it at `/api/v1`.
- `code`: 12 characters from Crockford's base32 (digits and letters without I, L, O and U), in
  three groups. Case, spaces and dashes don't matter.

The iPhone's camera opens a `terminator://` link in the app, which registers the scheme. The
app then sends the code with its device, as for `/auth/device-login`, to
`POST {server}/api/v1/auth/device-pair`:

```json
{"code": "K7Q2-M9XD-4TPA",
 "device": {"name": "Ada's iPhone", "platform": "ios", "app_version": "1.0"}}
```

It gets the same answer as `/auth/device-login` (`201`: access and refresh tokens and a
`device_id`), and from then on works as any device does. A wrong, used or expired code is
`401`, an inactive account `403`, and too many wrong codes from one address `429` (they count
with that address's failed logins, with `Retry-After`).

If the answer is lost (a timeout, a dropped connection), the app can send the same request
again for 2 minutes after the code was used, as long as its device has a `client_id` (the
install's own id, a random UUID the app keeps; see [Phone app devices](#phone-app-devices)): it
gets the device the first request made, logged in again (if the first is still being
handled, the retry waits for it). A retry never makes a device: if there's none (removed since,
from Settings or the app, or the first request failed before making it), it's `401`, and the
phone needs a new code. Only that phone can: the same code with another `client_id`,
or none, is `401` as for any used code. The server keeps only hashes of the code
and the `client_id`, for those 2 minutes, and logging out everywhere ends it as it ends a code. Logins this way are counted in
`terminator_auth_logins_total{via="pairing"}` ([metrics](metrics.md)).

### Signing up in the app

The phone app makes an account itself (since its 0.32.0), with the same rules as the web app's
sign-up page, and opens invite links (`terminator://signup`) with the server and code filled in.
It's the app's contract with the server:

1. **Ask whether the server takes sign-ups:** `GET /auth/signups` (no login) answers
   `{"signups": "open"}`, `"invite"` or `"closed"` ([Turning sign-ups on or off](#turning-sign-ups-on-or-off)). The web app's sign-up
   page says as much to anyone. With `closed` the app doesn't offer sign-up; with `invite` it
   asks for an invite code.
2. **Sign up:** `POST /auth/register` with `{"email", "password", "full_name", "invite_code"}`
   (the last two optional; the password 8 to 128 characters). It answers `201` with the user
   (`id`, `email`, ...) and no tokens. Refusals: `403` when sign-ups are closed or the invite
   code is missing, wrong, used or expired (`detail` says which), `409` when the email already
   has an account, `422` for a password too short or too long, `429` for too many sign-ups from
   one address (with `Retry-After`).
3. **Log in** as usual, with the same email and password: `POST /auth/device-login`
   ([Phone app devices](#phone-app-devices)).

**Sending one again safely.** A sign-up has its own key, the email, so it takes no
`client_id`. If its answer is lost (a timeout, a dropped connection), the app sends it again
and gets `409`: the first one made the account. It then logs in with the same email and
password, which finishes it (a `401` there means the email had an account already, someone
else's). Two copies at once make one account: the second is `409` too. Nothing is sent by email:
there's no email check, so on a server anyone can reach, sign-ups by invite keep them to the
people you invite.

**Invite links.** A new invite on **Admin › Invites** shows its code, the code as a link for
the app, and that link as a QR code: scanned with the app (or the iPhone's camera, which opens
it), it opens sign-up with the server and the code filled in. `POST /admin/invites` gives the
link too (`link`), and is safe to send again with a `client_id`
([Sending an invite again safely](#sending-an-invite-again-safely)). Like the code, it works once, until the invite expires; the code still works
on the web app's sign-up page.

```text
terminator://signup?v=1&server=https%3A%2F%2Fterminator.example.com&code=inv_...
```

- `v`: the link's version, `1`; the app refuses one it doesn't know.
- `server`: the address the invite was made at, as Admin was reached (no trailing slash), as
  in the QR code's login link.
- `code`: the invite code, as Admin shows it.

`tests/app_link_cases.json` writes invite links down case by case (`signup`, and
`signup_refused` for links the app opens nothing for), beside the
[Open in the app](ios-app.md#open-in-the-app) links, for the app to copy into its tests.

### Sending an invite again safely

The phone app makes invites too (Settings › Invite someone, its 0.38.0, for superusers), and
can lose the answer after the server made one (a timeout, a dropped connection). So
`POST /admin/invites` takes a `client_id`: the client's own id for the invite, up to 100
characters (a UUID, say), the same on every retry. The server keeps only a code's hash, so:

- **New**: made as usual, `201`, with the `code` and `link`.
- **Sent again within 10 minutes**: that invite comes back as it is, with the same `code` and
  `link`, and `200`; nothing is made, whatever the rest of the request says. Two copies sent at
  the same moment make one. For those 10 minutes the code is also kept encrypted in Redis
  (never in the database), so a retry can be given it; then Redis forgets it.
- **Sent again later**: `409`. The invite exists (on **Admin › Invites**, with its
  `client_id` in `GET /admin/invites`) but its code isn't shown again: withdraw it and make
  another.
- Ids are each superuser's own. Without `client_id` (the app's 0.38.0 sends an empty body),
  each request makes an invite, as before.

The Admin page's invite form sends one of its own, so a double click or a reload makes one
invite and shows its code. If Redis can't be reached, the invite is still made, but a retry
gets `409`.
