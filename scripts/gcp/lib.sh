# shellcheck shell=bash
# shellcheck disable=SC2034 # it sets names for the scripts that source it
# Shared by the scripts in scripts/gcp/ (sourced, not run). Guide:
# https://jzucker2.github.io/terminator/deploy/google-cloud/
#
# Bash 3.2 or later (macOS's own bash works): no ${x,,}, no associative arrays, and empty
# arrays expanded as ${a[@]+"${a[@]}"} (set -u).
#
# Every script takes --project, --region and --name (default terminator, the prefix of every
# resource it makes). They never change gcloud's own configuration, and never put a secret on
# a command line (where it would show in `ps` and gcloud's logs): secrets go on stdin.

set -euo pipefail

PROJECT=""
REGION=""
NAME="terminator"
# The rest of the arguments, for the script to read (common_args fills it).
ARGS=()

die() {
  echo "error: $*" >&2
  exit 1
}

# Reads --project, --region, --name and --help; anything else is left in ARGS.
common_args() {
  while [[ $# -gt 0 ]]; do
    case "$1" in
      --project) PROJECT=${2:?--project needs a value}; shift 2 ;;
      --region) REGION=${2:?--region needs a value}; shift 2 ;;
      --name) NAME=${2:?--name needs a value}; shift 2 ;;
      -h | --help) usage; exit 0 ;;
      *) ARGS+=("$1"); shift ;;
    esac
  done
  [[ -n $PROJECT ]] || die "--project is required (usage: $0 --help)"
  [[ -n $REGION ]] || die "--region is required (usage: $0 --help)"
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
  # Settings kept in Secret Manager, each in a secret named after it (the Redis CA is mounted
  # as a file instead). STRAVA_CLIENT_ID isn't secret, but there every job and service gets
  # it the same way.
  SECRET_SETTINGS=(SECRET_KEY TOKEN_ENCRYPTION_KEY STRAVA_CLIENT_ID STRAVA_CLIENT_SECRET
    DATABASE_URL REDIS_URL)
  REDIS_CA_SECRET="$NAME-redis-ca"
  REDIS_CA_PATH="/secrets/redis-ca/ca.pem"
  # A secret that exists while the API and worker still run with an older version of one of
  # the app's secrets (see restart_pending).
  RESTART_MARKER="$NAME-restart-pending"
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

# Whether a describe succeeds: `exists sql instances describe NAME`.
exists() {
  gcloud --project "$PROJECT" --quiet "$@" --format="value(name)" </dev/null >/dev/null 2>&1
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
  g secrets add-iam-policy-binding "$name" --member="serviceAccount:$SA" \
    --role=roles/secretmanager.secretAccessor --condition=None >/dev/null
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

# Whether a restart is pending. Only "not found" counts as no: any other error stops the
# script, rather than skip a restart that's needed.
restart_pending() {
  local out
  out=$(gcloud --project "$PROJECT" --quiet secrets describe "$RESTART_MARKER" \
    --format="value(name)" </dev/null 2>&1) && return 0
  [[ $out == *NOT_FOUND* || $out == *"not found"* ]] && return 1
  die "couldn't check for $RESTART_MARKER: $out"
}

restart_done() {
  g secrets delete "$RESTART_MARKER" --quiet >/dev/null
}

# The setting that makes a new revision (one the app ignores; not --revision-suffix, which
# would stay in the template and make the next deploy reuse the revision's name).
restart_setting() {
  echo "SECRETS_UPDATED_AT=$(date -u +%Y-%m-%dT%H:%M:%SZ)"
}

# --set-secrets for the app: each secret setting, and the Redis CA as a file.
secrets_flag() {
  local flag="" setting
  for setting in "${SECRET_SETTINGS[@]}"; do
    flag+="$setting=$(secret_name "$setting"):latest,"
  done
  echo "$flag$REDIS_CA_PATH=$REDIS_CA_SECRET:latest"
}

# The image, pulled through the Artifact Registry repository that mirrors ghcr.io.
image() {
  echo "$REGION-docker.pkg.dev/$PROJECT/$REPO/jzucker2/terminator:$1"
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
