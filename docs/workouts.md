# Workouts

Log what you did, exercise by exercise: the sets of a push day, the poses of a yoga session. A
workout is on its own or belongs to one of your activities (a Strava weight training session,
say). The **Workouts** page (in the menu behind your initials) lists yours; the API is under
`/workouts`.

## Logging one

1. **Log a workout** on the Workouts page, or **Log exercises and sets** on an activity's page,
   which gives it the activity's day. Name it if you like ("Push day") and add a note.
2. **Add an exercise**: search the [library](exercises.md), your own included, and add each
   exercise or pose you did. The same one can be there more than once.
3. Give each its **sets**: reps, seconds or both, and the weight, in kg or lb as you chose in
   Settings. Leave the weight out for body weight. No sets at all is fine too.

Move an entry up, remove it or change its sets whenever you like. An exercise's page shows the
last times you did it.

## What belongs to what

- **An activity has one workout at most.** The workout copies nothing of the activity's but its
  day.
- **It outlives the activity.** What you typed is yours, not Strava's: when the activity is
  deleted, or you unlink Strava, the workout stays, on its own.
- **It follows the exercise.** Rename one and your workouts show the new name; delete one of
  yours and they keep the name it had when you logged it.

Workouts are only for you, never sent on (webhooks included), and deleted with your account.
You can have 10,000, each with up to 100 exercises of 100 sets.

## With the API

```sh
curl -X POST -H "Authorization: Bearer $TOKEN" -H 'Content-Type: application/json' $API/workouts \
  -d '{"name": "Push day", "client_id": "a-new-id-each-time", "entries": [
        {"exercise_id": "<id>", "sets": [{"reps": 5, "weight_kg": 60}, {"reps": 5, "weight_kg": 62.5}]},
        {"exercise_id": "<id>", "sets": [{"duration_s": 60}], "note": "left side tight"}]}'
curl -H "Authorization: Bearer $TOKEN" "$API/workouts?exercise_id=<id>&limit=5"
```

| Endpoint | What it does |
| --- | --- |
| `GET /workouts` | Yours, latest day first, each with its entries: `first` and `last` (days), `activity_id`, `exercise_id`, `limit` (up to 100) and `offset`; `total` counts every match |
| `POST /workouts` | Log one: `name`, `done_on`, `note`, `activity_id`, `entries`, `client_id` ([below](#sending-one-again-safely)), all optional |
| `GET /workouts/{id}` | One |
| `PATCH /workouts/{id}` | Change the fields given. `entries` replaces all of them, so send the whole list; `activity_id: null` detaches it |
| `DELETE /workouts/{id}` | Delete one; its activity stays |

- **A set** has `reps`, `duration_s` or both, and `weight_kg` unless it's body weight. Weights
  are always kg here, whatever you see in the web app.
- **`done_on`** is the activity's day if left out, or today, in your time zone; it can't be
  later than today.
- **An entry** comes back with its exercise's `name` and `kind`, `exercise_deleted` when it was
  one of yours and is gone, and the `attribution` to show with a built-in pose. Its `id` is new
  each time `entries` is replaced.
- Workouts aren't in [`GET /changes`](changes.md) yet: list them.

### Entries of a deleted exercise

An entry keeps the name its exercise had when it was logged, for when the exercise is deleted.
If a workout has the same deleted exercise more than once, those names may differ (it was renamed
in between). Entries are sent without ids, so a `PATCH` with `entries` works out which is which:

1. an entry with the same sets and note, in the same place, is the one that was there;
2. then one with the same sets and note that moved;
3. the rest are matched in order.

So if several of them change at once, or change and move, their names can end up swapped. To
avoid that, move them in one request, then change one entry in each request after it. Entries
with the same sets and note can't be told apart when they move: each place keeps its name.

While the exercise is still there, entries show its name as it is now, and matching works the
same way: sending an entry again after a rename doesn't change the name it was logged with. One
that's new to the workout is logged with the name the exercise has now.

### Sending one again safely

`POST /workouts` takes a `client_id`, the client's own id for what it adds (up to 100
characters), the same on every retry, as [injuries](injuries.md#sending-one-again-safely) do: a
new one is stored (`201`); one you have already comes back as it is (`200`), whatever the rest of
the request says and even at the limit. Changing and deleting are safe to send again as they are.
