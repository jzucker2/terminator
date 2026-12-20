#!/usr/bin/env bash
# Sets or removes settings (environment variables) on the deployed API and worker together,
# such as LOG_LEVEL, TIMEZONE or the weather and air quality settings. deploy.sh keeps them.
# (Who may sign up is quicker with signups.sh, or Admin › Sign-ups: no restart.)
#
#   scripts/gcp/settings.sh --project my-project --region us-central1 LOG_LEVEL=debug
#   scripts/gcp/settings.sh --project my-project --region us-central1 --remove LOG_LEVEL
#
# A setting that's a secret (an API key) goes in Secret Manager instead, with --secret KEY: it
# asks for the value (hidden), or reads it from stdin, never from the command line. The secret
# is named after the setting (AIRNOW_API_KEY -> terminator-airnow-api-key) and labelled, so
# teardown.sh deletes it too; --remove-secret KEY takes it off both and deletes it.
#
#   scripts/gcp/settings.sh --project my-project --region us-central1 --secret AIRNOW_API_KEY
# The settings: https://jzucker2.github.io/terminator/reference/settings/
# Guide: https://jzucker2.github.io/terminator/deploy/google-cloud/

here=$(cd "$(dirname "$0")" && pwd)
# shellcheck source=scripts/gcp/lib.sh
. "$here/lib.sh"

usage() {
  cat <<EOF
Usage: $0 --project PROJECT --region REGION [--name NAME] [--env-file FILE] [KEY=VALUE ...] [options]

  KEY=VALUE            set a setting (on the API and worker together)
  --remove KEY         remove a setting
  --secret KEY         set a secret setting: asks for its value (hidden), or reads a line of
                       stdin for each, and keeps it in Secret Manager
  --remove-secret KEY  remove a secret setting, and delete its secret
EOF
}

common_args "$@"
set -- ${ARGS[@]+"${ARGS[@]}"}
SET=()
REMOVE=()
SECRETS=()
REMOVE_SECRETS=()
OWNED=" ENVIRONMENT SECURE_COOKIES FORWARDED_ALLOW_IPS STRAVA_REDIRECT_URI SECRETS_UPDATED_AT "
OWNED+="STRAVA_WEBHOOK_ENABLED STRAVA_WEBHOOK_SUBSCRIPTION_ID "
OWNED+="${SECRET_SETTINGS[*]} "
while [[ $# -gt 0 ]]; do
  case "$1" in
    --remove) REMOVE+=("${2:?}"); shift 2 ;;
    --secret) SECRETS+=("${2:?}"); shift 2 ;;
    --remove-secret) REMOVE_SECRETS+=("${2:?}"); shift 2 ;;
    [A-Z]*=*) SET+=("$1"); shift ;;
    *) die "expected KEY=VALUE, --remove KEY, --secret KEY or --remove-secret KEY, not $1" ;;
  esac
done
[[ ${#SET[@]} -gt 0 || ${#REMOVE[@]} -gt 0 || ${#SECRETS[@]} -gt 0 ||
  ${#REMOVE_SECRETS[@]} -gt 0 ]] || die "nothing to change (see --help)"
for item in ${SET[@]+"${SET[@]}"} ${REMOVE[@]+"${REMOVE[@]}"} ${SECRETS[@]+"${SECRETS[@]}"} \
  ${REMOVE_SECRETS[@]+"${REMOVE_SECRETS[@]}"}; do
  [[ $OWNED != *" ${item%%=*} "* ]] || die "${item%%=*} is set by deploy.sh, setup.sh or strava-webhook.sh"
done
for key in ${SECRETS[@]+"${SECRETS[@]}"} ${REMOVE_SECRETS[@]+"${REMOVE_SECRETS[@]}"}; do
  [[ $key =~ ^[A-Z][A-Z0-9_]*$ ]] || die "$key isn't a setting's name (like AIRNOW_API_KEY)"
  # The scripts' own secrets share the naming: never one of those.
  case $(secret_name "$key") in
    "$RESTART_MARKER" | "$REDIS_CA_SECRET" | "$NAME-new-user-password")
      die "$key would be one of the scripts' own secrets" ;;
  esac
done

# Secrets first, so the API and worker find them: each read, then stored only if it changed.
# The API and worker read secrets when they start, so a changed one means a new revision of
# both (note_restart, as setup.sh does: a run that fails before both have one leaves the note
# for the next run, or deploy.sh).
for key in ${SECRETS[@]+"${SECRETS[@]}"}; do
  value=$(read_secret "$key")
  [[ -n $value ]] || die "no value given for $key"
  name=$(secret_name "$key")
  if secret_differs "$name" "$value"; then
    note_restart
    printf '%s' "$value" | put_secret "$name"
  else
    grant_secret "$name"  # granted every time, as setup.sh does (a recreated service account)
  fi
  unset value
  # Labelled every time, so one made by hand before (the guide's old steps) is deleted by
  # teardown.sh too.
  g secrets update "$name" --update-labels="$SETTINGS_LABEL" >/dev/null
done
RESTART=""
if restart_pending; then
  RESTART=1
  SET+=("$(restart_setting)")
fi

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
if [[ ${#SECRETS[@]} -gt 0 ]]; then
  joined=""
  for key in "${SECRETS[@]}"; do
    joined+=",$key=$(secret_name "$key"):latest"
  done
  flags+=("--update-secrets=${joined#,}")
fi
if [[ ${#REMOVE_SECRETS[@]} -gt 0 ]]; then
  joined=$(printf ',%s' "${REMOVE_SECRETS[@]}")
  flags+=("--remove-secrets=${joined#,}")
fi
g run services update "$SERVICE" --region="$REGION" "${flags[@]}"
g run worker-pools update "$WORKER" --region="$REGION" "${flags[@]}"
# Both run with the latest secrets now.
[[ -z $RESTART ]] || restart_done
# Deleted only once neither uses them.
for key in ${REMOVE_SECRETS[@]+"${REMOVE_SECRETS[@]}"}; do
  name=$(secret_name "$key")
  if exists secrets describe "$name"; then
    g secrets delete "$name" --quiet
  fi
done
