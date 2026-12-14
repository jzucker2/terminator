#!/usr/bin/env bash
# Gives a user of the deployed terminator a new password (there's no emailed reset), with
# `python -m app.cli set-password` in a one-off Cloud Run job. It ends all their logins,
# phone app devices included; their API keys keep working.
#
#   scripts/gcp/set-password.sh --project my-project --region us-central1 --email ada@example.com
#
# It asks for the password (or reads it from stdin). The password reaches the job through a
# temporary secret, deleted again when the job ends: never a command line, the job's settings
# or its logs.
# Guide: https://jzucker2.github.io/terminator/admin/#forgotten-passwords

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

echo "== Setting a new password for $EMAIL (job $ADMIN_JOB)"
# shellcheck disable=SC2016 # "$0" is for the job's shell: the email
password_job "$EMAIL" 'set-password "$0"' "$NAME-set-password"

echo "Done: tell $EMAIL their new password some private way. Their logins have ended."
