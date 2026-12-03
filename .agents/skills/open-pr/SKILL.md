---
name: open-pr
description: Open a pull request on unhinted-marketing — fetch, cut the branch off latest origin/main, commit, comment sweep + two-axis review (both stamp HEAD for the pr-gate), push, gh pr create, then autopilot to merge-ready. Owns PR title/body/merge/evidence rules. Use when the user asks to open or create a PR, or to ship current work for review.
---

# Open a PR

## Steps

1. **Fetch, then branch off the fetched base.** `git fetch origin`, then `git checkout -b <prefix>/<slug> origin/main` — the PR starts from the latest remote main, not a possibly-stale local `main`. Release-line patches branch off `origin/release/vX.Y` instead (ADR 0059). Prefixes and commit subjects come from `git-conventions` — load it before step 2.
2. **Commit** per `git-conventions`.
3. **Review the diff** (`git diff <base>...HEAD`, where `<base>` is the PR's target — `origin/main`, or `origin/release/vX.Y` for a release-line patch): the comment sweep, then the two-axis code review — both defined below, and each must hold a stamp on an ancestor of HEAD before `gh pr create` gets through `.agents/hooks/pr-gate.sh`.
4. **Push and open.** `git push -u origin <branch>`, then `gh pr create` per the rules below.
5. **Follow to merge-ready.** Creating the PR is not the end — hand off to the `autopilot` skill, which loops on conflicts → comments → CI until the PR is merge-ready, and reports that state instead of merging. Merging is the owner's job; autopilot never does it.

## PR rules

- **Title** — same format as commit subjects in `git-conventions` (`type(scope): summary`, ≤72 chars, ASCII-only); use the dominant change's type/scope. CI's `conventions` job rejects non-conforming titles. Release notes (`generate_release_notes`) read PR titles, so keep them accurate.
- **Body** — follow `.github/pull_request_template.md`: `## Summary` (what + why), `#### Test plan`, plus the `ADR:` / `Breaking:` lines.
- **Merge method** — merge commit only (squash/rebase disabled): commit subjects land on `main` individually; the PR title does not.
- **Self-verified evidence** — run the gates that cover your diff yourself and paste commands + outcomes into `#### Test plan`: the path-tiered pytest targets and `cd web && pnpm run lint && pnpm test && pnpm run build` per `docs/TESTING.md` and `.agents/skills/repo-commands`. A change that touches `/api` behavior, the session flow, or a contract surface carries live proof — a real `pytest tests/api` run (needs `TEST_DATABASE_URL`), `python -m scripts.check_contract_drift <base> <head>` output, or a `verify-unhinted` run (`.agents/skills/verify-unhinted`) on a stack that run started; green unit tests alone do not prove the HTTP surface. Live LLM evals stay on-demand — never a PR requirement.
- **Code review** — run `.agents/skills/code-review` on the branch diff before `gh pr create`: two parallel read-only sub-agents, Standards (AGENTS.md hard boundaries + the *When reviewing changes* flags in `git-conventions` + `docs/TESTING.md` + `.agents/skills/web-ui-system`, plus a smell baseline) and Spec (the relevant ADR/STATUS section or the task brief — there is no issue-tracker spec file). Resolve or deliberately dismiss findings; when the report is clean the skill writes `.git/code-review-stamp`, which the pr-gate requires as an ancestor of HEAD alongside `comment-sicko-stamp` (the hook writes the sicko stamp itself when the subagent finishes; code-review stamps itself in step 6) (hooks in `.agents/hooks.json`, `.devin/hooks.v1.json`, and `.cursor/hooks.json`, shared script: `.agents/hooks/pr-gate.sh`). Blocking findings → fix, commit, re-run.
- **Comment sweep** — run `.agents/skills/no-comments` (Comment Sicko) on the branch diff; the hook auto-stamps HEAD when the subagent finishes successfully. Act on its findings before moving on — accepted kills get fixed or deleted, not stamped over.
