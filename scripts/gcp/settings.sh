#!/usr/bin/env bash
# Sets or removes settings (environment variables) on the deployed API and worker together,
# such as SIGNUPS, LOG_LEVEL or the weather and air quality settings. deploy.sh keeps them.
#
#   scripts/gcp/settings.sh --project my-project --region us-central1 SIGNUPS=closed
#   scripts/gcp/settings.sh --project my-project --region us-central1 --remove LOG_LEVEL
#
# Not for secrets (an API key): those go in Secret Manager (see the guide).
# The settings: https://jzucker2.github.io/terminator/reference/settings/
# Guide: https://jzucker2.github.io/terminator/deploy/google-cloud/

here=$(cd "$(dirname "$0")" && pwd)
# shellcheck source=scripts/gcp/lib.sh
. "$here/lib.sh"

usage() {
  cat <<EOF
Usage: $0 --project PROJECT --region REGION [--name NAME] KEY=VALUE ... [--remove KEY ...]
EOF
}

common_args "$@"
set -- ${ARGS[@]+"${ARGS[@]}"}
SET=()
REMOVE=()
OWNED=" ENVIRONMENT SECURE_COOKIES FORWARDED_ALLOW_IPS STRAVA_REDIRECT_URI SECRETS_UPDATED_AT "
OWNED+="STRAVA_WEBHOOK_ENABLED STRAVA_WEBHOOK_SUBSCRIPTION_ID "
OWNED+="${SECRET_SETTINGS[*]} "
while [[ $# -gt 0 ]]; do
  case "$1" in
    --remove) REMOVE+=("${2:?}"); shift 2 ;;
    [A-Z]*=*) SET+=("$1"); shift ;;
    *) die "expected KEY=VALUE or --remove KEY, not $1" ;;
  esac
done
[[ ${#SET[@]} -gt 0 || ${#REMOVE[@]} -gt 0 ]] || die "nothing to change (see --help)"
for item in ${SET[@]+"${SET[@]}"} ${REMOVE[@]+"${REMOVE[@]}"}; do
  [[ $OWNED != *" ${item%%=*} "* ]] || die "${item%%=*} is set by deploy.sh, setup.sh or strava-webhook.sh"
done

flags=()
# gcloud splits lists on commas; ^|^ makes it split on | instead, so values can hold commas.
if [[ ${#SET[@]} -gt 0 ]]; then
  joined=$(printf '|%s' "${SET[@]}")
  flags+=("--update-env-vars=^|^${joined#|}")
fi
if [[ ${#REMOVE[@]} -gt 0 ]]; then
  joined=$(printf ',%s' "${REMOVE[@]}")
  flags+=("--remove-env-vars=${joined#,}")
fi
g run services update "$SERVICE" --region="$REGION" "${flags[@]}"
g run worker-pools update "$WORKER" --region="$REGION" "${flags[@]}"
