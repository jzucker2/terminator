"""Keeping commits and pushes off master and main: the git hooks in .githooks (run in a scratch
repo with a local "remote") and the Claude Code hook that turns them on and refuses commands
that would skip or replace them (.claude/hooks/protect-master.sh)."""

# It runs git and our own hook script throughout, with fixed arguments: nothing untrusted.
# ruff: noqa: S603, S607

import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
CLAUDE_HOOK = ROOT / ".claude" / "hooks" / "protect-master.sh"

pytestmark = pytest.mark.skipif(
    not (shutil.which("git") and shutil.which("jq") and shutil.which("bash")),
    reason="needs git, jq and bash",
)


# --- The Claude Code hook --------------------------------------------------------------


def claude_hook(command: str, repo: Path) -> int:
    payload = json.dumps({"tool_input": {"command": command}})
    env = {**os.environ, "CLAUDE_PROJECT_DIR": str(repo)}
    done = subprocess.run(
        [str(CLAUDE_HOOK)], input=payload, text=True, capture_output=True, env=env, check=False
    )
    return done.returncode


@pytest.fixture
def clone(tmp_path) -> Path:
    repo = tmp_path / "clone"
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    return repo


@pytest.mark.parametrize(
    "command",
    [
        "git commit --no-verify -m x",
        "git commit -n -m x",
        "git commit -an -m x",
        'git commit -nm "x"',
        "git -C ../other commit -n",
        "cd /tmp && git push --no-verify origin feat",
        "git commit \\\n  --no-verify -m x",  # a continued line
        "git \\\n  -c core.hooksPath=/dev/null commit -m x",
        "git -c core.hooksPath=/dev/null push origin feat",
        "git config core.hooksPath x",
        "git -c core.hookspath=/dev/null commit -m x",  # config keys ignore case
        "git -c CORE.HOOKSPATH=/dev/null commit -m x",
        "GIT_CONFIG_COUNT=1 GIT_CONFIG_KEY_0=core.hooksPath GIT_CONFIG_VALUE_0=x git commit",
        "/usr/bin/git commit --no-verify",
    ],
)
def test_refuses_ways_around_the_git_hooks(clone, command):
    assert claude_hook(command, clone) == 2


@pytest.mark.parametrize(
    "command",
    [
        "git status",
        'git commit -m "fix: x"',
        "git commit --amend --no-edit",
        "git log -n 5",
        "git push -u origin feat",
        # Text that mentions them without running git.
        "python3 - <<'EOF'\ns = 'make install sets core.hooksPath; never --no-verify'\nEOF",
        "ls .githooks",
    ],
)
def test_lets_ordinary_commands_through(clone, command):
    assert claude_hook(command, clone) == 0


def test_turns_the_git_hooks_on(clone):
    claude_hook("git status", clone)
    path = subprocess.run(
        ["git", "-C", str(clone), "config", "--get", "core.hooksPath"],
        capture_output=True,
        text=True,
        check=True,
    )
    assert path.stdout.strip() == ".githooks"


# --- The git hooks ---------------------------------------------------------------------


def git(repo: Path, *args: str) -> int:
    return subprocess.run(
        ["git", "-C", str(repo), *args], capture_output=True, check=False
    ).returncode


@pytest.fixture
def work(tmp_path) -> Path:
    """A clone on master with one commit, the repo's hooks installed, and a bare remote."""
    remote, repo = tmp_path / "remote.git", tmp_path / "work"
    subprocess.run(["git", "init", "-q", "--bare", str(remote)], check=True)
    subprocess.run(["git", "init", "-q", "-b", "master", str(repo)], check=True)
    for key, value in (("user.email", "t@example.com"), ("user.name", "t")):
        git(repo, "config", key, value)
    assert git(repo, "commit", "-q", "--allow-empty", "-m", "init") == 0
    git(repo, "remote", "add", "origin", str(remote))
    for hook in ("pre-commit", "pre-push"):
        shutil.copy(ROOT / ".githooks" / hook, repo / ".git" / "hooks" / hook)
    return repo


def remote_branches(repo: Path) -> set[str]:
    out = subprocess.run(
        ["git", "-C", str(repo), "ls-remote", "--heads", "origin"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    return {line.split("refs/heads/")[1] for line in out.splitlines()}


def test_no_commits_on_master_or_main(work):
    assert git(work, "commit", "--allow-empty", "-m", "x") == 1
    git(work, "switch", "-q", "-c", "main")
    assert git(work, "commit", "--allow-empty", "-m", "x") == 1
    git(work, "switch", "-q", "-c", "feat")
    # A message that talks about pushing to master is just a message.
    assert git(work, "commit", "--allow-empty", "-m", "git push origin master") == 0


@pytest.mark.parametrize(
    "refspec", ["master", "HEAD:master", "refs/heads/master", "feat:main", "HEAD:refs/heads/main"]
)
def test_no_pushes_to_master_or_main(work, refspec):
    git(work, "switch", "-q", "-c", "feat")
    assert git(work, "push", "origin", refspec) == 1
    assert remote_branches(work) == set()


def test_other_branches_push(work):
    git(work, "switch", "-q", "-c", "feat")
    assert git(work, "push", "origin", "feat") == 0
    assert git(work, "push", "origin", "master:copy-of-master") == 0  # only the target counts
    assert remote_branches(work) == {"feat", "copy-of-master"}
