# Injuries

Keep track of an injury and how it's healing beside what you did: what it is, where on the
body (and which side), when it started and when it was over, with dated check-ins (a pain score, how it feels,
a note). The **Injuries** page lists yours, current ones first; each one's page has a check-in
form, its course and its details. Home lists your current injuries, each with a link to check
in.

## What it is, and where

- **Injury** is what it is or what it's called: "Sprained ankle", "Shin splints", "Runner's
  knee", "Tendinitis".
- **Body part** is where it is: "Ankle", "Knee". The form suggests common ones, but they're
  only suggestions: type any (it's free text, so nothing checks it).
- **Side**: left, right or both, for a body part that has two; leave it out for one that
  doesn't (back, neck). It's shown as "Knee (left)".

All but the injury are optional.

## Check-ins

A check-in is how the injury is on a date (today unless you pick another): any of a **pain
score** from 0 (none) to 10 (the worst), how it **feels** since the last check-in (better,
the same, worse) and a **note**. A check-in can't be after today or before the injury
started; one after it's over is fine (a follow-up). Check in as often as you like, more than
once a day too; delete one you got wrong.

### A daily reminder

With **check-in reminders** on (Settings › Notifications, or `check_in_reminders` with
`PATCH /users/me/preferences`; off by default), the phone app gets a notification once a day
at the hour you pick (`check_in_reminder_hour`, 7 pm until changed, in your time zone)
when you have a current injury without a check-in that day. Once you've checked in on each, it
isn't sent that day. It never names the injury: only that there's one to check in on goes
through Apple's push service, with the injuries' ids for the app
([Push notifications](push-notifications.md#a-sync-finishing-and-check-in-reminders)).

## The course

An injury's page shows its **course**: each day with a check-in or an activity, newest first,
the check-ins beside that day's activities, so you can see how a run or a workout went with
it. Every check-in is listed. Activities are shown from the day the injury started to the day
it was over (today while it lasts), or to its last check-in if that's later: at most the last
year of that, and the page says from when if it's less than all of it. Above it, **Sport**
and **Preset** narrow the activities to one sport type or one name preset (renamed with it,
or named like it, as on the Totals page), to see how the runs, or the leg days, went with it;
the check-ins all stay. Dates are in your time zone (the server's `TIMEZONE` until you pick
one, [Your time zone](accounts.md#your-time-zone)), as everywhere else: what's today (an
injury can't start, end or have a check-in after it), and which day an activity fell on.

When it's over, "It's over today" on its page ends it today; or set the day it was over in
its details. Clearing that day makes it current again.

## Pausing workouts in the rotation

If you have a [workout rotation](api.md#workout-rotation), a current injury's page suggests
leaving out the workouts that would make it worse: tick **Paused** beside them on the
Rotation page. They stay in their days, but aren't planned until you turn them back on, and
a day whose workouts are all paused is skipped. Their totals don't change.

## With the API

```sh
curl -X POST -H "Authorization: Bearer $TOKEN" -H 'Content-Type: application/json' $API/injuries \
  -d '{"name": "Sprained ankle", "body_part": "Ankle", "side": "left", "started_on": "2026-12-01"}'
curl -X POST -H "Authorization: Bearer $TOKEN" -H 'Content-Type: application/json' \
  $API/injuries/<id>/check-ins -d '{"pain": 4, "feeling": "better", "note": "Easy jog was fine"}'
curl -H "Authorization: Bearer $TOKEN" $API/injuries/<id>/course
curl -X PATCH -H "Authorization: Bearer $TOKEN" -H 'Content-Type: application/json' \
  $API/injuries/<id> -d '{"ended_on": "2026-12-20"}'
```

| Endpoint | What it does |
| --- | --- |
| `GET /injuries` | Yours, current ones first, each with its latest check-in |
| `POST /injuries` | Add one: `name`, `body_part`, `side` (`left`, `right` or `both`), `started_on`, `ended_on` (left out while it lasts), `note`, `client_id` ([below](#sending-one-again-safely)) |
| `GET /injuries/{id}` | One, with its check-ins, newest first |
| `PATCH /injuries/{id}` | Change the fields given; `"ended_on": null` makes it current again |
| `DELETE /injuries/{id}` | Delete it and its check-ins |
| `GET /injuries/{id}/course` | Its course: each date with check-ins or activities; `sport_type` and `preset` (each repeatable) narrow the activities |
| `POST /injuries/{id}/check-ins` | Check in: `checked_on` (today if left out), `pain`, `feeling`, `note` (at least one of these three), `client_id` |
| `DELETE /injuries/{id}/check-ins/{check_in_id}` | Delete a check-in |

Dates can't be after today, an injury can't be over before it started, and its start can't
move past its first check-in (delete that check-in first) (`422`). At most 200
injuries each, and 1,000 check-ins an injury. See the [API reference](reference/api.md) for
every field.

### Sending one again safely

A client that queues changes while offline (the phone app) can't always tell whether one was
stored: the answer can be lost after the server stored it (a timeout, a dropped connection, a
proxy's `502`). So `POST /injuries` and `POST /injuries/{id}/check-ins` take a `client_id`: the
client's own id for the injury or check-in, up to 100 characters (the app's local id, a UUID),
the same on every retry.

```json
{"name": "Sprained ankle", "started_on": "2026-12-01",
 "client_id": "3F2B8C1D-6E4A-4F0B-9A7C-2D5E8F1A3B6C"}
```

- **New**: stored as usual, `201`.
- **Seen before** (you have an injury with that `client_id`, or that injury a check-in with
  it): that one comes back as it is, with `200`, and nothing is stored, whatever the rest of
  the request says. Not even the limits are checked again, so a retry always gets its answer.
  Two copies sent at the same moment store one.
- Injuries' ids are each user's own, and check-ins' each injury's own. Both come back in
  `client_id` (`null` without one). Deleting one frees its id: sent again after that, it's
  stored again.
- Without `client_id`, nothing changes: each request adds one.

As for [measurements](apple-health.md#sending-one-again-safely).

## Privacy

Injuries are health information, so they're kept only for you: nobody else sees them, admins
included (whoever runs the server can reach its database). They're never sent anywhere, not
even to your [webhooks](webhooks.md), which carry activities only, and never in metrics.
Deleting an injury deletes its check-ins; [deleting your account](accounts.md#deleting-an-account)
deletes them all. The [privacy page](privacy.md) says so.
