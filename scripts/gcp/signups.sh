#!/usr/bin/env bash
# Chooses who may sign up on the deployed terminator, as Admin › Sign-ups does, with
# `python -m app.cli signups` in a one-off Cloud Run job: open (anyone who can reach it),
# invite (with a code from Admin), closed (superusers add accounts), or setting (back to the
# service's SIGNUPS setting, invite from the first deploy). It applies at once, with no
# restart or deploy, and stays chosen through deploys. Without a mode, it only shows it.
#
#   scripts/gcp/signups.sh --project my-project --region us-central1 open
#
# Guide: https://jzucker2.github.io/terminator/accounts/#turning-sign-ups-on-or-off

here=$(cd "$(dirname "$0")" && pwd)
# shellcheck source=scripts/gcp/lib.sh
. "$here/lib.sh"

usage() {
  cat <<EOF
Usage: $0 --project PROJECT --region REGION [open|invite|closed|setting] [--name NAME]
          [--env-file FILE]

  open      Anyone who can reach the site can make an account (there's no email check)
  invite    Only with a one-time code or link from Admin › Invites
  closed    No one; superusers add accounts (superuser.sh, or the create-user command)
  setting   Back to the service's SIGNUPS setting (settings.sh changes that)
  (none)    Only show who may sign up now; the answer is in the job's logs
EOF
}

MODE=""
common_args "$@"
set -- ${ARGS[@]+"${ARGS[@]}"}
while [[ $# -gt 0 ]]; do
  case "$1" in
    open | invite | closed | setting)
      [[ -z $MODE ]] || die "give one mode, not $MODE and $1"
      MODE=$1
      shift
      ;;
    *) die "unknown option $1 (see --help)" ;;
  esac
done

# The job gets the service's own SIGNUPS and ENVIRONMENT, so what it says about the setting is
# the service's. On their own lines, so a failure to read the service stops the script.
setting=$(service_setting SIGNUPS)
[[ -z $setting || $setting =~ ^(open|invite|closed)$ ]] ||
  die "$SERVICE's SIGNUPS ($setting) isn't open, invite or closed"
environment=$(deployed_environment)
settings="ENVIRONMENT=${environment:-production}"
[[ -z $setting ]] || settings+=",SIGNUPS=$setting"

if [[ -n $MODE ]]; then
  echo "== Sign-ups: $MODE (job $ADMIN_JOB)"
  cli_job "$settings" signups "$MODE"
else
  echo "== Who may sign up (job $ADMIN_JOB)"
  cli_job "$settings" signups
fi

echo "Done: the job's logs say who may sign up now (Admin › Sign-ups shows it too)."
