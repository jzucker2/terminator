# Privacy

Strava's [API Policy](https://www.strava.com/legal/api_policy) asks every app that uses its
API to publish a privacy policy (sections 2.1 and 7.3), saying what it does with users' data and
how they can have it deleted. Each server that runs terminator is its own app, with its own
Strava API application, so each serves its own: **`/privacy`** in the GUI, linked from every
page's footer and from the sign-up page. It's public, so people can read it before signing up.

The page is written from what the app does, and shows only what applies to the server:

- what's kept: the account (with its settings, including the time zone you pick, if you do),
  what comes from Strava, weather and air quality (named only when
  the server has them configured), injuries and their check-ins (health information: only for
  the user, never sent anywhere, webhooks included), body measurements and daily totals (steps, ...) from Apple Health or
  added by hand, with the goal picked for each kind of measurement (health information too, kept
  the same way), exercises and yoga poses the user added or changed, their routines, workouts
  they logged (kept when the activity one was for is deleted, or Strava unlinked), phone app devices, bug reports
  sent from the phone app, and crash reports the app sends by itself when the user turned on
  "Send crash reports" (iOS's report of a crash or hang: versions, the phone's model, where in
  the app's code it happened and a digest of that, to group the same crash; nothing personal), both kept for superusers until they delete one
  or the account goes ([Bug reports](bug-reports.md#crash-reports-from-the-app)), a record of what was deleted (activities, measurements, days
  of totals, check-ins, workouts, exercises: ids and when only, and an
  activity's start time, or its old one when its start time changes, kept 30 days for the
  phone app; [Changes since a time](changes.md)), webhooks,
  cookies, and
  the server's own
  records (request logs with addresses, login failure counts, monitoring totals);
- who sees it: only the user, plus what superusers see in Admin (bug reports included) and
  whoever runs the server;
- what's sent elsewhere: Strava, the National Weather Service, AirNow and Open-Meteo (each
  only when configured and only for users who turned the lookups on; Open-Meteo with a
  checkbox of its own), Apple's push service (named only
  when APNs is set up, for users who turned notifications on: activity, shoe and preset
  names, how many new activities a sync found, and for check-in reminders only that there's an
  injury to check in on, never what it is), and users' own webhooks;
- how long it's kept, and deleting it ([Deleting an account](accounts.md#deleting-an-account),
  [Unlinking Strava](accounts.md#unlinking-strava)), including when activities deleted on Strava,
  and access taken back on Strava's side, reach the server: within a day, soon after the next sync, or
  not until the user unlinks, following the Strava webhook and the settings in
  [Without the webhook](strava-webhook.md#without-the-webhook).

**Set a contact.** `PRIVACY_CONTACT` is how users reach you about their data: an email address
(shown as a `mailto:` link), an `https://` address, or plain text. Without it the page tells
people to ask whoever runs the server, which isn't much help to someone who can't log in:

```bash
PRIVACY_CONTACT=privacy@example.com
```

On Google Cloud: `scripts/gcp/settings.sh --project my-project --region us-central1
PRIVACY_CONTACT=privacy@example.com` ([Hosting on Google Cloud](deploy/google-cloud.md)).

**What it doesn't cover.** Your own backups, logs and hosting are yours to describe: the page
says only that backups, if you keep any, hold copies until they're replaced. If your server
needs more (a law that applies where you are, a club's own policy), link it from your contact
page. When the app changes what it keeps or sends, the page changes with it
(`app/web/templates/privacy.html`).
