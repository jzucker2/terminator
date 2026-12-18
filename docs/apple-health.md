# Apple Health

Body measurements from Apple Health, kept beside your activities: weight, waist, body fat,
lean body mass, BMI and height. The **Measurements** page shows the latest of each, a chart
and list of one over time, and a form to add one by hand (a waist measured with a tape, say).
It also shows [daily totals](#daily-totals): steps (running and walking apart), walking and
running distance, flights climbed and active energy.

Workouts from Apple Health aren't kept (see the [roadmap](roadmap.md)).

## What's kept

Each measurement is a kind, a value, when it was measured and where it came from. The
Measurements page shows that beside each one: the app or device that recorded it, through
Apple Health ("RENPHO, via Apple Health"), just "Apple Health" when the upload didn't say
which, or "Added here by hand" for ones typed into the form. The API has the same as `source`
(`health` or `manual`) and `source_name`. Values are stored in SI
units, and shown in yours (Settings: metric or imperial):

| Kind | HealthKit type | Stored in | Sent in | Shown in | Kept within ([goals](#goals)) |
| --- | --- | --- | --- | --- | --- |
| `weight` | `HKQuantityTypeIdentifierBodyMass` | kg | kg, g, lb, st | kg or lb | 0.5 kg |
| `waist` | `HKQuantityTypeIdentifierWaistCircumference` | m | m, cm, mm, in, ft | cm or in | 0.01 m (1 cm) |
| `body_fat` | `HKQuantityTypeIdentifierBodyFatPercentage` | fraction (0 to 1) | `fraction`, `%` (0 to 100) | % | 0.005 (half a point) |
| `lean_body_mass` | `HKQuantityTypeIdentifierLeanBodyMass` | kg | kg, g, lb, st | kg or lb | 0.5 kg |
| `bmi` | `HKQuantityTypeIdentifierBodyMassIndex` | count | count | a number | 0.2 |
| `height` | `HKQuantityTypeIdentifierHeight` | m | m, cm, mm, in, ft | cm or in | 0.01 m (1 cm) |

Each kind has a sensible range (a weight from 1 to 650 kg, body fat from 1% to 80%, ...), and
anything outside it is refused, which catches a value sent in the wrong unit.
`GET /apple-health/kinds` lists the kinds with their units, ranges and `keep_within` (in the
stored unit).

Like injuries, measurements are health data: kept only for you, never sent anywhere (outbound
webhooks carry activities only), and deleted with your account (see
[Privacy](privacy.md)). Unlinking Strava doesn't touch them.

## Sending from your iPhone

Apple Health has no web API: its data stays on the phone until something there sends it. So
the server takes uploads at `POST /api/v1/apple-health/samples` (the Integrations page shows
the full address), from:

- **[The iOS app](ios-app.md)**, with its login, like every other request it makes: the
  samples new or deleted since its last upload, and the last week's daily totals, in the
  background as Health gets them.
- **A Shortcut, or an app that exports Health data**, with a key. Make one on
  **Integrations**, under Apple Health: name it, copy it (it's shown once), and send it as
  `Authorization: Bearer <key>`. These keys have only the `apple_health` scope: they can send
  samples as you and nothing else (they can't read your measurements, or log in). Each user
  can have five; revoke one you no longer use, and it stops working at once.

A Shortcut can find recent samples with **Find Health Samples** and send them with **Get
Contents of URL** (method POST, the key in an `Authorization` header, a JSON body as below),
and an automation can run it every day.

### What to send

```json
{
  "samples": [
    {
      "id": "7A0C6E9E-5B9B-4C43-9C8F-0D0B3C1E2F11",
      "type": "HKQuantityTypeIdentifierBodyMass",
      "value": 165.2,
      "unit": "lb",
      "date": "2026-12-11T07:30:00-05:00",
      "source_name": "Withings"
    },
    {"type": "waist", "value": 81.5, "unit": "cm", "date": "2026-12-11T07:35:00-05:00"}
  ],
  "deleted": ["2F4D8C1A-0E3B-4F5A-9D6C-7B8E9F0A1B2C"]
}
```

- **`type`** is a kind (`weight`) or its HealthKit identifier.
- **`unit`** is one of the kind's units in the table; left out, the stored unit (kg, m,
  fraction). HealthKit's percent unit gives 0 to 1: send those as `fraction`, and 0 to 100 as
  `%`.
- **`source_name`** is the app or device that recorded it (a scale's app, such as RENPHO or
  Withings; "Ada's iPhone" for one typed into Health): HealthKit's `sourceRevision.source.name`,
  or the sample's Source in a Shortcut. Send it, so the page can say where each came from.
- **`date`** is when it was measured. Without an offset, it's read in your time zone (the
  server's `TIMEZONE` until you pick one, see [Your time zone](accounts.md#your-time-zone)).
  Not more than a day ahead.
- **`id`** is the sample's UUID in Apple Health. A sample sent again with the same id replaces
  itself, so uploads can overlap (send the last week every day, say). Without an id, the kind
  and time stand in: a sample of the same kind at the same moment replaces it.
- **`deleted`** lists ids of samples deleted in Apple Health: they're deleted here too, before
  the samples are stored.
- At most 1000 samples and 1000 deletions an upload.

The answer counts what happened:

```json
{"stored": 1, "updated": 0, "unchanged": 1, "deleted": 1, "refused": []}
```

A sample that can't be stored (an unknown type; a unit the kind doesn't take; a value
outside its range) is listed in `refused`, with its place in `samples`
and why, and the rest are stored. The whole upload is refused (`422`) only if it would take
you past 100,000 measurements.

## Daily totals

Steps and the like are counted all day in many small samples, by the phone and the watch at
once, so their samples overlap. Health's own total for a day removes the overlap, so these are
kept as a total per day, not as samples:

| Kind | HealthKit type | Stored in | Sent in |
| --- | --- | --- | --- |
| `steps` | `HKQuantityTypeIdentifierStepCount` | count | count |
| `running_steps` | none: the phone works it out (below) | count | count |
| `walking_running_distance` | `HKQuantityTypeIdentifierDistanceWalkingRunning` | m | m, km, mi, ft, ... |
| `flights_climbed` | `HKQuantityTypeIdentifierFlightsClimbed` | count | count |
| `active_energy` | `HKQuantityTypeIdentifierActiveEnergyBurned` | kcal | kcal, Cal, kJ |

They come in the same upload as samples, as `daily`, one entry per kind and day:

```json
{
  "daily": [
    {"type": "steps", "date": "2026-12-11", "value": 12840},
    {"type": "running_steps", "date": "2026-12-11", "value": 5210},
    {"type": "HKQuantityTypeIdentifierDistanceWalkingRunning", "date": "2026-12-11",
     "value": 9.8, "unit": "km"},
    {"type": "flights_climbed", "date": "2026-12-11", "value": 6},
    {"type": "active_energy", "date": "2026-12-11", "value": 812, "unit": "kcal"}
  ]
}
```

- **`date`** is the day in the phone's calendar, without a time.
- **`value`** is the whole day's total: `HKStatisticsCollectionQuery` with `.cumulativeSum`
  and a one-day interval gives it per day, overlap removed. A day sent again replaces that
  day's total of its kind, so send today's as often as you like, and the last few days each
  time to catch late syncs from the watch.
- **Running steps** aren't a HealthKit type. The phone works them out: for each running
  workout that day (`HKWorkout` with `.running`), the steps between its start and end, as a
  statistics query with that workout's predicate gives them, added up. Send `0` for a day
  without a run, so walking steps can be worked out for it.
- **Walking steps** are worked out here: steps less running steps, on days with both. They
  aren't sent or stored.
- Totals can't be negative, and each kind has a most a day may have (300,000 steps, say); a
  day before 1990 or more than a day ahead is refused. `GET /apple-health/daily/kinds` lists
  them with their units.
- At most 1000 entries an upload (200 days of all five kinds): send a long history in
  several.

The answer's `daily` counts them as `stored`, `updated` and `unchanged`, and lists what was
refused (its place in `daily` and why).

On **Measurements**, the Daily totals card charts one of them (steps, running steps, walking
steps, distance, flights or active energy) for the last 30, 90 or 365 days, with this week's
total, the daily average and the best day, and lists the days with every total. A daily step
goal, set in Settings › Preferences, is drawn on the steps chart, which counts the days that
met it. Totals can't be added by hand. A wrong day can be deleted, every kind at once (it
comes back if Apple Health sends it again).

Over the API, `GET /apple-health/daily` lists your days, newest first (`since`, `until`,
`limit`), each with `steps`, `running_steps`, `walking_steps`, `walking_running_distance_m`,
`flights_climbed` and `active_energy_kcal` (null for what wasn't sent), and
`DELETE /apple-health/daily/{day}` deletes one.

On **Home**, beside the week's activities, a Steps card shows today's steps, the week's, the
daily average and each day's, with a mark on the days that met your goal. It shows only on
weeks with steps (or, this week, steps today), and "Show steps on Home" on Integrations (on
until you turn it off; the API's `show_steps_on_home` preference) hides it.

### Today and this week

Home and Measurements count "Today" and "This week" the same way, and both cards say so in a
line under their figures.

**With your own time zone** (Settings › Preferences, or `time_zone` in
`PATCH /users/me/preferences`; see [Your time zone](accounts.md#your-time-zone)), both are
simply yours: Today is your day there, and This week the week holding it, starting on your
week's first day. It's the same week as Home's activities and totals. The line says "Today:
Sat 12 Dec · This week: from Mon 7 Dec (your time zone, ...)".

**Until you pick one**, the server can only guess, and the line says "Today: your phone's
day ... This week: the server's, from ...":

- **Today is your phone's day, as near as the server can tell.** A day's totals are dated by
  the phone's calendar, which is yours, not by the server's `TIMEZONE`. Where you're ahead of
  the server (in Asia, say, with the server on UTC), your phone starts a day before the server
  does, and an upload can hold tomorrow by the server's clock. Then that day is "Today":
  Measurements' chart ends on it and Home's card shows its steps, as soon as they're sent.
  Where you're behind the server (in the Americas with the server on UTC, in your evening),
  the server can't tell: an upload holds the server's yesterday, which is normal there every
  morning too. So "Today" stays the server's day, which your phone hasn't started: Home's
  Today is empty, and your phone's today shows as yesterday, until midnight on your phone.
  Picking your time zone fixes it.
- **This week is the server's week**: the week holding the server's today (in `TIMEZONE`),
  starting on your week's first day (Settings › Preferences). It's the same week as Home's
  activities and totals, so the steps beside them always cover the same days.

The two differ only for a few hours a week, where your phone is ahead of the server: when your
phone has started a new week and the server hasn't, "Today" is the first day of your next
week, after "This week" ends, and isn't counted in it. Its steps show as Today (and on
Measurements' chart) all the same. Where your phone is behind, the server's week starts a few
hours before yours does, and your last day of the week (by your phone) isn't counted in it
then, just as Home's activities from those hours fall in the server's new week.

The phone app's Home tab sends the phone's own time zone with each request (`tz`), so there
Today and This week are always the phone's. The rule is `apple_health.StepDays`, which both
pages use, and tests check they agree, with and without a time zone of your own.

## Goals

Each kind can have a goal: what you're aiming for with it, `lose`, `gain` or `keep` (none until
you pick one). Pick them on Settings › Measurement goals, or send `measurement_goals` in
`PATCH /users/me/preferences`; `GET /users/me` has them:

```json
{"measurement_goals": {"weight": "lose", "waist": "keep"}}
```

A `PATCH` is merged into yours: the kinds it names change and the others stay, and `null`
removes one (`{"waist": null}`). A kind left out of `GET /users/me`'s map has no goal.

The Measurements page shows each measurement's change since the one before of its kind (in
**Latest**, and in each kind's list): an arrow, the amount in your units (body fat in
percentage points) and the change as a share of the one before, "▼ 0.4 kg · 0.5%". With a goal
it's coloured, green toward it and red away from it, and says which in words too. The phone app
shows the same, by the same rule:

| Goal | Toward it | Away from it | Neither |
| --- | --- | --- | --- |
| none | | | any change |
| `lose` | down | up | no change |
| `gain` | up | down | no change |
| `keep` | a change no bigger than the kind's `keep_within`, either way | a bigger one | |

`keep_within` (the table [above](#whats-kept), and `GET /apple-health/kinds`) is there because
measurements wobble from day to day: water, a different scale, a tape held a little
differently. A change exactly at it counts as kept. Changes are worked out from the values as
stored (SI), before they're rounded for showing. One too small to show at one decimal in your
units reads "No change", and is coloured only for `keep` (it's kept), never as a rise or a fall
you can't see. "The one before" follows the lists' order (newest first, then by `id`), so of two
measured at the same moment, the one listed second is the one before the other.

### Against a week and a month ago

Beside the change since the one before, the Measurements page shows each one's change over
about a week and a month (in **Latest**, and in each kind's list), as daily weigh-ins wobble
too much for the one before to say much. Each is against an earlier measurement of the same
kind:

- **The one it's against**: the last one on or before the day 7 days back (a week) or 30 days
  back (a month), going by days in your time zone. Of several that day, the later (the lists'
  order: newest first, then by `id`). A newer one than that day doesn't count, however close.
- **After a gap** in measuring, the last one on or before that day can be further back: the
  change then says how many days it covers ("▼ 1.2 kg · 1.5% in 9 days"). Further back than
  10 days for a week, or 45 for a month, it shows nothing.
- **Shown and coloured** as the change since the one before is: the amount, the share of the
  earlier one, and toward or away from your goal by the same rule (the table above).

The phone app works them out the same way from what it keeps, so they show offline too. The
rule is written down case by case in
[measurement_change_cases.json](https://github.com/jzucker2/terminator/blob/master/tests/measurement_change_cases.json),
which the server's tests check it against and the app copies into its own: a change to the rule
adds its cases there, then the app copies the file again.

## By hand

The **Measurements** page's form adds one: pick the kind, type the value in your units (the
unit is beside each kind), and leave the time blank for now. A time you type is in your time
zone (the server's `TIMEZONE` until you pick one; the form names it), like every time the GUI
shows, whatever your browser's time zone. Over the API it's
`POST /apple-health/measurements` with `kind`, `value`, `unit` and `measured_at`. Delete a
wrong one from the list under the chart (or `DELETE /apple-health/measurements/{id}`). One
from Apple Health comes back if it's sent again: delete it in the Health app too.

### Sending one again safely

A client that queues measurements (the phone app, adding them while offline) can't always tell
whether one was stored: the answer can be lost after the server stored it (a timeout, a dropped
connection, a proxy's `502`). So `POST /apple-health/measurements` takes a `client_id` too:
the client's own id for that measurement, up to 100 characters (the app's local id, a UUID),
the same on every retry.

```json
{"kind": "weight", "value": 72.5, "unit": "kg", "measured_at": "2026-12-14T07:30:00Z",
 "client_id": "7A0C6E9E-5B9B-4C43-9C8F-0D0B3C1E2F11"}
```

- **New**: stored as usual, `201`.
- **Seen before** (you have a measurement with that `client_id`): that one comes back as it is,
  with `200`, and nothing is stored, whatever the rest of the request says. Not even the
  limits are checked again, so a retry always gets its answer. Two copies sent at the same
  moment store one.
- Each user's ids are their own, and measurements list theirs (`client_id`, `null` for those
  without one). Deleting a measurement frees its id: sent again after that, it's stored again.
- Without `client_id`, nothing changes: each request adds one.

## Reading them

`GET /apple-health/measurements` lists yours, newest first, each with its value in the
kind's stored unit: `kind` narrows it to one, and `after` and `before` to a time range. The
[API reference](reference/api.md) has the details.

It gives at most `limit` (500 by default, up to 5000). When there are more, a `Link` header
gives the next page: the same request with a `cursor`, as a path on this server.

```text
Link: </api/v1/apple-health/measurements?kind=weight&limit=500&cursor=eyJ0Ijo...>; rel="next"
```

Follow it until an answer has no `Link`. A cursor starts right after the last page's last
measurement, so a page that ends among several measured at the same moment (a scale's weight,
body fat and BMI) loses none of them, as asking again with `before` would. A cursor is
opaque; one this server didn't give is a `422`.

Daily totals (`GET /apple-health/daily`) page by day instead: `limit` counts days (366 by
default, up to 5000), and a page has each of its days whole, every kind. For the next page,
ask again with `until` set to the day before the oldest one you got, until a page is empty.
