# Quick start

1. Create a Strava API app at <https://www.strava.com/settings/api>. Set
   **Authorization Callback Domain** to `localhost`. When you connect, leave the activity
   permission checked; the callback refuses links without it.
2. Set up and run:

   ```bash
   make env          # creates .env with generated SECRET_KEY / TOKEN_ENCRYPTION_KEY
   # edit .env: STRAVA_CLIENT_ID, STRAVA_CLIENT_SECRET
   make up           # db, redis, migrations, api, worker
   ```

3. Open <http://localhost:8847/> for the web GUI (sign up, then link Strava from Account),
   or <http://localhost:8847/docs> for the API.
