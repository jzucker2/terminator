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
| `POST /bug-reports` | Send a report: `summary`, `report`, `app_version`, `client_id` |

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

It answers `201` with the report's `id`, `created_at`, `summary`, `app_version` and
`client_id` (not the report text sent). The server hides secrets again before storing it, in
case one slipped past the phone: the server's API keys, login tokens (JWTs), `Bearer`
headers and push tokens (64 hex digits) become `<api key>`, `<token>`, `Bearer <token>` and
`<push token>`.

**Limits:** 10 reports a user a day (`429`, with `Retry-After` in seconds; the day starts at
the first one) and 20 stored at once (`409`, until a superuser deletes some). A retry of one
already stored (below) counts against neither. A user's reports are stored one at a time, so
reports sent at once can't get past the 20 together.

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

## Reading them (Admin)

**Admin › Bug reports** lists every report, newest first: when it was sent, who sent it, the
start of what they wrote, the app's version and the report's length. Open one to read it whole;
**Delete** it once it's dealt with. The same, for scripts, as a superuser:

| Endpoint | What it does |
| --- | --- |
| `GET /admin/bug-reports` | Every report, newest first, without its text (`email`, `size` in characters) |
| `GET /admin/bug-reports/{id}` | One report, with its `report` text |
| `DELETE /admin/bug-reports/{id}` | Delete it |

## How long they're kept

Until a superuser deletes one, or the user deletes their account (a report goes with it).
Nothing deletes them on a clock; each user can have 20 at once, so they don't pile up unread
for ever. They're never sent anywhere (not to webhooks, not in metrics), and the server never
logs what one says (only its id and length). The [privacy page](privacy.md) says so.

## Metrics

`terminator_bug_reports_total` counts reports sent by result (`stored`, `duplicate`,
`rate_limited`, `full`), and `terminator_bug_reports_stored` is how many are waiting to be read
and deleted. The suggested alert `TerminatorBugReportReceived` says when a new one arrives. See
[Metrics](metrics.md).
