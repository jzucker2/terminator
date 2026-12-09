#!/usr/bin/env bash
# PreToolUse hook (Bash): refuse `git commit` and `git push` while on master or main, and any
# push that names master or main as its target. master changes only through pull requests.
# Exit 2 blocks the tool call and shows stderr to Claude.
set -u

input=$(cat)
cmd=$(jq -r '.tool_input.command // ""' <<<"$input")
cwd=$(jq -r '.cwd // empty' <<<"$input")

# Only commands that run git commit or git push (also after cd/&&/;, or with git -C dir).
if ! grep -Eq '(^|[;&|(]|[[:space:]])git([[:space:]]+-C[[:space:]]+[^[:space:]]+)?[[:space:]]+(commit|push)([[:space:]]|$)' <<<"$cmd"; then
  exit 0
fi

branch=$(git -C "${cwd:-${CLAUDE_PROJECT_DIR:-.}}" branch --show-current 2>/dev/null || true)

if [[ "$branch" == "master" || "$branch" == "main" ]]; then
  echo "Blocked: the current branch is $branch. Never commit or push to $branch; create a feature branch first (git switch -c <name>) and open a pull request." >&2
  exit 2
fi

if grep -Eq 'git([[:space:]]+-C[[:space:]]+[^[:space:]]+)?[[:space:]]+push([[:space:]].*)?[[:space:]:+](master|main)([[:space:]]|$)' <<<"$cmd"; then
  echo "Blocked: this push targets master/main. Push the feature branch by name and open a pull request." >&2
  exit 2
fi

exit 0
