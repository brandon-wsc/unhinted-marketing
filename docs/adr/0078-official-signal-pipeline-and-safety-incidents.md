# ADR 0078 — Official signal pipeline, safety incidents, and live questions

- **Date:** 2026-12-29
- **Related:** [ADR 0009](./0009-research-gate-and-tavily-ingest.md) (PG as sole signal store; on-demand Tavily in session); [ADR 0018](./0018-recommended-questions-worker-graph.md) (3-step scheduled question graph); [ADR 0050](./0050-ingest-schedule-instance-settings.md) (ingest schedule knobs); [ADR 0066](./0066-short-lived-db-transactions.md) (short-lived DB transactions); [ADR 0074](./0074-deterministic-voice-lint-before-reviewer.md) (deterministic precheck + semantic reviewer)

## Context

The signal pipeline currently ingests `google_trends_hk` (`pytrends`, title-only keywords prone to rate limits and celebrity/stock noise) plus unfiltered `google_news_hk` and `yahoo_news_hk` RSS feeds into `raw_news_events`. Three structural gaps make the resulting trends miss the mark for Hong Kong brands:

1. **Noisy, low-context sources.** Bare Google Trends terms and general news headlines rarely capture the shared, high-resonance Hong Kong moments (typhoons, black rain, major transit paralysis, long-weekend planning, local festivals).
2. **No lifecycle or state diff.** `upsert_signal` overwrites `ingested_at = now` on every poll and `list_top_signals` sorts strictly by `ingested_at DESC`. Stale items stay artificially fresh, and cancelled warnings never expire.
3. **No deterministic Brand Safety Gate.** Fatal accidents, casualties, and disasters from news feeds enter `raw_news_events` alongside safe signals, leaving avoidance to downstream LLM prompts. Furthermore, the session `reviewer` has no awareness of active local tragedies when evaluating playful user-prompted drafts.
4. **Cadence mismatch.** A 60-minute ingest cycle and 12-hour `recommended_questions` cache cannot surface a sudden T8 or Black Rain timely, yet re-running the full per-company `Question Run` on every weather transition would cause multi-tenant cost spikes and leave stale cards up after a warning is cancelled.

## Decision

### 1. Dual-track Official Signal ingestion and `pytrends` removal

Replace `google_trends_hk` (`pytrends`) and Trends-only `news_promoter` promotion with two authoritative Hong Kong ingestion tracks, while retaining general news RSS as secondary background fuel:

- **Breaking track (10–15 min polling):**
  - **Hong Kong Observatory (HKO) Open Data API** (`warnsum` for structured warning codes, `swt` for special weather tips, `fnd` for 9-day forecast).
  - **Transport Department Special Traffic News RSS**, gated by a strict territory-wide allowlist (MTR service disruptions/suspensions, cross-harbour tunnel full closures, major expressway paralysis, ferry/airport suspensions).
- **Calendar Lookahead track (daily):**
  - **GovHK 1823 public holidays JSON/iCal**, computing upcoming holiday and leave-bridging ("請 N 放 M") windows (e.g. 7-day and 3-day lookaheads).
  - **Deterministic local rule engine** (`lunar-python` for non-statutory lunar festivals and 24 solar terms such as 年廿八, 中秋正日, 冬至, plus fixed/weekday western rules such as Mother's Day, Father's Day, Back-to-School, Black Friday).
  - Unscheduled annual Hong Kong mega-events (e.g. Book Fair, DSE release, Budget) are explicitly out of MVP scope; general RSS covers them organically when news breaks.
- **Secondary background RSS (60 min):** `google_news_hk` and `yahoo_news_hk` remain active but pass through the same deterministic Brand Safety Gate before writing to `raw_news_events`.

### 2. State diff, lifecycle, and normalized `TrendObject` in PostgreSQL

PostgreSQL (`raw_news_events`) remains the sole durable signal store — no parallel queue or external store.

- Each Official Signal tracks a deterministic `state_hash`, lifecycle `status` (`potential | active | expired`), `expires_at` (TTL), and source track (`breaking | calendar | rss`).
- **Transition-only freshness:** `ingested_at` (used for recency ordering) advances **only on an actual state transition** (e.g., `NONE → potential T8 → active T8 → expired`). Repeated polls with an unchanged `state_hash` do not bump freshness or re-emit notifications.
- **Normalized `TrendObject` metadata** (typed in `schemas/perception.py`, stored in `metrics` JSONB) carries `fact_summary`, `implied_public_mood` (deterministic mapping for known official codes and calendar windows), and `trigger_window`.
- `list_top_signals` excludes `status = 'expired'` and rows past `expires_at`, ranking active Official Signals ahead of general RSS.

### 3. Deterministic denoise and fail-closed `safety_incidents` table

- **Denoise threshold (holiday/work-impact rule):** Weather and traffic signals that do not disrupt Hong Kong holidays or work/commute rhythms are dropped at ingest — specifically T1, plain T3 (without an HKO T8 pre-warning), Amber Rain, Red Rain, Cold/Hot warnings, and localized/routine roadworks. Retained breaking signals are T8+ (including HKO `potential` T8 pre-warnings), Black Rain, and territory-wide transit paralysis.
- **Brand Safety Gate (fail-closed):** Any ingested item (breaking or RSS) matching casualty, fatality, major multi-alarm fire, or severe disaster rules **never enters `raw_news_events`**. Instead, it is written to a dedicated **`safety_incidents`** table with a bounded TTL (48–72h), scope (`localized | territory_wide`), and concise summary.
- **Reviewer integration ([ADR 0074](./0074-deterministic-voice-lint-before-reviewer.md)):** Before calling the semantic `reviewer`, the session loads active (non-expired) `safety_incidents` as compact read-only context:
  - Drafts referencing an incident's location, event, or theme are rejected.
  - Unrelated commercial posts are not blocked by localized incidents.
  - Territory-wide disasters instruct the reviewer to flag tone-deaf banter.

### 4. Layered landing composition — Live Question slot (lazy on-read)

Breaking Official Signals and Calendar Lookahead signals feed different layers of the landing experience:

- **Calendar Lookahead** (and filtered RSS) feed the **12-hour scheduled `Question Run`** ([ADR 0018](./0018-recommended-questions-worker-graph.md)) and session `ranked_signals`.
- **Breaking Official Signals** feed session `ranked_signals` immediately and populate a **Live Question** slot on `GET /api/companies/{id}/recommended-questions` without recalculating the 12-hour scheduled batch:
  - **Lazy on-read:** Cached per `(company_id, signal_id, state_hash)` with `expires_at` tied to the signal's TTL. Inactive companies incur zero LLM cost.
  - **2-step fast path:** On cache miss for an `active` breaking signal, run `product_match` (PG retrieve) + 1 FAST-tier LLM call using `voice_pack` and the `TrendObject` (no Tavily, no DB transaction held across the LLM call per [ADR 0066](./0066-short-lived-db-transactions.md)).
  - **Inline await with shielded background fill:** `GET /recommended-questions` awaits the fast path up to a short inline budget (~3s) and prepends 1–2 Live Questions ahead of the scheduled cards. If the LLM call exceeds the inline budget, the GET soft-fails immediately to the cached scheduled questions without blocking the landing page, while the deduplicated in-flight task continues in the background (25s cap) and writes the result into `live_questions` via a fresh short-lived DB session so subsequent reads hit cache immediately.
  - **Instant withdrawal:** Once the underlying Official Signal transitions to `expired` (e.g. T8 lowered, MTR restored), its Live Question is omitted immediately on the next read.

## Considered Options

- **Re-trigger the full 12h `Question Run` on breaking transitions:** Rejected because multi-tenant fan-out spikes LLM cost, rapid HKO escalations require complex cooldown/debounce tuning, and cancelled warnings would linger until the next 12h tick.
- **Zero-LLM template Live Questions:** Rejected because generic templates cannot bridge a breaking moment to a company's specific products or voice before the user enters a session.
- **Background push or non-blocking miss for Live Questions:** Rejected because background push wastes tokens on inactive organizations, while a non-blocking miss forces an extra SPA poll/refresh path for a ~1–2s FAST-tier call.
- **Status flag on `raw_news_events` for safety blackouts:** Rejected in favor of a separate `safety_incidents` table so no signal query can accidentally leak a casualty event through a missing `WHERE` clause.
- **Hardcoded dates or LLM date extraction from Google News for annual mega-events:** Rejected as brittle and maintenance-heavy; deferred from MVP (future path is a date-free keyword watchlist boosted by RSS cluster count).

## Consequences

- `pytrends` dependency, `internal/perception/hot_search.py`, and Trends-only promotion in `news_promoter.py` are retired; `scheduler` adds a short-interval breaking-signal job alongside the daily calendar lookahead job and existing 60-minute RSS job.
- One Alembic migration adds lifecycle columns (`status`, `state_hash`, `expires_at`, `track`) to `raw_news_events`, creates `safety_incidents`, and adds the per-company Live Question cache table.
- `GET /api/companies/{id}/recommended-questions` keeps its existing response shape (`questions` list) while prepending active Live Questions; no SPA polling contract change is required.
- Session `reviewer` gains a tiny read-only DB lookup for active `safety_incidents` (0–3 rows in normal operation) before its semantic pass.
- Unit tests mock HKO JSON, TD RSS XML, 1823 holiday JSON, and deterministic lunar dates; no external network calls run in CI.
