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
Usage: $0 --project PROJECT --region REGION --email EMAIL [--name NAME] [--env-file FILE]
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

echo "== Creating $EMAIL (job $ADMIN_JOB)"
# shellcheck disable=SC2016 # "$0" is for the job's shell: the email
password_job "$EMAIL" 'create-user "$0" --superuser' "$NAME-new-user-password"

echo "Done: log in as $EMAIL."
