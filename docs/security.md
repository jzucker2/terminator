# Security notes

- Strava access and refresh tokens are Fernet-encrypted at rest (`TOKEN_ENCRYPTION_KEY`).
  Rotating that key makes stored tokens unreadable, so users would need to reconnect.
- Change `SECRET_KEY` and the Postgres password for any non-local deployment.
- Failed logins and sign-ups are rate limited (see [Accounts and sign-ups](accounts.md#accounts-and-sign-ups));
  behind a proxy, set `FORWARDED_ALLOW_IPS` so per-address limits see real addresses (see
  [Running behind a reverse proxy](deploy/reverse-proxy.md)). On a public
  server, keep sign-ups by invite or closed ([Turning sign-ups on or off](accounts.md#turning-sign-ups-on-or-off)).
- Logging out ends the session in that browser. If a login may have leaked (a lost phone, a
  shared computer), use "Log out everywhere", or a superuser can do it for any account.
- A QR code that logs the phone app in ([Logging in with a QR code](accounts.md#logging-in-with-a-qr-code))
  is shown only after the password again, works once, for 5 minutes, and is kept only as a
  hash. Whoever scans it first is logged in as you: don't share it or leave it on screen.
  Wrong codes count with the address's failed logins.
- API keys are stored only as SHA-256 hashes and shown once. `/metrics` accepts only an API
  key with the `metrics` scope, never a login token. Revoke a key that may have leaked with
  `make revoke-api-key`. Users' own Apple Health keys (`apple_health` scope) can only send
  samples as their owner, not read anything or log in; users revoke them on Integrations.
- Strava doesn't sign its webhook events, so the [Strava webhook](strava-webhook.md)'s address
  ends in a secret, `STRAVA_WEBHOOK_VERIFY_TOKEN`: only Strava, which has the address, can send
  events. The app's logs hide it, but a reverse proxy's or Cloud Run's request logs show it. If
  it leaks, replace it and subscribe again.
- The Docker image is scanned for known vulnerabilities (Trivy) on every change, for each
  release once it's published, and every week for the latest release, and installs Debian's
  security fixes when it's built (see
  [Development and releases](development.md#ci--images)). Pull new releases to get them.

## Reporting a vulnerability

Please don't open a public issue. Report it privately on GitHub instead: the repository's
**Security** tab, then **Report a vulnerability**
(<https://github.com/jzucker2/terminator/security/advisories/new>). Say what's affected and
how to reproduce it; you'll get an answer there.
