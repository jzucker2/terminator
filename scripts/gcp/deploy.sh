#!/usr/bin/env bash
# Deploys a release of terminator on what setup.sh made: runs its migrations (a Cloud Run
# job), then the API and web GUI (a Cloud Run service) and the worker (a Cloud Run worker
# pool), all from ghcr.io/jzucker2/terminator:<version>. Run it again for each upgrade.
#
#   scripts/gcp/deploy.sh --project my-project --region us-central1 --version 0.24.0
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
  --version VERSION         the release to run, e.g. 0.24.0
  --public-url URL          the address people use, if not the run.app one (a custom domain)
  --min-instances N         API instances kept running (default: 0, so it sleeps when idle;
                            1 if you use the Strava webhook, which must answer in 2 seconds)
  --max-instances N         API instances at most (default: 2)
  --worker-cpu CPU          the worker's vCPUs (default: 1)
  --worker-memory SIZE      the worker's memory (default: 1Gi)
EOF
}

VERSION=""
PUBLIC_URL=""
MIN_INSTANCES="0"
MAX_INSTANCES="2"
WORKER_CPU="1"
WORKER_MEMORY="1Gi"
common_args "$@"
set -- ${ARGS[@]+"${ARGS[@]}"}
while [[ $# -gt 0 ]]; do
  case "$1" in
    --version) VERSION=${2:?}; shift 2 ;;
    --public-url) PUBLIC_URL=${2%/}; shift 2 ;;
    --min-instances) MIN_INSTANCES=${2:?}; shift 2 ;;
    --max-instances) MAX_INSTANCES=${2:?}; shift 2 ;;
    --worker-cpu) WORKER_CPU=${2:?}; shift 2 ;;
    --worker-memory) WORKER_MEMORY=${2:?}; shift 2 ;;
    *) die "unknown option $1 (see --help)" ;;
  esac
done
[[ $VERSION =~ ^[0-9]+\.[0-9]+\.[0-9]+$ ]] || die "--version must be a release, like 0.24.0"

IMAGE=$(image "$VERSION")
CONNECTION=$(gq sql instances describe "$SQL" --format="value(connectionName)") ||
  die "no Cloud SQL instance $SQL: run setup.sh first"
NEW_SERVICE=""
exists run services describe "$SERVICE" --region="$REGION" || NEW_SERVICE=1
if [[ -z $PUBLIC_URL ]]; then
  # Cloud Run's address for the service: https://<service>-<project number>.<region>.run.app
  number=$(gq projects describe "$PROJECT" --format="value(projectNumber)")
  PUBLIC_URL="https://$SERVICE-$number.$REGION.run.app"
fi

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
VPC=(--network=default --subnet=default --vpc-egress=private-ranges-only)

echo "== Migrations: job $MIGRATE_JOB ($VERSION)"
# Before the new version serves anything, as `migrate` does in the compose stack. Its settings
# are set whole each time: alembic needs only these.
g run jobs deploy "$MIGRATE_JOB" --region="$REGION" --image="$IMAGE" "${DATA[@]}" \
  --set-secrets="$SECRETS" --set-env-vars="$ENV" \
  --command=alembic --args=upgrade,head --max-retries=0 --task-timeout=15m
g run jobs execute "$MIGRATE_JOB" --region="$REGION" --wait

echo "== API and web GUI: service $SERVICE"
g run deploy "$SERVICE" --region="$REGION" --image="$IMAGE" "${DATA[@]}" "${VPC[@]}" \
  --update-secrets="$SECRETS" --update-env-vars="$ENV" \
  --port=8847 --allow-unauthenticated --cpu=1 --memory=1Gi --cpu-boost \
  --min-instances="$MIN_INSTANCES" --max-instances="$MAX_INSTANCES" \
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
