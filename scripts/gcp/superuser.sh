#!/usr/bin/env bash
# Creates a superuser account on the deployed terminator (your first account), with
# `python -m app.cli create-user --superuser` in a one-off Cloud Run job.
#
#   scripts/gcp/superuser.sh --project my-project --region us-central1 --email you@example.com
#
# It asks for the password (or reads it from stdin). The password reaches the job through a
# temporary secret, deleted again when the job ends: never a command line, the job's settings
# or its logs. Other admin commands are in the GUI (Admin, Settings).
# Guide: https://jzucker2.github.io/terminator/deploy/google-cloud/

here=$(cd "$(dirname "$0")" && pwd)
# shellcheck source=scripts/gcp/lib.sh
. "$here/lib.sh"

usage() {
  cat <<EOF
Usage: $0 --project PROJECT --region REGION --email EMAIL [--name NAME]
EOF
}

EMAIL=""
common_args "$@"
set -- ${ARGS[@]+"${ARGS[@]}"}
while [[ $# -gt 0 ]]; do
  case "$1" in
    --email) EMAIL=${2:?}; shift 2 ;;
    *) die "unknown option $1 (see --help)" ;;
  esac
done
[[ $EMAIL =~ ^[^@[:space:],]+@[^@[:space:],]+$ ]] || die "--email needs an email address"

IMAGE=$(gq run services describe "$SERVICE" --region="$REGION" \
  --format="value(spec.template.spec.containers[0].image)") ||
  die "no Cloud Run service $SERVICE: run deploy.sh first"
CONNECTION=$(gq sql instances describe "$SQL" --format="value(connectionName)")

password=$(read_secret "Password for $EMAIL (8 to 128 characters)")
[[ ${#password} -ge 8 && ${#password} -le 128 ]] || die "the password must be 8 to 128 characters"

TEMP_SECRET="$NAME-new-user-password"
cleanup() {
  g secrets delete "$TEMP_SECRET" --quiet >/dev/null 2>&1 || true
}
trap cleanup EXIT
printf '%s' "$password" | put_secret "$TEMP_SECRET"
unset password

echo "== Creating $EMAIL (job $ADMIN_JOB)"
# The CLI reads the password from stdin when it's piped; the email is the script's $0.
g run jobs deploy "$ADMIN_JOB" --region="$REGION" --image="$IMAGE" \
  --set-cloudsql-instances="$CONNECTION" --service-account="$SA" \
  --set-secrets="$(secrets_flag),NEW_USER_PASSWORD=$TEMP_SECRET:latest" \
  --set-env-vars=ENVIRONMENT=production \
  --command=sh --args="-c,printenv NEW_USER_PASSWORD | python -m app.cli create-user \"\$0\" --superuser,$EMAIL" \
  --max-retries=0 --task-timeout=5m
g run jobs execute "$ADMIN_JOB" --region="$REGION" --wait

echo "Done: log in as $EMAIL."
