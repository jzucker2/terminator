# Quick start

You need Docker (with Compose), [uv](https://docs.astral.sh/uv/) and `make`.

1. Get the code: `git clone https://github.com/jzucker2/terminator.git && cd terminator`
2. Create a Strava API app at <https://www.strava.com/settings/api>. Set
   **Authorization Callback Domain** to `localhost`. When you connect, leave the activity
   permission checked; the callback refuses links without it.
3. Set up and run:

   ```bash
   make env          # creates .env with generated SECRET_KEY / TOKEN_ENCRYPTION_KEY
   # edit .env: STRAVA_CLIENT_ID, STRAVA_CLIENT_SECRET
   make up           # db, redis, migrations, api, worker
   ```

4. Open <http://localhost:8847/> for the web GUI (sign up, then link Strava from Integrations, in the menu behind your
   initials at the top right),
   or <http://localhost:8847/docs> for the API.
