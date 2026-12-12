# Executing the Knowledge Sources scenarios

> **Status:** Recommendation (docs only — no runner, step definitions, or scenario changes here). No ADR: this changes test execution, not a product contract.
> **Builds on:** [ADR 0075](../adr/0075-outbound-knowledge-sources-via-mcp.md) and [EXTERNAL_SOURCES_SPEC.md](./EXTERNAL_SOURCES_SPEC.md) (merged in #233).
> **Scope:** the 19 Gherkin scenarios in the spec's §7 and the KS1–KS3 delivery in §6.

## Decision

Use the **pytest-bdd runner the repository already has** for the **8 scenarios that are user-visible HTTP behavior**. Execute the other **11 at the unit/integration boundary** as plain tests, in the KS phase that makes them executable.

- Do **not** add `behave`.
- Do **not** leave the scenarios specification-only: every scenario gets a test home by KS3.
- Do **not** force all 19 into Gherkin. `docs/TESTING.md` assigns BDD to user-visible API behavior, keeps internals (normalizers, clients, harnesses) in plain unit tests, and defers `POST /messages` graph-turn API coverage. A 19-scenario step suite would contradict that policy and add step-definition churn for seams that unit tests cover more cheaply.

**Why the split:** registration, OAuth connect, discovery, and re-approval are HTTP actions a `.feature` expresses well. Schema hashing, credential selection, token refresh, slice caps, budgets, timeouts, and graph routing are internals; the spec's Gherkin stays their acceptance narrative, and a named unit test is their executable home.

**When:** not now. No HTTP or agent-tool scenario is executable until KS2; KS1 ships storage and pure helpers only. BDD starts at KS2; the internal tests land across KS1–KS3.

## What the repo actually has

Verified on `origin/main` at `7495fb2` (2026-12-12):

| Fact | Evidence |
|---|---|
| pytest-bdd is a declared dev dependency | `pyproject.toml` `[project.optional-dependencies].dev`: `pytest-bdd>=9.0.0` |
| The lock already pins it, with hashes | `requirements-dev.txt`: `pytest-bdd==9.0.0`, `gherkin-official==42.0.1` |
| A live BDD suite already exists | `tests/api/bdd/features/{smoke,attachments,mcp}.feature` + `tests/api/bdd/step_defs/test_*.py` |
| Async HTTP is bridged for steps | `tests/api/bdd/conftest.py` — sync `api` facade and `bdd_ctx` state bag |
| BDD is policy, not an experiment | `docs/TESTING.md`: "BDD (optional layer over Tier 2)" — user-visible API behavior only |
| CI already runs it | `.github/workflows/ci.yml` `backend-api` runs `pytest tests/api`; `backend-unit` runs `pytest tests/unit`. No separate BDD job exists |
| `behave` is absent | no dependency, script, workflow, or config references it |
| The spec's Gherkin is inert | it sits in fenced `gherkin` code blocks; pytest collects Python modules, not markdown |

The 19 scenarios are valid Gherkin but currently execute nowhere.

## Options compared

| Option | Step-definition mapping | CI gate | Dependency / lock impact | Verdict |
|---|---|---|---|---|
| **pytest-bdd for HTTP behavior + unit tests for internals** | 8 steps call the KS2 routes through the existing `api` facade and seed users/orgs with `register_user` / `join_org`. The other 11 have no steps; they run as named unit/integration tests over `normalizer.py`, `client.py`, and the harness. `ssrf.py` unit tests back the two discover scenarios among the 8. | Rides `backend-api` (`pytest tests/api`) for the 8 and `backend-unit` (`pytest tests/unit`) for the 11. A scenario bound with `scenarios()` and missing a step fails `backend-api`; a bare `.feature` is not collected, so binding and steps must land together. | **None.** `pytest-bdd` and `gherkin-official` are already hash-pinned. | **Chosen.** |
| **behave as a separate suite** | Every step would drive the routes and tools through a new `environment.py`: user/org seeding and DB cleanup rebuilt on `register_user` / `join_org` / `open_session`, async turns behind another sync loop bridge like `BddApi`. To justify behave you would also move the 11 internals into Gherkin, against the unit-test rule. Feature files would live outside pytest's tree, for example `tests/bdd/features/`. | New workflow job with its own pgvector service and `TEST_DATABASE_URL`, or a second command inside `backend-api`. | Add `behave` to the `dev` extra, run `scripts/regen_deps.sh`, commit the hash-pinned `requirements-dev.txt` diff, and pass the script's 7-day release-age gate. | **Rejected.** A second harness for zero capability. |
| **Keep the file specification-only** | No steps; reviewers read the Gherkin. | None. | None. | **Rejected as an end state.** The scenarios encode SSRF, tenant-isolation, drift, and publish-boundary invariants; leaving them unexecuted lets implementation drift silently. Acceptable only until each KS phase starts. |

## Scenario execution map

Phases are the ones in `EXTERNAL_SOURCES_SPEC.md` §6.

### KS1 — storage, SSRF, normalizer (1 plain-test scenario)

KS1 adds no HTTP route or agent tool, so no `.feature` scenario can run. The migration, ORM models, and repos are covered by plain unit/integration tests; the `AGENTS.md` Hard Boundary 3 amendment is a docs change with no test. Add:

- `tests/unit/test_knowledge_source_ssrf.py` — IP classes, redirects, cloud vs on-prem allowlist. Backs the cloud/on-prem registration scenarios.
- `tests/unit/test_knowledge_source_normalizer.py` — slice count, 1200-char and byte caps, `truncated`, `ref` synthesis. Executes the bounded-retrieval scenario.

These are the fast inner loop, not a substitute for the acceptance scenario.

### KS2 — MCP client, OAuth, API (8 BDD + 6 plain-test scenarios)

| Scenario | Feature file | Step-def home | Backed by |
|---|---|---|---|
| Org Admin registers a source with pinned tools | `knowledge_sources_registration.feature` | `test_knowledge_sources_registration.py` — `POST /discover`, `POST /knowledge-sources`, assert DB rows and that `delete_doc` is absent | routes + repos |
| Non-admin cannot register or modify | same | same — `403` on create | `require_company_settings_editor` |
| Org-shared token requires confirmation | same | same — `400`, no row written | create validation |
| Non-HTTPS and stdio rejected | same | same — create is rejected with a 4xx and no row | schema + SSRF |
| Cloud blocks private/metadata IPs | same | same — `/discover` rejects before outbound I/O | `ssrf.py` unit |
| On-prem allows allowlisted private hosts | same | same — allowlisted succeeds, non-allowlisted rejects | `ssrf.py` unit |
| Member connects a grant via OAuth PKCE | `knowledge_sources_grants.feature` | `test_knowledge_sources_grants.py` — start + callback with a stubbed token endpoint; assert encrypted row and redacted response | OAuth routes |
| Admin re-approves a drifted tool | `knowledge_sources_schema_pinning.feature` | `test_knowledge_sources_schema_pinning.py` — `POST /reapprove-tools`; assert new hash and `approved` | routes + hash unit |

The other six scenarios execute as client-unit tests in the same phase:

| Scenario | Test home | Assertion |
|---|---|---|
| Org-shared fallback serves queries only after opt-in | `test_knowledge_source_client.py` | shared token selected; member grant ignored; token never returned |
| Queries use the requesting member's own grant | same | no cross-user token; `auth_required` with empty slices |
| Expired grant refreshes once; revoked degrades | same | one refresh; `invalid_grant` marks the grant `expired` |
| Drifted schema suspends fail-closed | same | no invocation; `drift_suspended`; source `needs_reapproval` |
| Unpinned tool fails closed at call time | same | no outbound call; `tool_not_allowed` audit |
| Slow server fails closed | same | abort; no DB held; `timeout` audit |

Also add `tests/unit/test_knowledge_source_schema_hash.py` — canonical JSON (`sort_keys`, compact separators, `outputSchema: null`) and hash equality. The canonical hash lives in `client.py` per spec §5.

### KS3 — harness, grounding, UI (4 plain-test scenarios)

No new `.feature` file. These need the agent tool or the session turn:

| Scenario | Test home | Assertion |
|---|---|---|
| Missing grant degrades without parking | harness/session test with a stub turn | turn completes, reconnect notice, no parked status |
| Per-turn budget prevents runaway loops | harness test | 4th call refused without outbound I/O |
| Prompt injection cannot publish or mutate | `tests/unit/test_knowledge_source_tool.py`, plus `check_zone_boundary` | the tool cannot reach publish/confirm or product upsert; no row written |
| Source does not bypass `product_clarify` | extend `tests/unit/test_draft_harness.py` | clarify still fires; slices stay supplementary |

The missing-grant row uses a stub turn only to reach the assertion. That is narrower than the deferred `/messages` API coverage: no LLM calls, no SSE, and the graph is stubbed, matching the existing `tests/api/bdd/step_defs/test_mcp.py` pattern where a turn is needed to reach a gate. The draft-harness row stubs `run_typed` and asserts `product_clarify` directly. The zone-boundary gate is an additional static guard, not the behavioral assertion for prompt injection.

## Proposed file layout

```text
docs/knowledge/
  EXTERNAL_SOURCES_SPEC.md                 # narrative; §7 gains test links per phase
tests/
  unit/
    test_knowledge_source_ssrf.py          # KS1
    test_knowledge_source_normalizer.py    # KS1
    test_knowledge_source_schema_hash.py   # KS2
    test_knowledge_source_client.py        # KS2: selection, refresh, drift, timeout
    test_knowledge_source_tool.py          # KS3: injection boundary
  api/
    bdd/
      features/
        knowledge_sources_registration.feature
        knowledge_sources_grants.feature
        knowledge_sources_schema_pinning.feature
      step_defs/
        test_knowledge_sources_registration.py
        test_knowledge_sources_grants.py
        test_knowledge_sources_schema_pinning.py
```

Bind each feature with `scenarios("../features/<name>.feature")`, not per-scenario `@scenario` decorators: the whole file is then collected, so a scenario added without steps fails `backend-api` instead of sitting silently uncollected. The generic `the response status is {code:d}` step is currently duplicated in `test_smoke.py` and `test_mcp.py`; if the new features need it, move it to `tests/api/bdd/conftest.py` first rather than adding a third copy. Extend the existing `tests/unit/test_draft_harness.py` `run_propose_angles` clarify case for the knowledge-source payload.

## CI gating

No workflow change is needed.

- **BDD:** `pytest tests/api` in `backend-api` discovers `tests/api/bdd/step_defs/test_*.py` and provides Postgres plus `TEST_DATABASE_URL`. A scenario bound via `scenarios()` with a missing step fails that job.
- **Plain tests:** `pytest tests/unit` in `backend-unit`. Add `--cov=internal.knowledge_sources.ssrf --cov=internal.knowledge_sources.normalizer` to the Tier 1 command when KS1 lands; `--cov=cmd.api.routes` already covers the KS2 routes.
- **Determinism:** client and harness tests use fake MCP transports and stub turns, so they need no live LLM or external network.

## Dependency and lock impact

| Option | `pyproject.toml` | `requirements*.txt` | `scripts/regen_deps.sh` | `deps` job |
|---|---|---|---|---|
| Chosen (existing pytest-bdd) | none | none | none | unchanged |
| behave | add `behave` to `dev` | `requirements-dev.txt` moves; `requirements.txt` (runtime) and `requirements-ci.txt` (tooling, from `requirements-ci.in`) do not carry the `dev` extra | full regen; commit the dev lock diff; pass the 7-day age gate | picks up the new lock automatically |
| spec-only | none | none | none | unchanged |

The chosen option adds no dependency, so the hash-pinned locks and the `deps` job stay green by construction.

## Maintenance cost of writing tests early

- **8 scenarios' step definitions, not 19.** The HTTP scenarios need steps because that is the acceptance surface. The 11 internals are cheaper and clearer as named unit tests; writing Gherkin steps for them would duplicate assertions and tie the suite to seams KS2/KS3 are still designing.
- **Undefined steps fail only when bound.** A scenario bound via `scenarios()` with a missing step turns `backend-api` red; a bare `.feature` is collected by nothing. `xfail` or `skip` hides the gap and tends to stay after the feature ships.
- **Per phase, not all at once.** Copy an HTTP scenario into `.feature` only when its steps land; write an internal scenario's plain test when its module lands. The spec's Gherkin stays the acceptance narrative for the 11 internal scenarios. For a copied HTTP scenario, either keep the spec copy (manual sync) or replace it with a link in the implementing PR. This note does not edit §7.

## First concrete step

At KS2 kickoff, in the PR that adds `cmd/api/routes/knowledge_sources.py`:

1. Create `tests/api/bdd/features/knowledge_sources_registration.feature` with the two scenarios that need no agent turn: **Org Admin registers a Knowledge Source with pinned read-only tools** and **Non-admin member cannot register or modify a Knowledge Source**.
2. Create `step_defs/test_knowledge_sources_registration.py`, reusing `api`, `bdd_ctx`, and `register_user` / `join_org`. Point `/discover` at a stub MCP metadata/tools response; assert against the database with `open_session`.
3. Run:

```bash
TEST_DATABASE_URL=postgresql+asyncpg://postgres:PASSWORD@HOST:PORT/unhinted_test \
  pytest tests/api/bdd/step_defs/test_knowledge_sources_registration.py -q
```

No dependency, lock, or workflow change is required. KS1 starts with the unit files above and adds no `.feature`.

## Follow-ups

- Add `internal.knowledge_sources` to the path tiers in `docs/TESTING.md` when KS1 lands.
- Add the Knowledge Sources BDD suite to the numbered `API test priorities (behavior, not %)` list once it exists (item 11, Remote MCP, is the precedent).
- Once every scenario has a test home, add links from §7 to each feature or unit-test module; drop duplicated Gherkin only if the team wants `.feature` files to be the single copy.
