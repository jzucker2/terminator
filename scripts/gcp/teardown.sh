#!/usr/bin/env bash
# Deletes everything setup.sh and deploy.sh made: the Cloud Run service, worker pool and jobs,
# Memorystore, Cloud SQL (with its automatic backups), the secrets, the Artifact Registry
# repository and the service account. It leaves the project and its enabled APIs.
#
#   scripts/gcp/teardown.sh --project my-project --region us-central1
#
# It asks you to type the project ID first (or takes it as --confirm PROJECT, without a
# terminal). Export the database before, if you want to keep it
# (the guide says how), or pass --keep-database to leave Cloud SQL and the secrets its data
# needs (DATABASE_URL, and TOKEN_ENCRYPTION_KEY, without which its Strava tokens are unreadable).
# Guide: https://jzucker2.github.io/terminator/deploy/google-cloud/

here=$(cd "$(dirname "$0")" && pwd)
# shellcheck source=scripts/gcp/lib.sh
. "$here/lib.sh"

usage() {
  cat <<EOF
Usage: $0 --project PROJECT --region REGION [--name NAME] [--env-file FILE] [--keep-database] [--confirm PROJECT]
EOF
}

KEEP_DATABASE=""
answer=""
common_args "$@"
set -- ${ARGS[@]+"${ARGS[@]}"}
while [[ $# -gt 0 ]]; do
  case "$1" in
    --keep-database) KEEP_DATABASE=1; shift ;;
    --confirm) answer=${2:?}; shift 2 ;;
    *) die "unknown option $1 (see --help)" ;;
  esac
done

echo "This deletes terminator ($NAME) from project $PROJECT, region $REGION."
if [[ -z $KEEP_DATABASE ]]; then
  echo "That includes the database and its backups: every account and activity."
fi
if [[ -z $answer ]]; then
  [[ -t 0 ]] || die "run it in a terminal, or pass --confirm $PROJECT"
  read -rp "Type the project ID to go ahead: " answer
fi
[[ $answer == "$PROJECT" ]] || die "not confirmed; nothing deleted"

# Deletes a regional Cloud Run or Memorystore resource, if it's there:
# `delete_regional run services NAME`.
delete_regional() {
  local group=$1 kind=$2 name=$3
  if exists "$group" "$kind" describe "$name" --region="$REGION"; then
    g "$group" "$kind" delete "$name" --region="$REGION" --quiet
  fi
}
delete_secret() {
  if exists secrets describe "$1"; then
    g secrets delete "$1" --quiet
  fi
}

# The Strava app's subscription to this deployment's webhook (strava-webhook.sh): it would
# point at nothing, and Strava allows the app only one. A failure here is only a warning.
if exists secrets describe "$(secret_name STRAVA_WEBHOOK_VERIFY_TOKEN)" &&
  exists secrets describe "$(secret_name STRAVA_CLIENT_ID)" &&
  exists secrets describe "$(secret_name STRAVA_CLIENT_SECRET)"; then
  unsubscribed=""
  if token=$(webhook_token) && current=$(strava_subscription); then
    if [[ -z $current ]] || ! ours "${current#* }" "$token"; then
      unsubscribed=1
    else
      echo "== Unsubscribing the Strava app (${current%% *})"
      if reply=$(strava_subscriptions DELETE "/${current%% *}") &&
        [[ ${reply##*$'\n'} == 2* ]]; then
        unsubscribed=1
      fi
    fi
  fi
  if [[ -z $unsubscribed ]]; then
    echo "warning: couldn't check or remove the Strava app's webhook subscription; see" \
      "https://jzucker2.github.io/terminator/strava-webhook/" >&2
  fi
fi

delete_regional run worker-pools "$WORKER"
delete_regional run services "$SERVICE"
delete_regional run jobs "$MIGRATE_JOB"
delete_regional run jobs "$ADMIN_JOB"
delete_regional redis instances "$REDIS"
if [[ -z $KEEP_DATABASE ]] && exists sql instances describe "$SQL"; then
  g sql instances patch "$SQL" --no-deletion-protection --quiet
  g sql instances delete "$SQL" --quiet
fi
for setting in "${SECRET_SETTINGS[@]}"; do
  # A kept database needs its address, and the key its Strava tokens are encrypted with:
  # setup.sh would make a new one, and every stored token would be unreadable.
  if [[ -n $KEEP_DATABASE ]] &&
    [[ $setting == DATABASE_URL || $setting == TOKEN_ENCRYPTION_KEY ]]; then
    continue
  fi
  delete_secret "$(secret_name "$setting")"
done
delete_secret "$REDIS_CA_SECRET"
# The ones settings.sh --secret added (labelled), whatever they're for. Listed on a line of its
# own, so a failure stops the script (in a for loop's list it wouldn't).
added=$(gq secrets list --filter="labels.$SETTINGS_LABEL" --format="value(name.basename())") ||
  die "couldn't list the secrets settings.sh added"
for name in $added; do
  delete_secret "$name"
done
delete_secret "$NAME-new-user-password"  # superuser.sh's, if one was left
delete_secret "$NAME-set-password"  # set-password.sh's
delete_secret "$NAME-seed"  # seed.sh's
delete_secret "$RESTART_MARKER"
if exists artifacts repositories describe "$REPO" --location="$REGION"; then
  g artifacts repositories delete "$REPO" --location="$REGION" --quiet
fi
if exists iam service-accounts describe "$SA"; then
  g projects remove-iam-policy-binding "$PROJECT" --member="serviceAccount:$SA" \
    --role=roles/cloudsql.client --condition=None --quiet >/dev/null || true
  g iam service-accounts delete "$SA" --quiet
fi
echo "Done."
