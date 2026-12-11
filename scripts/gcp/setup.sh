#!/usr/bin/env bash
# Creates what terminator needs on Google Cloud, once: Cloud SQL (Postgres), Memorystore
# (Redis, with AUTH and TLS), the secrets, a service account, and an Artifact Registry
# repository that pulls the image from ghcr.io. Then deploy.sh runs a release on it.
#
#   scripts/gcp/setup.sh --project my-project --region us-central1
#
# Safe to run again: it skips what exists, and never makes new app secrets (a new
# TOKEN_ENCRYPTION_KEY would make stored Strava tokens unreadable). It asks for the Strava
# app's client ID and secret the first time (the secret can come on stdin).
# Guide: https://jzucker2.github.io/terminator/deploy/google-cloud/

here=$(cd "$(dirname "$0")" && pwd)
# shellcheck source=scripts/gcp/lib.sh
. "$here/lib.sh"

usage() {
  cat <<EOF
Usage: $0 --project PROJECT --region REGION [options]

  --name NAME              prefix of every resource (default: terminator)
  --sql-tier TIER          Cloud SQL machine (default: db-g1-small; db-f1-micro is cheaper,
                           with fewer connections)
  --redis-size GB          Memorystore size (default: 1)
  --strava-client-id ID    your Strava app's client ID (asked for if missing)
  --replace-strava-secret  ask for the Strava client secret again, and store it
EOF
}

SQL_TIER="db-g1-small"
REDIS_SIZE="1"
REPLACE_STRAVA=""
STRAVA_CLIENT_ID=""
common_args "$@"
set -- ${ARGS[@]+"${ARGS[@]}"}
while [[ $# -gt 0 ]]; do
  case "$1" in
    --sql-tier) SQL_TIER=${2:?}; shift 2 ;;
    --redis-size) REDIS_SIZE=${2:?}; shift 2 ;;
    --replace-strava-secret) REPLACE_STRAVA=1; shift ;;
    --strava-client-id) STRAVA_CLIENT_ID=${2:?}; shift 2 ;;
    *) die "unknown option $1 (see --help)" ;;
  esac
done
command -v curl >/dev/null || die "curl is needed"
command -v openssl >/dev/null || die "openssl is needed"

echo "== APIs"
g services enable run.googleapis.com sqladmin.googleapis.com redis.googleapis.com \
  secretmanager.googleapis.com artifactregistry.googleapis.com compute.googleapis.com

echo "== Artifact Registry: $REPO (pulls ghcr.io/jzucker2/terminator through it)"
if ! exists artifacts repositories describe "$REPO" --location="$REGION"; then
  g artifacts repositories create "$REPO" --location="$REGION" --repository-format=docker \
    --mode=remote-repository --remote-docker-repo=https://ghcr.io \
    --remote-repo-config-desc="ghcr.io, for terminator's image"
fi

echo "== Service account: $SA"
if ! exists iam service-accounts describe "$SA"; then
  g iam service-accounts create "$SA_ID" --display-name="terminator (Cloud Run)"
fi
g projects add-iam-policy-binding "$PROJECT" --member="serviceAccount:$SA" \
  --role=roles/cloudsql.client --condition=None >/dev/null

echo "== Cloud SQL: $SQL (Postgres 17, $SQL_TIER; takes several minutes the first time)"
if ! exists sql instances describe "$SQL"; then
  g sql instances create "$SQL" --region="$REGION" --database-version=POSTGRES_17 \
    --edition=ENTERPRISE --tier="$SQL_TIER" --availability-type=zonal \
    --storage-auto-increase --backup-start-time=03:00 --retained-backups-count=7 \
    --deletion-protection
fi
if ! exists sql databases describe "$DB" --instance="$SQL"; then
  g sql databases create "$DB" --instance="$SQL"
fi
CONNECTION=$(gq sql instances describe "$SQL" --format="value(connectionName)")

# The database user's password goes to the Cloud SQL API in a request body on stdin:
# `gcloud sql users create --password` would put it on the command line (and in gcloud's logs).
# The API answers with an operation, which it waits for: only a password that's really set
# gets stored in DATABASE_URL (after which this never runs again).
sql_user_password() {
  local password=$1 token url method reply code operation failed
  token=$(gq auth print-access-token)
  url="https://sqladmin.googleapis.com/v1/projects/$PROJECT/instances/$SQL/users"
  for method in POST PUT; do
    [[ $method == PUT ]] && url+="?name=$DB_USER"
    reply=$(printf '{"name": "%s", "password": "%s"}' "$DB_USER" "$password" |
      curl -sS -w '\n%{http_code}' -X "$method" --data-binary @- \
        -H @<(printf 'Authorization: Bearer %s\nContent-Type: application/json\n' "$token") "$url")
    code=${reply##*$'\n'}
    if [[ $code == 2* ]]; then
      operation=$(printf '%s\n' "${reply%$'\n'*}" |
        sed -n 's/^.*"name": *"\([^"]*\)".*$/\1/p' | sed -n 1p)
      [[ -n $operation ]] || die "Cloud SQL didn't say how setting the user went ($method)"
      g sql operations wait "$operation" --timeout=600 >/dev/null ||
        die "Cloud SQL didn't finish setting the user's password"
      failed=$(gq sql operations describe "$operation" --format="value(error.errors[0].code)")
      [[ -z $failed ]] || die "Cloud SQL couldn't set the user's password ($failed)"
      return 0
    fi
    [[ $method == POST && $code == 409 ]] || die "Cloud SQL refused the user ($method: HTTP $code)"
  done
}

# Whether a secret's latest version isn't VALUE: `secret_differs NAME VALUE`. Without a value
# to compare, only "not found" (no secret, or no versions) and a disabled or destroyed latest
# version count as differing; any other error stops the script, rather than store the same
# value again and restart the API and worker for nothing.
secret_differs() {
  local value out
  if value=$(gq secrets versions access latest --secret="$1" 2>/dev/null); then
    [[ $2 != "$value" ]]
    return
  fi
  # Again for gcloud's message, kept apart from the value (a warning would change it).
  if out=$(gq secrets versions access latest --secret="$1" 2>&1 >/dev/null); then
    die "couldn't read the secret $1 (it failed, then worked): run this again"
  fi
  case $out in
    *NOT_FOUND* | *"not found"* | *"DISABLED state"* | *"DESTROYED state"*) return 0 ;;
  esac
  die "couldn't read the secret $1: $out"
}

echo "== Secrets"
# Made here once, never again.
if ! exists secrets describe "$(secret_name DATABASE_URL)"; then
  echo "+ (a new database password, for user $DB_USER)" >&2
  db_password=$(openssl rand -hex 24)
  sql_user_password "$db_password"
  printf '%s' "postgresql+psycopg://$DB_USER:$db_password@/$DB?host=/cloudsql/$CONNECTION" |
    put_secret "$(secret_name DATABASE_URL)"
  unset db_password
fi
if ! exists secrets describe "$(secret_name SECRET_KEY)"; then
  openssl rand -base64 48 | tr -d '\n=' | tr '+/' '-_' | put_secret "$(secret_name SECRET_KEY)"
fi
if ! exists secrets describe "$(secret_name TOKEN_ENCRYPTION_KEY)"; then
  # A Fernet key: 32 random bytes, URL-safe base64.
  openssl rand -base64 32 | tr -d '\n' | tr '+/' '-_' | put_secret "$(secret_name TOKEN_ENCRYPTION_KEY)"
fi
if ! exists secrets describe "$(secret_name STRAVA_WEBHOOK_VERIFY_TOKEN)"; then
  # The Strava webhook's token (strava-webhook.sh turns it on): the last part of its address.
  openssl rand -hex 16 | tr -d '\n' | put_secret "$(secret_name STRAVA_WEBHOOK_VERIFY_TOKEN)"
fi
if [[ -n $STRAVA_CLIENT_ID ]] || ! exists secrets describe "$(secret_name STRAVA_CLIENT_ID)"; then
  if [[ -z $STRAVA_CLIENT_ID ]]; then
    [[ -t 0 ]] || die "--strava-client-id is needed (stdin isn't a terminal to ask on)"
    read -rp "Strava client ID (https://www.strava.com/settings/api): " STRAVA_CLIENT_ID
  fi
  [[ $STRAVA_CLIENT_ID =~ ^[0-9]+$ ]] || die "the Strava client ID is a number"
  if secret_differs "$(secret_name STRAVA_CLIENT_ID)" "$STRAVA_CLIENT_ID"; then
    note_restart
    printf '%s' "$STRAVA_CLIENT_ID" | put_secret "$(secret_name STRAVA_CLIENT_ID)"
  fi
fi
if [[ -n $REPLACE_STRAVA ]] || ! exists secrets describe "$(secret_name STRAVA_CLIENT_SECRET)"; then
  strava_secret=$(read_secret "Strava client secret (https://www.strava.com/settings/api)")
  [[ -n $strava_secret ]] || die "no Strava client secret given"
  note_restart
  printf '%s' "$strava_secret" | put_secret "$(secret_name STRAVA_CLIENT_SECRET)"
  unset strava_secret
fi

echo "== Memorystore: $REDIS (Redis 7.2, AUTH and TLS; takes several minutes the first time)"
if ! exists redis instances describe "$REDIS" --region="$REGION"; then
  g redis instances create "$REDIS" --region="$REGION" --tier=basic --size="$REDIS_SIZE" \
    --redis-version=redis_7_2 --network=default --connect-mode=direct-peering \
    --enable-auth --transit-encryption-mode=server-authentication \
    --persistence-mode=rdb --rdb-snapshot-period=1h
fi
# These follow the instance (its address, password and CA can change), so they're refreshed
# on every run, as a new secret version only when they differ (each version is billed).
redis_host=$(gq redis instances describe "$REDIS" --region="$REGION" --format="value(host)")
redis_port=$(gq redis instances describe "$REDIS" --region="$REGION" --format="value(port)")
redis_auth=$(gq redis instances get-auth-string "$REDIS" --region="$REGION" --format="value(authString)")
[[ $redis_auth =~ ^[A-Za-z0-9-]+$ ]] || die "unexpected characters in Memorystore's AUTH string"
# Memorystore's CA is the instance's own, so it pins the server by itself; the app connects to
# an IP address, so the host name check is off (ssl_check_hostname=false).
redis_url=$(printf 'rediss://:%s@%s:%s/0?ssl_ca_certs=%s&ssl_cert_reqs=required&ssl_check_hostname=false' \
  "$redis_auth" "$redis_host" "$redis_port" "$REDIS_CA_PATH")
unset redis_auth
redis_ca=$(gq redis instances describe "$REDIS" --region="$REGION" --format="value(serverCaCerts[0].cert)")
if secret_differs "$(secret_name REDIS_URL)" "$redis_url"; then
  note_restart
  printf '%s' "$redis_url" | put_secret "$(secret_name REDIS_URL)"
fi
unset redis_url
if secret_differs "$REDIS_CA_SECRET" "$redis_ca"; then
  note_restart
  printf '%s' "$redis_ca" | put_secret "$REDIS_CA_SECRET"
fi

# Grants are tied to the service account as it was when granted: after it's recreated (a
# teardown with --keep-database, say), the secrets kept need granting again.
echo "== Access to the secrets for $SA"
for setting in "${SECRET_SETTINGS[@]}"; do
  g secrets add-iam-policy-binding "$(secret_name "$setting")" --member="serviceAccount:$SA" \
    --role=roles/secretmanager.secretAccessor --condition=None >/dev/null
done
g secrets add-iam-policy-binding "$REDIS_CA_SECRET" --member="serviceAccount:$SA" \
  --role=roles/secretmanager.secretAccessor --condition=None >/dev/null

# The API and worker read secrets when they start: after one changed (in this run or an earlier
# one whose restart failed), give both a new revision (note_restart in lib.sh). Before the
# first deploy there's nothing to restart, and the note stays for deploy.sh.
if restart_pending; then
  restart="--update-env-vars=$(restart_setting)"
  restarted=0
  if exists run services describe "$SERVICE" --region="$REGION"; then
    echo "== Restarting $SERVICE with the new secrets"
    g run services update "$SERVICE" --region="$REGION" "$restart"
    restarted=$((restarted + 1))
  fi
  if exists run worker-pools describe "$WORKER" --region="$REGION"; then
    echo "== Restarting $WORKER with the new secrets"
    g run worker-pools update "$WORKER" --region="$REGION" "$restart"
    restarted=$((restarted + 1))
  fi
  if [[ $restarted == 2 ]]; then
    restart_done
  fi
fi

cat <<EOF

Done. Next, deploy a release (it creates the Cloud Run service, worker pool and migration job):

  scripts/gcp/deploy.sh --project $PROJECT --region $REGION --name $NAME \\
    --version <a release, e.g. 0.25.0>
EOF
