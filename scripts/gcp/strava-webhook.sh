#!/usr/bin/env bash
# Turns the Strava webhook (push updates from Strava) on or off for the deployed terminator:
# keeps one API instance running (Strava wants an answer within 2 seconds, faster than one
# can start), turns the webhook on in the API and worker, subscribes the Strava app to it, and
# keeps the subscription's id so events for any other are refused. --off undoes it.
#
#   scripts/gcp/strava-webhook.sh --project my-project --region us-central1
#   scripts/gcp/strava-webhook.sh --project my-project --region us-central1 --off
#
# The webhook's address ends in a secret token (setup.sh made it), so only Strava can send it
# events; nothing this prints shows it. Safe to run again.
# Guide: https://jzucker2.github.io/terminator/deploy/google-cloud/

here=$(cd "$(dirname "$0")" && pwd)
# shellcheck source=scripts/gcp/lib.sh
. "$here/lib.sh"

usage() {
  cat <<EOF
Usage: $0 --project PROJECT --region REGION [options]

  --name NAME        prefix of every resource (default: terminator)
  --env-file FILE    defaults from FILE instead of scripts/gcp/local.env
  --public-url URL   the address people use, if not the run.app one (as given to
                     deploy.sh; default: PUBLIC_URL= in local.env)
  --off              unsubscribe, and turn the webhook off (with auto scaling, the API then
                     sleeps when idle again only after: deploy.sh ... --min-instances 0)
EOF
}

PUBLIC_URL=""
OFF=""
common_args "$@"
set -- ${ARGS[@]+"${ARGS[@]}"}
while [[ $# -gt 0 ]]; do
  case "$1" in
    --public-url) PUBLIC_URL=${2:?}; shift 2 ;;
    --off) OFF=1; shift ;;
    *) die "unknown option $1 (see --help)" ;;
  esac
done
command -v curl >/dev/null || die "curl is needed"
exists secrets describe "$(secret_name STRAVA_WEBHOOK_VERIFY_TOKEN)" ||
  die "no webhook token yet: run setup.sh, then deploy.sh"

# Strava's answers to a subscription request: the body, a newline, the HTTP status.
status_of() { echo "${1##*$'\n'}"; }
body_of() { echo "${1%$'\n'*}"; }

# Updates the API and worker with the same settings (those that exist, for --off); the API
# gets SERVICE_ONLY's flags too.
SERVICE_ONLY=()
update_both() {
  if exists run services describe "$SERVICE" --region="$REGION"; then
    g run services update "$SERVICE" --region="$REGION" "$@" ${SERVICE_ONLY[@]+"${SERVICE_ONLY[@]}"}
  fi
  if exists run worker-pools describe "$WORKER" --region="$REGION"; then
    g run worker-pools update "$WORKER" --region="$REGION" "$@"
  fi
}

# Each on its own line: a failure stops the script (inside another's arguments it wouldn't).
token=$(webhook_token)
# The address, checked before anything is asked of Strava; not when turning it off, which needs
# none, so a bad --public-url (or local.env's) can't stop that.
if [[ -z $OFF ]]; then
  url=$(public_url)
  WEBHOOK=$(webhook_url "$url" "$token")
fi
current=$(strava_subscription)
current_id=${current%% *}
current_url=${current#* }

# Deletes the Strava app's subscription (this deployment's).
unsubscribe() {
  echo "== Unsubscribing the Strava app ($current_id: $(shown "$current_url"))"
  reply=$(strava_subscriptions DELETE "/$current_id")
  [[ $(status_of "$reply") == 2* ]] ||
    die "Strava didn't delete subscription $current_id (HTTP $(status_of "$reply"))"
  current=""
}

if [[ -n $OFF ]]; then
  if [[ -n $current ]] && ours "$current_url" "$token"; then
    unsubscribe
  elif [[ -n $current ]]; then
    echo "The Strava app's subscription ($current_id) is another deployment's; left alone."
  fi
  echo "== Turning the webhook off in $SERVICE and $WORKER"
  update_both --remove-env-vars=STRAVA_WEBHOOK_ENABLED,STRAVA_WEBHOOK_SUBSCRIPTION_ID
  cat <<EOF

The webhook is off. With auto scaling, to let the API sleep when idle again (cheaper):

  scripts/gcp/deploy.sh --project $PROJECT --region $REGION --name $NAME \\
    --version <the release it runs> --min-instances 0
EOF
  exit 0
fi

if [[ -n $current ]] && ! ours "$current_url" "$token"; then
  die "the Strava app already has a webhook subscription ($current_id, for $(shown "$current_url")),
and Strava allows one. Remove it where it was made (python -m app.strava_webhook_cli delete
$current_id, or that deployment's strava-webhook.sh --off), then run this again. If it's this
deployment's from before its token changed, see the guide's \"The Strava webhook\"."
fi

exists run services describe "$SERVICE" --region="$REGION" ||
  die "no Cloud Run service $SERVICE: run deploy.sh first"

# One API instance kept running, so Strava's events never wait for a cold start: the service's
# minimum (--min), unless it has a fixed number of instances (deploy.sh --scaling N), which
# already run all the time (gcloud is to refuse a minimum then).
annotations=$(gq run services describe "$SERVICE" --region="$REGION" \
  --format="value(metadata.annotations)") || die "couldn't read $SERVICE's scaling"
if [[ ";$annotations;" == *";run.googleapis.com/scalingMode=manual;"* ]]; then
  SERVICE_ONLY=()
  kept="its fixed number of API instances runs already"
else
  SERVICE_ONLY=(--min=1)
  kept="one API instance kept running"
fi
# On before subscribing: Strava checks the address while it subscribes.
echo "== Turning the webhook on in $SERVICE and $WORKER ($kept)"
update_both --update-env-vars=STRAVA_WEBHOOK_ENABLED=true
SERVICE_ONLY=()

if [[ -n $current && $current_url != "$WEBHOOK" ]]; then
  unsubscribe  # ours, for another address (--public-url changed)
fi
if [[ -n $current ]]; then
  echo "== The Strava app is already subscribed ($current_id: $(shown "$WEBHOOK"))"
  id=$current_id
else
  echo "== Subscribing the Strava app to $(shown "$WEBHOOK")"
  reply=$(strava_subscriptions POST "" "callback_url=$WEBHOOK" "verify_token=$token")
  if [[ $(status_of "$reply") != 2* ]]; then
    # Strava's message, without the token (JSON may escape the slashes around it), hidden
    # before it's shortened: a cut inside the token would leave a part that doesn't match.
    message=$(body_of "$reply" | tr -d '\n' | tr -d "\\\\")
    message=${message//"$token"/***}
    die "Strava refused the subscription (HTTP $(status_of "$reply")): ${message:0:300}"
  fi
  id=$(body_of "$reply" | tr -d ' \n' | sed -n 's/.*"id":\([0-9][0-9]*\).*/\1/p')
  [[ -n $id ]] || die "Strava didn't say the subscription's id"
fi

echo "== Refusing events for any other subscription"
update_both --update-env-vars="STRAVA_WEBHOOK_SUBSCRIPTION_ID=$id"
echo
echo "The Strava webhook is on (subscription $id)."
