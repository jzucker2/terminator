# Weather and air quality

Three sources, each set up on its own: the National Weather Service (weather, US) and AirNow
(air quality, US), which observe, and Open-Meteo (both, worldwide), which models. Each source's
answer is stored on its own (a row per activity and source, with its `provider`) and shown
beside the others, labelled; where a source has nothing (NWS and AirNow outside the US), only
the others show. Users turn weather and air quality on in Settings, and Open-Meteo as well
with a checkbox of its own, since it's one more service their start locations go to. How the
lookups run, and looking up what's missing, is in [Follow-ups](follow-ups.md). Settings shows a
source's choice only when the server has it set up; the phone app learns the same, and how far
back each reaches, from `GET /client-config`'s `conditions`
([The server's feature switches](ios-app.md#the-servers-feature-switches)).

## In the API

`GET /activities/{id}/conditions` has every source's reading (`weather_sources` and
`air_quality_sources`, in the order shown: NWS and AirNow first, then Open-Meteo), with
`weather` and `air_quality` kept as NWS's and AirNow's for older clients.

Every activity the API returns (`GET /activities` pages, one activity, Home, `GET /changes`)
also has a short `conditions_summary` since 0.87.0, for rows in a list: the temperature and
description, and the AQI and its category, each from the first source in that order with a
reading (so an activity outside the US gets Open-Meteo's), with the source's `provider` and the
name to credit (`weather_source`, `air_quality_source`: "National Weather Service", "AirNow
(preliminary data)", "Open-Meteo.com (CC BY 4.0) ...", "... CAMS ..."). Show the credit
wherever the summary is shown. It's `null` when nothing was found, and a half is `null` without
its reading. An activity comes again in `GET /changes` whenever its readings are stored or
replaced ([Changes since a time](changes.md#the-answer)), without counting as an edit of the
activity (so syncs don't fetch its gear from Strava again). Webhooks leave it out: their payload
has the full readings.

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
([Older activities](follow-ups.md#older-activities)). The key
travels in the request URL, so request URLs are never logged and AirNow's errors never
include them.

## Open-Meteo (worldwide, modelled)

[Open-Meteo](https://open-meteo.com/) has weather and air quality anywhere in the world, from
weather and air quality models rather than stations and monitors, so its values can differ
from NWS's and AirNow's, which is why both are kept and shown. It needs no key. To turn it on:

1. Set `OPEN_METEO=true` in `.env`.
2. Recreate the API and worker (`docker compose up -d`, or `make up`).
3. Users who have weather or air quality on also tick "Also from Open-Meteo" in Settings
   (off by default).

On Google Cloud, `scripts/gcp/settings.sh --project ... --region ... OPEN_METEO=true`
([Settings](deploy/google-cloud.md#settings)).

What it finds:

- **Weather**: the archive (`archive-api.open-meteo.com/v1/archive`), whose best match blends
  ECMWF's IFS model (no delay: today's hours are there) with the ERA5 reanalysis (back to
  1940), for the hour nearest the start at the start point: temperature, dew point, humidity,
  wind (asked for in m/s) and gusts, and a description from its WMO weather code, worded as
  NWS words its own ("Partly Cloudy"). Apparent temperature, precipitation and cloud cover are
  kept in `raw`.
- **Air quality**: `air-quality-api.open-meteo.com/v1/air-quality` (CAMS: 11 km apart in
  Europe, 45 km elsewhere), the US AQI for the hour nearest the start, and which
  pollutant it came from (PM2.5, PM10, O3, NO2, SO2, CO). The hour is shown in the activity's
  local time, with its UTC offset ("GMT-7"), from Strava's local start time; in GMT without
  one, or where the offset isn't whole hours (India's +5:30), since the model's hours are UTC's
  and the local time would be half past. It's asked for in GMT: Open-Meteo's own local times use a place's standard offset all
  year (GMT-8 for Los Angeles in July), so they'd be an hour off in summer. It's on the EPA's scale, so the same
  categories and colours as AirNow's. It goes back to about 2023: earlier hours have no values
  (nothing found).

Its terms:

- The free API is for **non-commercial use** (no ads or subscriptions), with 10,000 requests
  a day, 5,000 an hour and 600 a minute per server. A server used commercially needs one of
  its [paid plans](https://open-meteo.com/en/pricing): set its key as `OPEN_METEO_API_KEY`
  (a secret; on Google Cloud, `settings.sh --secret OPEN_METEO_API_KEY`), and requests go to
  its customer servers. The key travels in the request URL, like AirNow's, so request URLs
  are never logged and its errors never include them.
- Its data is **CC BY 4.0**: it's named wherever it's shown (the activity page links
  open-meteo.com, and names CAMS for air quality), and the API's and webhooks' `source`
  says so too.

Lookups run one at a time across the server (`RateLimit("open-meteo", 1)`), each a request,
retried like the others. "Look up missing" reaches older activities with `OPEN_METEO_HISTORY`
([Older activities](follow-ups.md#older-activities)).
