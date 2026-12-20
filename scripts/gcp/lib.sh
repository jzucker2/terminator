# shellcheck shell=bash
# shellcheck disable=SC2034 # it sets names for the scripts that source it
# Shared by the scripts in scripts/gcp/ (sourced, not run). Guide:
# https://jzucker2.github.io/terminator/deploy/google-cloud/
#
# Bash 3.2 or later (macOS's own bash works): no ${x,,}, no associative arrays, and empty
# arrays expanded as ${a[@]+"${a[@]}"} (set -u).
#
# Every script takes --project, --region and --name (default terminator, the prefix of every
# resource it makes), or reads them from local.env (see local.env.example), as deploy.sh and
# strava-webhook.sh do --public-url; --env-file reads another file instead (a development
# deployment's, say: scripts/gcp/dev.env). They never change gcloud's own configuration, and never put
# a secret on a command line (where it would show in `ps` and gcloud's logs): secrets go on
# stdin.

set -euo pipefail

PROJECT=""
REGION=""
NAME=""
# --public-url's default from local.env (public_url uses it).
LOCAL_PUBLIC_URL=""
# deploy.sh's --scaling default from local.env.
LOCAL_SCALING=""
# deploy.sh's --environment default from local.env.
LOCAL_ENVIRONMENT=""
# Defaults for --project, --region, --name, --public-url, --scaling and --environment, so they
# needn't be typed every time: KEY=value lines (PROJECT, REGION, NAME, PUBLIC_URL, SCALING,
# ENVIRONMENT) in scripts/gcp/local.env, which git ignores (as it does every *.env there).
# Arguments win over it. It's read, never sourced: nothing in it runs.
# --env-file names another file, which must exist (TERMINATOR_GCP_ENV too, but needn't).
LOCAL_ENV=${TERMINATOR_GCP_ENV:-"$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/local.env"}
# deploy.sh's --environment: production, or development for a deployment of unreleased
# changes beside it (the app says so on every page; see docs/deploy/google-cloud.md).
valid_environment() {
  [[ $1 == production || $1 == development ]]
}
# " --env-file FILE" if one was given (common_args sets it), for the commands a script prints
# next: they must read the same file, not production's local.env.
ENV_FILE_ARG=""
# The rest of the arguments, for the script to read (common_args fills it).
ARGS=()

die() {
  echo "error: $*" >&2
  exit 1
}

# deploy.sh's --scaling: auto (autoscaling, within --min-instances and --max-instances), or a
# fixed number of API instances (Cloud Run's manual scaling; 1 if Prometheus scrapes it).
valid_scaling() {
  [[ $1 == auto || $1 =~ ^[1-9][0-9]*$ ]]
}

# PROJECT, REGION and NAME from local.env, for whichever the arguments didn't give, and
# LOCAL_PUBLIC_URL and LOCAL_SCALING.
read_local_env() {
  [[ -f $LOCAL_ENV ]] || return 0
  local line key value n=0 used=""
  local pattern='^([A-Z_]+)=(.*)$'
  while IFS= read -r line || [[ -n $line ]]; do
    n=$((n + 1))
    line=${line%$'\r'}
    [[ -z ${line//[[:space:]]/} || $line =~ ^[[:space:]]*# ]] && continue
    [[ $line =~ $pattern ]] || die "$LOCAL_ENV line $n: expected KEY=value"
    key=${BASH_REMATCH[1]}
    value=${BASH_REMATCH[2]}
    value=${value#\"}
    value=${value%\"}
    # None of these has spaces: one is most likely a comment after the value, kept by mistake.
    [[ ! $value =~ [[:space:]] ]] ||
      die "$LOCAL_ENV line $n: no spaces (comments go on a line of their own)"
    case $key in
      PROJECT) [[ -n $PROJECT ]] || { PROJECT=$value; used="${used:+$used, }project"; } ;;
      REGION) [[ -n $REGION ]] || { REGION=$value; used="${used:+$used, }region"; } ;;
      NAME) [[ -n $NAME ]] || { NAME=$value; used="${used:+$used, }name"; } ;;
      PUBLIC_URL) LOCAL_PUBLIC_URL=$value ;;
      SCALING)
        valid_scaling "$value" ||
          die "$LOCAL_ENV line $n: SCALING must be auto or a whole number, 1 or more"
        LOCAL_SCALING=$value
        ;;
      ENVIRONMENT)
        valid_environment "$value" ||
          die "$LOCAL_ENV line $n: ENVIRONMENT must be production or development"
        LOCAL_ENVIRONMENT=$value
        ;;
      *)
        die "$LOCAL_ENV line $n: $key isn't one of PROJECT, REGION, NAME, PUBLIC_URL, SCALING," \
          "ENVIRONMENT"
        ;;
    esac
  done <"$LOCAL_ENV"
  # Said every time, so a default never acts on a project unnoticed.
  [[ -z $used ]] || echo "Using $used from $LOCAL_ENV: project $PROJECT, region $REGION." >&2
}

# Reads --project, --region, --name, --env-file and --help; anything else is left in ARGS.
# Missing ones come from local.env (or --env-file's file), if it has them.
common_args() {
  local named=""
  while [[ $# -gt 0 ]]; do
    case "$1" in
      --project) PROJECT=${2:?--project needs a value}; shift 2 ;;
      --region) REGION=${2:?--region needs a value}; shift 2 ;;
      --name) NAME=${2:?--name needs a value}; shift 2 ;;
      --env-file)
        LOCAL_ENV=${2:?--env-file needs a file}
        named=1
        ENV_FILE_ARG=" --env-file $(printf '%q' "$LOCAL_ENV")"
        shift 2
        ;;
      -h | --help) usage; exit 0 ;;
      *) ARGS+=("$1"); shift ;;
    esac
  done
  # A file asked for by name must be there: without it, the defaults would quietly be another
  # deployment's, or none.
  [[ -z $named || -f $LOCAL_ENV ]] || die "no file $LOCAL_ENV (--env-file)"
  read_local_env
  NAME=${NAME:-terminator}
  [[ -n $PROJECT ]] || die "--project is required, or PROJECT= in $LOCAL_ENV (usage: $0 --help)"
  [[ -n $REGION ]] || die "--region is required, or REGION= in $LOCAL_ENV (usage: $0 --help)"
  [[ $NAME =~ ^[a-z][a-z0-9-]{1,18}[a-z0-9]$ ]] ||
    die "--name must be 3-20 lower-case letters, digits and dashes, starting with a letter"
  command -v gcloud >/dev/null || die "gcloud isn't installed: https://cloud.google.com/sdk/docs/install"

  # Every resource's name, from NAME (used by the scripts that source this).
  REPO="$NAME-ghcr"
  SA_ID="$NAME-run"
  SA="$SA_ID@$PROJECT.iam.gserviceaccount.com"
  SQL="$NAME-db"
  DB="$NAME"
  DB_USER="$NAME"
  REDIS="$NAME-redis"
  SERVICE="$NAME"
  WORKER="$NAME-worker"
  MIGRATE_JOB="$NAME-migrate"
  ADMIN_JOB="$NAME-admin"
  # Settings kept in Secret Manager, each in a secret named after it. STRAVA_CLIENT_ID isn't
  # secret, but there every job and service gets it the same way.
  SECRET_SETTINGS=(SECRET_KEY TOKEN_ENCRYPTION_KEY STRAVA_CLIENT_ID STRAVA_CLIENT_SECRET
    DATABASE_URL REDIS_URL STRAVA_WEBHOOK_VERIFY_TOKEN)
  # Where setups before 0.31.0 kept Memorystore's CA, mounted as a file (worker pools can't
  # mount secrets): it's in REDIS_URL now. deploy.sh removes the mount from the service, and
  # teardown.sh deletes the secret.
  REDIS_CA_SECRET="$NAME-redis-ca"
  OLD_REDIS_CA_PATH="/secrets/redis-ca/ca.pem"
  # A secret that exists while the API and worker still run with an older version of one of
  # the app's secrets (see restart_pending).
  RESTART_MARKER="$NAME-restart-pending"
  # The label on secrets settings.sh --secret adds (AIRNOW_API_KEY, say), which teardown.sh
  # deletes by it: they aren't in SECRET_SETTINGS.
  SETTINGS_LABEL="settings_for=$NAME"
}

# What deploy.sh runs, for a command a script prints: a commit's image for a development
# deployment (ENVIRONMENT=development in the env file), else a release.
runs_hint() {
  if [[ $LOCAL_ENVIRONMENT == development ]]; then
    echo "--tag sha-<commit, from 0.40.0 on>"
  else
    echo "--version <release, e.g. 0.25.0>"
  fi
}

# The deployed API's ENVIRONMENT, from the label deploy.sh puts on it (from 0.42.0 on; empty
# for a service deployed before). Stops the script if the service can't be read.
deployed_environment() {
  gq run services describe "$SERVICE" --region="$REGION" \
    --format="value(metadata.labels.environment)" ||
    die "no Cloud Run service $SERVICE: run deploy.sh first"
}

# A plain setting of the deployed API (deploy.sh's or settings.sh's, not a secret's), or nothing
# if it isn't set. Read from gcloud's JSON, where each of the container's settings is a "name"
# line, then its "value". Stops the script if the service can't be read.
service_setting() {
  local want=$1 json line name="" name_re='"name": "([^"]*)"' value_re='"value": "([^"]*)"'
  json=$(gq run services describe "$SERVICE" --region="$REGION" \
    --format="json(spec.template.spec.containers[0].env)") ||
    die "no Cloud Run service $SERVICE: run deploy.sh first"
  while IFS= read -r line; do
    if [[ $line =~ $name_re ]]; then
      name=${BASH_REMATCH[1]}
    elif [[ $name == "$want" && $line =~ $value_re ]]; then
      printf '%s' "${BASH_REMATCH[1]}"
      return 0
    elif [[ $line == *"}"* ]]; then
      name=""
    fi
  done <<<"$json"
}

# A setting's secret: SECRET_KEY -> terminator-secret-key.
secret_name() {
  echo "$NAME-$(echo "$1" | tr '[:upper:]_' '[:lower:]-')"
}

# gcloud's stdin is /dev/null, except for a secret given with --data-file=-: a secret waiting
# on stdin (one piped to the script, or to put_secret) goes only where it's meant to.

# Runs gcloud for this project, showing the command first.
g() {
  echo "+ gcloud $*" >&2
  if [[ " $* " == *" --data-file=- "* ]]; then
    gcloud --project "$PROJECT" "$@"
  else
    gcloud --project "$PROJECT" "$@" </dev/null
  fi
}

# gcloud for reading (not shown, output kept).
gq() {
  gcloud --project "$PROJECT" --quiet "$@" </dev/null
}

# Whether something exists: `exists sql instances describe NAME`. Only gcloud saying it isn't
# there counts as no (its wording differs by kind; never a bare 404, which a project's id or
# number can hold); any other error stops the script, so a passing error is never taken for
# "missing": setup.sh would make a secret again (a new TOKEN_ENCRYPTION_KEY loses every stored
# Strava token), deploy.sh treat the service as new. Check existence only with this, never
# with a describe whose error is thrown away.
exists() {
  local out
  out=$(gcloud --project "$PROJECT" --quiet "$@" --format="value(name)" </dev/null 2>&1 >/dev/null) &&
    return 0
  case $out in
    *NOT_FOUND* | *"not found"* | *"Not found"* | *"Not Found"* | *"Cannot find"* | \
      *"does not exist"* | *"HTTPError 404"*) return 1 ;;
    # Cloud SQL answers 403 for an instance that isn't there, and gcloud says this. Taking it
    # for "missing" is safe: if it's there after all, setup.sh's create fails and stops, and
    # teardown.sh leaves it alone (as before).
    *"There was no instance found"*) return 1 ;;
  esac
  die "couldn't check whether it exists (gcloud $*): $out"
}

# Stores stdin as the latest version of a secret, creating it if needed, and lets the
# service account read it. The value never touches the command line.
put_secret() {
  local name=$1
  if exists secrets describe "$name"; then
    g secrets versions add "$name" --data-file=- >/dev/null
  else
    g secrets create "$name" --replication-policy=automatic --data-file=- >/dev/null
  fi
  grant_secret "$name"
}

# Lets the app's service account read a secret (again: a grant is tied to the account as it
# was, so a recreated one needs it anew).
grant_secret() {
  g secrets add-iam-policy-binding "$1" --member="serviceAccount:$SA" \
    --role=roles/secretmanager.secretAccessor --condition=None >/dev/null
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

# Cloud Run reads secrets when an instance starts, so after a secret changes the API and worker
# run with its old value until they get a new revision. setup.sh notes that before it changes
# one (note_restart), and the note goes only once both have one (setup.sh restarting them, or
# deploy.sh): a restart that fails, or that a run skips, is made by the next run.
note_restart() {
  restart_pending ||
    printf 'the API and worker need restarting: a secret changed' |
    g secrets create "$RESTART_MARKER" --replication-policy=automatic --data-file=- >/dev/null
}

# Whether a restart is pending (exists stops on an error, rather than skip a needed restart).
restart_pending() {
  exists secrets describe "$RESTART_MARKER"
}

restart_done() {
  g secrets delete "$RESTART_MARKER" --quiet >/dev/null
}

# The setting that makes a new revision (one the app ignores; not --revision-suffix, which
# would stay in the template and make the next deploy reuse the revision's name).
restart_setting() {
  echo "SECRETS_UPDATED_AT=$(date -u +%Y-%m-%dT%H:%M:%SZ)"
}

# --set-secrets for the app: each secret setting.
secrets_flag() {
  local flag="" setting
  for setting in "${SECRET_SETTINGS[@]}"; do
    flag+="$setting=$(secret_name "$setting"):latest,"
  done
  echo "${flag%,}"
}

# The image, pulled through the Artifact Registry repository that mirrors ghcr.io.
image() {
  echo "$REGION-docker.pkg.dev/$PROJECT/$REPO/jzucker2/terminator:$1"
}

# The address people use: PUBLIC_URL if given (--public-url, else PUBLIC_URL= in local.env),
# else Cloud Run's for the service, https://<service>-<project number>.<region>.run.app.
public_url() {
  local number
  if [[ -z ${PUBLIC_URL:-} && -n $LOCAL_PUBLIC_URL ]]; then
    PUBLIC_URL=$LOCAL_PUBLIC_URL
    echo "Using public URL $PUBLIC_URL from $LOCAL_ENV." >&2
  fi
  if [[ -n ${PUBLIC_URL:-} ]]; then
    [[ $PUBLIC_URL =~ ^https://[A-Za-z0-9.-]+(:[0-9]+)?(/[A-Za-z0-9._~/-]*)?$ ]] ||
      die "--public-url must be an https:// address, like https://terminator.example.com"
    echo "${PUBLIC_URL%/}"
  else
    number=$(gq projects describe "$PROJECT" --format="value(projectNumber)") ||
      die "couldn't read project $PROJECT's number (for the run.app address)"
    [[ $number =~ ^[0-9]+$ ]] || die "unexpected project number for $PROJECT: $number"
    echo "https://$SERVICE-$number.$REGION.run.app"
  fi
}

# A secret's latest value (for the scripts' own use: never shown). It stops the script if the
# secret can't be read or is empty: assign it on its own (`v=$(secret_value NAME)`), as a
# failure inside another command's arguments wouldn't stop anything.
secret_value() {
  local value
  value=$(gq secrets versions access latest --secret="$1") || die "couldn't read the secret $1"
  [[ -n $value ]] || die "the secret $1 is empty"
  printf '%s' "$value"
}

# The Strava webhook's token (STRAVA_WEBHOOK_VERIFY_TOKEN).
webhook_token() {
  secret_value "$(secret_name STRAVA_WEBHOOK_VERIFY_TOKEN)"
}

# Percent-encodes $1 for a form field or a URL's query.
urlencode() {
  local s=$1 out="" c i
  for ((i = 0; i < ${#s}; i++)); do
    c=${s:i:1}
    case $c in
      [A-Za-z0-9._~-]) out+=$c ;;
      *) out+=$(printf '%%%02X' "'$c") ;;
    esac
  done
  printf '%s' "$out"
}

# Strava's push subscriptions API (one subscription per Strava app), with the app's client ID
# and secret from Secret Manager in the request's form on stdin, never on a command line:
# `strava_subscriptions METHOD [PATH] [FIELD=VALUE ...]` prints the answer's body, a newline
# and its HTTP status. GET and DELETE send the form as the query, as Strava wants.
STRAVA_SUBSCRIPTIONS="https://www.strava.com/api/v3/push_subscriptions"
strava_subscriptions() {
  local method=$1 path=${2:-} form field get=() client_id client_secret
  shift $(($# < 2 ? $# : 2))
  # `|| exit 1` (secret_value said why): this runs inside if-tests too, where set -e doesn't.
  client_id=$(secret_value "$(secret_name STRAVA_CLIENT_ID)") || exit 1
  client_secret=$(secret_value "$(secret_name STRAVA_CLIENT_SECRET)") || exit 1
  form="client_id=$(urlencode "$client_id")&client_secret=$(urlencode "$client_secret")"
  for field in "$@"; do
    form+="&${field%%=*}=$(urlencode "${field#*=}")"
  done
  [[ $method == POST ]] || get=(-G)
  printf '%s' "$form" |
    curl -sS ${get[@]+"${get[@]}"} -X "$method" -w '\n%{http_code}' --data-binary @- \
      "$STRAVA_SUBSCRIPTIONS$path"
}

# The Strava app's subscription, if it has one: "ID CALLBACK_URL" (nothing if none).
strava_subscription() {
  local reply code
  reply=$(strava_subscriptions GET) || exit 1
  code=${reply##*$'\n'}
  [[ $code == 200 ]] || die "Strava didn't list the app's webhook subscriptions (HTTP $code)"
  printf '%s\n' "${reply%$'\n'*}" | tr -d "\\\\" | tr '{' '\n' |
    sed -n 's/.*"id": *\([0-9][0-9]*\).*"callback_url": *"\([^"]*\)".*/\1 \2/p' | sed -n 1p
}

# The webhook's address under the app's public address ($1), with its token ($2).
webhook_url() {
  echo "$1/api/v1/strava/webhook/$2"
}

# Whether a webhook address ($1) is this deployment's: it ends in its token ($2), whatever
# the host.
ours() {
  [[ -n $2 && $1 == */strava/webhook/"$2" ]]
}

# A webhook address with its token hidden, to show. One without a token shows as it is.
shown() {
  if [[ $1 == */strava/webhook/* ]]; then
    echo "${1%/strava/webhook/*}/strava/webhook/***"
  else
    echo "$1"
  fi
}

# Reads a secret value from the terminal without echoing it, or from stdin when piped.
read_secret() {
  local prompt=$1 value
  if [[ -t 0 ]]; then
    IFS= read -rsp "$prompt: " value
    echo >&2
  else
    IFS= read -r value || true
  fi
  printf '%s' "$value"
}

# Runs `python -m app.cli $2` in the one-off admin job ($ADMIN_JOB), with a password for the
# user $1 that it asks for (or reads from stdin). The password reaches the job only through a
# temporary secret named $3, deleted again when the script exits: never a command line, the
# job's settings or its logs. The CLI reads it from stdin, and the email is the job shell's
# $0, so $2 names it as "$0" (create-user "$0" --superuser). The job's settings are $4
# (--set-env-vars: ENVIRONMENT=production unless given).
password_job() {
  local email=$1 cli=$2 settings=${4:-ENVIRONMENT=production} password
  TEMP_SECRET=$3
  _admin_job_target

  password=$(read_secret "Password for $email (8 to 128 characters)")
  [[ ${#password} -ge 8 && ${#password} -le 128 ]] || die "the password must be 8 to 128 characters"

  trap _delete_temp_secret EXIT
  printf '%s' "$password" | put_secret "$TEMP_SECRET"
  unset password

  _run_admin_job "$(secrets_flag),NEW_USER_PASSWORD=$TEMP_SECRET:latest" "$settings" \
    --command=sh --args="-c,printenv NEW_USER_PASSWORD | python -m app.cli $cli,$email"
}

# Runs `python -m app.cli` with the arguments after $1 (joined with commas, as --args takes
# them, so none may hold one) in the one-off admin job ($ADMIN_JOB), with the settings $1
# (--set-env-vars), for a command that needs no password (signups.sh). Its output is in the
# job's logs.
cli_job() {
  local settings=$1
  shift
  _admin_job_target
  _run_admin_job "$(secrets_flag)" "$settings" \
    --command=python --args="-m,app.cli,$(IFS=,; echo "$*")"
}

# The deployed image and the database's connection name, for the admin job.
_admin_job_target() {
  JOB_IMAGE=$(gq run services describe "$SERVICE" --region="$REGION" \
    --format="value(spec.template.spec.containers[0].image)") ||
    die "no Cloud Run service $SERVICE: run deploy.sh first"
  JOB_CONNECTION=$(gq sql instances describe "$SQL" --format="value(connectionName)")
}

# Deploys the admin job with the secrets $1 and settings $2 and the command in the rest, then
# runs it and waits.
_run_admin_job() {
  local secrets=$1 settings=$2
  shift 2
  g run jobs deploy "$ADMIN_JOB" --region="$REGION" --image="$JOB_IMAGE" \
    --set-cloudsql-instances="$JOB_CONNECTION" --service-account="$SA" \
    --set-secrets="$secrets" --set-env-vars="$settings" "$@" \
    --max-retries=0 --task-timeout=5m
  g run jobs execute "$ADMIN_JOB" --region="$REGION" --wait
}

_delete_temp_secret() {
  g secrets delete "$TEMP_SECRET" --quiet >/dev/null 2>&1 || true
}
