---
name: open-pr
description: Open a pull request on unhinted-marketing — fetch, cut the branch off latest origin/main, commit, self-review + comment sweep, push, gh pr create. Owns PR title/body/merge/evidence rules. Use when the user asks to open or create a PR, or to ship current work for review.
---

# Open a PR

## Steps

1. **Fetch, then branch off the fetched base.** `git fetch origin`, then `git checkout -b <prefix>/<slug> origin/main` — the PR starts from the latest remote main, not a possibly-stale local `main`. Release-line patches branch off `origin/release/vX.Y` instead (ADR 0059). Prefixes and commit subjects come from `git-conventions` — load it before step 2.
2. **Commit** per `git-conventions`.
3. **Review the diff** (`git diff origin/main...HEAD`): self-review, then the comment sweep — both defined below.
4. **Push and open.** `git push -u origin <branch>`, then `gh pr create` per the rules below.
5. **Report** the PR URL and stop. The user merges and updates `main`.

## PR rules

- **Title** — same format as commit subjects in `git-conventions` (`type(scope): summary`, ≤72 chars, ASCII-only); use the dominant change's type/scope. CI's `conventions` job rejects non-conforming titles. Release notes (`generate_release_notes`) read PR titles, so keep them accurate.
- **Body** — follow `.github/pull_request_template.md`: `## Summary` (what + why), `#### Test plan`, plus the `ADR:` / `Breaking:` lines.
- **Merge method** — merge commit only (squash/rebase disabled): commit subjects land on `main` individually; the PR title does not.
- **Self-verified evidence** — run the gates that cover your diff yourself and paste commands + outcomes into `#### Test plan`: the path-tiered pytest targets and `cd web && pnpm run lint && pnpm test && pnpm run build` per `docs/TESTING.md` and `.agents/skills/repo-commands`. A change that touches `/api` behavior, the session flow, or a contract surface carries live proof — a real `pytest tests/api` run (needs `TEST_DATABASE_URL`), `python -m scripts.check_contract_drift <base> <head>` output, or a `verify-unhinted` run (`.agents/skills/verify-unhinted`) on a stack that run started; green unit tests alone do not prove the HTTP surface. Live LLM evals stay on-demand — never a PR requirement.
- **Self-review** — review the branch diff yourself before `gh pr create`: the `code-review` skill if your harness has it (two-axis Standards + Spec review against a fixed base), or a manual pass against the *When reviewing changes* flags in `git-conventions`. Standards sources are the AGENTS.md hard boundaries + those flags + `docs/TESTING.md` + `.agents/skills/web-ui-system`. There is no issue-tracker spec file — aim the Spec axis at the relevant ADR/STATUS section or the task brief, or accept "no spec available". Resolve or deliberately dismiss findings before opening; this is a convention, not a gate.
- **Comment sweep** — run `.agents/skills/no-comments` (Comment Sicko) on the branch diff before `gh pr create`; hooks in `.devin/hooks.v1.json` and `.cursor/hooks.json` (shared script: `.agents/hooks/pr-gate.sh`) block the command until the subagent has stamped HEAD.
