#!/usr/bin/env bash
# PreToolUse hook (Bash). master and main change only through pull requests; git itself
# enforces that with the repo's hooks (.githooks: pre-commit checks the branch being committed
# to, pre-push the remote refs being updated), which see what a command really does, wherever
# it runs. This hook makes sure git uses them, and refuses ways around them.
# Exit 2 blocks the tool call and shows stderr to Claude.
set -u

input=$(cat)
cmd=$(jq -r '.tool_input.command // ""' <<<"$input")
repo="${CLAUDE_PROJECT_DIR:-.}"

# Turn the hooks on in this clone if they aren't (a fresh clone, before `make install`).
if [[ "$(git -C "$repo" config --get core.hooksPath 2>/dev/null)" != ".githooks" ]]; then
  git -C "$repo" config core.hooksPath .githooks 2>/dev/null || true
fi

# Only in a git command (same segment, up to ; & | or a newline), so text that merely mentions
# them (a heredoc, a commit message on its own line) isn't refused.
if grep -Eq -- '(^|[^[:alnum:]_-])git[^;&|]*(--no-verify|hooksPath)' <<<"$cmd"; then
  echo "Blocked: this would skip or change the git hooks that keep commits and pushes off master/main." >&2
  exit 2
fi

exit 0
