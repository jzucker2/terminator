# Web GUI

The API container also serves a web GUI at `/` (turn it off with `WEB_ENABLED=false`; the API
works either way). Who can sign up is up to superusers, on Admin › Sign-ups (see [Turning sign-ups on or off](accounts.md#turning-sign-ups-on-or-off)).

| Page | What's there |
| --- | --- |
| Home | The page you land on: this week's totals per sport (runs of every kind together, as "Running"), each against the whole of last week (▲ or ▼ by how much distance, or time for a sport without distance), and its activities, with a small chart of each of your three main sports over the last 8 weeks (its link goes to weekly Totals); ← and → page through earlier weeks. Weeks start on Monday, or Sunday if you choose it in Settings (Totals and `GET /activities/totals` follow it too). Above them, your workout rotation (if you choose) and your current injuries; and the week's steps from [Apple Health](apple-health.md#daily-totals) (today's, the week's, the daily average and each day, with your step goal), on weeks with any, unless you turn that off on Integrations |
| Activities | Your synced activities, filtered by sport, gear, dates, whether they've been renamed and whether their full details are stored, with a Rename button on each row and the columns you pick ("Columns": heart rate, power, calories, gear, device, kudos and more; the home page's list follows it); each one with its stats (calories, temperature and perceived exertion too, once its full details are fetched: new activities get them by themselves, older ones from "Get full details from Strava" or a backfill in Settings), route shape, a link to Strava, Rename and Edit; a run's best efforts, splits and laps once its full details are stored ([Best efforts and records](full-details.md#best-efforts-and-records)) |
| Totals | Distance, moving time, elevation or count per week, month or year, as a bar chart and a table. For all sports, each bar is split by sport (the five you do most get their own colour, and a sport keeps its colour whatever you're looking at; the rest are "Other"), with a legend and a per-sport table; pick one sport, or "Running, every kind" (as on Activities' sport filter), for plain bars. Or split by name preset (each preset its colour, in your presets' order, with its icon; only activities renamed with a preset or named like one count), or pick one preset |
| Gear | Bikes and shoes with Strava's distance and their synced activities; active gear only unless you filter, with columns you pick, and checkboxes to mark several not active (or running) at once. Each item's page sets it active or not and running or not. "Refresh from Strava" (on the list, and on each item's page) fetches it again now, rather than at the next sync, as "Refresh gear" on Integrations does. Make any of them your local default (this app only; Strava keeps its own) from its row or its page; the default of each kind is highlighted |
| Records | Your three fastest best efforts at each distance (5K, 10K, ...), all time or one year, each linked to its run, and how many runs have no full details yet (or outdated ones), whose best efforts may be missing, with a link to them ([Best efforts and records](full-details.md#best-efforts-and-records)) |
| Rotation | Your workout rotation: what you did yesterday, what's on today (and what of it is done) and what's next tomorrow, and the days you rotate through, with, beside each workout, a Paused switch to leave it out for a while and a [routine](routines.md) to start it from. Optionally on Home too |
| Exercises | A library of exercises and yoga poses to search and filter by muscle, equipment, category and level; change any to suit you (and undo it), or add your own ([Exercises and yoga poses](exercises.md)) |
| Workouts | What you did, exercise by exercise, latest first: log one here or from an activity's page, pick exercises and poses from the library, and give each its sets (reps, weight in your units, seconds) and a note ([Workouts](workouts.md)) |
| Workout totals | From the Workouts page: volume, sets, reps, time or workouts per week, month or year, for everything, a muscle or an exercise ([Totals and progress](workouts.md#totals-and-progress)). An exercise's own page has its best sets and a chart |
| Routines | Exercises and poses in order with the sets to aim for: start a workout from one, copy a built-in one, or make your own ([Routines](routines.md)) |
| Injuries | Your injuries, current ones first; each one's page has check-ins (pain, how it feels, a note), its course beside that day's activities, and its details. Current ones are listed on Home too ([Injuries](injuries.md)) |
| Integrations | Where your data comes from, a section each: Strava and Apple Health. Link Strava (Strava's own Connect button) or unlink it (which deletes everything synced from it), start a sync (incremental, or full for superusers) and watch it run, refresh your gear; make keys for Apple Health and choose whether Home shows your steps; recent jobs ([Integrations](#integrations)) |
| Admin | Superusers only: every account with its Strava link and activity count (deactivate, activate, log out everywhere), invite codes, the weather, air quality, webhooks and push notifications switches (turning push off asks first), test or sample notifications (a run's, workout's or yoga session's) to one device or all with each phone's last answer, a check that Apple takes the key, the phone app's features (Apple Health sync, background refresh, notification actions, verbose logging), full details overnight, and bug reports sent from the phone app, to read and delete ([Bug reports](bug-reports.md)) |
| Settings | Name, password, log out everywhere, phone app devices and a [QR code to log the phone app in](accounts.md#logging-in-with-a-qr-code), [push notifications](push-notifications.md) to the phone app (always or only when something is missing), the [post-run stretch](post-run-stretch.md) (on or off, and its window), week start, units (metric or imperial) and clock (24-hour or 12-hour), measurement goals (lose, gain or keep, per kind; [Goals](apple-health.md#goals)), both display only, whether edits may remove gear, full details for your last 10, 50 or 100 activities without them, name presets, server settings, build info, and a "Report a bug" link that opens a GitHub issue with the version and commit filled in. Superusers also manage API keys here. And Delete account, which deletes yours and everything of it ([Deleting an account](accounts.md#deleting-an-account)) |
| Privacy | Public: what this server keeps, who sees it, what it sends elsewhere, and how to have it deleted ([Privacy](privacy.md)) |

Integrations, Rotation, Records, Gear, Workouts, Routines, Exercises, Injuries, Settings and Admin aren't in the bar along the top: they're in the menu behind
your initials at its right ([The top bar](#the-top-bar)).

Pages with a section in these docs link to it with a small **Docs** button beside their title
(it opens in a new tab).

Pages with filters (Activities, Gear, Exercises, an injury's course) have a **Clear filters** button, and
Totals a **Reset** one, greyed out until something is set.

How it works:

- Pages are rendered on the server (Jinja2) and use [htmx](https://htmx.org) (vendored in
  `app/web/static`, no CDN) to update filters, pages and job status in place. Charts and route
  shapes are SVG drawn on the server: no chart library, no map tiles from other sites.
- Login is a cookie (`terminator_session`, httpOnly, SameSite=Lax, lasting
  `REFRESH_TOKEN_EXPIRE_DAYS`). HTTPS is optional: once you serve the GUI over HTTPS, set
  `SECURE_COOKIES=true` so browsers never send the cookie over plain http. Every form carries a CSRF token. Pages send a strict Content-Security-Policy.
- **Renaming** an activity (the Rename button opens a dialog) changes it on Strava and here by
  default, and adds `Updated by terminator v<version>` to the end of its Strava description
  (replacing an earlier such line). Or pick "Only here": Strava keeps its name and syncs never
  undo it (it's stored as `local_name`, which the API returns too). Renaming on Strava needs
  the `activity:write` permission, which isn't asked for when linking: "Allow editing
  activities" on the Integrations page asks Strava for it. That re-link only catches up with an
  incremental sync, not a full backfill.
  A new name is tidied first: spaces and line breaks become single spaces, control characters
  go, and whitespace and invisible characters (such as zero-width spaces and bidi marks) are
  trimmed from both ends. Inside a name they stay (a zero-width joiner holds an emoji together),
  and so do the characters that finish a flag such as Scotland's. A name with nothing left is
  refused, as is one over 255 characters. Name presets are tidied the same way.
  The API does the same: `POST /api/v1/activities/{id}/rename` with
  `{"name": "...", "strava": true}` (`false` for here only), and
  `GET /api/v1/strava/connect?write=true` for the permission. With `?dry_run=true` (on the
  edit below too) it checks everything and answers with the activity as it would be, or the
  same error, without storing anything or calling Strava; the description it shows has the
  note added to the one stored here.
- **Editing** an activity (the Edit button on its page) changes its sport type, gear,
  description, and commute and trainer flags on Strava, then stores what Strava returns. Only
  what you changed is sent, and the description gets the same `Updated by terminator` line as a
  rename. It needs the same `activity:write` permission; if Strava refuses, nothing changes here.
  The API: `PATCH /api/v1/activities/{id}` with any of `sport_type`, `gear_id`, `description`,
  `commute` and `trainer`. Moving an activity to other gear fetches both from Strava again a
  moment later (a gear job each), so their distances on Gear are Strava's new ones.
  **Removing gear is off by default**, so no edit takes an activity's shoes or bike off by
  accident: turn on "Allow removing gear from activities" under Settings › Strava edits (only in
  the GUI, never the API). Then the edit dialog offers "Remove gear", and the API takes
  `"remove_gear": true` (403 while it's off). `gear_id: null` is always refused.
- **Send notification**, on a run's, workout's or yoga session's page while the server sends
  push notifications, sends its notifications to your phones again, as a new activity's,
  everything offered, whatever its age (see
  [Sending one again](push-notifications.md#sending-an-activitys-notifications-again)).
- **Name presets** are one-click names in the rename dialog, per Strava sport type. Each user
  edits their own under Settings; until then Workout offers Planks & Abs, Back & Bis,
  Chest & Tris, Leg Day and Post Run Stretch. Other sport types just take a custom name.
  The API: `GET /api/v1/users/me/name-presets`, `PUT .../name-presets/{sport_type}` with
  `{"names": [...]}`, `DELETE .../name-presets/{sport_type}`, and `DELETE .../name-presets` to
  go back to the defaults. Settings uses the same code (`services/presets.py`).
  Renaming with a preset also **links** the activity to it (`preset_name`, tagged "Preset"), so
  it's known to be that workout, not just named like it; a custom name drops the link, and
  syncs never change it. In the API, rename with `"preset": true` (422 if the name isn't one
  of your presets).
- **Generic names**: Strava names new activities "<time of day> <sport>", such as "Morning
  Run" or "Lunch Activity". Activities still named like that are tagged "Not renamed", and the
  Activities page's Name filter (or `generic_name=true` on the API) finds them;
  `generic_name=false` finds the renamed ones. A local rename counts as renamed. The sport
  labels are Strava's English ones (`GENERIC_SPORTS` in `app/models/strava.py`); a name with
  one not listed there counts as renamed.
- Linking Strava from the GUI goes through the same `/api/v1/strava/callback`, which then sends
  the browser back to Integrations with a message (instead of answering with JSON).
- The commit and build date on the settings page come from the image: CI and `make up` pass
  them as build args (`BUILD_SHA`, `BUILD_DATE`). Elsewhere they show "unknown".

## The top bar

The bar along the top of every page has the everyday pages: Home, Activities, Totals and
Measurements (on phones, in a row under the logo that scrolls sideways if it must). At its
right, a round avatar with your initials (from your name in Settings, or your email's first
letter without one) opens a menu with your name and email, then **Integrations**,
**Rotation**, **Records**, **Gear**, **Workouts**, **Routines**, **Exercises**, **Injuries**, **Settings**, **Admin** (superusers only, in amber) and
**Log out**. The avatar has a ring while you're on one of
those pages. The menu works without JavaScript; with it, a click outside or Esc closes it.

Your own picture in place of the initials is on the [roadmap](roadmap.md).

## Integrations

Integrations is where your data comes from, a section for each source: Strava for
activities, Apple Health for body measurements and daily totals (steps and more). In Apple
Health's section you make keys for a Shortcut (or an app that exports Health data) to send
them with, and revoke them (see [Apple Health](apple-health.md)); they're on the
**Measurements** page, each with its change since the one before and over about a week and a
month ([Against a week and a month ago](apple-health.md#against-a-week-and-a-month-ago)), coloured by your goal for it
when you've picked one in Settings ([Goals](apple-health.md#goals)). "Show steps on Home" (on until you turn it off) puts the week's steps
beside Home's activities. In Strava's section you link your account (you're sent to Strava to
approve access, then back), allow editing activities, start a sync (recent activities, or, for
superusers only, a full one of everything, which can take hours of Strava's shared rate limit)
and watch it run, "Refresh gear" (fetches your bikes and shoes again,
one gear job each, without a sync), or unlink it, which revokes our access at Strava and
deletes everything synced from it ([Unlinking Strava](accounts.md#unlinking-strava)). Below
it, your recent jobs: syncs, full details, gear and the rest, with how each ended.

This page was called Account until 0.34.0; `/account` still leads here.

## Garmin attribution

Strava's API Policy asks apps to follow
[Garmin's API brand guidelines](https://developer.garmin.com/brand-guidelines/api-brand-guidelines/)
for data from Garmin devices, which ask for "Garmin [device model]" beside it. So an activity
recorded on a Garmin device (its device, from Strava, starts with "Garmin") shows
**Garmin Forerunner 265** (its own model) under its title on its page, and under its name in
every list: Activities, this week on Home, a gear item's recent activities, an injury's course,
the workout rotation's other activities. Totals built from such activities (this week's on
Home, the Totals page) and each day of the workout rotation say which devices under their
heading: "Includes data from Garmin Forerunner 265 and Garmin Edge 540." The API carries it too
(`attribution` on each activity, the rotation's included; `garmin_devices` in totals and each
rotation day), and so do
[outbound webhooks](webhooks.md#what-a-delivery-looks-like).

Strava names an activity's device only in its full details, so an activity without them (older
ones, until a backfill or the nightly trickle fetches them; see
[Full details](full-details.md)) shows no attribution, even if a Garmin recorded it.

## Open in the app

If you use the iPhone app (you have a device on Settings › Logins), an activity's page, an
injury's, a piece of gear's, Measurements, the rotation and Totals have an **Open in the app**
button beside the title on an iPhone or iPad (not on a computer, where it would do nothing), which opens the same thing in the app; Safari asks first. It's a
`terminator://open` link, holding ids and the server's address only
([Open in the app](ios-app.md#open-in-the-app)).

## Installing it as an app

The GUI is a progressive web app: add it to your home screen (iOS: Share › Add to Home Screen
in Safari; Android: Chrome's "Install app" or "Add to Home screen") and it opens full screen,
with its own icon. Browsers allow that, and the service worker, only over HTTPS or on
`localhost`.

- **Icons** (`app/web/static`): `favicon.svg` is the source; `apple-touch-icon.png` (180, iOS),
  `icon-192.png` and `icon-512.png` are it full-bleed, and `icon-maskable-512.png` (Android,
  which crops icons to its own shape) has the face at 80% so no crop cuts into it.
  `manifest.webmanifest` lists them.
- **Service worker** (`/sw.js`, from `app/web/templates/sw.js`): served from `/` so it controls
  every page. It never stores pages (they hold your data and a CSRF token): pages always come
  from the network, and when that fails it shows `/offline`, a page without anyone's data.
  The scripts, styles, icon and manifest pages use have content-hashed addresses (`static_url`), so it
  caches them by full URL. The script lists those addresses, so it changes whenever one of
  the files does: the browser then installs the new worker, which takes over at once
  (`skipWaiting`, `clients.claim`) and deletes the old cache. Bump `REVISION` in it when
  its caching changes in a way that needs a fresh cache.
