#!/usr/bin/env bash
# Makes a new account full of made-up activities, gear, measurements and daily totals on a
# development deployment, with `python -m app.cli seed` in a one-off Cloud Run job, so there's
# something to look at without linking Strava. It refuses a production deployment (and so does
# the command itself), and an email already registered.
#
#   scripts/gcp/seed.sh --env-file scripts/gcp/dev.env --email demo@example.com [--days 90]
#
# It asks for the new account's password (or reads it from stdin). The password reaches the
# job through a temporary secret, deleted again when the job ends: never a command line, the
# job's settings or its logs. Remove the account again with "Delete account" in its Settings.
# Guide: https://jzucker2.github.io/terminator/deploy/google-cloud/#made-up-data

here=$(cd "$(dirname "$0")" && pwd)
# shellcheck source=scripts/gcp/lib.sh
. "$here/lib.sh"

usage() {
  cat <<EOF
Usage: $0 --project PROJECT --region REGION --email EMAIL [--days N] [--name NAME]
          [--env-file FILE]

  --email EMAIL   The new account's email (refused if it's registered already)
  --days N        How many days of made-up data, up to today (default 90, at most 730)
EOF
}

EMAIL=""
DAYS=90
common_args "$@"
set -- ${ARGS[@]+"${ARGS[@]}"}
while [[ $# -gt 0 ]]; do
  case "$1" in
    --email) EMAIL=${2:?}; shift 2 ;;
    --days) DAYS=${2:?}; shift 2 ;;
    *) die "unknown option $1 (see --help)" ;;
  esac
done
[[ $EMAIL =~ ^[^@[:space:],]+@[^@[:space:],]+$ ]] || die "--email needs an email address"
[[ $DAYS =~ ^[1-9][0-9]{0,2}$ && $DAYS -le 730 ]] || die "--days must be 1 to 730"

# On its own line, so a failure to read it stops the script.
environment=$(deployed_environment)
[[ $environment == development ]] ||
  die "$SERVICE is ${environment:-not labelled development (deploy.sh labels it from 0.42.0 on)}:" \
    "made-up data is only for a development deployment"

# The deployment's time zone, so "today" and the times of day are its own, as the GUI shows them.
timezone=$(service_setting TIMEZONE)
[[ -z $timezone || $timezone =~ ^[A-Za-z0-9_+/-]+$ ]] ||
  die "$SERVICE's TIMEZONE ($timezone) isn't a time zone name"
settings="ENVIRONMENT=development"
[[ -z $timezone ]] || settings+=",TIMEZONE=$timezone"

echo "== Making $EMAIL with $DAYS days of made-up data (job $ADMIN_JOB)"
# shellcheck disable=SC2016 # "$0" is for the job's shell: the email
password_job "$EMAIL" 'seed "$0" --days '"$DAYS" "$NAME-seed" "$settings"

echo "Done: log in as $EMAIL. Delete the account in its Settings when you're done with it."
