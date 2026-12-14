"""Keeping commits and pushes off master and main locally: the git hooks in .githooks (run in a
scratch repo with a local "remote"), and the Claude Code and Codex hooks that turn them on in a
clone (both .claude/hooks/protect-master.sh). GitHub's branch protection on master is the real
gate."""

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
    not (shutil.which("git") and shutil.which("bash")), reason="needs git and bash"
)


def git(repo: Path, *args: str) -> int:
    return subprocess.run(
        ["git", "-C", str(repo), *args], capture_output=True, check=False
    ).returncode


def test_the_claude_code_hook_turns_the_git_hooks_on(tmp_path):
    repo = tmp_path / "clone"
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    env = {**os.environ, "CLAUDE_PROJECT_DIR": str(repo)}
    subprocess.run([str(CLAUDE_HOOK)], input="{}", text=True, env=env, check=True)
    path = subprocess.run(
        ["git", "-C", str(repo), "config", "--get", "core.hooksPath"],
        capture_output=True,
        text=True,
        check=True,
    )
    assert path.stdout.strip() == ".githooks"


def _session_start_command(config: Path) -> str:
    [entry] = json.loads(config.read_text())["hooks"]["SessionStart"]
    [hook] = entry["hooks"]
    return str(hook["command"])


def test_the_codex_hook_runs_the_same_script_from_anywhere_in_a_clone(tmp_path):
    """.codex/hooks.json finds the shared script from the clone's root (no absolute path, no
    copy of it), and the script works without Claude Code's CLAUDE_PROJECT_DIR."""
    command = _session_start_command(ROOT / ".codex" / "hooks.json")
    repo = tmp_path / "clone"
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    (repo / ".claude" / "hooks").mkdir(parents=True)
    shutil.copy(CLAUDE_HOOK, repo / ".claude" / "hooks" / "protect-master.sh")
    (repo / "app").mkdir()
    env = {k: v for k, v in os.environ.items() if k != "CLAUDE_PROJECT_DIR"}
    subprocess.run(["sh", "-c", command], cwd=repo / "app", env=env, check=True)
    path = subprocess.run(
        ["git", "-C", str(repo), "config", "--get", "core.hooksPath"],
        capture_output=True,
        text=True,
        check=True,
    )
    assert path.stdout.strip() == ".githooks"


@pytest.mark.parametrize("config", [".claude/settings.json", ".codex/hooks.json"])
def test_session_hooks_name_no_machines_paths(config):
    command = _session_start_command(ROOT / config)
    assert command.endswith("/.claude/hooks/protect-master.sh")
    assert "/Users/" not in command and "/home/" not in command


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
