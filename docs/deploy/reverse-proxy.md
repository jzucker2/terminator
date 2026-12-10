# Running behind a reverse proxy

A reverse proxy in front of terminator gives it HTTPS: passwords and the login cookie are
encrypted on the way, and Strava can reach the [Strava webhook](../strava-webhook.md), which
needs a public `https://` address. There are ready-made setups for three proxies, each running
in Docker beside the stack from [Deploying](index.md):

- **[Caddy](#caddy)**: the least to set up. It gets and renews certificates by itself.
- **[nginx and certbot](#nginx-and-certbot)**: if you know nginx, or want its knobs.
- **[Nginx Proxy Manager](#nginx-proxy-manager)**: set up in a web GUI, rather than in config
  files. Handy if you already run it for other services.

Give terminator a hostname of its own, such as `terminator.example.com`. It can't be served
under a path of another site (`example.com/terminator/`): its pages, redirects, cookies and
offline support all assume they're at the root.

## What each setup does

All three do the same things, and were each tested with the stack (with a self-signed
certificate standing in for Let's Encrypt's):

- **HTTPS**, with a certificate from Let's Encrypt, renewed automatically, and plain `http://`
  redirected to `https://`.
- **Passes on who's asking.** The proxy adds `X-Forwarded-For` (the client's address) and
  `X-Forwarded-Proto` (`https`), and the API trusts them from the proxy's network only
  (`FORWARDED_ALLOW_IPS`). Without that, every request seems to come from the proxy, so the
  [login rate limits](../accounts.md#accounts-and-sign-ups) would lump all users together, and
  redirects the app builds would point at `http://`.
- **`SECURE_COOKIES=true`**, so browsers send the login cookie only over HTTPS.
- **Turns away requests over 1 MB.** Nothing the app accepts comes close. The default timeouts
  are fine: slow work (syncs, lookups) runs in [jobs](../jobs.md), never in a request.
- **Keeps `/metrics` off the internet.** It needs an API key anyway; the proxy answers 404,
  and Prometheus scrapes the API over the Docker network instead (see
  [Prometheus](#prometheus)).
- **The API's port isn't published any more**: only the proxy reaches it, over a Docker
  network of their own, `proxy` (subnet `10.247.47.0/24`; change it in the file if it clashes
  with one of yours).

Each setup is an extra compose file that goes beside `compose.yaml` and changes the stack (it
needs Docker Compose 2.24 or later: `docker compose version`). `COMPOSE_FILE` in `.env` turns
it on, so the usual commands (`docker compose up -d`, `pull`, `logs`) keep working unchanged.

## Before you start

- A DNS record (`A`, and `AAAA` for IPv6) for your hostname, pointing at the server.
- Ports 80 and 443 open to the internet, and nothing else on the server using them. Let's
  Encrypt checks the domain over port 80.
- In `.env`, the Strava callback on the new address:
  `STRAVA_REDIRECT_URI=https://terminator.example.com/api/v1/strava/callback`. In
  [Strava's API settings](https://www.strava.com/settings/api), set "Authorization Callback
  Domain" to `terminator.example.com`.

Run the commands below in the folder with `compose.yaml` and `.env`. Each section replaces
`terminator.example.com` with your hostname as one step.

## Caddy

The files: [`compose.caddy.yaml`](proxy/compose.caddy.yaml) and [`Caddyfile`](proxy/Caddyfile).

```sh
curl -fsSLO https://raw.githubusercontent.com/jzucker2/terminator/master/docs/deploy/proxy/compose.caddy.yaml
curl -fsSLO https://raw.githubusercontent.com/jzucker2/terminator/master/docs/deploy/proxy/Caddyfile
sed -i 's/terminator.example.com/YOUR-HOSTNAME/' Caddyfile
echo 'COMPOSE_FILE=compose.yaml:compose.caddy.yaml' >> .env
docker compose up -d
```

Caddy gets the certificate within a minute of starting (`docker compose logs caddy` shows
how it went), and renews it by itself. The certificates are kept in the `caddy_data` volume.

## nginx and certbot

The files: [`compose.nginx.yaml`](proxy/compose.nginx.yaml) and [`nginx.conf`](proxy/nginx.conf).
certbot gets the first certificate on its own, while nginx isn't running yet. After that,
the `certbot` service renews it through nginx when it's due, and nginx reloads every 6 hours
to pick up a renewed one.

```sh
curl -fsSLO https://raw.githubusercontent.com/jzucker2/terminator/master/docs/deploy/proxy/compose.nginx.yaml
curl -fsSLO https://raw.githubusercontent.com/jzucker2/terminator/master/docs/deploy/proxy/nginx.conf
sed -i 's/terminator.example.com/YOUR-HOSTNAME/g' nginx.conf
echo 'COMPOSE_FILE=compose.yaml:compose.nginx.yaml' >> .env
mkdir -p certbot/conf certbot/www

# The first certificate (Let's Encrypt writes to the email about it):
docker compose run --rm -p 80:80 --entrypoint certbot certbot certonly --standalone \
  -d YOUR-HOSTNAME -m you@example.com --agree-tos --no-eff-email

docker compose up -d
```

The certificates are in `certbot/conf`; back it up with `.env`. To change TLS settings,
[Mozilla's generator](https://ssl-config.mozilla.org/) writes nginx config to copy from.

## Nginx Proxy Manager

[Nginx Proxy Manager](https://nginxproxymanager.com) runs as a stack of its own. The API joins
a Docker network it shares with it, under the name `terminator`. The file:
[`compose.npm.yaml`](proxy/compose.npm.yaml).

1. Create the shared network once, and connect Nginx Proxy Manager to it:

   ```sh
   docker network create --subnet 10.247.47.0/24 proxy
   docker network connect proxy <its container, e.g. nginx-proxy-manager-app-1>
   ```

   (To keep it connected when its stack is recreated, add the network to its own compose
   file instead, as `external: true`.) If you already have a shared network for it, use that:
   rename `proxy` in `compose.npm.yaml`, and set `FORWARDED_ALLOW_IPS` there to its subnet
   (`docker network inspect <name>`).

2. Put the API on it:

   ```sh
   curl -fsSLO https://raw.githubusercontent.com/jzucker2/terminator/master/docs/deploy/proxy/compose.npm.yaml
   echo 'COMPOSE_FILE=compose.yaml:compose.npm.yaml' >> .env
   docker compose up -d
   ```

3. In Nginx Proxy Manager, add a proxy host (Hosts > Proxy Hosts > Add Proxy Host):

   - **Details**: Domain Names `terminator.example.com`; Scheme `http`; Forward
     Hostname / IP `terminator`; Forward Port `8847`; turn on Block Common Exploits.
   - **SSL**: SSL Certificate "Request a new Certificate" (or one you have); turn on Force
     SSL and HTTP/2 Support.
   - **Advanced**, Custom Nginx Configuration:

     ```nginx
     client_max_body_size 1m;

     location ~ ^/metrics(/|$) {
         return 404;
     }
     ```

It passes on `X-Forwarded-For`, `X-Forwarded-Proto` and the host by itself.

## Check it

```sh
curl -sI https://terminator.example.com/ | head -3     # a redirect to /login
curl -s -o /dev/null -w '%{http_code}\n' https://terminator.example.com/metrics   # 404
curl -sI http://terminator.example.com/ | grep -i location   # https://...
```

Then log in, and check the API sees your address rather than the proxy's (`10.247.47.x`):

```sh
docker compose logs api | tail -3
```

## Prometheus

With `/metrics` off the internet, Prometheus scrapes the API over a Docker network. If it runs
in Docker on the same server, connect it to `proxy` (`docker network connect proxy
<its container>`, or the network in its compose file), and scrape `api:8847` (`terminator`
for Nginx Proxy Manager's network) with the scrape config in [Metrics](../metrics.md), its
target changed:

```yaml
    static_configs:
      - targets: ["api:8847"]
```

For a Prometheus elsewhere, let its address through instead: the comment above the `/metrics`
block in `Caddyfile` and `nginx.conf` says how (in Nginx Proxy Manager, the same `allow`
lines go in that block).

## A proxy installed on the server

If a proxy already runs on the server itself (installed with the system's packages, say),
skip the compose files above:

- Publish the API to the server only: `API_PORT=127.0.0.1:8847` in `.env`.
- Proxy to `http://127.0.0.1:8847`, passing `Host`, `X-Forwarded-For` and `X-Forwarded-Proto`
  as `nginx.conf` does.
- Requests then reach the API from the stack's Docker network gateway, so trust that:
  `FORWARDED_ALLOW_IPS=` the address from
  `docker network inspect terminator_default --format '{{(index .IPAM.Config 0).Gateway}}'`.
- Set `SECURE_COOKIES=true`, and block `/metrics` as above.

This one wasn't tested like the three setups above.
