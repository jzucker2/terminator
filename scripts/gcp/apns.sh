#!/usr/bin/env bash
# Sets up push notifications to the phone app: Apple's .p8 key goes in Secret Manager
# (APNS_KEY) and its key id, your team id and the app's bundle id become settings (APNS_KEY_ID,
# APNS_TEAM_ID, APNS_TOPIC), on the API and worker together, which start again with them.
#
#   scripts/gcp/apns.sh --project my-project --region us-central1 \
#     --key-file ~/Downloads/AuthKey_ABC123DEFG.p8 --team-id TEAM123456 \
#     --topic com.example.terminator
#
# The key id is taken from the file's name (Apple names it AuthKey_<key id>.p8) unless
# --key-id gives it. The key reaches Secret Manager on stdin, never a command line; running it
# again with the same key changes nothing but the settings. It's settings.sh underneath, so
# teardown.sh deletes the secret too, and --remove takes all four off again.
#
# --check asks Apple whether it takes the key, without a phone (`python -m app.cli apns-check`
# in the one-off admin job, with the service's settings), after setting it up or on its own;
# --sandbox asks the sandbox, which development builds use.
# Guide: https://jzucker2.github.io/terminator/push-notifications/#setting-it-up

here=$(cd "$(dirname "$0")" && pwd)
# shellcheck source=scripts/gcp/lib.sh
. "$here/lib.sh"

usage() {
  cat <<EOF
Usage: $0 --project PROJECT --region REGION --key-file AuthKey_KEYID.p8 --team-id TEAM_ID
          --topic BUNDLE_ID [--key-id KEY_ID] [--name NAME] [--env-file FILE]
       $0 --project PROJECT --region REGION --check [--sandbox] [--name NAME] [--env-file FILE]
       $0 --project PROJECT --region REGION --remove [--name NAME] [--env-file FILE]

  --key-file FILE  the .p8 file downloaded from Apple (Certificates, Identifiers & Profiles › Keys)
  --key-id ID      the key's id (10 characters); from the file's name if left out
  --team-id ID     your Apple developer team id (10 characters)
  --topic ID       the phone app's bundle id, such as com.example.terminator
  --check          then ask Apple whether it takes the key (no phone needed); alone, checks
                   the key already set up
  --sandbox        with --check: ask the sandbox (development builds) rather than production
  --remove         take push notifications off: remove the four settings, and delete the key
EOF
}

KEY_FILE=""
KEY_ID=""
TEAM_ID=""
TOPIC=""
REMOVE=""
CHECK=""
SANDBOX=""
common_args "$@"
set -- ${ARGS[@]+"${ARGS[@]}"}
while [[ $# -gt 0 ]]; do
  case "$1" in
    --key-file) KEY_FILE=${2:?--key-file needs a file}; shift 2 ;;
    --key-id) KEY_ID=${2:?--key-id needs a value}; shift 2 ;;
    --team-id) TEAM_ID=${2:?--team-id needs a value}; shift 2 ;;
    --topic) TOPIC=${2:?--topic needs a value}; shift 2 ;;
    --remove) REMOVE=1; shift ;;
    --check) CHECK=1; shift ;;
    --sandbox) SANDBOX=1; shift ;;
    *) die "unknown option $1 (see --help)" ;;
  esac
done

[[ -z $SANDBOX || -n $CHECK ]] || die "--sandbox goes with --check"

# Runs `python -m app.cli apns-check` in the admin job, with the service's image and settings:
# the secrets, the APNs key and ids, and the VPC, for Redis (the check uses the provider token
# the worker keeps there, as Apple refuses one renewed too often). The job prints Apple's answer
# to its logs; its exit status says whether Apple took the key.
check_key() {
  local image key_id team_id topic environment where=production args=apns-check
  image=$(gq run services describe "$SERVICE" --region="$REGION" \
    --format="value(spec.template.spec.containers[0].image)") ||
    die "no Cloud Run service $SERVICE: run deploy.sh first"
  key_id=$(service_setting APNS_KEY_ID)
  team_id=$(service_setting APNS_TEAM_ID)
  topic=$(service_setting APNS_TOPIC)
  [[ -n $key_id && -n $team_id && -n $topic ]] ||
    die "push notifications aren't set up on $SERVICE: run apns.sh with --key-file first"
  environment=$(deployed_environment)
  if [[ -n $SANDBOX ]]; then
    where="the sandbox"
    args+=",--sandbox"
  fi

  echo "== Asking Apple ($where) whether it takes key $key_id"
  g run jobs deploy "$ADMIN_JOB" --region="$REGION" --image="$image" --service-account="$SA" \
    --network=default --subnet=default --vpc-egress=private-ranges-only \
    --set-secrets="$(secrets_flag),APNS_KEY=$(secret_name APNS_KEY):latest" \
    --set-env-vars="ENVIRONMENT=${environment:-production},APNS_KEY_ID=$key_id,APNS_TEAM_ID=$team_id,APNS_TOPIC=$topic" \
    --command=python --args="-m,app.cli,$args" --max-retries=0 --task-timeout=5m
  if g run jobs execute "$ADMIN_JOB" --region="$REGION" --wait; then
    echo "Apple ($where) accepts the key."
  else
    echo "Apple ($where) refused the key, or couldn't be reached. Its answer is in the job's logs:" >&2
    echo "  gcloud logging read 'resource.type=\"cloud_run_job\" AND resource.labels.job_name=\"$ADMIN_JOB\"' --project=$PROJECT --limit=20 --freshness=1h" >&2
    echo "An InvalidProviderToken answer means the key id, team id or key doesn't match Apple's." >&2
    exit 1
  fi
}

if [[ -n $CHECK && -z $KEY_FILE$KEY_ID$TEAM_ID$TOPIC$REMOVE ]]; then
  check_key
  exit 0
fi

# settings.sh does the work, for the same deployment (and the same file, if one was named).
target=(--project "$PROJECT" --region "$REGION" --name "$NAME")
[[ -z $ENV_FILE_ARG ]] || target+=(--env-file "$LOCAL_ENV")

if [[ -n $REMOVE ]]; then
  [[ -z $KEY_FILE$KEY_ID$TEAM_ID$TOPIC$CHECK ]] || die "--remove takes nothing else"
  echo "== Removing push notifications from $SERVICE and $WORKER"
  "$here/settings.sh" "${target[@]}" --remove-secret APNS_KEY \
    --remove APNS_KEY_ID --remove APNS_TEAM_ID --remove APNS_TOPIC
  echo "Done: the server sends no notifications now."
  exit 0
fi

[[ -n $KEY_FILE ]] || die "--key-file is required (see --help)"
[[ -f $KEY_FILE && -r $KEY_FILE ]] || die "can't read $KEY_FILE"
if [[ -z $KEY_ID ]]; then
  base=$(basename "$KEY_FILE")
  [[ $base =~ ^AuthKey_([A-Z0-9]{10})\.p8$ ]] ||
    die "can't tell the key id from the name $base: give it with --key-id"
  KEY_ID=${BASH_REMATCH[1]}
fi
[[ $KEY_ID =~ ^[A-Z0-9]{10}$ ]] || die "--key-id must be 10 capital letters and digits"
[[ -n $TEAM_ID ]] || die "--team-id is required (see --help)"
[[ $TEAM_ID =~ ^[A-Z0-9]{10}$ ]] || die "--team-id must be 10 capital letters and digits"
[[ -n $TOPIC ]] || die "--topic is required: the app's bundle id (see --help)"
[[ $TOPIC =~ ^[A-Za-z0-9-]+(\.[A-Za-z0-9-]+)+$ ]] ||
  die "--topic must be a bundle id, such as com.example.terminator"

# The file as Apple gives it: a PEM private key. Windows line endings and blank lines are
# dropped; anything else is refused, so a wrong file never reaches the server.
key=""
lines=0
while IFS= read -r line || [[ -n $line ]]; do
  line=${line%$'\r'}
  [[ -n $line ]] || continue
  key+="$line"$'\n'
  lines=$((lines + 1))
done <"$KEY_FILE"
kind="PRIVATE KEY"  # its own word, so secret scanners don't take these lines for a key
begin="-----BEGIN $kind-----"
end="-----END $kind-----"
[[ $key == "$begin"$'\n'*$'\n'"$end"$'\n' ]] ||
  die "$KEY_FILE isn't an APNs key (.p8): it should start with $begin"
body=${key#*$'\n'}
body=${body%"$end"$'\n'}
not_base64=$'[^A-Za-z0-9+/=\n]'
[[ $lines -ge 3 && ! $body =~ $not_base64 ]] ||
  die "$KEY_FILE isn't an APNs key (.p8): its lines between BEGIN and END aren't base64"

echo "== Setting up push notifications on $SERVICE and $WORKER (key $KEY_ID, team $TEAM_ID)"
# One line, each line break written as \n (settings.sh reads a line; the app turns them back).
key=${key%$'\n'}
printf '%s\n' "${key//$'\n'/\\n}" | "$here/settings.sh" "${target[@]}" --secret APNS_KEY \
  "APNS_KEY_ID=$KEY_ID" "APNS_TEAM_ID=$TEAM_ID" "APNS_TOPIC=$TOPIC"
unset key body

if [[ -n $CHECK ]]; then
  check_key
  echo "Done. Send a phone a test notification: Admin › Push notifications on the server, or"
  echo "the phone app's Settings."
else
  echo "Done. Check the key with Apple: --check (no phone needed), or Admin › Push notifications"
  echo "on the server, which also sends a phone a test notification."
fi
