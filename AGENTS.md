# Agent brief — Unhinted

Short map for coding agents. Prefer these sources over inventing parallel docs or shapes.

Execution conventions live in `.agents/skills/` — `git-conventions` (branch/commit/review flags), `no-comments` + `code-review` (the two pre-PR passes the pr-gate hook requires stamped), `open-pr` (PR open run order + PR rules), `alembic-migrations`, `web-ui-system`, `repo-commands`. Load the matching `SKILL.md` before the work; do not keep a second copy in harness-specific packs (`.cursor/rules`, `CLAUDE.md`, and similar).

## What this is

AI marketing assistant for Hong Kong: background **signal ingest** + user-guided **session** (chat → recommend → preview → confirm). LLM owns the session loop only; **Confirm / publish is traditional HTTP** (no LLM).

## Single sources of truth

| Concern | Authority | Notes |
|---------|-----------|--------|
| Product / architecture | [`docs/ROADMAP.md`](docs/ROADMAP.md) | Modes, graph scope, safety |
| Shipped vs held + decisions | [`docs/STATUS.md`](docs/STATUS.md) | Progress checklists |
| Locked decisions (ADR) | [`docs/adr/`](docs/adr/) | Prefer ADR over chat memory |
| Admin prompt tuning (ops) | [`docs/PROMPT_TUNING.md`](docs/PROMPT_TUNING.md) | How to use LLM records / node steps / Session Trace; retention explained |
| HK social craft (draft voice) | [`docs/VOICE.md`](docs/VOICE.md) | Default editor-voice craft + company `roast_level`; prompts in `internal/session/prompts.py` |
| Enterprise knowledge | [`docs/knowledge/README.md`](docs/knowledge/README.md) | MODEL / SESSION / COLLECT — planes, session contract, ingest |
| HTTP + Pydantic API shapes | [`schemas/`](schemas/) · FastAPI OpenAPI | Export: `python -m scripts.export_contracts` |
| Canonical draft + SSE catalog | [`schemas/contracts.py`](schemas/contracts.py) · [`docs/contracts/`](docs/contracts/) | JSON Schema mirrors |
| External tools | [`schemas/tools.py`](schemas/tools.py) | `query_market_trends`, `publish_social_post` |
| DB schema history | [`migrations/`](migrations/) | Alembic hex revisions — conventions: `alembic-migrations` skill |
| Test policy | [`docs/TESTING.md`](docs/TESTING.md) | Path-tiered gates; LLM nodes mocked in CI |
| Frontend UI system | [`web/src/components/ui/`](web/src/components/ui/) · [`web/src/index.css`](web/src/index.css) | shadcn primitives + semantic tokens; layers: `web-ui-system` skill |
| Visual design (docs + tokens + Penpot) | [`docs/design/`](docs/design/) | Brief + token inventory + Core `.penpot`; proposed harness desk — CSS apply later |
| Agent execution | this file + `.agents/skills/` | Portable `AGENTS.md` + on-demand skills; not a second product SSOT |

**Runtime state:** REST (e.g. `POST /api/sessions/{id}/messages`) is the client source of truth. SSE is an enhancement layer (live deltas / progress) that merges with dedupe — see [ADR 0002](docs/adr/0002-rest-source-of-truth-sse-enhancement.md). Public HTTP routes live under `/api` ([ADR 0006](docs/adr/0006-api-path-prefix-and-spa-proxy.md)); SPA document routes (`/admin`, …) are separate.

Nested [`web/AGENTS.md`](web/AGENTS.md) and [`migrations/AGENTS.md`](migrations/AGENTS.md) apply when the agent walks `AGENTS.md` from the git root to the current directory. They point at the skills; do not duplicate the rules.

## Hard boundaries (do not violate)

1. **Confirm ≠ chat** — Publishing only via UI Confirm → `POST /confirm` with `approval_token`. Chat phrases like「可以出」must not publish ([ADR 0003](docs/adr/0003-confirm-without-llm.md)).
2. **Canonical draft** — Shared `{ caption, hashtags, cta }` + media via `preview_images` / `media_ids` ([ADR 0008](docs/adr/0008-preview-images-append-only.md)); `image_url` compat on preview payload ([ADR 0001](docs/adr/0001-preview-canonical-draft.md)).
3. **Knowledge** — PostgreSQL is the sole durable knowledge store (signals, entities, edges, `products`, attachments). No parallel knowledge store; outbound read-only Knowledge Sources via MCP ([ADR 0075](docs/adr/0075-outbound-knowledge-sources-via-mcp.md)) are a scoped, turn-local Reference Facts exception only — they never replace `products` or `voice_pack` and never write back.
4. **Org catalog ≠ chat** — Mine propose / Approvals approve-reject are HTTP. Graph nodes must not upsert org products ([ADR 0011](docs/adr/0011-knowledge-commit-without-llm.md)).
5. **Graph scope** — LangGraph = session LLM zone. Preview persist / confirm are outside LLM publish.
6. **Stop ≠ blind resume** — Parked image OK resumes only via `POST /resume-image` ([ADR 0004](docs/adr/0004-stop-discard-and-image-resume.md)). Parked angle pick resumes via `POST /choose-angle` or a typed `POST /messages` ([ADR 0029](docs/adr/0029-angle-persona-bundled-gate.md)); Stop discards a parked turn, but Stop mid-resume / mid choose-angle re-parks. In-flight Send queues locally (max 3) and holds while the angle park is up ([ADR 0016](docs/adr/0016-queue-send-while-turn-in-flight.md)); in-flight empty Enter with a non-empty queue interrupts (`POST /stop` `mode: "interrupt"` — turn kept) then drains ([ADR 0035](docs/adr/0035-queue-then-interrupt.md)). Image-park explicit Send revises and re-parks — a direction change writes a new script + plan; a caption-only edit keeps the locked plan. It must not Stop and must not blind-resume ([ADR 0036](docs/adr/0036-image-direction-new-script.md)). Chat/JSON LLM calls stream + `aclose` on cancel (best-effort upstream abort).

## Enforced rails (rule → gate)

| Rule | Enforced by |
|------|-------------|
| Confirm ≠ chat; publish only via HTTP Confirm | `check_zone_boundary` (R4 bans `PublishSocialPost*` in the zone); semgrep keeps `/confirm` inside `features/session/api.ts`; confirm tests |
| Org catalog ≠ chat; graph scope | `check_zone_boundary` R1–R3 |
| Live org membership on every scoped route | `check_route_auth` R0–R3 |
| Public routes rate-limited or allowlisted | `check_route_auth` R4 + `PUBLIC_ROUTES_ALLOW` |
| No blocking sync calls inside `async def` | `check_async_blocking` |
| No external LLM/HTTP I/O inside AsyncSession functions | `check_db_session_io` + `DB_SESSION_IO_ALLOW` |
| User/external outbound HTTP uses guarded helpers; `follow_redirects=True` banned | `check_outbound_http` (R1–R3) + `OUTBOUND_ALLOW` |
| Contract surface edits carry docs | `check_contract_drift` |
| Contract mirrors / generated TS are fresh | `check_contracts_fresh` + TS codegen diff |
| Web HTTP goes through api modules; outbound web/relay `fetch()` sets an `AbortSignal` timeout | semgrep `.semgrep/web-boundary.yml` |
| Unused web exports/dependencies | `pnpm run knip` |
| Applied Alembic migrations are immutable | CI `conventions` job (`.github/workflows/ci.yml`) |
| No base64 / `data:` URIs in `preview_images.url` or `preview_drafts.image_url`; store object keys | `StoredMediaRef` (`internal/memory/media_ref_type.py`), Postgres `CHECK` constraints (`ck_preview_images_no_data_uri` / `ck_preview_drafts_no_data_uri`), and `tests/unit/test_preview_media_ref_guard.py` |
| Broad/silent `except` handler audit | `check_except_hygiene` (E1–E2) + advisory `scripts/except_audit.py` (`.github/workflows/audit-gate.yml`) |
| Agent doc commands resolve | `check_agents_commands` |
| PR titles/branches, dependency audit, secrets | CI `conventions`, `deps`, `secrets` jobs |
| No narrating comments; two-axis review | local `pr-gate` hook stamps (`comment-sicko`, `code-review`) — not CI-enforced |

## Before changing behavior

1. Check whether an ADR or STATUS Decision already locks the behavior.
2. If changing a product contract, follow the ADR lifecycle in [`docs/adr/README.md`](docs/adr/README.md#format), then code + tests.
3. Prefer extending `schemas/` over ad-hoc `dict` payloads for new API or SSE fields.
4. Do not add a second streaming-markdown stack; UI uses Streamdown + `@streamdown/cjk`.
5. A feature that adds or changes a contract, routing/behavior rule, or architectural decision gets `docs/adr/NNNN-<slug>.md` (next number) before or with the code. ADRs hold **active decisions only**; the lifecycle rules (refine in place, replace, prune, no `Status` field, no amendment blocks) live in [`docs/adr/README.md`](docs/adr/README.md#format). Pure bug fixes, docs-only, and chore/tooling changes do not need an ADR.

## Graph node tests (mock LLM)

- CI gates **mock** `complete_json` / repos — **no** `OPENAI_API_KEY` required on GitHub.
- Opt-in step I/O buffer: `node_trace_recording()` in `internal/session/trace.py` (not persisted yet).
- Live LLM evals stay optional / on-demand (`python -m scripts.eval_agent`) — never a required PR check. Cases grade **set coverage** (`queries_require_any`); a red live case means fix the node, not a Latin-only / no-kana prompt patch.
