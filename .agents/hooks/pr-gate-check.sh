#!/bin/bash
# pr-gate.sh rewrites `gh pr create` to route through this script because
# a hook payload carries no cwd — the hook cannot tell which worktree the
# command targets. Run inside the caller's shell, `git rev-parse` here
# resolves the real worktree's git-dir and HEAD.
set -u

GIT_DIR=$(git rev-parse --git-dir 2>/dev/null) || {
  echo "pr-gate: not inside a git worktree — cannot verify stamps." >&2
  exit 1
}
HEAD=$(git rev-parse HEAD 2>/dev/null) || {
  echo "pr-gate: cannot resolve HEAD — cannot verify stamps." >&2
  exit 1
}

for name in comment-sicko code-review; do
  stamp="$GIT_DIR/$name-stamp"
  if [ ! -f "$stamp" ]; then
    echo "pr-gate: $name has not run on this branch — see .agents/skills/open-pr." >&2
    exit 1
  fi
  if [ "$(cat "$stamp")" != "$HEAD" ]; then
    echo "pr-gate: $name stamped $(cat "$stamp"), which is not HEAD ($HEAD) — re-run the pass." >&2
    exit 1
  fi
done

[ $# -eq 0 ] || exec "$@"
