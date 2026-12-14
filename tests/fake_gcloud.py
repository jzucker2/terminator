"""Stand-ins for `gcloud` and `curl` for tests/test_gcp_scripts.py: never Google Cloud.

Installed as executables named gcloud and curl (see the test's `cloud` fixture). Each call is
appended to $FAKE_LOG as JSON ({"tool", "argv", "stdin"}). `gcloud` keeps what exists, and
secrets' values and labels, in $FAKE_STATE, so a describe after a create finds it, as on Google
Cloud.
$FAKE_FAIL makes a gcloud call fail when its argv contains that text (with $FAKE_FAIL_MESSAGE,
if set), and $FAKE_ACCESS_ERROR
every secret read, with that message; $FAKE_ACCESS_FAILS_ONCE fails only the first read, and
later ones warn on stderr, as gcloud can. `curl` answers as the
Cloud SQL Admin API does, or, for www.strava.com, as Strava's push subscriptions API.
"""

import json
import os
import sys
from pathlib import Path
from urllib.parse import parse_qs

PROJECT_NUMBER = "123456789012"
REDIS_HOST, REDIS_PORT = "10.20.30.40", "6378"
REDIS_AUTH = "fake-redis-auth-string"
REDIS_CA = "-----BEGIN CERTIFICATE-----\nfake\n-----END CERTIFICATE-----"
ACCESS_TOKEN = "fake-access-token"
# What the Cloud SQL Admin API answers a user insert or update with (pretty-printed, as it is).
SQL_OPERATION = "fake-operation-0001"
# The first subscription Strava makes (each later one gets the next number).
STRAVA_SUBSCRIPTION_ID = 4321
VERBS = {
    "describe", "create", "delete", "deploy", "execute", "enable", "update", "patch", "add",
    "access", "add-iam-policy-binding", "remove-iam-policy-binding", "get-auth-string",
    "print-access-token", "wait", "list",
}  # fmt: skip


def log(tool: str, argv: list[str], stdin: str | None, **extra: str) -> None:
    with open(os.environ["FAKE_LOG"], "a") as f:
        f.write(json.dumps({"tool": tool, "argv": argv, "stdin": stdin, **extra}) + "\n")


def option(argv: list[str], name: str) -> str | None:
    for i, arg in enumerate(argv):
        if arg.startswith(name + "="):
            return arg.split("=", 1)[1]
        if arg == name and i + 1 < len(argv):
            return argv[i + 1]
    return None


def not_found(group: str, name: str, project: str | None) -> str:
    """What gcloud says when a describe finds nothing, by kind, as its own source words it:
    Cloud Run's commands and Cloud SQL's instance describe have messages of their own (Cloud
    SQL answers 403 for a missing instance); the rest are API errors in gcloud's standard
    format (status, then the API's message), whose message here is only an example."""
    command = f"gcloud.{group.replace(' ', '.').replace('-', '_')}.describe"
    message = {
        "run services": f"Cannot find service [{name}]",
        "run worker-pools": f"Cannot find worker pool [{name}]",
        "run jobs": f"Cannot find job [{name}].",
        "sql instances": f"There was no instance found at projects/{project}/instances/{name} "
        "or you are not authorized to access it.",
        "sql databases": "HTTPError 404: Not Found",
        "secrets": f"NOT_FOUND: Secret [projects/{PROJECT_NUMBER}/secrets/{name}] not found.",
        "iam service-accounts": "NOT_FOUND: Unknown service account",
        "artifacts repositories": "NOT_FOUND: Requested entity was not found.",
    }.get(group, f"NOT_FOUND: Resource '{name}' was not found")
    return f"ERROR: ({command}) {message}"


def env_settings(value: str | None) -> dict[str, str]:
    """--update-env-vars's pairs: comma-separated, or gcloud's ^DELIM^ form (settings.sh's)."""
    if not value:
        return {}
    delimiter = ","
    if value.startswith("^") and value.count("^") >= 2:
        delimiter, value = value[1:].split("^", 1)
    return dict(pair.split("=", 1) for pair in value.split(delimiter) if pair)


def update_env(state: dict, key: str, argv: list[str]) -> None:
    env = state.setdefault(f"env/{key}", {})
    env.update(env_settings(option(argv, "--update-env-vars")))
    for name in (option(argv, "--remove-env-vars") or "").split(","):
        env.pop(name, None)


def gcloud(argv: list[str]) -> int:
    stdin = sys.stdin.read() if "--data-file=-" in argv else None
    if stdin is None and os.environ.get("FAKE_GCLOUD_READS_STDIN"):
        sys.stdin.read()  # as a gcloud that read its stdin would: whatever waits there is gone
    log("gcloud", argv, stdin)
    if (fail := os.environ.get("FAKE_FAIL")) and fail in " ".join(argv):
        print(
            f"ERROR: (fake) {os.environ.get('FAKE_FAIL_MESSAGE', fail + ' failed')}",
            file=sys.stderr,
        )
        return 1
    state_file = Path(os.environ["FAKE_STATE"])
    state = json.loads(state_file.read_text()) if state_file.exists() else {}
    words = [a for a in argv if not a.startswith("-")]
    # Drop --project's value, which isn't an option=value pair.
    if (project := option(argv, "--project")) and project in words and "--project" in argv:
        words.remove(project)
    verb_at = next((i for i, w in enumerate(words) if w in VERBS), None)
    if verb_at is None:
        return 0
    group, verb = " ".join(words[:verb_at]), words[verb_at]
    name = words[verb_at + 1] if verb_at + 1 < len(words) else ""
    if group == "secrets versions":
        name = option(argv, "--secret") or name
        group = "secrets"
    if group == "iam service-accounts":
        name = name.split("@")[0]  # created by ID, described by email, as gcloud does
    key = f"{group}/{name}"
    fmt = option(argv, "--format") or ""

    if verb == "print-access-token":
        print(ACCESS_TOKEN)
    elif verb == "get-auth-string":
        print(os.environ.get("FAKE_REDIS_AUTH", REDIS_AUTH))
    elif group == "sql operations":
        if verb == "describe":  # value(error.errors[0].code): empty when it succeeded
            print(os.environ.get("FAKE_SQL_OP_ERROR", ""))
        return 0
    elif verb == "describe" and group == "projects":
        print(PROJECT_NUMBER)
    elif verb == "describe":
        if key not in state:
            print(not_found(group, name, project), file=sys.stderr)
            return 1
        values = {
            # As gcloud prints a dict (key=value;...): a service's scaling mode, from deploy's
            # --scaling (gcloud's run.googleapis.com/scalingMode annotation, which it sets to
            # manual or automatic), beside an annotation every service has.
            "value(metadata.annotations)": ";".join(
                ["run.googleapis.com/ingress=all", *state.get(f"annotations/{key}", [])]
            ),
            "value(connectionName)": f"{project}:us-central1:{name}",
            "value(host)": REDIS_HOST,
            "value(port)": REDIS_PORT,
            "value(serverCaCerts[0].cert)": REDIS_CA,
            # A service's labels, from deploy's --update-labels (empty when it has none).
            **{f"value(metadata.labels.{k})": v for k, v in state.get(f"labels/{key}", {}).items()},
        }
        if fmt.startswith("value(metadata.labels.") and fmt not in values:
            values[fmt] = ""
        if fmt == "json(spec.template.spec.containers[0].env)":  # as gcloud prints it
            env = [{"name": k, "value": v} for k, v in state.get(f"env/{key}", {}).items()]
            containers = [{"env": env}] if env else [{}]
            values[fmt] = json.dumps(
                {"spec": {"template": {"spec": {"containers": containers}}}}, indent=2
            )
        print(values.get(fmt, state[key] if isinstance(state[key], str) else name))
    elif verb == "access":
        if error := os.environ.get("FAKE_ACCESS_ERROR"):
            print(f"ERROR: (gcloud.secrets.versions.access) {error}", file=sys.stderr)
            return 1
        if os.environ.get("FAKE_ACCESS_FAILS_ONCE"):
            if not state.get("fake access failed"):
                state["fake access failed"] = True
                state_file.write_text(json.dumps(state))
                print("ERROR: (gcloud.secrets.versions.access) UNAVAILABLE", file=sys.stderr)
                return 1
            print("WARNING: (fake) a newer gcloud is available", file=sys.stderr)
        if key not in state:
            print(
                f"ERROR: (gcloud.secrets.versions.access) NOT_FOUND: Secret [projects/"
                f"{project}/secrets/{name}] not found or has no versions.",
                file=sys.stderr,
            )
            return 1
        sys.stdout.write(state[key])
    elif group == "secrets" and verb == "update":
        if key not in state:
            print(not_found(group, name, project).replace("describe", "update"), file=sys.stderr)
            return 1
        labels = state.setdefault(f"labels/{key}", {})
        for pair in (option(argv, "--update-labels") or "").split(","):
            if pair:
                labels.update([pair.split("=", 1)])
    elif group == "run services" and verb == "update":  # settings.sh
        update_env(state, key, argv)
    elif group == "secrets" and verb == "list":
        # Only --filter="labels.KEY=VALUE" and value(name.basename()), what teardown.sh asks.
        wanted = (option(argv, "--filter") or "").removeprefix("labels.").split("=", 1)
        assert len(wanted) == 2 and fmt == "value(name.basename())", argv
        for k, labels in state.items():
            if k.startswith("labels/secrets/") and labels.get(wanted[0]) == wanted[1]:
                print(k.removeprefix("labels/secrets/"))
    elif verb in {"create", "deploy"} or (group == "secrets" and verb == "add"):
        if group == "run" and verb == "deploy":
            key = f"run services/{name}"
            update_env(state, key, argv)
            labels = state.setdefault(f"labels/{key}", {})
            for pair in (option(argv, "--update-labels") or "").split(","):
                if pair:
                    labels.update([pair.split("=", 1)])
            if (scaling := option(argv, "--scaling")) is not None:
                state[f"annotations/{key}"] = (
                    ["run.googleapis.com/scalingMode=automatic"]
                    if scaling == "auto"
                    else [
                        "run.googleapis.com/manualInstanceCount=" + scaling,
                        "run.googleapis.com/scalingMode=manual",
                    ]
                )
        state[key] = stdin if stdin is not None else (option(argv, "--image") or "")
    elif verb == "delete":
        state.pop(key, None)
        state.pop(f"labels/{key}", None)
        state.pop(f"env/{key}", None)
        if group == "sql instances":  # its databases go with it
            state = {k: v for k, v in state.items() if not k.startswith("sql databases/")}
    state_file.write_text(json.dumps(state))
    return 0


def strava(argv: list[str], form: str) -> tuple[str, object]:
    """Strava's push subscriptions API: one subscription per app, kept in $FAKE_STATE.
    $FAKE_STRAVA_CODE makes every call answer with that status, $FAKE_STRAVA_POST_CODE only
    a subscribe."""
    url = next(a for a in reversed(argv) if a.startswith("https://"))
    method = option(argv, "-X") or ("GET" if "-G" in argv else "POST")
    fields = {k: v[0] for k, v in parse_qs(form).items()}
    if fields.get("client_secret") is None or fields.get("client_id") is None:
        return "401", {"message": "Authorization Error"}
    if code := os.environ.get("FAKE_STRAVA_CODE"):
        return code, {"message": "(fake) refused"}
    if method == "POST" and (code := os.environ.get("FAKE_STRAVA_POST_CODE")):
        # Naming what it refused, as an API's error might: the address, token and all.
        return code, {"message": "(fake) refused", "callback_url": fields.get("callback_url")}
    state_file = Path(os.environ["FAKE_STATE"])
    state = json.loads(state_file.read_text()) if state_file.exists() else {}
    sub = state.get("strava subscription")
    answer: tuple[str, object]
    if method == "GET":
        answer = "200", [sub] if sub else []
    elif method == "POST":
        if sub:
            return "400", {"message": "Bad Request", "errors": [{"code": "already exists"}]}
        sub = {"id": STRAVA_SUBSCRIPTION_ID + len(state.get("strava ids", [])),
               "resource_state": 2, "application_id": 12345,
               "callback_url": fields["callback_url"]}  # fmt: skip
        state["strava subscription"] = sub
        state["strava verify token"] = fields["verify_token"]  # not listed, as on Strava
        state["strava ids"] = [*state.get("strava ids", []), sub["id"]]
        answer = "201", {"id": sub["id"]}
    elif method == "DELETE":
        if not sub or not url.endswith(f"/{sub['id']}"):
            return "404", {"message": "Resource Not Found"}
        del state["strava subscription"]
        answer = "204", ""
    else:
        return "405", {}
    state_file.write_text(json.dumps(state))
    return answer


def curl(argv: list[str]) -> int:
    headers = ""
    for i, arg in enumerate(argv):
        if arg == "-H" and argv[i + 1].startswith("@"):
            headers = Path(argv[i + 1][1:]).read_text()
    stdin = sys.stdin.read()
    log("curl", argv, stdin, headers=headers)
    if any("strava.com" in a for a in argv):
        code, answer = strava(argv, stdin)
        # Strava answers compact JSON, with its slashes escaped as \/ (as Rails can).
        print(json.dumps(answer, separators=(",", ":")).replace("/", "\\/") if answer else "")
        print(code, end="")
        return 0
    codes = os.environ.get("FAKE_CURL_CODES", "200").split(",")
    with open(os.environ["FAKE_LOG"]) as f:
        calls = sum(1 for line in f if '"tool": "curl"' in line)
    code = codes[min(calls, len(codes)) - 1]
    body = {"kind": "sql#operation", "name": SQL_OPERATION, "status": "PENDING"}
    if "-o" in argv:  # the body goes elsewhere (-o /dev/null): just the status
        pass
    elif code.startswith("2"):  # -w '\n%{http_code}': the body, a newline, the status
        print(json.dumps(body, indent=2))
    else:
        print(json.dumps({"error": {"code": int(code)}}))
    print(code, end="")
    return 0


if __name__ == "__main__":
    tool = Path(sys.argv[0]).name
    sys.exit(gcloud(sys.argv[1:]) if tool == "gcloud" else curl(sys.argv[1:]))
