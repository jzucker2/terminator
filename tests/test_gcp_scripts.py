"""The Google Cloud scripts (scripts/gcp/, docs/deploy/google-cloud.md), against fake gcloud
and curl (tests/fake_gcloud.py): nothing reaches Google Cloud.

They check what can't be tried without a real project: that no secret is ever on a command
line, that re-running setup never makes new app secrets, the order deploy runs things in, and
that the temporary password secret is gone even when its job fails. Run with
GCLOUD_HELP_CHECK=1 (and gcloud installed), it also checks every flag against gcloud's help.
"""

import json
import os
import pty
import re
import shutil
import subprocess
import sys
import termios
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from cryptography.fernet import Fernet
from redis import Redis

from tests import fake_gcloud

# No Postgres: they run on their own, in parallel (make test-scripts).
pytestmark = pytest.mark.no_database

ROOT = Path(__file__).resolve().parent.parent
SCRIPTS = ROOT / "scripts" / "gcp"
# macOS's own bash is 3.2, the oldest the scripts promise to work with; use it where it is.
BASH = "/bin/bash" if Path("/bin/bash").exists() else "bash"
BASE = ["--project", "my-proj", "--region", "us-central1"]
STRAVA_SECRET = "made-up-strava-secret-0123456789abcdef"
PASSWORD = "made-up-pass-word-42"
MARKER = "terminator-restart-pending"  # a restart is pending (lib.sh note_restart)

Call = dict[str, Any]


class Cloud:
    """Runs a script against the fakes; keeps what it did."""

    def __init__(self, tmp: Path) -> None:
        self.tmp = tmp
        self.log = tmp / "log.jsonl"
        self.state = tmp / "state.json"
        bin_dir = tmp / "bin"
        bin_dir.mkdir()
        for tool in ["gcloud", "curl"]:
            exe = bin_dir / tool
            exe.write_text(
                f"#!{sys.executable}\n"
                f"import sys; sys.path.insert(0, {str(ROOT)!r})\n"
                "from tests.fake_gcloud import curl, gcloud\n"
                f"sys.exit({'gcloud' if tool == 'gcloud' else 'curl'}(sys.argv[1:]))\n"
            )
            exe.chmod(0o755)
        self.env = {
            **os.environ,
            "PATH": f"{bin_dir}:{os.environ['PATH']}",
            "FAKE_LOG": str(self.log),
            "FAKE_STATE": str(self.state),
            # The scripts' defaults file: never the repo's own scripts/gcp/local.env, which
            # holds a real project if the user made one. Tests write this one when they need it.
            "TERMINATOR_GCP_ENV": str(tmp / "local.env"),
        }
        self.local_env = tmp / "local.env"

    def run(
        self,
        script: str,
        *args: str,
        stdin: str = "",
        check: bool = True,
        base: bool = True,
        **env: str,
    ) -> subprocess.CompletedProcess[str]:
        """Run a script, with BASE's --project and --region unless `base` is False."""
        self.log.write_text("")
        done = subprocess.run(  # noqa: S603 (our own scripts)
            [BASH, str(SCRIPTS / script), *(BASE if base else []), *args],
            input=stdin,
            capture_output=True,
            text=True,
            env={**self.env, **env},
            check=False,
        )
        if check:
            assert done.returncode == 0, done.stderr
        return done

    def calls(self, tool: str = "gcloud") -> list[Call]:
        lines = self.log.read_text().splitlines()
        return [c for c in map(json.loads, lines) if c["tool"] == tool]

    def where(self, *words: str) -> list[Call]:
        return [c for c in self.calls() if all(w in c["argv"] for w in words)]

    def secrets(self) -> dict[str, str]:
        state: dict[str, str] = json.loads(self.state.read_text())
        return {k.split("/", 1)[1]: v for k, v in state.items() if k.startswith("secrets/")}


@pytest.fixture
def cloud(tmp_path: Path) -> Cloud:
    return Cloud(tmp_path)


def flag(call: Call, name: str) -> str:
    for arg in call["argv"]:
        if arg.startswith(name + "="):
            return str(arg.split("=", 1)[1])
    raise AssertionError(f"{name} not in {call['argv']}")


def set_up(cloud: Cloud) -> None:
    cloud.run("setup.sh", "--strava-client-id", "12345", stdin=STRAVA_SECRET + "\n")


def test_setup_makes_everything_and_keeps_secrets_off_command_lines(cloud: Cloud) -> None:
    set_up(cloud)
    secrets = cloud.secrets()
    assert set(secrets) == {
        "terminator-secret-key", "terminator-token-encryption-key",
        "terminator-strava-client-id", "terminator-strava-client-secret",
        "terminator-database-url", "terminator-redis-url",
        "terminator-strava-webhook-verify-token",
        MARKER,  # nothing to restart yet: the first deploy clears it
    }  # fmt: skip
    assert re.fullmatch(r"[0-9a-f]{32}", secrets["terminator-strava-webhook-verify-token"])
    Fernet(secrets["terminator-token-encryption-key"].encode())  # a valid key
    assert len(secrets["terminator-secret-key"]) >= 60
    assert secrets["terminator-strava-client-id"] == "12345"
    assert secrets["terminator-strava-client-secret"] == STRAVA_SECRET
    url = secrets["terminator-database-url"]
    match = re.fullmatch(
        r"postgresql\+psycopg://terminator:([0-9a-f]{48})@/terminator"
        r"\?host=/cloudsql/my-proj:us-central1:terminator-db",
        url,
    )
    assert match, url
    db_password = match.group(1)
    redis_url = secrets["terminator-redis-url"]
    assert redis_url.startswith(
        f"rediss://:{fake_gcloud.REDIS_AUTH}@{fake_gcloud.REDIS_HOST}:{fake_gcloud.REDIS_PORT}/0"
        "?ssl_cert_reqs=required&ssl_check_hostname=false&ssl_ca_data="
    )
    # redis-py reads the CA from the URL itself: no file, which worker pools can't mount.
    kwargs = Redis.from_url(redis_url).connection_pool.connection_kwargs
    assert kwargs["ssl_ca_data"] == fake_gcloud.REDIS_CA
    assert kwargs["ssl_cert_reqs"] == "required"

    # The database password went to Cloud SQL's API in the body, the token in a header file.
    (user,) = cloud.calls("curl")
    assert json.loads(user["stdin"]) == {"name": "terminator", "password": db_password}
    assert f"Bearer {fake_gcloud.ACCESS_TOKEN}" in user["headers"]

    # No secret on any command line.
    argvs = " ".join(" ".join(c["argv"]) for c in cloud.calls() + cloud.calls("curl"))
    for name, value in secrets.items():
        if name != "terminator-strava-client-id":
            assert value not in argvs, name
    assert db_password not in argvs and fake_gcloud.ACCESS_TOKEN not in argvs

    # Every secret is readable by the service account, and the instances are as intended.
    granted = {c["argv"][4] for c in cloud.where("secrets", "add-iam-policy-binding")}
    assert granted == set(secrets) - {MARKER}  # the note is for the scripts only
    (sql,) = cloud.where("sql", "instances", "create")
    for f in ["--database-version=POSTGRES_17", "--edition=ENTERPRISE", "--deletion-protection"]:
        assert f in sql["argv"]
    (redis,) = cloud.where("redis", "instances", "create")
    for f in ["--enable-auth", "--transit-encryption-mode=server-authentication",
              "--persistence-mode=rdb"]:  # fmt: skip
        assert f in redis["argv"]
    (repo,) = cloud.where("artifacts", "repositories", "create")
    assert "--remote-docker-repo=https://ghcr.io" in repo["argv"]


def test_gcloud_cant_swallow_a_secret_waiting_on_stdin(cloud: Cloud) -> None:
    cloud.run(
        "setup.sh", "--strava-client-id", "12345", stdin=STRAVA_SECRET + "\n",
        FAKE_GCLOUD_READS_STDIN="1",
    )  # fmt: skip
    secrets = cloud.secrets()
    assert secrets["terminator-strava-client-secret"] == STRAVA_SECRET
    assert all(secrets.values()), [name for name, value in secrets.items() if not value]
    deploy(cloud)
    cloud.run(
        "superuser.sh", "--email", "admin@example.com", stdin=PASSWORD + "\n",
        FAKE_GCLOUD_READS_STDIN="1",
    )  # fmt: skip
    (stored,) = cloud.where("create", "terminator-new-user-password")
    assert stored["stdin"] == PASSWORD


def test_running_setup_again_makes_no_new_secrets(cloud: Cloud) -> None:
    set_up(cloud)
    before = cloud.secrets()
    cloud.run("setup.sh")  # no Strava values this time: it doesn't ask again
    assert cloud.secrets() == before
    assert not [c for c in cloud.calls() if "create" in c["argv"] or "add" in c["argv"]]
    assert cloud.calls("curl") == []  # the database password stays as it was


def test_an_existing_database_user_gets_its_password_set(cloud: Cloud) -> None:
    cloud.run("setup.sh", "--strava-client-id", "1", stdin="s\n", FAKE_CURL_CODES="409,200")
    post, put = cloud.calls("curl")
    assert "POST" in post["argv"] and "PUT" in put["argv"]
    assert put["argv"][-1].endswith("/users?name=terminator")
    (wait,) = cloud.where("sql", "operations", "wait")
    assert fake_gcloud.SQL_OPERATION in wait["argv"]


def test_the_database_password_is_stored_only_once_cloud_sql_has_set_it(cloud: Cloud) -> None:
    set_up(cloud)
    calls = cloud.calls()

    def at(*words: str) -> int:
        return next(i for i, c in enumerate(calls) if all(w in c["argv"] for w in words))

    waited, checked = at("operations", "wait"), at("operations", "describe")
    assert waited < checked < at("create", "terminator-database-url")


@pytest.mark.parametrize(
    "fails", [{"FAKE_FAIL": "operations wait"}, {"FAKE_SQL_OP_ERROR": "INTERNAL_ERROR"}]
)
def test_setup_stops_if_cloud_sql_cant_set_the_password(
    cloud: Cloud, fails: dict[str, str]
) -> None:
    done = cloud.run(
        "setup.sh", "--strava-client-id", "1", stdin="s\n", check=False, **fails
    )  # fmt: skip
    assert done.returncode != 0 and "Cloud SQL" in done.stderr
    assert "terminator-database-url" not in cloud.secrets()


def test_the_first_deploy_starts_with_the_latest_secrets_and_clears_the_note(
    cloud: Cloud,
) -> None:
    set_up(cloud)
    calls = deploy(cloud)
    apps = (["run", "deploy"], ["run", "worker-pools"])
    service, worker = [c for c in calls if c["argv"][2:4] in apps]
    assert "SECRETS_UPDATED_AT=" in flag(service, "--update-env-vars")
    assert "SECRETS_UPDATED_AT=" in flag(worker, "--update-env-vars")
    assert MARKER not in cloud.secrets()
    cloud.run("setup.sh")
    assert not cloud.where("update")  # nothing changed: no restart
    later = deploy(cloud)
    assert not [a for c in later for a in c["argv"] if "SECRETS_UPDATED_AT" in a]


def test_changed_secrets_restart_the_api_and_worker(cloud: Cloud) -> None:
    set_up(cloud)
    deploy(cloud)
    cloud.run("setup.sh", FAKE_REDIS_AUTH="a-new-auth-string")
    assert "a-new-auth-string" in cloud.secrets()["terminator-redis-url"]
    service, worker = cloud.where("update")
    assert service["argv"][2:6] == ["run", "services", "update", "terminator"]
    assert worker["argv"][2:6] == ["run", "worker-pools", "update", "terminator-worker"]
    # A setting the app ignores makes the new revision; a --revision-suffix would stay in the
    # template, and the next deploy would try to make a revision of the same name.
    assert flag(service, "--update-env-vars").startswith("SECRETS_UPDATED_AT=")
    assert flag(service, "--update-env-vars") == flag(worker, "--update-env-vars")
    assert not [a for a in service["argv"] + worker["argv"] if "--revision-suffix" in a]
    assert MARKER not in cloud.secrets()
    calls = cloud.calls()
    noted = next(i for i, c in enumerate(calls) if "create" in c["argv"] and MARKER in c["argv"])
    stored = next(
        i for i, c in enumerate(calls) if "terminator-redis-url" in c["argv"] and "add" in c["argv"]
    )
    assert noted < stored  # noted before the secret changes
    cloud.run("setup.sh", "--replace-strava-secret", stdin="a-new-strava-secret\n")
    assert len(cloud.where("update")) == 2  # a new Strava secret too


@pytest.mark.parametrize("fails", ["worker-pools update", "worker-pools describe"])
def test_a_restart_that_didnt_happen_happens_next_time(cloud: Cloud, fails: str) -> None:
    set_up(cloud)
    deploy(cloud)
    # The worker's restart fails, or checking for the worker does (setup stops there).
    cloud.run("setup.sh", check=False, FAKE_REDIS_AUTH="a-new-auth-string", FAKE_FAIL=fails)
    assert MARKER in cloud.secrets()
    cloud.run("setup.sh", FAKE_REDIS_AUTH="a-new-auth-string")  # the secrets match now
    assert len(cloud.where("update")) == 2
    assert MARKER not in cloud.secrets()


def test_setup_stops_if_it_cant_tell_whether_a_restart_is_pending(cloud: Cloud) -> None:
    set_up(cloud)
    done = cloud.run("setup.sh", check=False, FAKE_FAIL=f"secrets describe {MARKER}")
    assert done.returncode != 0 and "couldn't check" in done.stderr


def test_setup_stops_if_it_cant_read_a_secret(cloud: Cloud) -> None:
    """A passing error isn't "different": it would store the same value again and restart
    the API and worker for nothing."""
    set_up(cloud)
    deploy(cloud)
    before = cloud.secrets()
    done = cloud.run(
        "setup.sh", check=False, FAKE_ACCESS_ERROR="UNAVAILABLE: the service is unavailable"
    )
    assert done.returncode != 0
    assert "couldn't read the secret terminator-redis-url: " in done.stderr
    assert "UNAVAILABLE" in done.stderr
    assert cloud.secrets() == before and MARKER not in before
    assert not cloud.where("add") and not cloud.where("update")


def test_setup_stops_if_a_secret_read_fails_then_works(cloud: Cloud) -> None:
    # The second read is only for gcloud's message: it working (with a warning, even) is
    # still no value to compare, so nothing is stored.
    set_up(cloud)
    deploy(cloud)
    done = cloud.run("setup.sh", check=False, FAKE_ACCESS_FAILS_ONCE="1")
    assert done.returncode != 0
    assert "couldn't read the secret terminator-redis-url (it failed, then worked)" in done.stderr
    assert not cloud.where("add") and not cloud.where("update")


@pytest.mark.parametrize("state", ["DISABLED", "DESTROYED"])
def test_a_disabled_or_destroyed_secret_is_stored_again(cloud: Cloud, state: str) -> None:
    set_up(cloud)
    deploy(cloud)
    error = f"FAILED_PRECONDITION: Secret Version [.../versions/2] is in {state} state."
    cloud.run("setup.sh", FAKE_ACCESS_ERROR=error)
    stored = {c["argv"][c["argv"].index("add") + 1] for c in cloud.where("add")}
    assert "terminator-redis-url" in stored
    assert len(cloud.where("update")) == 2  # and the API and worker restart with them


# Every secret setup.sh checks for before making it (or asking for it), read from the script, so
# one added later is covered too.
CHECKED_SECRETS = re.findall(
    r'exists secrets describe "\$\(secret_name (\w+)\)"', (SCRIPTS / "setup.sh").read_text()
)


def test_setup_checks_the_secrets_it_makes_once() -> None:
    assert {"DATABASE_URL", "SECRET_KEY", "TOKEN_ENCRYPTION_KEY"} <= set(CHECKED_SECRETS)


@pytest.mark.parametrize("setting", CHECKED_SECRETS)
def test_a_failed_check_for_a_secret_never_makes_it_again(cloud: Cloud, setting: str) -> None:
    """An error checking for a secret isn't "it's missing": a new TOKEN_ENCRYPTION_KEY would
    lose every stored Strava token, a new SECRET_KEY log everyone out."""
    set_up(cloud)
    deploy(cloud)
    before = cloud.secrets()
    name = "terminator-" + setting.lower().replace("_", "-")
    done = cloud.run("setup.sh", check=False, FAKE_FAIL=f"secrets describe {name}")
    assert done.returncode != 0 and "couldn't check whether it exists" in done.stderr
    assert f"secrets describe {name}" in done.stderr  # and gcloud's own message
    assert cloud.secrets() == before
    assert not cloud.where("add") and not cloud.where("create") and not cloud.where("update")


@pytest.mark.parametrize(
    "message",
    [
        # Not "not found", whatever the project's id or number holds.
        "PERMISSION_DENIED: Permission denied on resource project acme-404.",
        "UNAVAILABLE: projects/1234040567/secrets/x: the service is unavailable",
    ],
)
def test_only_gcloud_saying_not_found_means_missing(cloud: Cloud, message: str) -> None:
    set_up(cloud)
    deploy(cloud)
    before = cloud.secrets()
    name = "terminator-token-encryption-key"
    done = cloud.run(
        "setup.sh", check=False, FAKE_FAIL=f"secrets describe {name}", FAKE_FAIL_MESSAGE=message
    )
    assert done.returncode != 0 and message in done.stderr
    assert cloud.secrets() == before and not cloud.where("add") and not cloud.where("create")


@pytest.mark.parametrize(
    "message",
    [
        "NOT_FOUND: Secret [projects/1/secrets/x] not found or has no versions.",
        "HTTPError 404: The Cloud SQL instance does not exist.",
        "HTTPError 404: Not Found",
        "Cannot find service [terminator]",
        "There was no instance found at projects/p/instances/i or you are not authorized to "
        "access it.",
    ],
)
def test_gcloud_saying_not_found_means_missing(cloud: Cloud, message: str) -> None:
    # setup.sh, before any secret exists: each wording lets it make TOKEN_ENCRYPTION_KEY.
    name = "terminator-token-encryption-key"
    cloud.run(
        "setup.sh", "--strava-client-id", "12345", stdin=STRAVA_SECRET + "\n",
        FAKE_FAIL=f"secrets describe {name}", FAKE_FAIL_MESSAGE=message,
    )  # fmt: skip
    assert cloud.secrets()[name]


def test_a_failed_check_for_the_service_never_redeploys_it_as_new(cloud: Cloud) -> None:
    """deploy.sh sets SIGNUPS=invite on a new service only: a passing error mustn't change a
    SIGNUPS someone set."""
    set_up(cloud)
    deploy(cloud)
    done = cloud.run(
        "deploy.sh", "--version", "0.27.0", check=False, FAKE_FAIL="run services describe"
    )
    assert done.returncode != 0 and "couldn't check whether it exists" in done.stderr
    assert not cloud.where("deploy") and not cloud.where("execute")  # (this run's calls)


def test_no_script_throws_away_a_describes_error() -> None:
    """Existence is checked only with lib.sh's exists, which stops on anything but "not found"."""
    for script in sorted(SCRIPTS.glob("*.sh")):
        for number, line in enumerate(script.read_text().splitlines(), 1):
            if "describe" in line:
                assert "/dev/null" not in line and "|| true" not in line, (script.name, number)


def test_setup_stops_without_the_strava_secret(cloud: Cloud) -> None:
    done = cloud.run("setup.sh", "--strava-client-id", "1", stdin="", check=False)
    assert done.returncode != 0 and "no Strava client secret" in done.stderr


def deploy(cloud: Cloud, *args: str) -> list[Call]:
    cloud.run("deploy.sh", "--version", "0.25.0", *args)
    return cloud.calls()


def test_deploy_wants_the_ca_in_redis_url(cloud: Cloud) -> None:
    """A REDIS_URL from before 0.31.0 names a mounted CA file, which worker pools can't have."""
    set_up(cloud)
    state = json.loads(cloud.state.read_text())
    state["secrets/terminator-redis-url"] = (
        "rediss://:pw@10.0.0.3:6378/0?ssl_ca_certs=/secrets/redis-ca/ca.pem&ssl_cert_reqs=required"
    )
    cloud.state.write_text(json.dumps(state))
    done = cloud.run("deploy.sh", "--version", "0.25.0", check=False)
    assert done.returncode != 0 and "run setup.sh again first" in done.stderr
    assert cloud.where("deploy") == []
    # An unreadable REDIS_URL stops it too, rather than skipping the check.
    done = cloud.run("deploy.sh", "--version", "0.25.0", check=False, FAKE_ACCESS_ERROR="DENIED")
    assert done.returncode != 0 and "couldn't read the secret terminator-redis-url" in done.stderr
    assert cloud.where("deploy") == []
    cloud.run("setup.sh")  # rewrites it, and then the deploy goes ahead
    assert "ssl_ca_data=" in cloud.secrets()["terminator-redis-url"]
    deploy(cloud)


def test_deploy_migrates_first_then_runs_the_api_and_worker(cloud: Cloud) -> None:
    set_up(cloud)
    calls = deploy(cloud)
    ran = [c for c in calls if "deploy" in c["argv"] or "execute" in c["argv"]]
    steps = [" ".join(c["argv"][2:5]) for c in ran]
    assert steps == [
        "run jobs deploy",
        "run jobs execute",
        "run deploy terminator",
        "run worker-pools deploy",
    ]
    image = "us-central1-docker.pkg.dev/my-proj/terminator-ghcr/jzucker2/terminator:0.25.0"
    job, execute, service, worker = ran
    assert "--wait" in execute["argv"]
    for c in [job, service, worker]:
        assert flag(c, "--image") == image
        assert flag(c, "--set-cloudsql-instances") == "my-proj:us-central1:terminator-db"
        assert flag(c, "--service-account") == "terminator-run@my-proj.iam.gserviceaccount.com"
    secrets = flag(service, "--update-secrets")
    for setting in ["SECRET_KEY", "TOKEN_ENCRYPTION_KEY", "STRAVA_CLIENT_ID", "DATABASE_URL",
                    "REDIS_URL"]:  # fmt: skip
        assert f"{setting}=terminator-{setting.lower().replace('_', '-')}:latest" in secrets
    assert "redis-ca" not in secrets  # worker pools can't mount secrets as files
    assert flag(job, "--set-secrets") == flag(worker, "--update-secrets") == secrets
    # The service drops the CA file it mounted before 0.31.0; the worker pool never had it, and
    # gcloud refuses any file path for one.
    assert flag(service, "--remove-secrets") == "/secrets/redis-ca/ca.pem"
    assert not any(a.startswith("--remove-secrets") for a in worker["argv"])
    env = flag(service, "--update-env-vars")
    url = "https://terminator-123456789012.us-central1.run.app"
    assert f"STRAVA_REDIRECT_URI={url}/api/v1/strava/callback" in env
    assert "SIGNUPS=invite" in env  # the first deploy
    assert "FORWARDED_ALLOW_IPS=169.254.0.0/16" in env and "SECURE_COOKIES=true" in env
    # Settings you add yourself survive: the service and worker get updates, not replacements.
    assert not [a for a in service["argv"] + worker["argv"] if a.startswith("--set-env-vars")]
    assert flag(worker, "--args") == "-m,app.worker" and flag(worker, "--instances") == "1"
    assert flag(job, "--command") == "alembic" and flag(job, "--args") == "upgrade,head"
    assert "--vpc-egress=private-ranges-only" in service["argv"] + worker["argv"]


def test_later_deploys_leave_signups_alone_and_take_a_custom_domain(cloud: Cloud) -> None:
    set_up(cloud)
    deploy(cloud)
    calls = deploy(cloud, "--public-url", "https://terminator.example.com/")
    (service,) = [c for c in calls if c["argv"][2:4] == ["run", "deploy"]]
    env = flag(service, "--update-env-vars")
    assert "SIGNUPS" not in env
    assert "STRAVA_REDIRECT_URI=https://terminator.example.com/api/v1/strava/callback" in env


def test_deploy_stops_if_migrations_fail(cloud: Cloud) -> None:
    set_up(cloud)
    done = cloud.run("deploy.sh", "--version", "0.24.0", check=False, FAKE_FAIL="jobs execute")
    assert done.returncode != 0
    assert not cloud.where("run", "deploy", "terminator")


@pytest.mark.parametrize("version", ["latest", "v0.24.0", "0.24"])
def test_deploy_wants_a_release_number(cloud: Cloud, version: str) -> None:
    assert cloud.run("deploy.sh", "--version", version, check=False).returncode != 0


def test_deploy_wants_every_secret_setup_makes(cloud: Cloud) -> None:
    """deploy.sh stops while a secret is missing; setup.sh makes it."""
    set_up(cloud)
    state = json.loads(cloud.state.read_text())
    del state["secrets/terminator-strava-webhook-verify-token"]
    cloud.state.write_text(json.dumps(state))
    done = cloud.run("deploy.sh", "--version", "0.25.0", check=False)
    assert done.returncode != 0 and "run setup.sh" in done.stderr
    assert not cloud.where("deploy")
    set_up(cloud)
    deploy(cloud)


def _scaling_flags(call: Call) -> list[str]:
    return [a for a in call["argv"] if a.startswith(("--min", "--max", "--scaling"))]


def test_deploy_leaves_the_apis_minimum_instances_alone_unless_given(cloud: Cloud) -> None:
    """The service's minimum (--min), clearing the revision's (which deploys before 0.35.0
    set, and would otherwise still apply)."""
    set_up(cloud)
    deploy(cloud)
    (service,) = [c for c in deploy(cloud) if c["argv"][2:4] == ["run", "deploy"]]
    assert _scaling_flags(service) == []
    (service,) = [
        c for c in deploy(cloud, "--min-instances", "0") if c["argv"][2:4] == ["run", "deploy"]
    ]
    assert _scaling_flags(service) == ["--min=0", "--min-instances=default"]


def test_deploy_keeps_the_apis_maximum_instances_unless_given(cloud: Cloud) -> None:
    """A new service autoscales up to 2; a maximum given then lasts through deploys."""
    set_up(cloud)

    def service_of(*args: str) -> Call:
        return next(c for c in deploy(cloud, *args) if c["argv"][2:4] == ["run", "deploy"])

    assert _scaling_flags(service_of()) == ["--max=2"]  # the first deploy
    given = service_of("--max-instances", "3")
    assert _scaling_flags(given) == ["--max=3", "--max-instances=default"]
    assert _scaling_flags(service_of()) == []


def test_deploy_sets_a_fixed_number_of_instances(cloud: Cloud) -> None:
    """--scaling 1 (one instance, always: for Prometheus) is Cloud Run's manual scaling, also on
    a new service, and lasts; --scaling auto goes back. No limits with a fixed number."""
    set_up(cloud)

    def service_of(*args: str) -> Call:
        return next(c for c in deploy(cloud, *args) if c["argv"][2:4] == ["run", "deploy"])

    assert _scaling_flags(service_of("--scaling", "1")) == ["--scaling=1"]  # no --max=2
    assert _scaling_flags(service_of()) == []
    assert _scaling_flags(service_of("--scaling", "auto", "--max-instances", "2")) == [
        "--scaling=auto",
        "--max=2",
        "--max-instances=default",
    ]
    refused = (["--scaling", "1", "--max-instances", "2"], ["--scaling", "0"], ["--scaling", "x"])
    for args in refused:
        done = cloud.run("deploy.sh", "--version", "0.25.0", *args, check=False)
        assert done.returncode != 0 and "--scaling" in done.stderr, args


def test_deploy_stops_if_it_cant_read_the_project_number(cloud: Cloud) -> None:
    """Rather than deploy with a run.app address missing it (STRAVA_REDIRECT_URI)."""
    set_up(cloud)
    done = cloud.run("deploy.sh", "--version", "0.25.0", check=False, FAKE_FAIL="projects describe")
    assert done.returncode != 0 and "couldn't read project my-proj's number" in done.stderr
    assert not cloud.where("deploy")


def test_deploy_wants_an_https_public_url(cloud: Cloud) -> None:
    set_up(cloud)
    for url in ["http://terminator.example.com", "terminator.example.com", "https://a b"]:
        done = cloud.run("deploy.sh", "--version", "0.25.0", "--public-url", url, check=False)
        assert done.returncode != 0 and "--public-url" in done.stderr, url


RUN_APP = "https://terminator-123456789012.us-central1.run.app"


def webhook_on(cloud: Cloud, *args: str, **env: str) -> subprocess.CompletedProcess[str]:
    return cloud.run("strava-webhook.sh", *args, **env)


def strava_calls(cloud: Cloud) -> list[tuple[str, dict[str, str]]]:
    """(method, form) of each call to Strava."""
    from urllib.parse import parse_qs

    calls = []
    for c in cloud.calls("curl"):
        if any("strava.com" in a for a in c["argv"]):
            method = c["argv"][c["argv"].index("-X") + 1]
            calls.append((method, {k: v[0] for k, v in parse_qs(c["stdin"]).items()}))
    return calls


def test_the_webhook_leaves_a_fixed_number_of_instances_alone(cloud: Cloud) -> None:
    """With deploy.sh --scaling 1, that instance runs all the time already, and gcloud is to
    refuse a minimum with manual scaling: no --min."""
    set_up(cloud)
    deploy(cloud, "--scaling", "1")
    done = webhook_on(cloud)
    service = next(c for c in cloud.calls() if c["argv"][2:5] == ["run", "services", "update"])
    assert flag(service, "--update-env-vars") == "STRAVA_WEBHOOK_ENABLED=true"
    assert not [a for a in service["argv"] if a.startswith("--min")]
    assert "its fixed number of API instances runs already" in done.stderr + done.stdout


def test_the_webhook_stops_if_it_cant_read_the_scaling(cloud: Cloud) -> None:
    set_up(cloud)
    deploy(cloud)
    done = webhook_on(cloud, check=False, FAKE_FAIL="value(metadata.annotations)")
    assert done.returncode != 0 and "couldn't read" in done.stderr
    assert not [c for c in cloud.calls() if "update" in c["argv"]]


def test_the_webhook_goes_on_and_its_token_stays_secret(cloud: Cloud) -> None:
    set_up(cloud)
    deploy(cloud)
    token = cloud.secrets()["terminator-strava-webhook-verify-token"]
    done = webhook_on(cloud)

    # Strava got the address with the token, and the app's own credentials, all on stdin.
    (listed, (method, form)) = strava_calls(cloud)
    assert listed[0] == "GET" and method == "POST"
    assert form == {
        "client_id": "12345",
        "client_secret": STRAVA_SECRET,
        "callback_url": f"{RUN_APP}/api/v1/strava/webhook/{token}",
        "verify_token": token,
    }
    for c in cloud.calls() + cloud.calls("curl"):
        assert token not in " ".join(c["argv"]) and STRAVA_SECRET not in " ".join(c["argv"])
    assert token not in done.stdout + done.stderr
    assert "/strava/webhook/***" in done.stdout

    # On (and one API instance running) before subscribing, as Strava checks the address then;
    # then the subscription's id, so events for others are refused.
    order = [c for c in cloud.calls() if "update" in c["argv"]]
    post = next(i for i, c in enumerate(cloud.calls("curl")) if "-G" not in c["argv"])
    service, worker, service_id, worker_id = order
    assert flag(service, "--update-env-vars") == "STRAVA_WEBHOOK_ENABLED=true"
    assert flag(service, "--min") == "1"  # the service's minimum
    assert "worker-pools" in worker["argv"] and flag(worker, "--update-env-vars") == (
        "STRAVA_WEBHOOK_ENABLED=true"
    )
    assert not [a for a in worker["argv"] if a.startswith("--min") or not a]
    expected = f"STRAVA_WEBHOOK_SUBSCRIPTION_ID={fake_gcloud.STRAVA_SUBSCRIPTION_ID}"
    assert flag(service_id, "--update-env-vars") == flag(worker_id, "--update-env-vars") == expected
    log = [json.loads(line) for line in cloud.log.read_text().splitlines()]
    assert log.index(service) < next(  # the service was on before Strava was asked
        i for i, c in enumerate(log) if c["tool"] == "curl" and "-G" not in c["argv"]
    )
    assert post == 1

    # Again: nothing new at Strava, the same id.
    webhook_on(cloud)
    assert [m for m, _ in strava_calls(cloud)] == ["GET"]
    assert flag(cloud.where("update")[-1], "--update-env-vars") == expected


def test_a_new_address_moves_the_subscription(cloud: Cloud) -> None:
    set_up(cloud)
    deploy(cloud)
    webhook_on(cloud)
    webhook_on(cloud, "--public-url", "https://terminator.example.com/")
    (_, (delete, _), (post, form)) = strava_calls(cloud)
    assert (delete, post) == ("DELETE", "POST")
    assert form["callback_url"].startswith("https://terminator.example.com/api/v1/strava/webhook/")
    moved = fake_gcloud.STRAVA_SUBSCRIPTION_ID + 1
    assert flag(cloud.where("update")[-1], "--update-env-vars").endswith(f"={moved}")


def test_another_deployments_subscription_is_left_alone(cloud: Cloud) -> None:
    set_up(cloud)
    deploy(cloud)
    state = json.loads(cloud.state.read_text())
    other = {
        "id": 99,
        "callback_url": "https://other.example.com/api/v1/strava/webhook/other0123456789",
    }
    state["strava subscription"] = other
    cloud.state.write_text(json.dumps(state))
    done = webhook_on(cloud, check=False)
    assert done.returncode != 0 and "already has a webhook subscription (99" in done.stderr
    assert "other0123456789" not in done.stderr
    assert [m for m, _ in strava_calls(cloud)] == ["GET"] and not cloud.where("update")
    done = webhook_on(cloud, "--off")
    assert "left alone" in done.stdout
    assert json.loads(cloud.state.read_text())["strava subscription"] == other


def subscribed(cloud: Cloud, callback_url: str) -> dict[str, object]:
    """The Strava app with a subscription already, made elsewhere."""
    state = json.loads(cloud.state.read_text())
    state["strava subscription"] = sub = {"id": 99, "callback_url": callback_url}
    cloud.state.write_text(json.dumps(state))
    return sub


def test_an_address_without_a_token_is_shown_as_it_is(cloud: Cloud) -> None:
    set_up(cloud)
    deploy(cloud)
    subscribed(cloud, "https://other.example.com/api/v1/strava/webhook")
    done = webhook_on(cloud, check=False)
    assert done.returncode != 0
    assert "(99, for https://other.example.com/api/v1/strava/webhook)" in done.stderr


def test_the_webhook_goes_off_again(cloud: Cloud) -> None:
    set_up(cloud)
    deploy(cloud)
    webhook_on(cloud)
    webhook_on(cloud, "--off")
    assert [m for m, _ in strava_calls(cloud)] == ["GET", "DELETE"]
    service, worker = cloud.where("update")
    for c in (service, worker):
        assert flag(c, "--remove-env-vars") == (
            "STRAVA_WEBHOOK_ENABLED,STRAVA_WEBHOOK_SUBSCRIPTION_ID"
        )
    assert "strava subscription" not in json.loads(cloud.state.read_text())


def test_a_new_token_goes_in_with_the_webhook_off(cloud: Cloud) -> None:
    """The guide's order: --off, a new token, on. Without --off, the script stops at the old
    subscription; the old token back as the latest gets it going again."""
    set_up(cloud)
    deploy(cloud)
    webhook_on(cloud)
    old = cloud.secrets()["terminator-strava-webhook-verify-token"]

    def token(value: str) -> None:
        state = json.loads(cloud.state.read_text())
        state["secrets/terminator-strava-webhook-verify-token"] = value
        cloud.state.write_text(json.dumps(state))

    new = "new-token-0123456789abcdef"
    token(new)
    done = webhook_on(cloud, check=False)
    assert done.returncode != 0 and "before its token changed" in done.stderr

    token(old)
    webhook_on(cloud, "--off")
    token(new)
    webhook_on(cloud)
    sub = json.loads(cloud.state.read_text())["strava subscription"]
    assert sub["callback_url"] == f"{RUN_APP}/api/v1/strava/webhook/{new}"


def test_the_webhook_needs_the_service_deployed(cloud: Cloud) -> None:
    set_up(cloud)
    done = webhook_on(cloud, check=False)
    assert done.returncode != 0 and "run deploy.sh first" in done.stderr
    assert [m for m, _ in strava_calls(cloud)] == ["GET"] and not cloud.where("update")


def test_the_webhook_stops_if_strava_refuses(cloud: Cloud) -> None:
    set_up(cloud)
    deploy(cloud)
    done = webhook_on(cloud, check=False, FAKE_STRAVA_CODE="500")
    assert done.returncode != 0 and "HTTP 500" in done.stderr
    assert not cloud.where("update")


def test_the_webhook_stops_on_a_bad_public_url_before_doing_anything(cloud: Cloud) -> None:
    set_up(cloud)
    deploy(cloud)
    done = webhook_on(cloud, "--public-url", "http://terminator.example.com", check=False)
    assert done.returncode != 0 and "--public-url" in done.stderr
    assert not strava_calls(cloud) and not cloud.where("update")


def test_stravas_refusal_is_shown_without_the_token(cloud: Cloud) -> None:
    set_up(cloud)
    deploy(cloud)
    token = cloud.secrets()["terminator-strava-webhook-verify-token"]
    done = webhook_on(cloud, check=False, FAKE_STRAVA_POST_CODE="400")
    assert done.returncode != 0 and "HTTP 400" in done.stderr and "(fake) refused" in done.stderr
    assert token not in done.stdout + done.stderr
    assert "/strava/webhook/***" in done.stderr


def test_a_long_refusal_is_shortened_after_the_token_is_hidden(cloud: Cloud) -> None:
    """Strava's message is cut to 300 characters: a cut inside the token must show none of it."""
    set_up(cloud)
    deploy(cloud)
    token = cloud.secrets()["terminator-strava-webhook-verify-token"]

    def message(url: str) -> str:
        """Strava's message as the fake sends it and the script reads it (backslashes gone)."""
        callback = f"{url}/api/v1/strava/webhook/{token}"
        answer = {"message": "(fake) refused", "callback_url": callback}
        return json.dumps(answer, separators=(",", ":"))

    # Paddings that put the 300th character just inside the token, in its middle and at its
    # last character: a cut made before hiding it would show part of it.
    base = "https://terminator.example.com/"
    start = message(base).index(token)
    for inside in (1, len(token) // 2, len(token) - 1):
        url = base + "a" * (300 - start - inside)
        assert message(url).index(token) + inside == 300
        done = webhook_on(cloud, "--public-url", url, check=False, FAKE_STRAVA_POST_CODE="400")
        assert done.returncode != 0 and "HTTP 400" in done.stderr
        shown = done.stdout + done.stderr
        assert not any(token[i : i + 6] in shown for i in range(len(token) - 5)), inside


def test_a_secret_that_cant_be_read_stops_the_webhook_script(cloud: Cloud) -> None:
    set_up(cloud)
    deploy(cloud)
    unreadable = "--secret=terminator-strava-client-secret"
    done = webhook_on(cloud, check=False, FAKE_FAIL=unreadable)
    assert done.returncode != 0 and "couldn't read the secret" in done.stderr
    assert not strava_calls(cloud) and not cloud.where("update")
    # Teardown only warns, and goes on.
    webhook_on(cloud)
    done = cloud.run("teardown.sh", "--confirm", "my-proj", FAKE_FAIL=unreadable)
    assert "warning: couldn't check or remove" in done.stderr
    assert [m for m, _ in strava_calls(cloud)] == []
    assert not [k for k in json.loads(cloud.state.read_text()) if k.startswith("secrets/")]


def test_teardown_unsubscribes_the_strava_app(cloud: Cloud) -> None:
    set_up(cloud)
    deploy(cloud)
    webhook_on(cloud)
    cloud.run("teardown.sh", "--confirm", "my-proj")
    assert [m for m, _ in strava_calls(cloud)] == ["GET", "DELETE"]
    left = json.loads(cloud.state.read_text())
    assert not [
        k for k in left if k.startswith(("secrets/", "run ", "sql ", "strava subscription"))
    ]


def test_teardown_goes_on_if_strava_cant_be_reached(cloud: Cloud) -> None:
    set_up(cloud)
    deploy(cloud)
    webhook_on(cloud)
    done = cloud.run("teardown.sh", "--confirm", "my-proj", FAKE_STRAVA_CODE="503")
    assert "warning: couldn't check or remove" in done.stderr
    assert not [k for k in json.loads(cloud.state.read_text()) if k.startswith("secrets/")]


def test_superuser_passes_the_password_only_through_a_temporary_secret(cloud: Cloud) -> None:
    set_up(cloud)
    deploy(cloud)
    cloud.run("superuser.sh", "--email", "admin@example.com", stdin=PASSWORD + "\n")
    (created,) = cloud.where("secrets", "create", "terminator-new-user-password")
    assert created["stdin"] == PASSWORD
    (job,) = cloud.where("run", "jobs", "deploy", "terminator-admin")
    assert "NEW_USER_PASSWORD=terminator-new-user-password:latest" in flag(job, "--set-secrets")
    assert flag(job, "--args").endswith(",admin@example.com")
    argvs = " ".join(" ".join(c["argv"]) for c in cloud.calls())
    assert PASSWORD not in argvs
    assert "terminator-new-user-password" not in cloud.secrets()  # deleted again


def test_the_temporary_secret_goes_even_when_the_job_fails(cloud: Cloud) -> None:
    set_up(cloud)
    deploy(cloud)
    done = cloud.run(
        "superuser.sh", "--email", "a@example.com", stdin=PASSWORD + "\n", check=False,
        FAKE_FAIL="jobs execute",
    )  # fmt: skip
    assert done.returncode != 0
    assert "terminator-new-user-password" not in cloud.secrets()


def test_set_password_passes_the_password_only_through_a_temporary_secret(cloud: Cloud) -> None:
    set_up(cloud)
    deploy(cloud)
    done = cloud.run("set-password.sh", "--email", "ada@example.com", stdin=PASSWORD + "\n")
    assert "their logins have ended" in done.stdout.lower()
    (created,) = cloud.where("secrets", "create", "terminator-set-password")
    assert created["stdin"] == PASSWORD
    (job,) = cloud.where("run", "jobs", "deploy", "terminator-admin")
    assert "NEW_USER_PASSWORD=terminator-set-password:latest" in flag(job, "--set-secrets")
    assert flag(job, "--args") == (
        '-c,printenv NEW_USER_PASSWORD | python -m app.cli set-password "$0",ada@example.com'
    )
    assert cloud.where("run", "jobs", "execute", "terminator-admin")
    argvs = " ".join(" ".join(c["argv"]) for c in cloud.calls())
    assert PASSWORD not in argvs
    assert "terminator-set-password" not in cloud.secrets()  # deleted again


def test_set_password_refuses_bad_input_before_touching_anything(cloud: Cloud) -> None:
    set_up(cloud)
    deploy(cloud)
    done = cloud.run("set-password.sh", "--email", "a@example.com", stdin="short\n", check=False)
    assert done.returncode != 0 and not cloud.where("secrets", "create")
    done = cloud.run("set-password.sh", "--email", "not-an-email", stdin=PASSWORD, check=False)
    assert done.returncode != 0 and "needs an email address" in done.stderr


def _deploy_development(cloud: Cloud) -> None:
    cloud.run("deploy.sh", "--tag", "sha-1a2b3c4", "--environment", "development")


def test_deploy_labels_the_service_with_its_environment(cloud: Cloud) -> None:
    set_up(cloud)
    deploy(cloud)
    (service,) = cloud.where("run", "deploy", "terminator")
    assert flag(service, "--update-labels") == "environment=production"


def test_seed_makes_made_up_data_on_a_development_deployment(cloud: Cloud) -> None:
    set_up(cloud)
    _deploy_development(cloud)
    done = cloud.run(
        "seed.sh", "--email", "demo@example.com", "--days", "30", stdin=PASSWORD + "\n"
    )
    assert "log in as demo@example.com" in done.stdout.lower()
    (created,) = cloud.where("secrets", "create", "terminator-seed")
    assert created["stdin"] == PASSWORD
    (job,) = cloud.where("run", "jobs", "deploy", "terminator-admin")
    assert "NEW_USER_PASSWORD=terminator-seed:latest" in flag(job, "--set-secrets")
    assert flag(job, "--set-env-vars") == "ENVIRONMENT=development"  # no TIMEZONE set
    assert flag(job, "--args") == (
        '-c,printenv NEW_USER_PASSWORD | python -m app.cli seed "$0" --days 30,demo@example.com'
    )
    assert cloud.where("run", "jobs", "execute", "terminator-admin")
    argvs = " ".join(" ".join(c["argv"]) for c in cloud.calls())
    assert PASSWORD not in argvs
    assert "terminator-seed" not in cloud.secrets()  # deleted again


def test_seed_uses_the_deployments_time_zone(cloud: Cloud) -> None:
    set_up(cloud)
    _deploy_development(cloud)
    cloud.run("settings.sh", "TIMEZONE=America/New_York", "LOG_LEVEL=info")
    cloud.run("seed.sh", "--email", "demo@example.com", stdin=PASSWORD + "\n")
    (job,) = cloud.where("run", "jobs", "deploy", "terminator-admin")
    assert flag(job, "--set-env-vars") == "ENVIRONMENT=development,TIMEZONE=America/New_York"
    # Something that isn't a time zone name never reaches the job's settings.
    cloud.run("settings.sh", "TIMEZONE=UTC,SIGNUPS=open")
    done = cloud.run("seed.sh", "--email", "b@example.com", stdin=PASSWORD, check=False)
    assert done.returncode != 0 and "isn't a time zone name" in done.stderr


def test_seed_refuses_production_and_unlabelled_deployments(cloud: Cloud) -> None:
    set_up(cloud)
    deploy(cloud)  # production
    done = cloud.run("seed.sh", "--email", "a@example.com", stdin=PASSWORD, check=False)
    assert done.returncode != 0 and "only for a development deployment" in done.stderr
    assert "terminator is production" in done.stderr
    assert not cloud.where("secrets", "create", "terminator-seed")
    # A service deployed before 0.42.0 has no label: refused too.
    state = json.loads(cloud.state.read_text())
    state.pop("labels/run services/terminator")
    cloud.state.write_text(json.dumps(state))
    done = cloud.run("seed.sh", "--email", "a@example.com", stdin=PASSWORD, check=False)
    assert done.returncode != 0 and "not labelled development" in done.stderr
    # No service at all.
    cloud.state.write_text(json.dumps({}))
    done = cloud.run("seed.sh", "--email", "a@example.com", stdin=PASSWORD, check=False)
    assert done.returncode != 0 and "run deploy.sh first" in done.stderr


@pytest.mark.parametrize(
    ("args", "message"),
    [
        (["--email", "not-an-email"], "needs an email address"),
        (["--email", "a@example.com", "--days", "0"], "--days must be 1 to 730"),
        (["--email", "a@example.com", "--days", "731"], "--days must be 1 to 730"),
        (["--email", "a@example.com", "--days", "9,x"], "--days must be 1 to 730"),
    ],
)
def test_seed_refuses_bad_input_before_touching_anything(
    cloud: Cloud, args: list[str], message: str
) -> None:
    set_up(cloud)
    _deploy_development(cloud)
    done = cloud.run("seed.sh", *args, stdin=PASSWORD, check=False)
    assert done.returncode != 0 and message in done.stderr
    assert not cloud.where("secrets", "create", "terminator-seed")


def test_signups_chooses_who_may_sign_up_in_the_admin_job(cloud: Cloud) -> None:
    set_up(cloud)
    deploy(cloud)  # a new service: SIGNUPS=invite
    done = cloud.run("signups.sh", "open")
    assert "job's logs say who may sign up" in done.stdout
    (job,) = cloud.where("run", "jobs", "deploy", "terminator-admin")
    assert flag(job, "--command") == "python"
    assert flag(job, "--args") == "-m,app.cli,signups,open"
    # The service's own SIGNUPS, so the command reports the setting it falls back to.
    assert flag(job, "--set-env-vars") == "ENVIRONMENT=production,SIGNUPS=invite"
    assert "NEW_USER_PASSWORD" not in flag(job, "--set-secrets")  # no password, no secret
    assert "DATABASE_URL=" in flag(job, "--set-secrets")
    assert cloud.where("run", "jobs", "execute", "terminator-admin")
    assert not cloud.where("secrets", "create")
    # No restart and no deploy: the choice is in the database, read on every request.
    assert not cloud.where("run", "services", "update")
    # Without a mode, it only shows it.
    cloud.run("signups.sh")
    assert flag(cloud.where("run", "jobs", "deploy", "terminator-admin")[-1], "--args") == (
        "-m,app.cli,signups"
    )


@pytest.mark.parametrize(
    ("args", "message"),
    [
        (["anyone"], "unknown option anyone"),
        (["open", "closed"], "give one mode, not open and closed"),
    ],
)
def test_signups_refuses_bad_input_before_touching_anything(
    cloud: Cloud, args: list[str], message: str
) -> None:
    set_up(cloud)
    deploy(cloud)
    done = cloud.run("signups.sh", *args, check=False)
    assert done.returncode != 0 and message in done.stderr
    assert not cloud.where("run", "jobs", "deploy", "terminator-admin")


def test_signups_refuses_an_odd_signups_setting_and_a_missing_service(cloud: Cloud) -> None:
    set_up(cloud)
    deploy(cloud)
    cloud.run("settings.sh", "SIGNUPS=open,LOG_LEVEL=debug")  # not a mode: never sent on
    done = cloud.run("signups.sh", "closed", check=False)
    assert done.returncode != 0 and "isn't open, invite or closed" in done.stderr
    cloud.state.write_text(json.dumps({}))
    done = cloud.run("signups.sh", "closed", check=False)
    assert done.returncode != 0 and "run deploy.sh first" in done.stderr
    assert not cloud.where("run", "jobs", "deploy", "terminator-admin")


def test_superuser_refuses_a_short_password(cloud: Cloud) -> None:
    set_up(cloud)
    deploy(cloud)
    done = cloud.run("superuser.sh", "--email", "a@example.com", stdin="short\n", check=False)
    assert done.returncode != 0 and not cloud.where("secrets", "create")


def test_settings_updates_the_api_and_worker_and_guards_deploys_own(cloud: Cloud) -> None:
    cloud.run("settings.sh", "SIGNUPS=closed", "NWS_USER_AGENT=a, b", "--remove", "LOG_LEVEL")
    service, worker = cloud.where("update")
    for c in [service, worker]:
        assert flag(c, "--update-env-vars") == "^|^SIGNUPS=closed|NWS_USER_AGENT=a, b"
        assert flag(c, "--remove-env-vars") == "LOG_LEVEL"
    assert service["argv"][2:5] == ["run", "services", "update"]
    assert worker["argv"][2:5] == ["run", "worker-pools", "update"]
    owned = ["ENVIRONMENT", "SECRETS_UPDATED_AT", "STRAVA_WEBHOOK_ENABLED",
             "STRAVA_WEBHOOK_SUBSCRIPTION_ID", "SECRET_KEY", "REDIS_URL",
             "STRAVA_WEBHOOK_VERIFY_TOKEN"]  # fmt: skip
    for key in owned:  # the first and last of each list too
        assert cloud.run("settings.sh", f"{key}=x", check=False).returncode != 0, key
        assert cloud.run("settings.sh", "--remove", key, check=False).returncode != 0, key


AIRNOW = "terminator-airnow-api-key"
AIRNOW_REF = f"AIRNOW_API_KEY={AIRNOW}:latest"


def test_settings_secret_goes_to_secret_manager_and_both(cloud: Cloud) -> None:
    set_up(cloud)
    deploy(cloud)
    key = "made-up-airnow-key-0123"
    cloud.run("settings.sh", "--secret", "AIRNOW_API_KEY", stdin=key + "\n")
    assert cloud.secrets()[AIRNOW] == key
    calls = cloud.calls()
    assert not [c for c in calls if any(key in a for a in c["argv"])]  # only ever on stdin
    (grant,) = cloud.where("add-iam-policy-binding", AIRNOW)
    assert (
        flag(grant, "--member") == "serviceAccount:terminator-run@my-proj.iam.gserviceaccount.com"
    )
    state = json.loads(cloud.state.read_text())
    assert state[f"labels/secrets/{AIRNOW}"] == {"settings_for": "terminator"}
    service, worker = cloud.where("update", "--region=us-central1")
    for c in (service, worker):
        assert flag(c, "--update-secrets") == AIRNOW_REF
        assert "SECRETS_UPDATED_AT=" in flag(c, "--update-env-vars")  # a new revision reads it
    assert calls.index(grant) < calls.index(service)  # stored before either asks for it
    assert MARKER not in cloud.secrets()  # both restarted

    # The same value again: no new version, so no restart; still granted (the service account
    # may be a new one) and given to both.
    cloud.run("settings.sh", "--secret", "AIRNOW_API_KEY", stdin=key + "\n")
    assert not cloud.where("versions", "add") and not cloud.where("create")
    assert cloud.where("add-iam-policy-binding", AIRNOW)
    service, worker = cloud.where("update", "--region=us-central1")
    assert flag(service, "--update-secrets") == AIRNOW_REF
    assert not any(a.startswith("--update-env-vars") for a in service["argv"])

    # A new value is a new version, and a restart.
    cloud.run("settings.sh", "--secret", "AIRNOW_API_KEY", stdin="another-key\n")
    assert cloud.secrets()[AIRNOW] == "another-key"
    assert cloud.where("versions", "add", AIRNOW)
    (service, worker) = cloud.where("update", "--region=us-central1")
    assert "SECRETS_UPDATED_AT=" in flag(worker, "--update-env-vars")


def test_settings_secrets_several_at_once_and_with_plain_ones(cloud: Cloud) -> None:
    set_up(cloud)
    deploy(cloud)
    cloud.run(
        "settings.sh", "LOG_LEVEL=debug", "--secret", "AIRNOW_API_KEY", "--secret", "OTHER_KEY",
        stdin="first\nsecond\n",
    )  # fmt: skip
    secrets = cloud.secrets()
    assert secrets[AIRNOW] == "first" and secrets["terminator-other-key"] == "second"
    service, _ = cloud.where("update", "--region=us-central1")
    assert flag(service, "--update-secrets") == (
        f"{AIRNOW_REF},OTHER_KEY=terminator-other-key:latest"
    )
    assert flag(service, "--update-env-vars").startswith("^|^LOG_LEVEL=debug|SECRETS_UPDATED_AT=")


def test_settings_secret_values_are_only_ever_data(cloud: Cloud) -> None:
    """Values shells could read as syntax are stored as typed, and never run."""
    set_up(cloud)
    deploy(cloud)
    marker = cloud.tmp / "ran"
    value = f"!(x) -n ( ) == $(touch {marker}) * `touch {marker}` 'q\" \\"
    cloud.run("settings.sh", "--secret", "AIRNOW_API_KEY", stdin=value + "\n")
    assert cloud.secrets()[AIRNOW] == value
    assert not marker.exists()
    cloud.run("settings.sh", "--secret", "AIRNOW_API_KEY", stdin=value + "\n")  # compared too
    assert not cloud.where("versions", "add")


def test_settings_remove_secret_takes_it_off_both_then_deletes_it(cloud: Cloud) -> None:
    set_up(cloud)
    deploy(cloud)
    cloud.run("settings.sh", "--secret", "AIRNOW_API_KEY", stdin="k\n")
    cloud.run("settings.sh", "--remove-secret", "AIRNOW_API_KEY")
    calls = cloud.calls()
    service, worker = cloud.where("update", "--region=us-central1")
    for c in (service, worker):
        assert flag(c, "--remove-secrets") == "AIRNOW_API_KEY"
    (deleted,) = cloud.where("secrets", "delete", AIRNOW)
    assert calls.index(worker) < calls.index(deleted)  # nothing still uses it
    assert AIRNOW not in cloud.secrets()


@pytest.mark.parametrize(
    ("args", "stdin", "message"),
    [
        (["--secret", "SECRET_KEY"], "x\n", "set by deploy.sh, setup.sh"),
        (["--secret", "REDIS_URL"], "x\n", "set by deploy.sh, setup.sh"),
        (["--remove-secret", "DATABASE_URL"], "", "set by deploy.sh, setup.sh"),
        (["--secret", "airnow_api_key"], "x\n", "isn't a setting's name"),
        (["--secret", "AIRNOW_API_KEY"], "\n", "no value given for AIRNOW_API_KEY"),
        (["--secret", "RESTART_PENDING"], "x\n", "one of the scripts' own secrets"),
        (["--remove-secret", "RESTART_PENDING"], "", "one of the scripts' own secrets"),
        (["--secret", "NEW_USER_PASSWORD"], "x\n", "one of the scripts' own secrets"),
        (["--secret", "REDIS_CA"], "x\n", "one of the scripts' own secrets"),
        (["--bogus"], "", "--secret KEY or --remove-secret KEY"),
    ],
)
def test_settings_refuses_secrets_it_shouldnt_touch(
    cloud: Cloud, args: list[str], stdin: str, message: str
) -> None:
    set_up(cloud)
    deploy(cloud)
    before = cloud.secrets()
    done = cloud.run("settings.sh", *args, stdin=stdin, check=False)
    assert done.returncode != 0 and message in done.stderr
    assert cloud.secrets() == before and not cloud.where("update")


def test_teardown_deletes_the_secrets_settings_added_and_only_ours(cloud: Cloud) -> None:
    set_up(cloud)
    deploy(cloud)
    cloud.run("settings.sh", "--secret", "AIRNOW_API_KEY", stdin="k\n")
    # Another copy in the same project (--name other) keeps its own.
    state = json.loads(cloud.state.read_text())
    state["secrets/other-airnow-api-key"] = "theirs"
    state["labels/secrets/other-airnow-api-key"] = {"settings_for": "other"}
    cloud.state.write_text(json.dumps(state))
    cloud.run("teardown.sh", "--confirm", "my-proj")
    assert cloud.secrets() == {"other-airnow-api-key": "theirs"}


def test_teardown_stops_if_it_cant_list_the_added_secrets(cloud: Cloud) -> None:
    set_up(cloud)
    deploy(cloud)
    done = cloud.run("teardown.sh", "--confirm", "my-proj", check=False, FAKE_FAIL="secrets list")
    assert done.returncode != 0 and "couldn't list the secrets settings.sh added" in done.stderr


def test_failures_meant_to_be_ignored_are_on_every_bash(cloud: Cloud) -> None:
    """`g ... || true` (g runs gcloud inside an if) carries on, in the bash these tests run,
    /bin/bash 3.2 on macOS: an unbinding that fails doesn't stop the teardown, and a
    temporary secret that can't be deleted doesn't fail superuser.sh's exit trap."""
    set_up(cloud)
    deploy(cloud)
    done = cloud.run(
        "superuser.sh", "--email", "a@example.com", stdin=PASSWORD + "\n",
        FAKE_FAIL="secrets delete terminator-new-user-password",
    )  # fmt: skip
    assert done.returncode == 0
    cloud.run("teardown.sh", "--confirm", "my-proj", FAKE_FAIL="remove-iam-policy-binding")
    assert cloud.where("iam", "service-accounts", "delete")
    assert "iam service-accounts/terminator-run" not in json.loads(cloud.state.read_text())


def test_teardown_deletes_everything_once_confirmed(cloud: Cloud) -> None:
    set_up(cloud)
    deploy(cloud)
    refused = cloud.run("teardown.sh", check=False)  # no terminal, no --confirm
    assert refused.returncode != 0 and not cloud.where("delete")
    cloud.run("teardown.sh", "--confirm", "my-proj")
    assert json.loads(cloud.state.read_text()) == {}
    patch, delete = cloud.where("sql", "instances")[-2:]
    assert "--no-deletion-protection" in patch["argv"] and "delete" in delete["argv"]


def test_teardown_can_keep_the_database_and_the_secrets_its_data_needs(cloud: Cloud) -> None:
    set_up(cloud)
    kept = ["terminator-database-url", "terminator-token-encryption-key"]
    before = {name: cloud.secrets()[name] for name in kept}
    cloud.run("teardown.sh", "--keep-database", "--confirm", "my-proj")
    left = json.loads(cloud.state.read_text())
    assert set(left) == {
        "sql instances/terminator-db", "sql databases/terminator", *(f"secrets/{n}" for n in kept)
    }  # fmt: skip
    # Set up again: the kept database still opens, and its Strava tokens still decrypt.
    set_up(cloud)
    assert {name: cloud.secrets()[name] for name in kept} == before


def test_a_secret_typed_at_a_terminal_keeps_its_spaces() -> None:
    script = f'. "{SCRIPTS}/lib.sh"; v=$(read_secret Secret); printf "[%s]" "$v"'
    terminal, its_end = pty.openpty()
    bash = subprocess.Popen(  # noqa: S603 (our own script)
        [BASH, "-c", script], stdin=its_end, stdout=its_end, stderr=its_end,
        start_new_session=True,
    )  # fmt: skip
    seen = b""
    while b"Secret:" not in seen:
        seen += os.read(terminal, 1024)
    # bash prints the prompt a moment before it turns echo off: type once it has.
    deadline = time.monotonic() + 10
    while termios.tcgetattr(its_end)[3] & termios.ECHO:
        assert time.monotonic() < deadline, "echo never went off"
        time.sleep(0.01)
    os.close(its_end)
    os.write(terminal, b"  two  words  \n")
    while True:
        try:
            chunk = os.read(terminal, 1024)
        except OSError:  # the terminal closes when bash exits
            break
        if not chunk:
            break
        seen += chunk
    os.close(terminal)
    assert bash.wait(timeout=10) == 0
    assert b"[  two  words  ]" in seen
    assert b"two" not in seen.split(b"Secret:")[1].split(b"[")[0]  # not echoed as it's typed


def test_every_script_has_help_and_wants_a_project(cloud: Cloud) -> None:
    for script in sorted(p.name for p in SCRIPTS.glob("*.sh") if p.name != "lib.sh"):
        helped = subprocess.run(  # noqa: S603 (our own scripts)
            [BASH, str(SCRIPTS / script), "--help"], capture_output=True, text=True,
            env=cloud.env, check=False,
        )  # fmt: skip
        assert helped.returncode == 0 and "Usage:" in helped.stdout, script
        bare = subprocess.run(  # noqa: S603 (our own scripts)
            [BASH, str(SCRIPTS / script), "--region", "x"], capture_output=True, text=True,
            env=cloud.env, check=False,
        )  # fmt: skip
        assert bare.returncode != 0 and "--project is required" in bare.stderr, script


GLOBAL = {"--project", "--quiet", "--format", "--help"}


@pytest.mark.skipif(
    not os.environ.get("GCLOUD_HELP_CHECK") or shutil.which("gcloud") is None,
    reason="set GCLOUD_HELP_CHECK=1, with gcloud installed",
)
def test_every_gcloud_command_and_flag_exists(cloud: Cloud) -> None:
    """Each command the scripts run, checked against the installed gcloud's own help (offline)."""
    used: dict[tuple[str, ...], set[str]] = {}

    def collect(run: Callable[[], object]) -> None:
        run()
        for c in cloud.calls():
            words = [a for a in c["argv"] if not a.startswith("-") and a != "my-proj"]
            verb = next(i for i, w in enumerate(words) if w in fake_gcloud.VERBS)
            path = tuple(words[: verb + 1])
            flags = {a.split("=", 1)[0] for a in c["argv"] if a.startswith("--")} - GLOBAL
            used.setdefault(path, set()).update(flags)

    collect(lambda: set_up(cloud))
    collect(lambda: deploy(cloud))
    collect(lambda: deploy(cloud, "--min-instances", "0", "--max-instances", "2"))
    collect(lambda: deploy(cloud, "--scaling", "1"))
    collect(lambda: cloud.run("superuser.sh", "--email", "a@example.com", stdin=PASSWORD))
    collect(lambda: cloud.run("set-password.sh", "--email", "a@example.com", stdin=PASSWORD))
    collect(lambda: _deploy_development(cloud))
    collect(lambda: cloud.run("seed.sh", "--email", "a@example.com", stdin=PASSWORD))
    collect(lambda: cloud.run("signups.sh", "open"))
    collect(lambda: cloud.run("settings.sh", "A=b", "--remove", "C"))
    collect(lambda: cloud.run("settings.sh", "--secret", "D_KEY", stdin="d\n"))
    collect(lambda: cloud.run("settings.sh", "--remove-secret", "D_KEY"))
    collect(lambda: _apns(cloud))
    collect(lambda: cloud.run("apns.sh", "--check", "--sandbox"))  # needs the key: before --remove
    collect(lambda: cloud.run("apns.sh", "--remove"))
    collect(lambda: cloud.run("strava-webhook.sh"))
    collect(lambda: cloud.run("strava-webhook.sh", "--off"))
    collect(lambda: cloud.run("teardown.sh", "--confirm", "my-proj"))
    real = {k: v for k, v in os.environ.items() if k not in {"FAKE_LOG", "FAKE_STATE"}}
    missing = []
    for path, flags in sorted(used.items()):
        help_text = subprocess.run(  # noqa: S603 (gcloud's own help, offline)
            ["gcloud", *path, "--help"],  # noqa: S607
            capture_output=True,
            text=True,
            env=real,
            check=True,
        ).stdout
        for f in flags:
            negated = f.startswith("--no-") and f"--[no-]{f[5:]}" in help_text
            if f not in help_text and f"--[no-]{f[2:]}" not in help_text and not negated:
                missing.append(f"gcloud {' '.join(path)} {f}")
    assert not missing


# --- Defaults from local.env ------------------------------------------------------------------


def _project_region_service(cloud: Cloud) -> tuple[str, str, str]:
    """What settings.sh acted on: gcloud's --project, the --region and the service's name."""
    (call,) = cloud.where("services", "update")
    argv = call["argv"]
    project = argv[argv.index("--project") + 1]
    return project, flag(call, "--region"), argv[argv.index("update") + 1]


def test_defaults_come_from_local_env(cloud: Cloud) -> None:
    cloud.local_env.write_text(
        '# my project\n\nPROJECT=file-proj\r\nREGION="europe-west1"\n  # indented comment\n'
        "NAME=club\n"
    )
    done = cloud.run("settings.sh", "A=b", base=False)
    assert _project_region_service(cloud) == ("file-proj", "europe-west1", "club")
    # It says so, every time, so a default never acts on a project unnoticed.
    assert "Using project, region, name from" in done.stderr
    assert "project file-proj, region europe-west1" in done.stderr


def test_arguments_win_over_local_env(cloud: Cloud) -> None:
    cloud.local_env.write_text("PROJECT=file-proj\nREGION=europe-west1\nNAME=club\n")
    done = cloud.run("settings.sh", "A=b", "--name", "other")  # BASE's project and region
    assert _project_region_service(cloud) == ("my-proj", "us-central1", "other")
    assert "Using" not in done.stderr  # nothing came from the file


def test_some_from_local_env(cloud: Cloud) -> None:
    cloud.local_env.write_text("PROJECT=file-proj\n")
    done = cloud.run("settings.sh", "A=b", "--region", "asia-east1", base=False)
    assert _project_region_service(cloud) == ("file-proj", "asia-east1", "terminator")
    assert "Using project from" in done.stderr


def test_public_url_from_local_env(cloud: Cloud) -> None:
    set_up(cloud)
    cloud.local_env.write_text("PUBLIC_URL=https://terminator.example.com/\n")
    done = cloud.run("deploy.sh", "--version", "0.25.0")
    (service,) = [c for c in cloud.calls() if c["argv"][2:4] == ["run", "deploy"]]
    redirect = "STRAVA_REDIRECT_URI=https://terminator.example.com/api/v1/strava/callback"
    assert redirect in flag(service, "--update-env-vars")
    assert "Using public URL https://terminator.example.com/ from" in done.stderr
    # --public-url wins over it.
    cloud.run("deploy.sh", "--version", "0.25.0", "--public-url", "https://other.example.com")
    (service,) = [c for c in cloud.calls() if c["argv"][2:4] == ["run", "deploy"]]
    assert "https://other.example.com/api/v1/strava/callback" in flag(service, "--update-env-vars")


def test_scaling_from_local_env(cloud: Cloud) -> None:
    """SCALING= (1 for Prometheus) is the default for --scaling, set every deploy, the first one
    included; --scaling wins over it."""
    set_up(cloud)
    cloud.local_env.write_text("SCALING=1\n")

    def service_of(*args: str) -> tuple[Call, str]:
        done = cloud.run("deploy.sh", "--version", "0.25.0", *args)
        call = next(c for c in cloud.calls() if c["argv"][2:4] == ["run", "deploy"])
        return call, done.stderr

    service, stderr = service_of()
    assert _scaling_flags(service) == ["--scaling=1"]  # a new service, but the file says 1
    assert "Using scaling 1 from" in stderr
    service, stderr = service_of()
    assert _scaling_flags(service) == ["--scaling=1"]  # every deploy
    service, stderr = service_of("--scaling", "auto")
    assert _scaling_flags(service) == ["--scaling=auto"] and "Using scaling" not in stderr


def test_a_bad_public_url_in_local_env_doesnt_stop_turning_the_webhook_off(cloud: Cloud) -> None:
    set_up(cloud)
    deploy(cloud)
    cloud.local_env.write_text("PUBLIC_URL=http://terminator.example.com\n")
    done = cloud.run("strava-webhook.sh", "--off", check=False)
    assert done.returncode == 0, done.stderr
    assert "The webhook is off" in done.stdout


def test_a_bad_public_url_in_local_env_stops_deploy(cloud: Cloud) -> None:
    set_up(cloud)
    cloud.local_env.write_text("PUBLIC_URL=http://terminator.example.com\n")
    done = cloud.run("deploy.sh", "--version", "0.25.0", check=False)
    assert done.returncode != 0 and "must be an https:// address" in done.stderr
    assert cloud.where("deploy") == []


@pytest.mark.parametrize(
    ("content", "message"),
    [
        ("PROJECT file-proj\n", "line 1: expected KEY=value"),
        ("PROJECT=p\nREGION=r\nTOKEN_ENCRYPTION_KEY=x\n", "line 3: TOKEN_ENCRYPTION_KEY isn't"),
        ("PROJECT=p  # mine\n", "line 1: no spaces"),
        ("project=p\n", "line 1: expected KEY=value"),
        ("PROJECT=p\nREGION=r\nSCALING=0\n", "line 3: SCALING must be auto or a whole"),
        ("PROJECT=p\nREGION=r\nSCALING=two\n", "line 3: SCALING must be auto or a whole"),
    ],
)
def test_a_bad_local_env_stops_it(cloud: Cloud, content: str, message: str) -> None:
    cloud.local_env.write_text(content)
    done = cloud.run("settings.sh", "A=b", base=False, check=False)
    assert done.returncode != 0 and message in done.stderr
    assert cloud.calls() == []


def test_local_env_is_read_not_run(cloud: Cloud) -> None:
    marker = cloud.tmp / "ran"
    cloud.local_env.write_text(f"PROJECT=$(touch {marker})\nREGION=r\n")
    cloud.run("settings.sh", "A=b", base=False, check=False)
    assert not marker.exists()


def test_without_local_env_project_is_required(cloud: Cloud) -> None:
    done = cloud.run("settings.sh", "A=b", base=False, check=False)
    assert done.returncode != 0
    assert "--project is required, or PROJECT= in" in done.stderr


def test_teardown_still_asks_for_the_project(cloud: Cloud) -> None:
    """A default never stands in for typing the project to tear it down."""
    cloud.local_env.write_text("PROJECT=file-proj\nREGION=europe-west1\n")
    done = cloud.run("teardown.sh", base=False, check=False)
    assert done.returncode != 0 and "--confirm file-proj" in done.stderr
    assert cloud.where("delete") == []


def test_local_env_is_ignored_by_git() -> None:
    """local.env, and any other deployment's file there (--env-file scripts/gcp/dev.env)."""
    ignored = subprocess.run(
        ["git", "check-ignore", "scripts/gcp/local.env", "scripts/gcp/dev.env"],  # noqa: S607
        cwd=ROOT,
        check=False,
        capture_output=True,
        text=True,
    )
    assert ignored.stdout.split() == ["scripts/gcp/local.env", "scripts/gcp/dev.env"]
    assert (SCRIPTS / "local.env.example").exists()


# --- A development deployment (docs/deploy/google-cloud.md) --------------------------------


def _service(cloud: Cloud) -> Call:
    (service,) = [c for c in cloud.calls() if c["argv"][2:4] == ["run", "deploy"]]
    return service


def test_deploy_runs_a_commits_image_as_a_development_server(cloud: Cloud) -> None:
    set_up(cloud)
    done = cloud.run("deploy.sh", "--tag", "sha-1a2b3c4", "--environment", "development")
    image = "us-central1-docker.pkg.dev/my-proj/terminator-ghcr/jzucker2/terminator:sha-1a2b3c4"
    for c in cloud.where("deploy"):  # the migrations job, the service and the worker pool
        assert flag(c, "--image") == image
        assert "ENVIRONMENT=development" in flag(
            c, "--set-env-vars" if "jobs" in c["argv"] else "--update-env-vars"
        )
    assert "Deployed sha-1a2b3c4 (development)" in done.stdout
    assert "its own Strava API application" in done.stdout
    assert "warning" not in done.stderr


def test_a_release_deploys_as_production(cloud: Cloud) -> None:
    done = cloud.run("setup.sh", "--strava-client-id", "12345", stdin=STRAVA_SECRET + "\n")
    assert "--version <release, e.g. 0.25.0>" in done.stdout and "--env-file" not in done.stdout
    deploy(cloud)
    assert "ENVIRONMENT=production" in flag(_service(cloud), "--update-env-vars")
    assert "Strava API application" not in cloud.run("deploy.sh", "--version", "0.25.0").stdout


def test_deploying_a_commit_as_production_warns(cloud: Cloud) -> None:
    set_up(cloud)
    done = cloud.run("deploy.sh", "--tag", "sha-1a2b3c4")
    assert "warning: sha-1a2b3c4 isn't a release" in done.stderr
    assert "ENVIRONMENT=production" in flag(_service(cloud), "--update-env-vars")


@pytest.mark.parametrize(
    ("args", "message"),
    [
        (["--tag", "latest"], "--tag must be a commit's image"),
        (["--tag", "sha-XYZ1234"], "--tag must be a commit's image"),
        (["--tag", "sha-123"], "--tag must be a commit's image"),
        (["--tag", "sha-1a2b3c4", "--version", "0.25.0"], "--version or --tag, not both"),
        (["--version", "0.25.0", "--environment", "staging"], "--environment must be"),
    ],
)
def test_deploy_refuses_bad_tags_and_environments(
    cloud: Cloud, args: list[str], message: str
) -> None:
    set_up(cloud)
    done = cloud.run("deploy.sh", *args, check=False)
    assert done.returncode != 0 and message in done.stderr
    assert cloud.where("deploy") == []


def test_env_file_names_another_deployments_defaults(cloud: Cloud) -> None:
    """--env-file reads a file of its own (scripts/gcp/dev.env), in place of local.env, with
    ENVIRONMENT= as deploy.sh's default for --environment."""
    cloud.local_env.write_text("PROJECT=my-proj\nREGION=us-central1\n")  # production's
    dev = cloud.tmp / "dev.env"
    dev.write_text(
        "PROJECT=my-proj\nREGION=us-central1\nNAME=terminator-dev\nENVIRONMENT=development\n"
    )
    done = cloud.run("setup.sh", "--env-file", str(dev), "--strava-client-id", "67890",
                     base=False, stdin=STRAVA_SECRET + "\n")  # fmt: skip
    assert "terminator-dev-secret-key" in cloud.secrets()
    # What it says to run next reads the same file (never production's local.env), and runs a
    # commit's image.
    assert f"--name terminator-dev --env-file {dev}" in done.stdout
    assert "--tag sha-<commit, from 0.40.0 on>" in done.stdout and "--version" not in done.stdout
    done = cloud.run("deploy.sh", "--env-file", str(dev), "--tag", "sha-1a2b3c4", base=False)
    service = _service(cloud)
    assert service["argv"][4] == "terminator-dev"
    assert "ENVIRONMENT=development" in flag(service, "--update-env-vars")
    assert "Using environment development from" in done.stderr
    hint = "superuser.sh --project my-proj --region us-central1 \\\n    --name terminator-dev"
    assert f"{hint} --env-file {dev}" in done.stdout
    # --environment wins over the file.
    cloud.run("deploy.sh", "--env-file", str(dev), "--tag", "sha-1a2b3c4",
              "--environment", "production", base=False)  # fmt: skip
    assert "ENVIRONMENT=production" in flag(_service(cloud), "--update-env-vars")


def test_a_missing_env_file_stops_it(cloud: Cloud) -> None:
    """A file asked for by name must be there: else the defaults would be another deployment's."""
    cloud.local_env.write_text("PROJECT=my-proj\nREGION=us-central1\n")
    done = cloud.run(
        "settings.sh", "--env-file", str(cloud.tmp / "dev.env"), "A=b", base=False, check=False
    )
    assert done.returncode != 0 and "no file" in done.stderr
    assert cloud.calls() == []


def test_a_bad_environment_in_an_env_file_stops_it(cloud: Cloud) -> None:
    cloud.local_env.write_text("PROJECT=p\nREGION=r\nENVIRONMENT=staging\n")
    done = cloud.run("settings.sh", "A=b", base=False, check=False)
    assert done.returncode != 0
    assert "line 3: ENVIRONMENT must be production or development" in done.stderr


# --- apns.sh ----------------------------------------------------------------------------------

# A made-up key in a .p8's shape (the header is split so secret scanners don't take this file for
# a key; the body is plain base64, nothing real).
P8_LINES = ["-----BEGIN " + "PRIVATE KEY-----", "AAAAAAAAAAAAAAAAAAAAAAAAAAAA", "AA==",
            "-----END " + "PRIVATE KEY-----"]  # fmt: skip
P8_ONE_LINE = "\\n".join(P8_LINES)  # as the app reads it: each line break written \n
APNS = "terminator-apns-key"
APNS_SETTINGS = (
    "^|^APNS_KEY_ID=ABC123DEFG|APNS_TEAM_ID=TEAM123456|APNS_TOPIC=com.example.terminator"
)


def _p8(cloud: Cloud, name: str = "AuthKey_ABC123DEFG.p8", text: str | None = None) -> Path:
    path = cloud.tmp / name
    path.write_text("\n".join(P8_LINES) + "\n" if text is None else text)
    return path


def _apns(cloud: Cloud, *args: str, key: Path | None = None, check: bool = True):
    key = key or _p8(cloud)
    return cloud.run(
        "apns.sh", "--key-file", str(key), "--team-id", "TEAM123456",
        "--topic", "com.example.terminator", *args, check=check,
    )  # fmt: skip


def test_apns_stores_the_key_and_sets_the_ids_on_both(cloud: Cloud) -> None:
    set_up(cloud)
    deploy(cloud)
    _apns(cloud)
    assert cloud.secrets()[APNS] == P8_ONE_LINE
    assert not [c for c in cloud.calls() if any("AAAAAAAA" in a for a in c["argv"])]  # stdin only
    state = json.loads(cloud.state.read_text())
    assert state[f"labels/secrets/{APNS}"] == {"settings_for": "terminator"}  # teardown deletes it
    service, worker = cloud.where("update", "--region=us-central1")
    assert service["argv"][2:5] == ["run", "services", "update"]
    assert worker["argv"][2:5] == ["run", "worker-pools", "update"]
    for c in (service, worker):
        assert flag(c, "--update-secrets") == f"APNS_KEY={APNS}:latest"
        assert flag(c, "--update-env-vars").startswith(APNS_SETTINGS + "|SECRETS_UPDATED_AT=")
    assert MARKER not in cloud.secrets()  # both started again with it

    # Again with the same key, from a file with Windows line endings: nothing new to store.
    crlf = _p8(cloud, "AuthKey_ABC123DEFG.p8", "\r\n".join(P8_LINES) + "\r\n")
    _apns(cloud, key=crlf)
    assert not cloud.where("versions", "add")
    service, _ = cloud.where("update", "--region=us-central1")
    assert flag(service, "--update-env-vars") == APNS_SETTINGS


def test_apns_key_id_from_the_option(cloud: Cloud) -> None:
    set_up(cloud)
    deploy(cloud)
    _apns(cloud, "--key-id", "ZYX987WVUT", key=_p8(cloud, "push-key.p8"))
    service, _ = cloud.where("update", "--region=us-central1")
    assert "APNS_KEY_ID=ZYX987WVUT|" in flag(service, "--update-env-vars")


@pytest.mark.parametrize(
    ("name", "text", "args", "message"),
    [
        ("push-key.p8", None, [], "can't tell the key id"),
        ("AuthKey_ABC123DEFG.p8", "not a key\n", [], "isn't an APNs key"),
        ("AuthKey_ABC123DEFG.p8", "\n".join([*P8_LINES[:1], "not base64!", *P8_LINES[3:]]), [],
         "aren't base64"),
        ("AuthKey_ABC123DEFG.p8", None, ["--team-id", "team"], "--team-id must be"),
        ("AuthKey_ABC123DEFG.p8", None, ["--topic", "terminator"], "--topic must be a bundle id"),
        ("AuthKey_ABC123DEFG.p8", None, ["--key-id", "short"], "--key-id must be"),
    ],
)  # fmt: skip
def test_apns_refuses_what_isnt_right(cloud: Cloud, name, text, args, message) -> None:
    done = _apns(cloud, *args, key=_p8(cloud, name, text), check=False)
    assert done.returncode != 0 and message in done.stderr
    assert not cloud.where("update") and not cloud.where("secrets")


def test_apns_needs_its_arguments(cloud: Cloud) -> None:
    for args, message in (
        ([], "--key-file is required"),
        (["--key-file", str(cloud.tmp / "missing.p8")], "can't read"),
        (["--key-file", str(_p8(cloud))], "--team-id is required"),
        (["--key-file", str(_p8(cloud)), "--team-id", "TEAM123456"], "--topic is required"),
        (["--remove", "--team-id", "TEAM123456"], "--remove takes nothing else"),
    ):
        done = cloud.run("apns.sh", *args, check=False)
        assert done.returncode != 0 and message in done.stderr, args


def test_apns_remove_takes_all_four_off(cloud: Cloud) -> None:
    set_up(cloud)
    deploy(cloud)
    _apns(cloud)
    cloud.run("apns.sh", "--remove")
    for c in cloud.where("update", "--region=us-central1"):
        assert flag(c, "--remove-secrets") == "APNS_KEY"
        assert flag(c, "--remove-env-vars") == "APNS_KEY_ID,APNS_TEAM_ID,APNS_TOPIC"
    assert APNS not in cloud.secrets()


def test_apns_on_another_deployment_with_its_env_file(cloud: Cloud) -> None:
    """--env-file (a development deployment's) reaches settings.sh: that deployment's services."""
    cloud.local_env.write_text("PROJECT=my-proj\nREGION=us-central1\n")  # production's
    dev = cloud.tmp / "dev.env"
    dev.write_text(
        "PROJECT=my-proj\nREGION=us-central1\nNAME=terminator-dev\nENVIRONMENT=development\n"
    )
    cloud.run(
        "apns.sh", "--env-file", str(dev), "--key-file", str(_p8(cloud)),
        "--team-id", "TEAM123456", "--topic", "com.example.terminator.dev", base=False,
    )  # fmt: skip
    service, worker = cloud.where("update", "--region=us-central1")
    assert service["argv"][5] == "terminator-dev" and worker["argv"][5] == "terminator-dev-worker"
    assert "terminator-dev-apns-key" in cloud.secrets()
    assert "APNS_TOPIC=com.example.terminator.dev" in flag(service, "--update-env-vars")


def _check_job(cloud: Cloud) -> tuple[Call, Call]:
    (deployed,) = cloud.where("jobs", "deploy", "terminator-admin")
    (executed,) = cloud.where("jobs", "execute", "terminator-admin")
    return deployed, executed


def test_apns_check_asks_apple_in_the_admin_job(cloud: Cloud) -> None:
    """--check alone runs `app.cli apns-check` with the service's APNs settings and Redis."""
    set_up(cloud)
    deploy(cloud)
    _apns(cloud)
    done = cloud.run("apns.sh", "--check")
    assert "Apple (production) accepts the key." in done.stdout
    assert not cloud.where("update") and not cloud.where("secrets", "versions")  # changes nothing
    deployed, executed = _check_job(cloud)
    assert flag(deployed, "--command") == "python"
    assert flag(deployed, "--args") == "-m,app.cli,apns-check"
    assert flag(deployed, "--set-secrets").endswith(f",APNS_KEY={APNS}:latest")
    assert "REDIS_URL=terminator-redis-url:latest" in flag(deployed, "--set-secrets")
    assert flag(deployed, "--set-env-vars") == (
        "ENVIRONMENT=production,APNS_KEY_ID=ABC123DEFG,APNS_TEAM_ID=TEAM123456,"
        "APNS_TOPIC=com.example.terminator"
    )
    assert flag(deployed, "--vpc-egress") == "private-ranges-only"  # Redis is on the VPC
    assert flag(deployed, "--max-retries") == "0"
    assert "--wait" in executed["argv"]


def test_apns_check_after_setting_it_up_and_in_the_sandbox(cloud: Cloud) -> None:
    set_up(cloud)
    deploy(cloud)
    done = _apns(cloud, "--check", "--sandbox")
    assert "Apple (the sandbox) accepts the key." in done.stdout
    assert cloud.secrets()[APNS] == P8_ONE_LINE  # set up first
    deployed, _ = _check_job(cloud)
    assert flag(deployed, "--args") == "-m,app.cli,apns-check,--sandbox"


def test_apns_check_says_where_to_look_when_apple_refuses(cloud: Cloud) -> None:
    set_up(cloud)
    deploy(cloud)
    _apns(cloud)
    done = cloud.run("apns.sh", "--check", check=False, FAKE_FAIL="execute terminator-admin")
    assert done.returncode != 0
    assert "refused the key, or couldn't be reached" in done.stderr
    assert 'resource.labels.job_name="terminator-admin"' in done.stderr


def test_apns_check_needs_it_set_up(cloud: Cloud) -> None:
    set_up(cloud)
    deploy(cloud)
    done = cloud.run("apns.sh", "--check", check=False)
    assert done.returncode != 0 and "aren't set up on terminator" in done.stderr
    assert not cloud.where("jobs", "deploy", "terminator-admin")
    for args, message in (
        (["--sandbox"], "--sandbox goes with --check"),
        (["--remove", "--check"], "--remove takes nothing else"),
    ):
        done = cloud.run("apns.sh", *args, check=False)
        assert done.returncode != 0 and message in done.stderr, args
