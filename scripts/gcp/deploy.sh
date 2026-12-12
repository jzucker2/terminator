#!/usr/bin/env bash
# Deploys a release of terminator on what setup.sh made: runs its migrations (a Cloud Run
# job), then the API and web GUI (a Cloud Run service) and the worker (a Cloud Run worker
# pool), all from ghcr.io/jzucker2/terminator:<version>. Run it again for each upgrade.
#
#   scripts/gcp/deploy.sh --project my-project --region us-central1 --version 0.25.0
#
# Settings you add yourself (settings.sh) are kept: it only sets the ones it owns.
# Guide: https://jzucker2.github.io/terminator/deploy/google-cloud/

here=$(cd "$(dirname "$0")" && pwd)
# shellcheck source=scripts/gcp/lib.sh
. "$here/lib.sh"

usage() {
  cat <<EOF
Usage: $0 --project PROJECT --region REGION --version VERSION [options]

  --name NAME               prefix of every resource (default: terminator)
  --version VERSION         the release to run, e.g. 0.25.0
  --public-url URL          the address people use, if not the run.app one (a custom domain;
                            default: PUBLIC_URL= in local.env)
  --min-instances N         API instances kept running (default: as it is; 0 for a new
                            service, so it sleeps when idle. strava-webhook.sh sets 1)
  --max-instances N         API instances at most (default: MAX_INSTANCES= in local.env, else
                            as it is; 2 for a new service. 1 if Prometheus scrapes it; later
                            deploys keep it)
  --worker-cpu CPU          the worker's vCPUs (default: 1)
  --worker-memory SIZE      the worker's memory (default: 1Gi)
EOF
}

VERSION=""
PUBLIC_URL=""
MIN_INSTANCES=""
MAX_INSTANCES=""
WORKER_CPU="1"
WORKER_MEMORY="1Gi"
common_args "$@"
set -- ${ARGS[@]+"${ARGS[@]}"}
while [[ $# -gt 0 ]]; do
  case "$1" in
    --version) VERSION=${2:?}; shift 2 ;;
    --public-url) PUBLIC_URL=${2:?}; shift 2 ;;
    --min-instances) MIN_INSTANCES=${2:?}; shift 2 ;;
    --max-instances) MAX_INSTANCES=${2:?}; shift 2 ;;
    --worker-cpu) WORKER_CPU=${2:?}; shift 2 ;;
    --worker-memory) WORKER_MEMORY=${2:?}; shift 2 ;;
    *) die "unknown option $1 (see --help)" ;;
  esac
done
[[ $VERSION =~ ^[0-9]+\.[0-9]+\.[0-9]+$ ]] || die "--version must be a release, like 0.25.0"

IMAGE=$(image "$VERSION")
CONNECTION=$(gq sql instances describe "$SQL" --format="value(connectionName)") ||
  die "no Cloud SQL instance $SQL: run setup.sh first"
for setting in "${SECRET_SETTINGS[@]}"; do
  exists secrets describe "$(secret_name "$setting")" ||
    die "no secret $(secret_name "$setting"): run setup.sh first"
done
# Before 0.31.0, REDIS_URL named a mounted file for Memorystore's CA, which worker pools can't
# mount: setup.sh now puts the CA in the URL itself. (Read on its own line: secret_value stops
# the script only there, not inside a test.)
redis_url=$(secret_value "$(secret_name REDIS_URL)")
[[ $redis_url != *ssl_ca_certs=* ]] ||
  die "REDIS_URL still names the CA as a file: run setup.sh again first (it updates it)"
unset redis_url
NEW_SERVICE=""
exists run services describe "$SERVICE" --region="$REGION" || NEW_SERVICE=1
PUBLIC_URL=$(public_url)

# The settings this script owns, set on every deploy. Cloud Run's front end is the only way in,
# and connects from a link-local address: trust its X-Forwarded-For and -Proto.
ENV="ENVIRONMENT=production,SECURE_COOKIES=true,FORWARDED_ALLOW_IPS=169.254.0.0/16"
ENV+=",STRAVA_REDIRECT_URI=$PUBLIC_URL/api/v1/strava/callback"
# A run.app address is public from the start: sign-ups by invite, unless you change it later.
[[ -n $NEW_SERVICE ]] && ENV+=",SIGNUPS=invite"
# A secret changed since the API and worker last started (setup.sh's note): a new revision
# for both, which this makes anyway unless nothing else changed.
RESTART=""
if restart_pending; then
  RESTART=1
  ENV+=",$(restart_setting)"
fi
SECRETS=$(secrets_flag)
# Postgres through the Cloud SQL connector's unix socket; Redis over the VPC.
DATA=(--set-cloudsql-instances="$CONNECTION" --service-account="$SA")
# Left as it is unless given (strava-webhook.sh keeps one running).
MIN=()
[[ -z $MIN_INSTANCES ]] || MIN=(--min-instances="$MIN_INSTANCES")
# Likewise, so --max-instances 1 (one instance, for Prometheus) lasts; a new service gets 2.
# MAX_INSTANCES= in local.env is the default for --max-instances (set on every deploy).
if [[ -z $MAX_INSTANCES && -n $LOCAL_MAX_INSTANCES ]]; then
  MAX_INSTANCES=$LOCAL_MAX_INSTANCES
  echo "Using max instances $MAX_INSTANCES from $LOCAL_ENV." >&2
fi
MAX=()
if [[ -n $MAX_INSTANCES ]]; then
  MAX=(--max-instances="$MAX_INSTANCES")
elif ! exists run services describe "$SERVICE" --region="$REGION"; then
  MAX=(--max-instances=2)
fi
VPC=(--network=default --subnet=default --vpc-egress=private-ranges-only)

echo "== Migrations: job $MIGRATE_JOB ($VERSION)"
# Before the new version serves anything, as `migrate` does in the compose stack. Its settings
# are set whole each time: alembic needs only these.
g run jobs deploy "$MIGRATE_JOB" --region="$REGION" --image="$IMAGE" "${DATA[@]}" \
  --set-secrets="$SECRETS" --set-env-vars="$ENV" \
  --command=alembic --args=upgrade,head --max-retries=0 --task-timeout=15m
g run jobs execute "$MIGRATE_JOB" --region="$REGION" --wait

echo "== API and web GUI: service $SERVICE"
# --remove-secrets drops the CA file that services deployed before 0.31.0 mount (a no-op when
# there's none). Not on the worker pool: gcloud refuses any file path for one, and it never had
# the mount.
g run deploy "$SERVICE" --region="$REGION" --image="$IMAGE" "${DATA[@]}" "${VPC[@]}" \
  --update-secrets="$SECRETS" --remove-secrets="$OLD_REDIS_CA_PATH" --update-env-vars="$ENV" \
  --port=8847 --allow-unauthenticated --cpu=1 --memory=1Gi --cpu-boost \
  ${MIN[@]+"${MIN[@]}"} ${MAX[@]+"${MAX[@]}"} \
  --startup-probe=httpGet.path=/health/live,httpGet.port=8847,periodSeconds=5,failureThreshold=24

echo "== Worker: worker pool $WORKER"
g run worker-pools deploy "$WORKER" --region="$REGION" --image="$IMAGE" "${DATA[@]}" "${VPC[@]}" \
  --update-secrets="$SECRETS" --update-env-vars="$ENV" \
  --command=python --args="-m,app.worker" --instances=1 \
  --cpu="$WORKER_CPU" --memory="$WORKER_MEMORY"

# Both run with the latest secrets now.
[[ -z $RESTART ]] || restart_done

cat <<EOF

Deployed $VERSION: $PUBLIC_URL

The first time:
- In https://www.strava.com/settings/api, set "Authorization Callback Domain" to
  ${PUBLIC_URL#https://}
- Create your account: scripts/gcp/superuser.sh --project $PROJECT --region $REGION \\
    --name $NAME --email you@example.com
EOF
