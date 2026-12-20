# Bug reports

The [phone app](ios-app.md) makes a bug report from its Settings: what the user wrote (what
happened, what they expected), facts about the app (versions, the server, the sync state,
settings) and its recent logs, as plain text. It redacts the report on the phone first: no
email addresses, tokens or health values. Besides sharing the report, the app can send it to the
server with `POST /bug-reports`, and the server's superusers read it on **Admin › Bug reports**.

Sending one needs a login: each report belongs to an account and goes when the account does. A
report made on the login screen (logging in failing, say) can only be shared, as before.

## Sending one

| Endpoint | What it does |
| --- | --- |
| `POST /bug-reports` | Send a report: `summary`, `report`, `app_version`, `client_id`, `source`, `signature` |

```json
{"summary": "The Home tab shows yesterday's steps.",
 "report": "# Terminator bug report\n\nMade 2026-12-17T08:30:00Z.\n...",
 "app_version": "1.4.0 (12)",
 "client_id": "8C1D3F2B-4F0B-6E4A-9A7C-2D5E8F1A3B6C"}
```

- `summary`: what happened, in the user's words (may be empty), up to 4,000 characters.
- `report`: the app's report as text, its facts and logs, up to 400,000 bytes in UTF-8 (an
  emoji is 4 bytes, most log text 1 a character). JSON escaping can at most double plain text
  (quotes, backslashes, slashes, newlines), so a request stays inside the
  [reverse proxies'](deploy/reverse-proxy.md) 1 MB limit. A report longer than that is refused
  (`422`): leave out the oldest logs first.
- `app_version`: optional, up to 50 characters, shown in Admin's list.
- `source` (since 0.85.0): who wrote it, `user` (a person, the default) or `crash_report` (the
  app on its own, [below](#crash-reports-from-the-app)).
- `signature` (since 0.86.0, optional): which crash it is, a short digest of where it happened,
  the same each time that crash happens, so Admin shows repeats as one
  ([below](#the-same-crash-again)). Up to 100 letters, digits and `._:-` (anything else is a
  `422`).

It answers `201` with the report's `id`, `created_at`, `summary`, `app_version`, `client_id`,
`source` and `signature` (not the report text sent). The server hides secrets again before storing it, in
case one slipped past the phone: the server's API keys, login tokens (JWTs), `Bearer`
headers and push tokens (64 hex digits) become `<api key>`, `<token>`, `Bearer <token>` and
`<push token>`.

**Limits:** 10 reports a user a day (`429`, with `Retry-After` in seconds; the day starts at
the first one) and 20 stored at once (`409`, until a superuser deletes some). Crash reports
(`source: "crash_report"`) have limits of their own, the same numbers counted apart, so the app's
can never use up the room for a report the person writes. Nothing is deleted to make room. A
retry of one already stored (below) counts against neither. A user's reports are stored one at
a time, so reports sent at once can't get past the 20 together.

### Sending one again safely

The app queues changes while offline and retries any whose answer was lost, so a report must
not be stored twice. `POST /bug-reports` takes a `client_id`, as
[injuries](injuries.md#sending-one-again-safely) do: the app's own id for the report, up to 100
characters, the same on every retry.

- **New**: stored, `201`.
- **Seen before** (you sent a report with that `client_id`): that one comes back as it is,
  with `200`, and nothing is stored, whatever the rest of the request says. The limits aren't
  checked again, so a retry always gets its answer, even one sent while the first copy is
  still being stored (it waits for it). Two copies sent at the same moment store one.
- Ids are each user's own. Once a superuser deletes the report, its id is free again.
- Without `client_id`, each request stores one.

## Crash reports from the app

With **Send crash reports** on in the app's Settings (off until the user turns it on), the app
sends each new crash or hang that iOS reports to it (Apple's MetricKit) as a bug report of its
own, with `source: "crash_report"`:

- `summary`: what happened, written by the app (`Sent by the app: the app crashed
  (EXC_BAD_ACCESS, SIGSEGV) on 2026-12-19, in 0.38.1 (46).`).
- `report`: the usual facts, then that crash's whole report from iOS: its exception, signal and
  termination reason, and each thread's frames (`Terminator +0x1a2b3c`). No logs, and nothing
  personal: versions, the phone's model, binaries and offsets. An Objective-C exception's
  message is left out, since it could hold anything.
- `app_version`: the version it happened in, not the one sending it.
- `client_id`: `metrickit-` and a digest of the report, the same on every try, so a crash is
  stored once however often it's sent.
- `signature`: once the app sends one, a digest of the crashing thread's top frames, the same
  for that crash on every day and every phone.

The app also keeps its own cap (a few a day, from the last week). It's a bug report like any
other: kept until a superuser deletes it or the account goes, and shown on Admin marked
**Crash report**. Every report a person sends also has a "Crashes and performance (from iOS)"
section, whether or not this is on.

### The same crash again

One crash can happen on many days, and on many phones, and each time is a report of its own.
Reports with the same `signature` show once on Admin's list, their newest, with how many times
that crash was reported (from any user); the count links to all of them, where **Delete all**
deletes every report of it once it's dealt with. Reports without one (every report a person
writes, and crash reports from apps that don't send one) show one by one, as before.

## Reading them (Admin)

**Admin › Bug reports** lists every report, newest first: when it was sent, who sent it, the
start of what they wrote (crash reports marked **Crash report**), the app's version and the
report's length. Open one to read it whole;
**Delete** it once it's dealt with. The same, for scripts, as a superuser:

| Endpoint | What it does |
| --- | --- |
| `GET /admin/bug-reports` | Every report, newest first, without its text (`email`, `size` in characters, `source`, `signature`, and `repeats`: how many stored share its signature); `?signature=` for one crash's |
| `DELETE /admin/bug-reports?signature=...` | Delete every report of that crash: `{"deleted": n}` |
| `GET /admin/bug-reports/{id}` | One report, with its `report` text |
| `DELETE /admin/bug-reports/{id}` | Delete it |

## How long they're kept

Until a superuser deletes one, or the user deletes their account (a report goes with it).
Nothing deletes them on a clock; each user can have 20 at once (and 20 crash reports), so they
don't pile up unread for ever. They're never sent anywhere (not to webhooks, not in metrics), and the server never
logs what one says (only its id and length). The [privacy page](privacy.md) says so.

## Metrics

`terminator_bug_reports_total` counts reports sent by `source` (`user`, `crash_report`) and
result (`stored`, `duplicate`, `rate_limited`, `full`), and `terminator_bug_reports_stored` is
how many are waiting to be read and deleted. The suggested alert `TerminatorBugReportReceived`
says when a new one a person wrote arrives, and `TerminatorCrashReportReceived` when the app
sent a crash report, so either can be silenced on its own. See
[Metrics](metrics.md).
