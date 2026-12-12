---
name: open-pr
description: Open a pull request on unhinted-marketing — fetch, cut the branch off latest origin/main, commit, comment sweep + two-axis review (both stamp HEAD for the pr-gate), push, gh pr create, then autopilot to merge-ready. Owns PR title/body/merge/evidence rules. Use when the user asks to open or create a PR, or to ship current work for review.
---

# Open a PR

## Steps

1. **Fetch, then branch off the fetched base.** `git fetch origin`, then `git checkout -b <prefix>/<slug> origin/main` — the PR starts from the latest remote main, not a possibly-stale local `main`. Release-line patches branch off `origin/release/vX.Y` instead (ADR 0059). Prefixes and commit subjects come from `git-conventions` — load it before step 2.
2. **Commit** per `git-conventions`.
3. **Review the diff** (`git diff <base>...HEAD`, where `<base>` is the PR's target — `origin/main`, or `origin/release/vX.Y` for a release-line patch): the comment sweep, then the two-axis code review — both defined below, and each must stamp the current HEAD before `gh pr create` gets through the pr-gate.
4. **Push and open.** `git push -u origin <branch>`, then `gh pr create` per the rules below.
5. **Follow to merge-ready.** Creating the PR is not the end — hand off to the `autopilot` skill, which loops on conflicts → comments → CI until the PR is merge-ready, and reports that state instead of merging. Merging is the owner's job; autopilot never does it.

## PR rules

- **Title** — same format as commit subjects in `git-conventions` (`type(scope): summary`, ≤72 chars, ASCII-only); use the dominant change's type/scope. CI's `conventions` job rejects non-conforming titles. Release notes (`generate_release_notes`) read PR titles, so keep them accurate.
- **Body** — follow `.github/pull_request_template.md`: `## Summary` (what + why), `#### Test plan`, plus the `ADR:` / `Breaking:` lines.
- **Merge method** — merge commit only (squash/rebase disabled): commit subjects land on `main` individually; the PR title does not.
- **Self-verified evidence** — run the gates that cover your diff yourself and paste commands + outcomes into `#### Test plan`: the path-tiered pytest targets and `cd web && pnpm run lint && pnpm test && pnpm run build` per `docs/TESTING.md` and `.agents/skills/repo-commands`. A change that touches `/api` behavior, the session flow, or a contract surface carries live proof — a real `pytest tests/api` run (needs `TEST_DATABASE_URL`), `python -m scripts.check_contract_drift <base> <head>` output, or a `verify-unhinted` run (`.agents/skills/verify-unhinted`) on a stack that run started; green unit tests alone do not prove the HTTP surface. Live LLM evals stay on-demand — never a PR requirement.
- **Comment sweep** — run `.agents/skills/no-comments` (Comment Sicko) on the branch diff first. Act on its findings — accepted kills get fixed or deleted, not stamped over — commit those fixes, then stamp HEAD yourself in the working tree you just swept; hooks cannot see your shell's cwd:

  ```bash
  git rev-parse HEAD > "$(git rev-parse --git-dir)/comment-sicko-stamp"
  ```

- **Code review** — run `.agents/skills/code-review` on the branch diff once the sweep's commits are final: two parallel read-only sub-agents, Standards (AGENTS.md hard boundaries + the *When reviewing changes* flags in `git-conventions` + `docs/TESTING.md` + `.agents/skills/web-ui-system`, plus a smell baseline) and Spec (the relevant ADR/STATUS section or the task brief — there is no issue-tracker spec file). Resolve or deliberately dismiss findings; when the report is clean the skill writes `$(git rev-parse --git-dir)/code-review-stamp`, which the pr-gate requires to equal HEAD alongside `comment-sicko-stamp` (both stamps are written from the skills — this one by the sweep step above, `code-review` for itself — in the worktree you ran them in; hooks cannot see the agent's cwd. Wired by `.claude/settings.json` (Claude Code, and Devin which loads it natively), `.agents/hooks.json` (Antigravity), and `.cursor/hooks.json` (Cursor) through `.agents/hooks/pr-gate.sh` → `.agents/hooks/pr-gate-check.sh`). Blocking findings → fix, commit, re-run.
- **When the gate blocks** — for shell tools that accept a rewritten command (Claude Code's Bash, Devin's exec, Antigravity's run_command), `gh pr create` is rewritten to run through `.agents/hooks/pr-gate-check.sh`, which compares both stamps to the real worktree's HEAD and fails the command with a `pr-gate:` reason on stderr when a stamp is missing or stale. Any new commit, amend, or rebase invalidates both stamps; re-run that pass, then retry. Cursor cannot rewrite input, so its hook checks stamps from the directory the hook runs in (the workspace root in the usual setup) — run the pass there before creating from a Cursor session.
