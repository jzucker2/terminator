# Push notifications

When a new run, workout or yoga session arrives, the phone app can get a notification with
actions on it. A run gets two: one to pick its shoes, and one to rename it. For a workout you
pick one of your name presets. For yoga you rename it. They go through Apple's push service (APNs) to the
[phone app devices](accounts.md#phone-app-devices) of users who turn them on.

The phone app is [terminator-iOS](ios-app.md), and [For the phone app](#for-the-phone-app) is
the spec it's built against: it reads payload version 2 since its 0.3.0 (see
[Notifications: payload versions](ios-app.md#notifications-payload-versions)).

## Setting it up

A server sends nothing until it has an APNs key, from an Apple developer account:

1. On [Certificates, Identifiers & Profiles](https://developer.apple.com/account/resources/authkeys/list),
   go to Keys, add one with **Apple Push Notifications service (APNs)** on, and download its
   `.p8` file. Apple lets you download it only once. Note the key id shown beside it.
2. Your team id is in [Membership details](https://developer.apple.com/account#MembershipDetailsCard).
3. Set these four, then restart the API and the worker. With the compose stack, in development
   or on a server, they go in `.env` (`make env` made it; the four are there, commented out),
   and `make up` (on a server, `docker compose up -d`) starts both again with them. Until they're
   set, step 4 answers "APNs isn't set up on this server".

   | Setting | What it is |
   | --- | --- |
   | `APNS_KEY` | The `.p8` file's contents. In an env file put it on one line, with each line break written as `\n` (`awk 'BEGIN { ORS = "\\n" } 1' AuthKey_ABC123DEFG.p8` prints it so) |
   | `APNS_KEY_ID` | The key's id (10 characters) |
   | `APNS_TEAM_ID` | Your team id (10 characters) |
   | `APNS_TOPIC` | The app's bundle id, such as `com.example.terminator` |

   On Google Cloud, `apns.sh` does all four in one go, from the downloaded file: it checks the
   file, stores the key as a secret (`APNS_KEY`, written on one line for you), sets the other
   three, and starts the API and worker again with them. The key id comes from the file's name
   (`AuthKey_<key id>.p8`), or `--key-id`:

   ```console
   $ scripts/gcp/apns.sh --project my-project --region us-central1 \
       --key-file ~/Downloads/AuthKey_ABC123DEFG.p8 \
       --team-id TEAM123456 --topic com.example.terminator
   ```

   See [Push notifications](deploy/google-cloud.md#push-notifications) there.
4. Check that Apple accepts them, without a phone:

   ```console
   $ make apns-check              # production (App Store and TestFlight builds)
   $ make apns-check sandbox=1    # development builds from Xcode
   $ docker compose exec api python -m app.cli apns-check   # on a server
   $ scripts/gcp/apns.sh --project my-project --region us-central1 --check   # Google Cloud
   ```

   Or press **Check production** or **Check the sandbox** on Admin › Push notifications.

   This sends to a made-up device token. Apple answers `BadDeviceToken` once it has accepted the
   key, and `InvalidProviderToken` if it hasn't. Nothing reaches any phone. See
   [Commands](reference/commands.md).
5. Once a phone has logged in to the app with notifications allowed, send it a test
   notification from **Admin › Push notifications** (see below), or from the app's own
   settings.

### The switch and test notifications

On **Admin › Push notifications**, superusers can:

- **Turn notifications off for everyone** (after a confirmation), for example while something
  misbehaves, and back on. Off, nothing more is sent, including notifications already queued
  and tests, and they aren't sent later. Phones stay registered (their push tokens are kept)
  and users keep their choices, so turning it back on works at once. The API's form is
  `PATCH /admin/push {"enabled": false}`.
- **Send a test notification** ("Notifications work", category `terminator.test`) to one
  device, anyone's, or to every device that can get one (a push token, an active owner). Each
  is a job, as the app's own test is; Admin › Jobs shows what Apple said. The API's form is
  `POST /admin/push/test`, with `{"device_id": "..."}` for one device or `{}` for all; it
  answers with the jobs, which `GET /jobs/{job_id}` reads.
- **Send a sample** in place of the test: pick "Sample run", "Sample workout" or "Sample yoga"
  beside the button (`"kind": "run"`, `"workout"` or `"yoga"` in the API). Each phone gets a
  [sample](#samples) of its owner's newest activity of that sport. For one phone whose owner
  has none, it says so (`404` in the API); sent to all, an owner without one gets nothing and
  that job's result is `no_activity`.
- **See each phone's last test**: the table of phones (owner, phone, its build: development
  or App Store and TestFlight) shows what Apple said to its last test, from here or from the
  phone app, such as "Sent", "Apple doesn't know this phone's token: it was dropped, ..." or
  "Apple refused the key", while its job is kept (`JOB_RESULT_TTL_S`). A phone whose token a
  test dropped stays in the table with that answer, marked "No push token", until the app sends
  a new token or the answer expires.
- **Check the key with Apple**, for production or the sandbox, without a phone: the same
  check as `apns-check` above, run as a job in the worker (so it uses the worker's provider
  token and network). The page shows the answer under the buttons: "Apple accepted the key",
  or "Apple refused the key" with Apple's reason. It's also a superuser's
  `POST /admin/push/check {"sandbox": false}`, answering with the job; the job's result is
  `accepted`, `auth_failed`, `refused` or `off`, and it fails if APNs can't be reached. It works
  while notifications are switched off, and isn't retried.

## Turning them on

Each user turns them on for themselves, in Settings › Notifications or with
`PATCH /users/me/preferences`. They're off by default.

| Preference | What it does |
| --- | --- |
| `notify_new_activities` | Notifications for new runs, workouts and yoga sessions |
| `notify_always` | `false` (the default): only when something is missing (below). `true`: for every one |
| `notify_run_always` | The same for runs only: `true` sends a run's notifications for every run, even with nothing missing, while workouts and yoga still get theirs only when something is missing. Off by default; with `notify_always` on it changes nothing |
| `notify_run_shoes`, `notify_run_rename`, `notify_workout`, `notify_yoga` | Each kind of notification (below) on its own: a run's shoes, a run's name, a workout's preset, a yoga session's name. All on by default, so `notify_new_activities` alone sends every kind |
| `notify_sync_done` | A notification when a Strava sync you started finishes ([below](#a-sync-finishing-and-check-in-reminders)). Off by default, and not tied to `notify_new_activities` |
| `check_in_reminders`, `check_in_reminder_hour` | A daily reminder to check in on a current injury, at that hour (0 to 23, in your time zone, or the server's `TIMEZONE`; 19 until changed) ([below](#a-sync-finishing-and-check-in-reminders)). Off by default, and not tied to `notify_new_activities` |

`GET /users/me` also says when one of each kind was last sent (`run_shoes_notified_at`,
`run_rename_notified_at`, `workout_notified_at`, `yoga_notified_at`, `sync_done_notified_at`,
`check_in_notified_at`: when Apple took it for at least one of your phones; `null` until one
is). Samples don't count. Settings › Notifications
shows each kind's switch with that time beside it, and says so when a run's shoes can't be
offered because Strava's edit permission is missing.

With a kind off, an activity that would only get that kind gets nothing (its job's result is
`off`), and one that gets another kind still gets that: a run with its shoes off still gets
its name notification. A sport with all its kinds off isn't queued at all. Only the
notification stops: `missing` on `GET /activities` (and `?missing=`) still lists what's
missing, so a "what needs doing" list stays as it is.

They go to every device of theirs that has a push token, and only for activities that started
within `FOLLOWUP_MAX_AGE_DAYS`. A full sync's history, or a first link, never sends a flood of
them.

## What each sport gets

The same rules say what each activity is missing in the API (`missing` on `GET /activities`,
[API](api.md#reading-activities)), whether or not it got a notification.

| Sport types | Notification | Offers | Sent when |
| --- | --- | --- | --- |
| Run, TrailRun, VirtualRun | Shoes (`terminator.run.shoes`) | Its shoes (your active running gear, the default first) | It has no shoes, or your default ones (Strava's primary, which Strava puts on by itself, or the default you set here) |
| Run, TrailRun, VirtualRun | Name (`terminator.run.rename`) | A new name | It's still named as Strava names new ones ("Morning Run") |
| Workout, WeightTraining | `terminator.workout` | Your [name presets](web-gui.md) for that sport type; picking one renames it to the preset | It isn't named with a preset |
| Yoga | `terminator.yoga` | A new name | It's still named as Strava names new ones |
| Run, TrailRun, VirtualRun | Stretch (`terminator.run.stretch`) | Nothing: a reminder | There's no [post-run stretch](post-run-stretch.md) after it yet, about an hour after it ends |

With `notify_always` (or, for runs, `notify_run_always`), each is sent whether something is
missing or not, so a run gets both (the shoes one only when there are shoes to offer: see
below). That's a way to check every run's shoes, not only those with none or the default. A run's shoes and name come in two notifications because iOS shows one kind of action
well on a notification: a text field for the name would swallow the list of shoes beside it.

Other sports get none. Picking shoes edits the activity on Strava, so it needs the
`activity:write` permission. Without it a run gets no shoes notification, and a rename from
its name notification happens here only. A workout whose sport type has no presets gets no
notification. Strava's names are recognised in English only ("Morning", "Lunch", "Afternoon",
"Evening", "Night", then the sport).

Runs and workouts never get each other's actions: runs don't get presets.

If an old pair keeps turning up already set on new runs, it's your default pair on Strava:
Strava puts its default on every new activity by itself. Change the default on Strava (or
retire the old pair there), or set a default of your own here on the Gear page, which is
also counted as missing shoes. A pair you no longer use stays in the list of shoes offered
until Strava marks it retired or you mark it not active on the Gear page.

## A sync finishing, and check-in reminders

Two kinds aren't about a new activity. Each is off until you turn it on, by itself: neither
needs `notify_new_activities`, and that switch doesn't turn them on.

| Notification | Sent when | Says |
| --- | --- | --- |
| A Strava sync finishing (`terminator.sync.done`) | A sync you started finishes: the Sync button on Integrations, `POST /strava/sync`, or linking Strava (its first sync, of everything). Never the nightly syncs, nor new activities from Strava's webhook (each has its own notification) | How many new activities it found, and whether it was a full sync |
| Checking in on an injury (`terminator.injury.check_in`) | Once a day, at your `check_in_reminder_hour` (in your time zone, or the server's `TIMEZONE` until you pick one), when you have a current injury (started, not ended) without a check-in that day | That there's an injury to check in on, never which: its payload has the injuries' ids only, so no health details go through Apple |

A sync that fails, or that's still retrying, sends nothing; one you start while another is
already running (a nightly one, say) isn't queued, so nothing tells you when that one ends. The
check-in reminder is looked for once an hour by the worker's maintenance: if no worker was
running at your hour, it goes at the first look after, the same day. Once you've checked in on
each current injury that day, it isn't sent. Neither has actions; a tap opens the app (the
check-in reminder's `injury_ids` say which injuries to offer).

## For the phone app

### Registering

Log in with `POST /auth/device-login`, and send the APNs device token as `push_token` (hex),
with `push_sandbox: true` for development builds. Send it again with `PATCH /devices/current`
on each launch, because the token can change. If Apple says it doesn't know a token, the server
drops it, and that device gets nothing until the app sends a token again. See
[Phone app devices](accounts.md#phone-app-devices).

`POST /devices/current/test-push` sends a test notification (category `terminator.test`) to
the phone that asks. It answers `202` with a job; `GET /jobs/{job_id}` then gives the result:
`sent`, or what Apple said (while APNs can't be reached it waits for a retry, as below). It
answers `409` without a push token, and `503` while the server can't send notifications.

### Samples

To check how the app shows a real notification and that its buttons work, without waiting for
a new activity, send `{"kind": "run"}` (or `"workout"`, `"yoga"`) to the same
`POST /devices/current/test-push`. The server builds the notifications of the user's newest
activity of that sport (Run, TrailRun, VirtualRun; Workout, WeightTraining; Yoga) as it would
for a new one, and sends them to this phone:

- Everything that sport gets is offered, as with `notify_always`, even if nothing is missing.
  It doesn't need `notify_new_activities` on, or that sport's kinds, and it doesn't count as
  the last one sent.
- The title starts with "Sample: ", and the payload has `"sample": true` in `terminator`.
- It carries the activity's real id, so its buttons change that activity (picking shoes sets
  them; a rename renames it, on Strava too if `rename_on_strava`), unless the app sends them
  as a dry run: `?dry_run=true` on `PATCH /activities/{id}` and
  `POST /activities/{id}/rename` runs every check the real request runs (the activity is
  yours, the gear exists, the name's tidying and limits, the preset, Strava's write
  permission) and answers as it would, but stores nothing and sends nothing to Strava. Only
  what Strava itself would refuse isn't checked. It has the activity's
  collapse ids too, so it replaces that activity's own notification on the phone, if one is
  still showing.
- It answers `404` ("No run to send a sample of.") if the user has no such activity. The job's
  result is `sent` (or what Apple said), `no_activity` if the activity was deleted before the
  job ran, or `not_eligible` if there's nothing to offer (a workout with no presets for its
  sport type). A run always has something: without permission to write to Strava it offers
  no shoes, but still a rename, kept here.

Without a `kind` (or without a body), it's the plain test notification. Samples share the test
notification's job, so a sample and a test can't both be waiting for the same phone.

### Sending an activity's notifications again

`POST /activities/{id}/notify` (and **Send notification** on an activity's page in the web
app) sends one activity's notifications to all of the user's phones again, as a new
activity's, not a sample: no "Sample: " and no `sample` in the payload, so its buttons change
that activity, and it counts as the last one sent of each kind. Unlike a new activity's:

- it works for an activity of any age, and without `notify_new_activities` on;
- everything its sport gets is offered, as with `notify_always`, even if nothing is missing,
  whatever kinds the user turned off.

It still needs APNs set up and the superusers' switch on (`503` otherwise), a sport that gets
notifications (`422` for others), a phone with a push token (`409`), and for a workout, name
presets for its sport type (`409`: nothing to offer). It answers `202` with
a job (`GET /jobs/{job_id}`: `sent`, or why not, as for a new activity's); while one for the
activity is pending, that one comes back (`already_queued`). It uses the activity's collapse
ids, so it replaces that activity's notification on the phone if one is still showing. It goes
to every phone of the user, not only the one asking. A run linked without Strava's write
permission gets its name notification only (no shoes to offer), and the job still ends `sent`.

### Payload versions per phone

The app can say which payload version it reads: `push_payload_version` in the device at
`POST /auth/device-login` (or `/auth/device-pair`), and again with `PATCH /devices/current` after
an update. It's optional, so nothing changes for an app that doesn't send it:

- Not said (`null`, every app before this): sent everything, as before.
- The server's version (today 2) or newer: sent everything.
- Older than the server's: held back. That phone gets no notifications, tests included, until
  its app is updated and says a newer version, rather than ones it can't read. If none of the
  user's phones reads it, the job's result is `old_app`.

Admin › Push notifications shows each phone's version ("not said" for one that didn't). So a
new payload version can go out without breaking phones still on an old app: once the app sends
its version, the server holds the new one back from those that don't read it yet.

### Wording

The server is the source of truth for what notifications say and what each kind is called.
A client uses these words as they are: the iOS app takes them from here (and from
`GET /labels`, which lists each kind's name, see
[The web app's words and icons](ios-app.md#the-web-apps-words-and-icons)), never words of its
own for them. A change to them is made here first, then in the app. A test checks this table against
the code.

| Kind (`aps.category`) | Name (`GET /labels`; Settings, beside each one's switch) | Title | Body |
| --- | --- | --- | --- |
| `terminator.run.shoes` | A run's shoes | The run's name | Which shoes did you wear? |
| `terminator.run.rename` | A run's name | The run's name | Give it a name? |
| `terminator.workout` | A workout's preset | The workout's name | Which workout was it? |
| `terminator.yoga` | A yoga session's name | The session's name | Give it a name? |
| `terminator.run.stretch` | Stretch after a run | The run's name | Time for your post-run stretch. |
| `terminator.sync.done` | A Strava sync finishing | Strava sync done | New activities: {count}. |
| `terminator.injury.check_in` | Checking in on an injury | Injury check-in | How are you feeling today? |
| `terminator.test` | Test notification | Notifications work | This phone gets them. |

- The title is the activity's name as the user sees it (its name here if it was renamed here
  only), or "New activity" without one ("Your run" for the stretch reminder).
- `{count}` is how many new activities the sync found (`new_activities` in the payload, `0`
  when none).
- A [sample](#samples)'s title starts with "Sample: ".
- An activity recorded on a Garmin device has a subtitle, "Garmin" and the device's model
  ("Garmin Forerunner 265"), which Garmin requires wherever its data is shown.
- The buttons' words are the app's own, not set here: the server says only which action
  each kind has, if any ([Actions](#actions)).

### The payload

There's an example below of every kind of notification the server sends. Each is exactly what
the server sends for the activity it describes, whole (a test builds them and compares), so a
client can test against them as they are; the iOS app copies them into its tests.

#### A run: shoes, name and the stretch reminder

A new run with no shoes (Strava's default ones count as none), Strava's name and no stretch
after it yet (the [post-run stretch](post-run-stretch.md) is on by default), recorded on a
Garmin, gets two at once, the shoes first, and a stretch reminder later. The shoes:

```json
{
  "aps": {
    "alert": {
      "title": "Morning Run",
      "subtitle": "Garmin Forerunner 265",
      "body": "Which shoes did you wear?"
    },
    "category": "terminator.run.shoes",
    "sound": "default",
    "thread-id": "terminator.activities"
  },
  "terminator": {
    "v": 2,
    "event": "activity.created",
    "activity_id": "6f0c1d2e-8a4b-4c3d-9e5f-1a2b3c4d5e6f",
    "sport_type": "Run",
    "missing": ["shoes", "name", "stretch"],
    "rename_on_strava": true,
    "shoes": [
      {"id": "g12345", "name": "Pegasus 41", "current": true},
      {"id": "g67890", "name": "Vaporfly 3", "current": false}
    ]
  }
}
```

And the name:

```json
{
  "aps": {
    "alert": {
      "title": "Morning Run",
      "subtitle": "Garmin Forerunner 265",
      "body": "Give it a name?"
    },
    "category": "terminator.run.rename",
    "sound": "default",
    "thread-id": "terminator.activities"
  },
  "terminator": {
    "v": 2,
    "event": "activity.created",
    "activity_id": "6f0c1d2e-8a4b-4c3d-9e5f-1a2b3c4d5e6f",
    "sport_type": "Run",
    "missing": ["shoes", "name", "stretch"],
    "rename_on_strava": true,
    "rename": true
  }
}
```

The [stretch reminder](post-run-stretch.md#the-reminder), sent while there's still no stretch
after the run, a while after it ends:

```json
{
  "aps": {
    "alert": {
      "title": "Morning Run",
      "subtitle": "Garmin Forerunner 265",
      "body": "Time for your post-run stretch."
    },
    "category": "terminator.run.stretch",
    "sound": "default",
    "thread-id": "terminator.activities"
  },
  "terminator": {
    "v": 2,
    "event": "activity.stretch",
    "activity_id": "6f0c1d2e-8a4b-4c3d-9e5f-1a2b3c4d5e6f",
    "sport_type": "Run",
    "missing": ["shoes", "name", "stretch"]
  }
}
```

With the post-run stretch turned off, there's no reminder and `stretch` isn't in `missing`.

#### A workout

A new workout not named with one of the user's presets (here the default ones for `Workout`),
not recorded on a Garmin, so with no subtitle:

```json
{
  "aps": {
    "alert": {
      "title": "Evening Workout",
      "body": "Which workout was it?"
    },
    "category": "terminator.workout",
    "sound": "default",
    "thread-id": "terminator.activities"
  },
  "terminator": {
    "v": 2,
    "event": "activity.created",
    "activity_id": "2b7e4f1a-3c5d-4e6f-8a9b-0c1d2e3f4a5b",
    "sport_type": "Workout",
    "missing": ["preset"],
    "rename_on_strava": true,
    "presets": ["Planks & Abs", "Back & Bis", "Chest & Tris", "Leg Day", "Post Run Stretch"]
  }
}
```

#### Yoga

A new yoga session still named as Strava names new ones:

```json
{
  "aps": {
    "alert": {
      "title": "Morning Yoga",
      "body": "Give it a name?"
    },
    "category": "terminator.yoga",
    "sound": "default",
    "thread-id": "terminator.activities"
  },
  "terminator": {
    "v": 2,
    "event": "activity.created",
    "activity_id": "9d8c7b6a-5f4e-4d3c-8b2a-1f0e9d8c7b6a",
    "sport_type": "Yoga",
    "missing": ["name"],
    "rename_on_strava": true,
    "rename": true
  }
}
```

#### A sample

A [sample](#samples) is a real activity's notification (here the yoga session's above), with
"Sample: " before its title and `sample: true`:

```json
{
  "aps": {
    "alert": {
      "title": "Sample: Morning Yoga",
      "body": "Give it a name?"
    },
    "category": "terminator.yoga",
    "sound": "default",
    "thread-id": "terminator.activities"
  },
  "terminator": {
    "v": 2,
    "event": "activity.created",
    "activity_id": "9d8c7b6a-5f4e-4d3c-8b2a-1f0e9d8c7b6a",
    "sport_type": "Yoga",
    "missing": ["name"],
    "rename_on_strava": true,
    "rename": true,
    "sample": true
  }
}
```

#### A sync finishing

A full sync you started (here linking Strava) that found 12 new activities. No activity, no
actions:

```json
{
  "aps": {
    "alert": {
      "title": "Strava sync done",
      "body": "New activities: 12."
    },
    "category": "terminator.sync.done",
    "sound": "default",
    "thread-id": "terminator.sync"
  },
  "terminator": {
    "v": 2,
    "event": "sync.done",
    "full": true,
    "new_activities": 12
  }
}
```

#### A check-in reminder

Two current injuries without a check-in on 7 December, oldest first. Their names aren't in it:

```json
{
  "aps": {
    "alert": {
      "title": "Injury check-in",
      "body": "How are you feeling today?"
    },
    "category": "terminator.injury.check_in",
    "sound": "default",
    "thread-id": "terminator.injuries"
  },
  "terminator": {
    "v": 2,
    "event": "injury.check_in",
    "day": "2026-12-07",
    "injury_ids": [
      "4a1b2c3d-5e6f-4a7b-8c9d-0e1f2a3b4c5d",
      "7e6d5c4b-3a2f-4e1d-9c8b-7a6f5e4d3c2b"
    ]
  }
}
```

#### A test notification

A [test notification](#the-switch-and-test-notifications) is about no activity, has no
actions and no thread:

```json
{
  "aps": {
    "alert": {
      "title": "Notifications work",
      "body": "This phone gets them."
    },
    "category": "terminator.test",
    "sound": "default"
  },
  "terminator": {
    "v": 2,
    "event": "test"
  }
}
```

#### What's in them

- `aps.category` is `terminator.run.shoes`, `terminator.run.rename`, `terminator.workout`,
  `terminator.yoga`, `terminator.run.stretch`, `terminator.sync.done`,
  `terminator.injury.check_in` or `terminator.test`. Each has one kind of action, except the
  stretch reminder, a sync finishing, the check-in reminder and the test, which have none.
- `subtitle` is there only for activities recorded on a Garmin device: Garmin requires that
  attribution wherever its data is shown.
- `terminator.v` is the payload's version. It goes up only for changes that could break the
  app. New keys may appear at any time; ignore the ones you don't know. Version 2 (0.43.0)
  split a run's single `terminator.run` notification, which had both the shoes and the rename,
  into `terminator.run.shoes` and `terminator.run.rename`.
- `sample: true` is there only on a [sample](#samples): the app can say so, or ignore it.
- `event` is `activity.created` for a new activity's notifications, `activity.stretch` for a
  run's [stretch reminder](post-run-stretch.md#the-reminder), `sync.done` for a sync finishing
  (with `full` and `new_activities`), `injury.check_in` for a check-in reminder (with `day`,
  the server's date it's for, and `injury_ids`, the current injuries without a check-in that
  day, oldest first) and `test` for a test.
- `missing` lists everything missing from the activity (`shoes`, `name`, `preset`, `stretch`),
  not only what this notification offers. It's empty when the user asked for every activity
  and nothing was.
- Only what this notification offers is there:
  - `shoes` (`terminator.run.shoes`): at most 6, the current one marked;
  - `rename: true` (`terminator.run.rename`, `terminator.yoga`);
  - `presets` (`terminator.workout`): at most 8 names, in the user's order.
- The whole payload stays under Apple's 4 KB limit: if long names would take it over, the last
  presets or shoes are left out.
- Each notification has a collapse id, so a resend replaces the earlier one rather than adding
  another: the activity's id for a workout or yoga, and the activity's id followed by `:shoes`
  or `:rename` for a run's two (`:stretch` for its stretch reminder), so neither replaces the
  other; `sync-done` for a sync finishing and `check-in` for a check-in reminder, so a new one
  replaces the last. Both of a run's share the
  `thread-id`, so they're grouped together. Each expires after a day if the phone can't be
  reached.

### Actions

The shoes and presets are different for each user and each notification, so fixed categories
can't list them. Build the actions from the payload in a **Notification Content Extension**
(`UNNotificationExtensionCategory` set to `terminator.run.shoes` and `terminator.workout`), by
setting `extensionContext.notificationActions` when it receives the notification. The rename
is the same every time, so `terminator.run.rename` and `terminator.yoga` can be ordinary
categories registered at launch, each with the one text input action. Suggested identifiers:

| Category | Action | Identifier | What to call |
| --- | --- | --- | --- |
| `terminator.run.shoes` | A shoe | `shoes:<id>` | `PATCH /activities/{activity_id}` `{"gear_id": "<id>"}` |
| `terminator.run.rename`, `terminator.yoga` | Rename (`UNTextInputNotificationAction`) | `rename` | `POST /activities/{activity_id}/rename` `{"name": "<typed>", "strava": <rename_on_strava>}` |
| `terminator.workout` | A preset | `preset:<index>` | `POST /activities/{activity_id}/rename` `{"name": "<preset>", "preset": true, "strava": <rename_on_strava>}` |

Never put a text input action and a list of buttons on the same notification: that's why a
run's come in two. After one of a run's is acted on, the other stays until it's acted on or
dismissed; remove it yourself if you want to
(`removeDeliveredNotifications(withIdentifiers:)`), for example when the run gets its name
some other way. A delivered notification's request identifier is its collapse id, so a run's
other one is `<activity_id>:shoes` or `<activity_id>:rename`.

Handle the response in `userNotificationCenter(_:didReceive:)` without opening the app
(actions without `.foreground`). Use the login stored in the keychain, refreshing it with
`/auth/refresh` if it has expired, and finish within the background time iOS allows. These are
the same endpoints as the GUI's edits ([API](api.md)), so a refusal (`403` without write
permission, `422`) changes nothing. Show it on the next launch, not as another notification.

## When something fails

Each activity's notifications are one job (`push-<activity id>`), which sends a run's two
together, queued when a sync or a Strava webhook
event stores the activity. One from a sync waits for the activity's [full details](full-details.md)
job, however that ends, because the details name the device (Garmin's attribution). When it
runs it checks everything again: the switch, the user's choices, what's missing. At most 4 run
at once across all users. One the user asked for again ([above](#sending-an-activitys-notifications-again))
is a job of its own (`push-again-<activity id>`), under the same limit and retries, so a new
activity's job still waiting for its details doesn't hold it up.

A sync finishing is a job of its own, one per sync (`push-sync-done-<sync job id>`), queued by
the sync once it completes, with the new activities every attempt of the sync stored (kept in
Redis as it goes, since a retry finds an earlier attempt's activities stored already); a check-in reminder is one per user and day (`push-check-in-<user id>-<day>`),
queued by that hour's look (`queue_check_in_reminders`, from the worker's maintenance, once an
hour), at most once a day each. Both are under the same limit and retries.

| What happens | Result | What then |
| --- | --- | --- |
| Apple took it (either of a run's two) on at least one device | `sent` | Done |
| Apple doesn't know the token (the app was deleted, or the token belongs to another build) | `unregistered` | The token is dropped from that device |
| Apple refused the key (for any device, either of a run's two) | `auth_failed` | Not retried, even if a device couldn't be reached, and nothing more is sent in that job (other devices, a run's second): sending on would make a new provider token on the spot, which Apple limits. Fix the settings (`make apns-check`). It fires the `TerminatorPushKeyRefused` alert |
| Apple refused the payload | `refused` | Not retried; logged with Apple's reason |
| APNs can't be reached, is rate limiting, or answered 5xx | `unavailable` | Retried after 1, 5 and 30 minutes. Each of a run's two is tried before that, and the retry sends both again: a device that already had one gets it again, replacing it |
| Every phone's app reads only an older payload version ([Payload versions per phone](#payload-versions-per-phone)) | `old_app` | Done: nothing is sent until the app is updated |
| Nothing to send | `nothing_missing`, `not_eligible`, `no_device`, `off`, `inactive`, `gone` | Done |
| A [sample](#samples) whose activity is gone by the time its job runs | `no_activity` | Done |
| A sync finishing, with Strava unlinked by the time its job runs | `gone` | Done |
| A check-in reminder no longer needed when its job runs: each current injury has a check-in that day, another job sent one that day already (only if Redis lost the day's claim: the job's own retry, after a phone couldn't be reached, sends to every phone again, replacing it where it arrived), or the day is over (a retry past midnight) | `checked_in`, `already_sent`, `too_late` | Done |

Requests are signed in with a provider token made from the key. Apple wants it renewed no more
often than every 20 minutes and no less than every 60, so there's one for every 40 minutes of
the clock. The first job that needs it makes it, it's kept in Redis (encrypted), and every other
job uses it, `apns-check` included. If Redis loses it, a new one can come too soon: Apple
answers `TooManyProviderTokenUpdates`, the job counts as `unavailable` and is retried, and a
later try works.
[Jobs](jobs.md) says what happens to queued notifications when the worker or Redis restarts.

## Privacy

To reach the phone, a notification carries the activity's name and sport type, and your shoes'
or presets' names, through Apple's push service. Nothing else about the activity is in it (no
location, no times, no numbers). A sync finishing carries only how many new activities it
found; a check-in reminder, only that there's an injury to check in on and the injuries' ids,
never their names or anything you wrote about them. It goes only to your own devices, and only
once you turn notifications on. The [privacy page](privacy.md) says so.

## Metrics

`terminator_push_notifications_total{result}` counts each run, with the results above plus
`error` (tests and samples add `no_activity`); `terminator_stretch_reminders_total{result}`
counts the [stretch reminders](post-run-stretch.md#when-something-fails);
`terminator_sync_done_notifications_total{result}` and
`terminator_check_in_reminders_total{result}` count a sync finishing and the check-in
reminders ([above](#a-sync-finishing-and-check-in-reminders)), with their results above;
`terminator_apns_checks_total{result}` counts the checks of the key from Admin. See [Metrics](metrics.md) and [Prometheus](prometheus/index.md).
