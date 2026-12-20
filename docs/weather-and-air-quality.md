# Weather and air quality

## Weather (National Weather Service)

`api.weather.gov` needs no key or account, but asks every request to say what the app is and
how to reach whoever runs it. To turn weather on:

1. Set `NWS_USER_AGENT` in `.env` to the app's name and a contact, e.g.
   `NWS_USER_AGENT=terminator (you@example.com)` (an email or a URL).
2. Recreate the API and worker (`docker compose up -d`, or `make up`).
3. Users turn on "Look up the weather" in Settings.

What it finds: the observation nearest the activity's start, from the nearest of up to three
observation stations (`/points/{lat},{lon}`, then `/stations/{id}/observations` within an hour
of the start). Which stations serve a point is kept in Redis for 30 days.

## Air quality (EPA AirNow)

AirNow needs a free API key. To turn air quality on:

1. Request an account at https://docs.airnowapi.org/ (Log In › Request an AirNow API Account),
   then log in: your key is on your account page.
2. Set `AIRNOW_API_KEY` in `.env` (it's a secret: keep `.env` private).
3. Recreate the API and worker (`docker compose up -d`, or `make up`).
4. Users turn on "Look up the air quality" in Settings.

What it finds: AirNow's worst reading near the start (AirNow calls its data preliminary). For
an activity that started in the last two hours that's the current hour's, from AirNow's 2026
API (`/aq/observation/current/ziplatlong`, which replaced `/aq/observation/latLong/current/`;
AirNow picks the closest reading per pollutant within 25 miles). Otherwise it's that day's
daily AQI, from the monitoring sites around the start (`/aq/dailydata/`): of the sites within
25 miles, the nearest one's for each pollutant (ozone, PM2.5, PM10), and the worst of those,
named after its site. That replaced `/aq/observation/latLong/historical/`, which AirNow
retired on 30 September 2026; before 0.83.0, activities looked up more than two hours after
they started got no air quality. If the daily endpoint goes away too (a 404 or 410), the
lookups fail and are retried, where Admin › Jobs shows them, rather than storing "nothing
nearby" for everyone. With `AIRNOW_HISTORY`, "Look up missing" reaches older activities too
([Air quality for older activities](follow-ups.md#air-quality-for-older-activities)). The key
travels in the request URL, so request URLs are never logged and AirNow's errors never
include them.
