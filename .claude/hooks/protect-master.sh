#!/usr/bin/env bash
# PreToolUse hook (Bash). master and main change only through pull requests; git itself
# enforces that with the repo's hooks (.githooks: pre-commit checks the branch being committed
# to, pre-push the remote refs being updated), which see what a command really does, wherever
# it runs. This hook makes sure git uses them, and refuses commands that would skip or replace
# them. Reading shell text can't be exact, so it errs on refusing: any command that runs git
# and mentions a way around the hooks anywhere. pre-push is the gate that doesn't depend on
# this: commits that dodge pre-commit (cherry-pick, rebase, ...) still can't be pushed.
# Exit 2 blocks the tool call and shows stderr to Claude. tests/test_protect_master.py.
set -u

input=$(cat)
cmd=$(jq -r '.tool_input.command // ""' <<<"$input")
repo="${CLAUDE_PROJECT_DIR:-.}"

# Turn the hooks on in this clone if they aren't (a fresh clone, before `make install`).
if [[ "$(git -C "$repo" config --get core.hooksPath 2>/dev/null)" != ".githooks" ]]; then
  git -C "$repo" config core.hooksPath .githooks 2>/dev/null || true
fi

refuse() {
  echo "Blocked: $1 The git hooks keep commits and pushes off master/main; don't skip or replace them." >&2
  exit 2
}

# One line: backslash-newline continuations joined, other newlines as spaces.
flat=${cmd//$'\\\n'/ }
flat=${flat//$'\n'/ }

# Only commands that run git (git, /usr/bin/git, command git, ...).
grep -Eq '(^|[^[:alnum:]_.-])git([[:space:]]|$)' <<<"$flat" || exit 0

if grep -Eq -- '--no-verify' <<<"$flat"; then
  refuse "--no-verify skips the hooks."
fi
if grep -Eiq -- 'hookspath|GIT_CONFIG_' <<<"$flat"; then
  refuse "this would change git's hooks path or its config from the environment."
fi
# git commit's -n is --no-verify, alone or bundled with other short flags (-an, -nm).
if grep -Eq '(^|[^[:alnum:]_.-])git([[:space:]]|[[:space:]].*[[:space:]])commit([[:space:]]|$)' <<<"$flat" &&
  grep -Eq '(^|[[:space:]])-[[:alpha:]]*n[[:alpha:]]*([[:space:]]|$)' <<<"$flat"; then
  refuse "git commit -n is --no-verify."
fi

exit 0
