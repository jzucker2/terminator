# Exercises and yoga poses

A library to pick from: 897 exercises and 290 yoga poses, built in, which you can search, change
to suit you and add to. The **Exercises** page (in the menu behind your initials) lists them;
the API is under `/exercises`. [Workouts](workouts.md) log what you
did with them, and [routines](routines.md) put them in order to do again.

## The library

| | Exercises | Yoga poses |
| --- | --- | --- |
| **How many** | 897 | 290 |
| **What's there** | Name, category, level, equipment, the muscles worked most and those that help, compound or isolation, push, pull or static | English and Sanskrit names, other names, category, level (for some), muscles (for most), how to do it, cues, easier ways, when to avoid it, breath, gaze, how long it's usually held |
| **What isn't** | Instructions, pictures | Pictures |
| **From** | [free-exercise-db](https://github.com/yuhonas/free-exercise-db) (public domain, the Unlicense) | [Open Yoga Poses](https://github.com/syntithenai/open-yoga-poses) (CC BY-SA 4.0) |

**Why the exercises have no instructions or pictures.** The data set has both, but they aren't
its own to give away: it says itself not to assume the pictures are public domain, and its
instructions turn up word for word on a commercial site. So only the facts are here. Write your
own on the ones you use.

**Searching** looks at names, Sanskrit names and other names; accents, hyphens and case don't
matter ("pushup" finds "Push-Up", "savasana" finds "Śavāsana"), and the closest names come first.
Filters narrow it by kind, category, muscle, equipment, level, and whose it is.

## Yours

- **Add** an exercise or a pose of your own: only the name is needed.
- **Change** a built-in one: rename it, note the seat height, set how long you hold it. You then
  see your version in its place, marked "changed", and it keeps its id, so whatever refers to it
  still does. A newer version of the built-in one doesn't alter yours. **Undo my changes** goes
  back to it.

An exercise's page shows when you last did it, with the sets you [logged](workouts.md). Delete one
of yours and what you logged with it stays, under the name it had.

Both are only for you: nobody else sees them. You can have at most 500, added and changed
together. They're deleted with your account.

## With the API

```sh
curl -H "Authorization: Bearer $TOKEN" "$API/exercises?q=squat&equipment=barbell"
curl -X POST -H "Authorization: Bearer $TOKEN" -H 'Content-Type: application/json' $API/exercises \
  -d '{"name": "Sled push", "category": "strongman", "muscles": ["quadriceps", "glutes"]}'
curl -X PATCH -H "Authorization: Bearer $TOKEN" -H 'Content-Type: application/json' \
  $API/exercises/<id> -d '{"cues": ["seat at height 4"]}'
```

| Endpoint | What it does |
| --- | --- |
| `GET /exercises` | The library and yours, by name: `q`, `kind` (`exercise` or `pose`), `category`, `muscle`, `equipment`, `level`, `source` (`library`, `customized` or `own`), `limit` (up to 500) and `offset`, or `cursor` ([Paging](api.md#paging)); `total` counts every match |
| `POST /exercises` | Add your own: `name`, `kind` (`exercise` if left out; it can't be changed later) and any of the other fields, `client_id` ([below](#sending-one-again-safely)) |
| `GET /exercises/{id}` | One, with your changes if you made any |
| `GET /exercises/{id}/progress` | How it has gone in your workouts: best sets and each day ([Totals and progress](workouts.md#totals-and-progress)) |
| `PATCH /exercises/{id}` | Change the fields given; `null` clears one. A built-in one becomes `customized` |
| `DELETE /exercises/{id}` | Delete one of yours, or your changes to a built-in one (without any, nothing changes) |

- A built-in one's `id` is the same on every server and in every release, so a client can keep it.
- `GET /labels` lists the categories of each kind, muscles, equipment and levels under
  `exercises`, with the words the web app uses.
- Show `attribution` with a pose that has one: its licence asks for it.
- [`GET /changes`](changes.md#exercises-workouts-and-routines) has those you changed or deleted since
  the last pull, and says when an update changed the library (0.96.0).

### Sending one again safely

`POST /exercises` takes a `client_id`, the client's own id for what it adds (up to 100
characters), the same on every retry, as [injuries](injuries.md#sending-one-again-safely) do: a
new one is stored (`201`); one you have already comes back as it is (`200`), whatever the rest of
the request says and even at the limit. Changing and deleting are safe to send again as they are.

## Licences

The poses' data is © Steve Ryan and Open Yoga Poses contributors, under
[CC BY-SA 4.0](https://creativecommons.org/licenses/by-sa/4.0/), not this project's MIT licence:
if you pass it on, or something made from it, credit them and share it under the same licence.
It was changed here (some fields left out or renamed, muscles and levels put on our lists). The
web app credits it wherever it shows poses.
[The data's README](https://github.com/jzucker2/terminator/blob/master/app/data/exercises/README.md)
has the exact versions and what was left out.
