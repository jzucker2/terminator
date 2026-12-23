# Changes since a time

The [phone app](ios-app.md) keeps a copy of your data and syncs it with the server. Pulling
everything each time (the newest 600 activities, 500 measurements, a year of daily totals, all
gear and injuries, and each injury's check-ins) is slow on a phone connection and mostly sends what it already has.
**`GET /changes?since=<cursor>`** answers with only what changed since its last pull. The iOS
app syncs with it since its 0.16.0 ([how](ios-app.md#what-the-app-uses)).

| Endpoint | What it does |
| --- | --- |
| `GET /changes?since=` | What changed since `since` (the last answer's `cursor`) |

## The answer

```json
{"cursor": "eyJ2IjoxLCJ0IjoiMjAyNi0xMi0xOFQwODozMDowMCswMDowMCIsImIiOiIuLi4ifQ",
 "reset": false,
 "refetch_activities": false,
 "activities": [{"id": "...", "name": "Morning Run", "missing": ["shoes"], "...": "..."}],
 "measurements": [],
 "days": [{"day": "2026-12-18", "steps": 4200, "...": "..."}],
 "gear": null,
 "injuries": null,
 "check_ins": [{"id": "...", "injury_id": "...", "checked_on": "2026-12-18", "pain": 3, "...": "..."}],
 "exercises": [],
 "refetch_exercises": false,
 "workouts": [{"id": "...", "done_on": "2026-12-18", "entries": ["..."], "...": "..."}],
 "refetch_workouts": false,
 "routines": null,
 "deleted": {"activities": ["..."], "measurements": [], "days": [], "check_ins": [],
             "exercises": [], "workouts": []}}
```

- `activities`, `measurements` and `days`: those that changed since the cursor, each as
  `GET /activities`, `GET /apple-health/measurements` and `GET /apple-health/daily` give them (a
  day whole, every total it has). Store them by id: they replace what you have.
- `check_ins`: check-ins added since (they're never edited), each as `GET /injuries/{id}` gives
  it, with its injury's `injury_id`. Store them by id under their injury.
- `exercises`, `workouts` and `routines` (since 0.96.0): [below](#exercises-workouts-and-routines).
- `deleted`: the ids of activities, measurements, check-ins, exercises and workouts, and the days,
  deleted since.
  Some may never have reached you; drop what you have of them. A check-in deleted with its
  injury isn't listed: drop an injury's check-ins when the injury leaves `injuries`. **Apply `deleted` first**, then the rest:
  a day deleted and sent again since is in both.
- `gear` and `injuries`: the whole list, as `GET /gear` and `GET /injuries` give it, if
  anything in it changed since; otherwise `null`. Replace yours with it: what isn't in it was
  deleted. Adding or deleting any check-in also sends `injuries` (each one's `last_check_in`
  may have changed). With `check_ins` and `deleted.check_ins` (since 0.66.0) there's no need
  to fetch any injury's check-ins again (`GET /injuries/{id}`); before them, the app did that
  for every injury it kept them for whenever `injuries` wasn't `null`, and it still may.
- `cursor`: keep it, once everything here is stored, and send it as `since` next time. It's
  opaque: don't read anything into it.

An activity also comes again when its weather or air quality is stored or replaced (looked
up after it synced, or by "Look up missing"), with its new `conditions_summary`
([Weather and air quality](weather-and-air-quality.md#in-the-api)), so a phone that pulled it
before its lookups ran gets the summary too.

Something that changed in the few minutes before the last answer may come again (the server
looks back a little before the cursor, so a change that was being saved at that moment isn't
missed). Storing by id makes that harmless.

### Starting again (`reset`)

`reset: true` means the answer has nothing else in it: pull everything the usual way
(`GET /activities` and the rest, a page at a time: [Paging](api.md#paging)), then keep this
answer's `cursor`. It was taken before that
pull, so nothing changed in between is missed. It happens:

- without `since`: the first sync, or after logging in again;
- with a cursor over 30 days old (deletions older than that aren't kept), or one that isn't
  this server's (another server, a newer cursor format);
- when more than 1,000 activities, measurements, days or check-ins, or deletions of one kind,
  changed since
  (workouts have a limit [of their own](#exercises-workouts-and-routines); a full Strava sync rewrites every activity, unlinking Strava deletes them all).

### Activities' `missing` (`refetch_activities`)

An activity's `missing` (shoes, name, preset, stretch) depends on more than the activity: on
your name presets, which gear is your default, and your [post-run stretch](post-run-stretch.md)
switch and window. When any of them changed since the cursor, every activity's `missing` may
have, so `refetch_activities: true`: pull activities again the usual way (the rest of the
answer still applies).

A run's `stretch` also depends on the workouts after it. So `activities` also has each run
whose stretch window holds an activity that changed, was deleted or moved since the cursor (the
server records a deleted activity's start, and a moved one's old start, for this), even though
the run itself didn't change.
Store it as any other changed activity.

### Exercises, workouts and routines

Since 0.96.0. An app that starts keeping them reads each whole once (`GET /exercises`,
`GET /workouts`, `GET /routines`), keeping a cursor taken **before** that: the cursor it already has
may be newer than changes it never looked at. Read exercises and workouts, then and whenever told to
again, by `next_cursor`, not `offset` ([Paging](api.md#paging)): with `offset`, one that moves or goes
between two pages makes another be skipped, and nothing sends that one later. The one that moved may
still come twice or not at all, so store them by `id`, then pull `GET /changes` with the cursor from
before: it has that one.

- **`exercises`**: your own that you added or changed, and your versions of the built-in ones, as
  `GET /exercises` gives them. Undo your changes to a built-in one and it's here too, as it came
  (`source: "library"`), never in `deleted`: only your own are. Store them by id.
- **`refetch_exercises`**: the built-in library itself changed, which only an update of the server
  does. Pull `GET /exercises` again.
- **`workouts`**: those logged or changed, as `GET /workouts` gives them, each with all its entries.
  A workout also comes when something else changes how it looks: its activity was deleted
  (`activity_id` is `null` then), or an exercise in it was renamed or deleted (its entries say so).
- **`refetch_workouts`**: more than 100 workouts changed that way (you renamed an exercise you do
  every week, say), or the built-in library did. `workouts` is empty: pull `GET /workouts` again.
  Everything else in the answer, `deleted.workouts` included, still applies, so this isn't a
  `reset`.
- **`routines`**: the whole list, as `GET /routines` gives it, built-in ones too, if anything in it
  changed since (also an exercise's name); otherwise `null`. Replace yours with it.

The answer after a `reset` has `routines` once more, as it has `gear` and `injuries`: they may have
changed while you were pulling them.

With a cursor from a server before 0.96.0, both flags are `true` and `routines` is sent, once.
The [rotation's](api.md#workout-rotation) rules and each preset's routine aren't here: read
`GET /rotation/rules`.

## How long deletions are kept

The server records each deletion of an activity, a measurement, a day of totals, a workout, an
exercise of yours (or your changes to a built-in one) or a check-in
(not those deleted with their injury), whatever deleted it (you, the app, a sync finding it gone from Strava, unlinking Strava), as which one
and when (and an activity's start time, for [runs' stretch](#activities-missing-refetch_activities)),
never what it was. An activity whose start time changes gets a record of its old start too
(not a deletion: it's never listed in `deleted`), kept the same way. The database records them itself (triggers on the tables), so a
new way of deleting can't forget to. They're kept **30 days** and then cleared by the worker's
maintenance, at most once an hour ([jobs](jobs.md)); a cursor older than that gets `reset`.
They're deleted with your account. The [privacy page](privacy.md) says so.

## Metrics

`terminator_changes_requests_total{result}` counts answers (`changes`, `reset`),
`terminator_deletions_kept` is how many deletion records there are, and
`terminator_deletions_purged_total` how many the worker has cleared. See
[Metrics](metrics.md).
