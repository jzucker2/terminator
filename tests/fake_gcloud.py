"""Stand-ins for `gcloud` and `curl` for tests/test_gcp_scripts.py: never Google Cloud.

Installed as executables named gcloud and curl (see the test's `cloud` fixture). Each call is
appended to $FAKE_LOG as JSON ({"tool", "argv", "stdin"}). `gcloud` keeps what exists, and
secrets' values, in $FAKE_STATE, so a describe after a create finds it, as on Google Cloud.
$FAKE_FAIL makes a gcloud call fail when its argv contains that text.
"""

import json
import os
import sys
from pathlib import Path

PROJECT_NUMBER = "123456789012"
REDIS_HOST, REDIS_PORT = "10.20.30.40", "6378"
REDIS_AUTH = "fake-redis-auth-string"
REDIS_CA = "-----BEGIN CERTIFICATE-----\nfake\n-----END CERTIFICATE-----"
ACCESS_TOKEN = "fake-access-token"
# What the Cloud SQL Admin API answers a user insert or update with (pretty-printed, as it is).
SQL_OPERATION = "fake-operation-0001"
VERBS = {
    "describe", "create", "delete", "deploy", "execute", "enable", "update", "patch", "add",
    "access", "add-iam-policy-binding", "remove-iam-policy-binding", "get-auth-string",
    "print-access-token", "wait",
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


def gcloud(argv: list[str]) -> int:
    stdin = sys.stdin.read() if "--data-file=-" in argv else None
    if stdin is None and os.environ.get("FAKE_GCLOUD_READS_STDIN"):
        sys.stdin.read()  # as a gcloud that read its stdin would: whatever waits there is gone
    log("gcloud", argv, stdin)
    if (fail := os.environ.get("FAKE_FAIL")) and fail in " ".join(argv):
        print(f"ERROR: (fake) {fail} failed", file=sys.stderr)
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
            print(f"ERROR: (fake) {key} not found", file=sys.stderr)
            return 1
        values = {
            "value(connectionName)": f"{project}:us-central1:{name}",
            "value(host)": REDIS_HOST,
            "value(port)": REDIS_PORT,
            "value(serverCaCerts[0].cert)": REDIS_CA,
        }
        print(values.get(fmt, state[key] if isinstance(state[key], str) else name))
    elif verb == "access":
        if key not in state:
            return 1
        sys.stdout.write(state[key])
    elif verb in {"create", "deploy"} or (group == "secrets" and verb == "add"):
        if group == "run" and verb == "deploy":
            key = f"run services/{name}"
        state[key] = stdin if stdin is not None else (option(argv, "--image") or "")
    elif verb == "delete":
        state.pop(key, None)
        if group == "sql instances":  # its databases go with it
            state = {k: v for k, v in state.items() if not k.startswith("sql databases/")}
    state_file.write_text(json.dumps(state))
    return 0


def curl(argv: list[str]) -> int:
    headers = ""
    for i, arg in enumerate(argv):
        if arg == "-H" and argv[i + 1].startswith("@"):
            headers = Path(argv[i + 1][1:]).read_text()
    log("curl", argv, sys.stdin.read(), headers=headers)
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
