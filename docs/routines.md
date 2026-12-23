# Routines

Exercises and poses in order, each with the sets to aim for: a push day, a sun salutation. Log a
workout from one and everything is filled in, for you to change what went differently. The
**Routines** page (in the menu behind your initials, or from Workouts) lists yours and the
built-in ones; the API is under `/routines`.

## Using one

- **Start a workout** on a routine's page, or pick the routine under **Start from a routine**
  when [logging a workout](workouts.md#logging-one), also one for an activity. The workout gets
  its exercises with their sets and notes, and its name unless you give another. The note on the
  routine itself stays there.
- **Tie one to a workout in your rotation**: on the Rotation page, pick a routine for a name
  preset. That page and Home then offer to start today's, and it's picked already when you log
  exercises for an activity renamed with that preset ([Workout
  rotation](api.md#workout-rotation)).
- The workout is a **copy**: change it as you like, and change or delete the routine later,
  without either touching the other.

## Built in

Push day, Pull day, Leg day, Sun Salutation A and Evening wind-down. They're the same for
everyone and can't be changed: **Make my own copy** gives you one that can. The strength ones say
sets and reps but no weights, since those are yours to choose. They're a place to start, not
advice.

## Your own

**Add a routine**, name it, then add exercises and poses from the [library](exercises.md), your
own included, and give each its sets: reps, seconds or both, and the weight if you want one.

Or start from what you did: **Save as a routine**, on a workout's page, makes one with its
exercises and the sets and notes you logged. A workout with more than a routine can hold is
refused, saying what's too many.

A routine shows an exercise's name as it is now. Delete one of your exercises and it stays in the
routine, marked as deleted, with the name it had when the routine was last changed; workouts
started from it still have it.

You can have 100, each with up to 50 exercises of 20 sets. They're only for you, and deleted with
your account.

## With the API

```sh
curl -X POST -H "Authorization: Bearer $TOKEN" -H 'Content-Type: application/json' $API/routines \
  -d '{"name": "Arms", "client_id": "a-new-id-each-time", "entries": [
        {"exercise_id": "<id>", "sets": [{"reps": 8, "weight_kg": 40}, {"reps": 8, "weight_kg": 40}]},
        {"exercise_id": "<id>", "sets": [{"duration_s": 60}], "note": "slowly"}]}'
curl -X POST -H "Authorization: Bearer $TOKEN" -H 'Content-Type: application/json' $API/workouts \
  -d '{"routine_id": "<id>", "client_id": "another-new-id"}'
```

| Endpoint | What it does |
| --- | --- |
| `GET /routines` | All of them with their entries: yours by name, then the built-in ones; `source` (`own` or `library`) for one of the two |
| `POST /routines` | Add one: `name`, and optionally `note`, `entries` (or a `workout_id`, to copy one of your workouts') and `client_id` ([below](#sending-one-again-safely)) |
| `GET /routines/{id}` | One, yours or built in |
| `PATCH /routines/{id}` | Change the fields given. `entries` replaces all of them, so send the whole list |
| `DELETE /routines/{id}` | Delete one; workouts logged from it stay |
| `POST /workouts` with `routine_id` | Log a workout from one, instead of sending `entries` |

- **Entries** are exactly a workout's ([Workouts](workouts.md#with-the-api)), so one becomes the
  other as it is. To log a changed version in one go, send the changed `entries` to
  `POST /workouts` instead of `routine_id` (both is a `422`, also when
  `entries` is an empty list). Only `routine_id` can bring an
  exercise you've deleted.
- **A built-in one** has `source: "library"` and no `created_at` or `updated_at`; changing or
  deleting it is a `422`. Its id is the same on every server. To copy it, `POST` its name, note
  and entries.
- [`GET /changes`](changes.md#exercises-workouts-and-routines) sends the whole list when anything in
  it changed (0.96.0).

### Sending one again safely

`POST /routines` takes a `client_id`, the client's own id for what it adds (up to 100
characters), the same on every retry, as [workouts](workouts.md#sending-one-again-safely) do: a
new one is stored (`201`); one you have already comes back as it is (`200`), whatever the rest of
the request says and even at the limit.
