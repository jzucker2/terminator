#!/usr/bin/env bash
# SessionStart hook, for Claude Code (.claude/settings.json) and Codex (.codex/hooks.json): turn
# on the repo's git hooks (.githooks) in this clone, as `make install` does, so a fresh clone
# gets them too. Outside Claude Code, CLAUDE_PROJECT_DIR is unset and the clone is the one the
# session runs in. They refuse commits on master or main and pushes to
# them; GitHub's branch protection on master is the gate that can't be skipped.
git -C "${CLAUDE_PROJECT_DIR:-.}" config core.hooksPath .githooks 2>/dev/null || true
exit 0
