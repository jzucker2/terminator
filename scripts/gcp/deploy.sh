#!/usr/bin/env bash
# Deploys a release of terminator on what setup.sh made: runs its migrations (a Cloud Run
# job), then the API and web GUI (a Cloud Run service) and the worker (a Cloud Run worker
# pool), all from ghcr.io/jzucker2/terminator:<version>. Run it again for each upgrade.
#
#   scripts/gcp/deploy.sh --project my-project --region us-central1 --version 0.25.0
#
# A development deployment runs a commit's image instead (master's, or a branch's: the Docker
# workflow pushes sha-<commit> for each), marked as such:
#
#   scripts/gcp/deploy.sh --env-file scripts/gcp/dev.env --tag sha-1a2b3c4 --environment development
#
# Settings you add yourself (settings.sh) are kept: it only sets the ones it owns.
# Guide: https://jzucker2.github.io/terminator/deploy/google-cloud/

here=$(cd "$(dirname "$0")" && pwd)
# shellcheck source=scripts/gcp/lib.sh
. "$here/lib.sh"

usage() {
  cat <<EOF
Usage: $0 --project PROJECT --region REGION (--version VERSION | --tag TAG) [options]

  --name NAME               prefix of every resource (default: terminator)
  --env-file FILE           defaults from FILE instead of scripts/gcp/local.env
  --version VERSION         the release to run, e.g. 0.25.0
  --tag sha-COMMIT          instead of --version: a commit's image, e.g. sha-1a2b3c4 (master's,
                            or a branch's once the Docker workflow has run on it), for a
                            development deployment: commits from 0.40.0 on (older images
                            don't know ENVIRONMENT=development)
  --environment ENV         production, or development: the app says it's a development server
                            on every page, and asks search engines not to index it (default:
                            ENVIRONMENT= in the env file, else production). Set every deploy
  --public-url URL          the address people use, if not the run.app one (a custom domain;
                            default: PUBLIC_URL= in local.env)
  --scaling auto|N          the API's instances: N, always (Cloud Run's manual scaling; 1 if
                            Prometheus scrapes it), or auto, between --min-instances and
                            --max-instances (default: SCALING= in local.env, else as it is;
                            auto for a new service). Later deploys keep it
  --min-instances N         with auto scaling: API instances kept running (default: as it is;
                            0 for a new service, so it sleeps when idle. strava-webhook.sh sets
                            1)
  --max-instances N         with auto scaling: API instances at most (default: as it is; 2 for
                            a new service)
  --worker-cpu CPU          the worker's vCPUs (default: 1)
  --worker-memory SIZE      the worker's memory (default: 1Gi)
EOF
}

VERSION=""
TAG=""
ENVIRONMENT=""
PUBLIC_URL=""
MIN_INSTANCES=""
MAX_INSTANCES=""
SCALING=""
WORKER_CPU="1"
WORKER_MEMORY="1Gi"
common_args "$@"
set -- ${ARGS[@]+"${ARGS[@]}"}
while [[ $# -gt 0 ]]; do
  case "$1" in
    --version) VERSION=${2:?}; shift 2 ;;
    --tag) TAG=${2:?}; shift 2 ;;
    --environment) ENVIRONMENT=${2:?}; shift 2 ;;
    --public-url) PUBLIC_URL=${2:?}; shift 2 ;;
    --min-instances) MIN_INSTANCES=${2:?}; shift 2 ;;
    --max-instances) MAX_INSTANCES=${2:?}; shift 2 ;;
    --scaling) SCALING=${2:?}; shift 2 ;;
    --worker-cpu) WORKER_CPU=${2:?}; shift 2 ;;
    --worker-memory) WORKER_MEMORY=${2:?}; shift 2 ;;
    *) die "unknown option $1 (see --help)" ;;
  esac
done
if [[ -n $TAG ]]; then
  [[ -z $VERSION ]] || die "--version or --tag, not both"
  # Only a commit's tag: it names one image for good, where latest moves (and a registry
  # proxying ghcr.io may keep an older latest for a while).
  [[ $TAG =~ ^sha-[0-9a-f]{7,40}$ ]] || die "--tag must be a commit's image, like sha-1a2b3c4"
else
  [[ $VERSION =~ ^[0-9]+\.[0-9]+\.[0-9]+$ ]] || die "--version must be a release, like 0.25.0"
fi
if [[ -z $ENVIRONMENT && -n $LOCAL_ENVIRONMENT ]]; then
  ENVIRONMENT=$LOCAL_ENVIRONMENT
  echo "Using environment $ENVIRONMENT from $LOCAL_ENV." >&2
fi
ENVIRONMENT=${ENVIRONMENT:-production}
valid_environment "$ENVIRONMENT" || die "--environment must be production or development"
# What's deployed, for the messages: the release, or the commit's tag.
RUNS=${TAG:-$VERSION}
[[ -z $TAG || $ENVIRONMENT == development ]] ||
  echo "warning: $TAG isn't a release, and this deploys it as production" \
    "(--environment development for a development deployment)" >&2
for count in "$MIN_INSTANCES" "$MAX_INSTANCES"; do
  [[ -z $count || $count =~ ^[0-9]+$ ]] || die "--min-instances and --max-instances are numbers"
done
if [[ -z $SCALING && -n $LOCAL_SCALING ]]; then
  SCALING=$LOCAL_SCALING
  echo "Using scaling $SCALING from $LOCAL_ENV." >&2
fi
[[ -z $SCALING ]] || valid_scaling "$SCALING" ||
  die "--scaling must be auto or a whole number, 1 or more"
# Cloud Run ignores (and gcloud refuses some of) the limits with a fixed number of instances.
[[ $SCALING == auto || -z $SCALING ]] || [[ -z $MIN_INSTANCES && -z $MAX_INSTANCES ]] ||
  die "--min-instances and --max-instances are for --scaling auto, not a fixed number"

IMAGE=$(image "$RUNS")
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
ENV="ENVIRONMENT=$ENVIRONMENT,SECURE_COOKIES=true,FORWARDED_ALLOW_IPS=169.254.0.0/16"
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
# The API's scaling, left as it is unless given; a new service autoscales from 0 to 2.
# --scaling N is Cloud Run's manual scaling (exactly N instances); auto is autoscaling, within
# the service's limits (--min and --max: for the service, not each revision). Revision-level
# limits (--min-instances, --max-instances), which deploys before 0.35.0 set, are cleared
# when new limits are given, so they can't cap the service's.
SCALE=()
[[ -z $SCALING ]] || SCALE+=(--scaling="$SCALING")
[[ -z $MIN_INSTANCES ]] || SCALE+=(--min="$MIN_INSTANCES" --min-instances=default)
[[ -z $MAX_INSTANCES ]] || SCALE+=(--max="$MAX_INSTANCES" --max-instances=default)
if [[ -n $NEW_SERVICE && -z $MAX_INSTANCES && ( -z $SCALING || $SCALING == auto ) ]]; then
  SCALE+=(--max=2)
fi
VPC=(--network=default --subnet=default --vpc-egress=private-ranges-only)

echo "== Migrations: job $MIGRATE_JOB ($RUNS)"
# Before the new version serves anything, as `migrate` does in the compose stack. Its settings
# are set whole each time: alembic needs only these.
g run jobs deploy "$MIGRATE_JOB" --region="$REGION" --image="$IMAGE" "${DATA[@]}" \
  --set-secrets="$SECRETS" --set-env-vars="$ENV" \
  --command=alembic --args=upgrade,head --max-retries=0 --task-timeout=15m
g run jobs execute "$MIGRATE_JOB" --region="$REGION" --wait

echo "== API and web GUI: service $SERVICE"
# --remove-secrets drops the CA file that services deployed before 0.31.0 mount (a no-op when
# there's none). Not on the worker pool: gcloud refuses any file path for one, and it never had
# the mount. The environment label is for seed.sh, which seeds only a development deployment.
g run deploy "$SERVICE" --region="$REGION" --image="$IMAGE" "${DATA[@]}" "${VPC[@]}" \
  --update-secrets="$SECRETS" --remove-secrets="$OLD_REDIS_CA_PATH" --update-env-vars="$ENV" \
  --update-labels="environment=$ENVIRONMENT" \
  --port=8847 --allow-unauthenticated --cpu=1 --memory=1Gi --cpu-boost \
  ${SCALE[@]+"${SCALE[@]}"} \
  --startup-probe=httpGet.path=/health/live,httpGet.port=8847,periodSeconds=5,failureThreshold=24

echo "== Worker: worker pool $WORKER"
g run worker-pools deploy "$WORKER" --region="$REGION" --image="$IMAGE" "${DATA[@]}" "${VPC[@]}" \
  --update-secrets="$SECRETS" --update-env-vars="$ENV" \
  --command=python --args="-m,app.worker" --instances=1 \
  --cpu="$WORKER_CPU" --memory="$WORKER_MEMORY"

# Both run with the latest secrets now.
[[ -z $RESTART ]] || restart_done

cat <<EOF

Deployed $RUNS ($ENVIRONMENT): $PUBLIC_URL

The first time:
- In https://www.strava.com/settings/api, set "Authorization Callback Domain" to
  ${PUBLIC_URL#https://}
- Create your account: scripts/gcp/superuser.sh --project $PROJECT --region $REGION \\
    --name $NAME$ENV_FILE_ARG --email you@example.com
EOF
if [[ $ENVIRONMENT == development ]]; then
  cat <<EOF

A development deployment: give it its own Strava API application (setup.sh's
--strava-client-id), never production's, whose callback domain and webhook it would take.
See "A development deployment" in docs/deploy/google-cloud.md.
EOF
fi
