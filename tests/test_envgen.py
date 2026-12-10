"""python -m app.envgen: settings for a server, with fresh secrets, as JSON or .env lines."""

import json
import subprocess
import sys

from cryptography.fernet import Fernet

from app import envgen
from app.core.version import get_version

EXAMPLE = """\
# a comment
TERMINATOR_VERSION=0.1.0
SECRET_KEY=
TOKEN_ENCRYPTION_KEY=change-me
POSTGRES_PASSWORD=
POSTGRES_USER=app
STRAVA_CLIENT_ID=
TIMEZONE="America/New_York"
# STRAVA_WEBHOOK_VERIFY_TOKEN=
"""


def test_fills_in_secrets_and_the_version():
    values = envgen.generate(EXAMPLE)
    assert list(values) == [
        "TERMINATOR_VERSION",
        "SECRET_KEY",
        "TOKEN_ENCRYPTION_KEY",
        "POSTGRES_PASSWORD",
        "POSTGRES_USER",
        "STRAVA_CLIENT_ID",
        "TIMEZONE",
    ]  # in order; commented-out settings left out
    assert values["TERMINATOR_VERSION"] == get_version()
    assert len(values["SECRET_KEY"]) == 64
    Fernet(values["TOKEN_ENCRYPTION_KEY"].encode())  # a valid key
    assert values["POSTGRES_PASSWORD"].isalnum()
    assert (values["POSTGRES_USER"], values["STRAVA_CLIENT_ID"]) == ("app", "")
    assert values["TIMEZONE"] == "America/New_York"
    assert envgen.generate(EXAMPLE)["SECRET_KEY"] != values["SECRET_KEY"]  # fresh every run


def test_keeps_secrets_already_set():
    assert envgen.generate("SECRET_KEY=mine\n")["SECRET_KEY"] == "mine"


def test_env_format_keeps_the_example_and_fills_in_secrets():
    values = envgen.generate(EXAMPLE)
    out = envgen.render(EXAMPLE, values, "env")
    assert envgen.parse(out) == values
    assert out.startswith("# a comment\n") and "# STRAVA_WEBHOOK_VERIFY_TOKEN=\n" in out
    assert 'TIMEZONE="America/New_York"' in out  # unchanged lines kept as written


def test_dev_example_makes_a_working_env():
    text = (envgen.ROOT / ".env.example").read_text()
    values = envgen.parse(envgen.render(text, envgen.generate(text), "env"))
    assert values["SECRET_KEY"] != "change-me"
    Fernet(values["TOKEN_ENCRYPTION_KEY"].encode())
    # The dev database password matches the DATABASE_URL beside it, so it stays as it is.
    assert values["POSTGRES_PASSWORD"] == envgen.parse(text)["POSTGRES_PASSWORD"]


def test_command_reads_the_deploy_example(tmp_path):
    run = subprocess.run(
        [sys.executable, "-m", "app.envgen"], capture_output=True, text=True, check=True
    )
    values = json.loads(run.stdout)
    assert values["SIGNUPS"] == "invite" and values["SECRET_KEY"]
    assert envgen.main(["--from", str(tmp_path / "nope")]) == 1


def test_secret_prints_one_fresh_value():
    def run(name: str) -> str:
        done = subprocess.run(  # noqa: S603 (our own module)
            [sys.executable, "-m", "app.envgen", "--secret", name],
            capture_output=True, text=True, check=True,
        )  # fmt: skip
        return done.stdout

    token = run("STRAVA_WEBHOOK_VERIFY_TOKEN")
    assert token.endswith("\n") and len(token.splitlines()) == 1
    assert len(token.strip()) == 32 and token.strip() != run("STRAVA_WEBHOOK_VERIFY_TOKEN").strip()
    from app.core.config import WEBHOOK_TOKEN

    assert WEBHOOK_TOKEN.fullmatch(token.strip())  # what Settings wants of it
    Fernet(run("TOKEN_ENCRYPTION_KEY").strip().encode())
    refused = subprocess.run(
        [sys.executable, "-m", "app.envgen", "--secret", "STRAVA_CLIENT_SECRET"],
        capture_output=True, text=True, check=False,
    )  # fmt: skip
    assert refused.returncode != 0 and not refused.stdout
