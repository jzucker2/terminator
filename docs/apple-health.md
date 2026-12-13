# Apple Health

Body measurements from Apple Health, kept beside your activities: weight, waist, body fat,
lean body mass, BMI and height. The **Measurements** page shows the latest of each, a chart
and list of one over time, and a form to add one by hand (a waist measured with a tape, say).

Only measurements, for now: step counts and workouts aren't kept (see the
[roadmap](roadmap.md)).

## What's kept

Each measurement is a kind, a value, when it was measured and where it came from. The
Measurements page shows that beside each one: the app or device that recorded it, through
Apple Health ("RENPHO, via Apple Health"), just "Apple Health" when the upload didn't say
which, or "Added here by hand" for ones typed into the form. The API has the same as `source`
(`health` or `manual`) and `source_name`. Values are stored in SI
units, and shown in yours (Settings: metric or imperial):

| Kind | HealthKit type | Stored in | Sent in | Shown in |
| --- | --- | --- | --- | --- |
| `weight` | `HKQuantityTypeIdentifierBodyMass` | kg | kg, g, lb, st | kg or lb |
| `waist` | `HKQuantityTypeIdentifierWaistCircumference` | m | m, cm, mm, in, ft | cm or in |
| `body_fat` | `HKQuantityTypeIdentifierBodyFatPercentage` | fraction (0 to 1) | `fraction`, `%` (0 to 100) | % |
| `lean_body_mass` | `HKQuantityTypeIdentifierLeanBodyMass` | kg | kg, g, lb, st | kg or lb |
| `bmi` | `HKQuantityTypeIdentifierBodyMassIndex` | count | count | a number |
| `height` | `HKQuantityTypeIdentifierHeight` | m | m, cm, mm, in, ft | cm or in |

Each kind has a sensible range (a weight from 1 to 650 kg, body fat from 1% to 80%, ...), and
anything outside it is refused, which catches a value sent in the wrong unit.
`GET /apple-health/kinds` lists the kinds with their units and ranges.

Like injuries, measurements are health data: kept only for you, never sent anywhere (outbound
webhooks carry activities only), and deleted with your account (see
[Privacy](privacy.md)). Unlinking Strava doesn't touch them.

## Sending from your iPhone

Apple Health has no web API: its data stays on the phone until something there sends it. So
the server takes uploads at `POST /api/v1/apple-health/samples` (the Integrations page shows
the full address), from:

- **The phone app** (planned), with its login, like every other request it makes.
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
- **`date`** is when it was measured. Without an offset, it's read in the server's
  `TIMEZONE`. Not more than a day ahead.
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

A sample that can't be stored (an unknown type, so step counts for now; a unit the kind
doesn't take; a value outside its range) is listed in `refused`, with its place in `samples`
and why, and the rest are stored. The whole upload is refused (`422`) only if it would take
you past 100,000 measurements.

## By hand

The **Measurements** page's form adds one: pick the kind, type the value in your units (the
unit is beside each kind), and leave the time blank for now. A time you type is in the
server's `TIMEZONE` (the form names it), like every time the GUI shows, whatever your
browser's time zone. Over the API it's
`POST /apple-health/measurements` with `kind`, `value`, `unit` and `measured_at`. Delete a
wrong one from the list under the chart (or `DELETE /apple-health/measurements/{id}`). One
from Apple Health comes back if it's sent again: delete it in the Health app too.

## Reading them

`GET /apple-health/measurements` lists yours, newest first, each with its value in the
kind's stored unit: `kind` narrows it to one, and `after` and `before` to a time range. The
[API reference](reference/api.md) has the details.
