# Post-run stretch

After a run, the server reminds you to do your post-run stretch, and counts the run as missing
its stretch (`stretch` in its `missing`) until you've done one. It's on by default, and each
user can turn it off or change how long the stretch can wait.

## What counts as a stretch

A run (Run, TrailRun or VirtualRun) has its stretch when a **workout** (Workout or
WeightTraining) whose name or preset has "stretch" in it (case doesn't count) starts after the
run began and within your **window** of the run's end. The run's end is its start plus its
elapsed time. The default "Post Run Stretch" [name preset](web-gui.md) counts, and so does a
workout you renamed "Hamstring stretch" or one Strava synced with "Stretch" in its name. A
local rename counts as well as one on Strava.

Until then the run's `missing` includes `stretch`, alongside `shoes` and `name`:
`{"sport_type": "Run", "missing": ["shoes", "stretch"]}`. It stays missing after the window has
passed: a run with no stretch after it is missing one for good, judged by your current window.
Changing the window or turning the stretch off changes what every run shows, old runs too.

The rules are the same everywhere: `missing` on [`GET /activities`](api.md#reading-activities)
and `GET /activities/{id}`, the filter (`?missing=stretch`), `GET /home`'s "Needs doing" (the
last 7 days) and [`GET /changes`](changes.md).

## Turning it off, and the window

In Settings › Post-run stretch, or with `PATCH /users/me/preferences`:

| Preference | Default | What it does |
| --- | --- | --- |
| `stretch_reminders` | `true` | Off: no run is missing a stretch, and no reminders are sent |
| `stretch_window_h` | `3` | How many hours after the run's end a stretch can start and still count, 1 to 12 |

`GET /users/me` has both, and `run_stretch_notified_at`: when the last reminder was sent (when
Apple took it for at least one of your phones; `null` until one is).

## The reminder

With [push notifications](push-notifications.md) on (`notify_new_activities`), a recent run
gets a reminder of its own (`terminator.run.stretch`), separate from its shoes and name
notifications. It goes an hour after the run ends, or halfway through a window shorter than two
hours, and only if there's still no stretch then. A run that reaches the server after that time
(Strava synced it late) gets it straight away, unless its window has already passed.
`notify_always` and `notify_run_always` make no difference to it, and a stretch never makes a run's own notifications
go.

The reminder carries the run's name and sport type, like the run's other notifications, and has
no actions: tapping it opens the app. Its text is "Time for your post-run stretch.", and its
collapse id is `<activity_id>:stretch`. [The payload](push-notifications.md#the-payload) has a
full example, as it's sent.

## When something fails

Each run's reminder is a job (`push-stretch-<activity id>`), queued when a sync or a Strava
webhook event stores the run, and scheduled for when it's due (status `scheduled` until then).
When it runs it checks everything again: the switches, the window, whether there's a stretch
now. If the run's [full details](full-details.md) job is still queued or running then (the
details name the device, for Garmin's attribution), it hands over to a job that waits for it
(`push-stretch-<activity id>-details`), as the run's own notifications wait. It shares the push notifications' limit (at most 4 at once across all users) and retries
(after 1, 5 and 30 minutes).

| What happens | Result |
| --- | --- |
| Apple took it on at least one device | `sent` |
| The run's details job is still queued or running: handed over to a job that waits for it | `waiting` |
| There's a stretch now | `stretched` |
| The window passed before it could go (a run that reached the server late, or a retry) | `too_late` |
| Notifications, or the stretch, turned off (by the user, or for everyone) | `off` |
| Not a run (its sport changed since), or it has no start time | `not_eligible` |
| No phone with a push token, every phone's app too old, the user deactivated, the run gone | `no_device`, `old_app`, `inactive`, `gone` |
| Apple refused it, the key, or the token; APNs couldn't be reached | `refused`, `auth_failed`, `unregistered`, `unavailable` (as for [other notifications](push-notifications.md#when-something-fails)) |

It's counted in `terminator_stretch_reminders_total{result}` ([Metrics](metrics.md)).

## For the phone app

`stretch` is a new value of `missing`, and `terminator.run.stretch` a new notification category
with no actions. The app ignores values and categories it doesn't know, so an app that doesn't
know them yet shows the reminder as a plain notification and leaves `stretch` out of a run's
summary. The preferences above are what an in-app switch and window picker change.
