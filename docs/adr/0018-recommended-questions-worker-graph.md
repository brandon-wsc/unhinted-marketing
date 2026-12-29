# ADR 0018 — Recommended questions worker graph + fill contract

- **Date:** 2026-08-24
- **Related:** [ADR 0003](./0003-confirm-without-llm.md) (Confirm stays HTTP); [ADR 0009](./0009-research-gate-and-tavily-ingest.md) (Tavily is ingest, persist to PG); [ADR 0007](./0007-admin-trace-viewer.md) (session node-steps stay session-scoped); [ADR 0011](./0011-knowledge-commit-without-llm.md) (org catalog commit stays HTTP); [ADR 0078](./0078-official-signal-pipeline-and-safety-incidents.md) (Official Signal pipeline, safety incidents, and Live Questions)

## Context

Landing recommended questions are a ~12h cache per company ([`cmd/api/routes/questions.py`](../../cmd/api/routes/questions.py)). Originally `GET /api/companies/{id}/recommended-questions` was read-only (no row → 404; expired row → 200 + `is_stale`) and filled only on the scheduler clock ([`cmd/scheduler/main.py`](../../cmd/scheduler/main.py)), leaving landing cards empty for new companies or missed ticks.

With [ADR 0078](./0078-official-signal-pipeline-and-safety-incidents.md), upstream timing fuel shifts from noisy, title-only Google Trends (`pytrends`, retired) to structured **Calendar Lookahead Official Signals** plus Brand-Safety-filtered HK news RSS, while breaking weather/transit signals are composed separately via the on-demand **Live Question** slot. Because signals are already structured and safety-screened at ingest, the scheduled question worker no longer needs multi-hop Tavily research (`shallow_research` / `deep_research`) to explain bare keywords; deep research stays on-demand inside the user's Session ([ADR 0009](./0009-research-gate-and-tavily-ingest.md)).

Constraints that must not move:

- LangGraph **session** graph stays the chat LLM zone. ROADMAP already excludes `question_generator` from that graph.
- Confirm / org catalog commit stay traditional HTTP ([ADR 0003](./0003-confirm-without-llm.md), [ADR 0011](./0011-knowledge-commit-without-llm.md)).
- Knowledge stays PostgreSQL. Ingest adapters persist into `raw_news_events`, not a second store ([ADR 0009](./0009-research-gate-and-tavily-ingest.md), [ADR 0078](./0078-official-signal-pipeline-and-safety-incidents.md)).

## Decision

### 1. Boundaries

1. **Not the session graph.** Question generation is a dedicated **worker LangGraph**. A run must not `start` a session, Confirm/publish, or upsert org catalog. Clicking a card remains `sendMessage` into a session.
2. **Knowledge stays PostgreSQL.** Official signals and RSS persist as `raw_news_events` (existing provenance). No parallel cache/index for question facts.
3. **LLM zone is the worker graph only.** HTTP Confirm and Approvals stay zero-LLM.

### 2. HTTP fill contract

Full generation exceeds a landing spinner, so GET miss **starts** fill in the background and answers **202 immediately** — there is no in-request wait window.

| Case | Behaviour |
|------|-----------|
| GET, row exists, not expired | 200 as today, with active breaking **Live Questions** prepended ([ADR 0078](./0078-official-signal-pipeline-and-safety-incidents.md)) |
| GET, row exists, expired | 200 + `is_stale: true` (with active Live Questions prepended). **Do not** auto-run the scheduled graph (avoids surprise cost on every landing) |
| GET, no row | Start or **join** the in-flight run for that `company_id` as a **background task**; respond **202** immediately with a small generating body (`run_id`, `status`, `retry_after_seconds` — extend [`schemas/perception.py`](../../schemas/perception.py); not a 404). SPA keeps loading and **polls GET** with backoff |
| GET, no row, last run `failed` | 202 body with `status: failed` so the SPA can show an error note + retry CTA (POST refresh) instead of an infinite spinner |
| POST `/api/companies/{id}/recommended-questions/refresh` | Force a new run even if cache is valid (dedupe if one already in-flight). Same 202 pattern. **Landing uses this only as the empty-state retry after `failed`.** Expired cache stays 200; the scheduler (or CLI `--force`) does routine replacement. Not a user-facing “refresh these cards” control. |

- **Background execution:** the graph runs as a task decoupled from the request handler (no awaiting a long graph inside a uvicorn worker). **“Join” means polling `question_runs` in PostgreSQL, never in-memory futures** — the contract must hold with multiple API workers.
- **Run status contract:** `question_runs.status` = `running | succeeded | failed`; `failed` is terminal and surfaced via the 202 body.
- **Stampede:** one active run per company (Postgres advisory lock). A **global cap** additionally bounds concurrent graph runs so the scheduler fan-out (N companies at one tick) does not burst LLM cost — enforced at the Postgres job claim (`QUESTION_RUN_MAX_CONCURRENCY`, [ADR 0067](./0067-multi-replica-coordination.md) §4). Scheduler invokes the **same** graph + lock; it is refresh, not the only fill.
- **Cadence:** per-company **jitter** (hash of `company_id`) staggers the 12h tick; `question_cache_ttl_hours` must exceed the scheduler interval (13h vs 12h) so cache does not expire just before the tick.
- **New company:** first landing GET is the fill trigger. Register-time enqueue is optional later, not required here.
- Authorized members no longer get 404 “run the question-generator worker” as the empty contract.

```mermaid
sequenceDiagram
  participant SPA
  participant GET
  participant Job
  SPA->>GET: recommended-questions
  alt cache hit fresh
    GET-->>SPA: 200 questions (+ active Live Questions)
  else cache hit stale
    GET-->>SPA: 200 questions is_stale (+ active Live Questions)
  else miss
    GET->>Job: start or join per-company lock (background task)
    GET-->>SPA: 202 generating (run_id, status)
    loop poll with backoff
      SPA->>GET: recommended-questions
      GET-->>SPA: 202 (running/failed) or 200
    end
  end
  Note over SPA: POST refresh is empty-state retry after failed only
```

### 3. Worker LangGraph

- **Purpose:** ordered nodes + admin trace. **Not** interrupt/resume — no Stop, no `approval_token`, no user-facing thread resume.
- **Each run is a fresh invoke** (`thread_id` / run id = new UUID). Do **not** use `company_id` as a durable checkpoint thread (a failed mid-run must not resume into a later GET).
- **Checkpointer:** optional/off for v1. Persistence is `recommended_questions` + trace tables, not graph state.
- **State** is company-scoped (profile, voice, audience, products, signal shortlists) — not session `SessionState`.

Node names are locked as the 3-step zero-Tavily pipeline contract; prompt/threshold internals may tune without a superseding ADR unless HTTP or “not session graph” changes:

| Node | Job |
|------|-----|
| `select_signals` | Load non-expired HK signals from `raw_news_events` (prioritizing Calendar Lookahead Official Signals, then Brand-Safety-filtered RSS); if corpus is empty/thin, trigger calendar/RSS ingest. Score and shortlist against the **company fingerprint** (name tokens + profile + catalog product names + audience hooks), apply cluster cap, and deterministically block named-org roasts and pure celebrity noise |
| `product_match` | Same PG hybrid retrieve rules as session (org wins SKU); **read-only** — no catalog upsert |
| `compose_questions` | 5–7 zh-HK questions; inject `voice_pack` / `roast_level` and `TrendObject` (`fact_summary`, `implied_public_mood`); bind real `source_signal_ids` (no round-robin fake refs); **dedupe against question texts / trend combos served in the last N days** (query past `recommended_questions` rows — no separate history table) |

**Soft-fail:** LLM miss falls back to template-composed questions from selected signals with a low-quality flag rather than leaving an empty landing.

**Scheduler:** Calendar lookahead and RSS ingest keep their own clocks. The question graph may trigger ingest in `select_signals` so questions do not depend on tick order. Breaking Official Signals bypass this 12h graph and compose on demand via the **Live Question** slot ([ADR 0078](./0078-official-signal-pipeline-and-safety-incidents.md)).

### 4. Sources and audience

- **Calendar Lookahead Official Signals** ([ADR 0078](./0078-official-signal-pipeline-and-safety-incidents.md)) are the primary scheduled timing fuel (1823 public holidays + leave-bridging windows + deterministic lunar/western festivals).
- **Filtered RSS news feeds** (`google_news_hk`, `yahoo_news_hk`) provide secondary background timing fuel after passing the deterministic Brand Safety Gate.
- **Google Trends HK (`pytrends`)** is retired ([ADR 0078](./0078-official-signal-pipeline-and-safety-incidents.md)). **YouTube Data API** remains deferred.
- **Tavily** is not called by the scheduled question worker; it runs on demand inside the user's Session ([ADR 0009](./0009-research-gate-and-tavily-ingest.md)) once a user clicks a card.
- **Meta / platform-native** stays ROADMAP Phase 3 — future source, not shipped here.
- **Audience** comes from company `voice_pack` + `audience_catalog` + catalog products, not `region=HK` recency. `list_top_signals` remains a shared corpus; **selection is per-company**.

### 5. Observability

`session_node_steps` is session-FK’d ([ADR 0007](./0007-admin-trace-viewer.md)). Do **not** overload Session Trace.

- **`question_runs`**: `company_id`, `run_id`, status (`running | succeeded | failed`), trigger = `get_miss` | `refresh` | `scheduler`, quality flags, error, started/finished timestamps.
- Node I/O: dedicated **`question_node_steps`** (mirror of session steps) so `select_signals` / `product_match` (non-LLM) are visible. `llm_call_records` keep `caller=node:question_*` + `company_id`.
- Admin: list runs by company, **with aggregated tokens/cost per run from `llm_call_records`**. Platform admin, not a tenant debugger.

## Considered Options

- **7-node Tavily-researched worker graph (`ensure_signals → cheap_screen → shallow_research → filter → deep_research → product_match → compose_questions`)**: The previous implementation existed to rescue bare Google Trends keywords and unfiltered news headlines via per-candidate Tavily lookups and multi-stage LLM screening. Replaced by the 3-step zero-Tavily pipeline once upstream signals became structured and safety-gated ([ADR 0078](./0078-official-signal-pipeline-and-safety-incidents.md)), cutting latency and Tavily/LLM cost while keeping deep research on-demand in Session.

## Consequences

- SPA: treat 202 + poll GET with backoff and a max-attempt cap; show a generating state instead of a vanishing section; a `failed` run shows an error note + retry CTA (POST refresh). Expired cache stays on screen until the scheduler tick — no stale chip, no landing force-run. Active breaking Official Signals prepend 1–2 Live Questions transparently ([ADR 0078](./0078-official-signal-pipeline-and-safety-incidents.md)). Rationale on cards stays zh-HK or omitted.
- Cost: miss + ~12h staggered scheduler with zero Tavily calls; POST refresh only for failed-empty retry (and CLI). Per-company lock + global questions cap enforced in the Postgres job claim ([ADR 0067](./0067-multi-replica-coordination.md)).
- Session handoff (optional, separable): `POST /api/sessions/{id}/messages` may accept `source_question_id` so the first turn reuses the question's `source_signal_ids` and triggers on-demand Tavily research only if needed; the click target remains `sendMessage`.
- Graph/prompt tuning of selection/compose does not need a new ADR unless the HTTP fill contract or session-graph boundary changes.
- Tests: mock LLM like session nodes; GET miss without signals still triggers ingest in `select_signals`; no Tavily mock required for the question worker.
- Out of this ADR: register-time enqueue (duplicate of first GET); Meta ingest; YouTube Data API (deferred).
