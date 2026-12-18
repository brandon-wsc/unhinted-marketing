# Unhinted — Roadmap

> **Stack:** Python (FastAPI) · LangGraph · PostgreSQL (+ pgvector) · React (Tailwind + shadcn/ui)  
> **Market focus (MVP):** Hong Kong hot search & trends  
> **Product model:** Backend autopilot for signals + user-guided session for content → preview → confirm post

---

## Vision

An AI marketing assistant that **continuously scans HK market signals** (Google Trends in MVP; Meta Graph API in Phase 3), surfaces **actionable content recommendations** tied to company profile and personas, and guides users through **iterative preview** until they confirm—at which point posts go out via **traditional platform APIs** (no LLM involved in publish).

---

## Architecture Principles

| Principle | Decision |
|-----------|----------|
| LLM boundary | LangGraph owns **chat → recommend → preview edit loop** only |
| Confirm / publish | **Traditional HTTP handler** — validate token, call platform API, write receipt. Zero LLM. |
| Autopilot vs session | Hot search & question batch = **background workers**; preview = **on-demand session** |
| Grounding | All factual claims cite `source_signal_ids` verifiable in PostgreSQL |
| BYOK | LiteLLM routes cheap models (scan/summary) vs strong models (strategy/reviewer) |
| Knowledge | PostgreSQL only — signals, topics, personas, graph edges in JSONB |
| Preview | **Revision chain** — user can keep requesting edits until satisfied |
| Auth boundary | **JWT access + refresh**; all session APIs require authenticated user; Confirm validates user owns session |

---

## User System & Authentication

### Model

```
users ──< organization_members >── entities (type=company)
  │
  └──< sessions (user_id, company_id)
```

| Table | Purpose |
|-------|---------|
| `users` | Account: email (unique), password_hash, display_name, is_active |
| `organization_members` | Multi-tenant RBAC: user ↔ company entity, role (`owner` \| `admin` \| `member`) |
| `refresh_tokens` | Hashed refresh token family (rotation + revoke on logout) |

**MVP scope:** email/password login; one default company per new user (auto-created `entities` row + `organization_members` as `owner`). OAuth (Google / Meta) deferred to Phase 4.

### API (`/api/auth/*`)

| Method | Path | Notes |
|--------|------|-------|
| POST | `/api/auth/register` | Create user + default org; returns tokens |
| POST | `/api/auth/login` | Email/password → access + refresh JWT |
| POST | `/api/auth/refresh` | Rotate refresh token; new access token |
| POST | `/api/auth/logout` | Revoke refresh token family |
| GET | `/api/auth/me` | Current user + org memberships |
| PATCH | `/api/auth/me` | Update own display name ([ADR 0046](./adr/0046-account-settings-profile.md)) |

Access token: **15 min** (Bearer header). Refresh token: **7 days** (httpOnly cookie in browser; body for CLI).

### Frontend Login Panel

- Route: `/login` (public) · `/register` (public) · `/` (protected dashboard shell)
- shadcn/ui Card + Form; email/password; error toasts
- Auth context stores access token (memory); refresh via cookie on 401
- Unauthenticated users redirected to `/login`

### Security Defaults

- Passwords: **argon2** via passlib
- JWT signed with `JWT_SECRET` (min 32 bytes in prod)
- Rate limit login/register (Redis or in-memory MVP)
- `sessions.user_id` must match authenticated user on all session endpoints

---

## System Modes (User-Facing)

```
┌─────────────────────────────────────────────────────────────────┐
│  Login / Register                                               │
│  • Email + password · JWT session                               │
└────────────────────────────┬────────────────────────────────────┘
                             ▼
┌─────────────────────────────────────────────────────────────────┐
│  Landing (Chat Mode entry)                                      │
│  • Recommended questions (JSON, cached ~12h)                    │
│  • Based on: company profile + hot search + personas            │
│  • User picks a question or free-form chat                      │
│  • Build order: Landing UI after Chat shell + Agent UI          │
└────────────────────────────┬────────────────────────────────────┘
                             ▼
┌─────────────────────────────────────────────────────────────────┐
│  Chat Mode (discussion)                                         │
│  • Free-form Q&A via `chat` node                                │
│  • Assistant text streams token-by-token over SSE               │
│    (`message.delta` → final `message.assistant`)                │
│  • UI: Streamdown for streaming + final markdown (zh-HK CJK)    │
└────────────────────────────┬────────────────────────────────────┘
                             ▼
┌─────────────────────────────────────────────────────────────────┐
│  Agent Mode                                                     │
│  • session_agent tools surface relevant HK signals              │
│  • propose_angles: can_do[] / cannot_do[] + brief ideas         │
│  • draft_post: brief → grounded post copy                        │
│  • Plan, then user Execute → executor_image_gen → Preview      │
│  • UI: `agent.progress` action-record trail (node + model) —    │
│    do not stream structured Agent JSON as chat markdown; then   │
│    brief / interrupt cards                                      │
│  • Persist trail on user turn:                                  │
│    `session_messages.metadata.agent_actions`                    │
│  • Interrupt CTA: `draft.awaiting_image_ok` + snapshot          │
│    `interrupted` (graph checkpoint / `awaiting_image_ok`)       │
│    so Generate-image survives refresh and failed resume         │
└────────────────────────────┬────────────────────────────────────┘
                             ▼
┌─────────────────────────────────────────────────────────────────┐
│  Preview Mode (iterative)                                       │
│  • Split: left chat (narrow) · right preview (wide); resizable  │
│  • Paged (content-width): Chat primary; Preview / Record as     │
│    push pages (history icon → Record; ready banner → Preview;   │
│    上一頁 back)                                                 │
│  • Canonical draft: caption / hashtags / cta / image_url        │
│  • MVP skin: Instagram phone mock (FB/Threads skins later)      │
│  • AI revise (chat) → reviewer → new revision → SSE             │
│  • User edit: POST /sessions/{id}/draft (no LLM) → new token    │
│  • Chat "可以出" ≠ publish — UI Confirm button only           │
└────────────────────────────┬────────────────────────────────────┘
                             ▼
┌─────────────────────────────────────────────────────────────────┐
│  Confirm (NO LangGraph, NO LLM)                                 │
│  POST /sessions/{id}/confirm                                    │
│  • Dirty UI → auto POST /draft then confirm with new token      │
│  • Read preview_draft · validate approval_token                 │
│  • Platform API (Meta/IG/etc.) · idempotency_key · receipt      │
└─────────────────────────────────────────────────────────────────┘
```

**Phase 3 UI build order:** Chat shell → chat token stream → Agent progress/brief UI → Landing cards → Preview + Confirm → History (sidebar / mobile Record).

**Preview UX (2026-07-30):** One shared draft across Meta siblings; Confirm auto-flushes dirty local fields; optional Apply saves without publishing. Not a markdown editor.

**History UX (2026-07-31):** `sessions.title` + `pinned`; `GET /sessions` list; desktop Gemini-style sidebar; mobile Record push page.

**Frontend chat stack:** hand-rolled React session client (`useSession` + `fetch` SSE with Bearer). No Vercel AI SDK `useChat`. Assistant markdown via standalone [Streamdown](https://streamdown.ai/) + `@streamdown/cjk`.
---

## LangGraph Scope

LangGraph implements the **Session LLM Zone** only. **`preview` is not a graph node** — it is a mode + persist side-effect after image gen (or after a copy-only revise passes review): write `preview_drafts`, set `mode=PREVIEW`, emit SSE.

```
nodes:
  control:     fast_rule_checker · thread_recap · ack_confirm
  agent:       session_agent           # create_agent loop; tools: research,
                                       # propose_angles, draft_post, revise_draft,
                                       # plan_image, handoff, query_market_trends,
                                       # read_attachment (ADR 0062/0064)
  strategy:    angle_gate              # park for user pick when ≥1 angle (ADR 0029/0030; no LLM)
  execute:     executor_image_gen      # dispatch image worker (no LLM; async job)
               hold_locked_plan        # image-park caption revise keeps the locked plan
  quality:     grounding_check · reviewer · _reviewer_fail_bump · review_exhausted
  persist:     persist_preview         # mode=PREVIEW side-effect, no LLM

checkpoint: PostgreSQL LangGraph checkpointer (PostgresSaver);
            thread_id = session.id; checkpoint tables owned by checkpointer setup
            (not hand-written into Alembic app migrations)

NOT in graph: hot_search_worker · question_generator · DALL-E worker · POST /confirm ·
              platform adapters · preview (mode + persist_preview side-effect)
```

### Edge map

```
START → fast_rule_checker ──(confirm-adjacent? → ack_confirm → END)
      → thread_recap → session_agent ─┬─(handoff start)────→ angle_gate ⏸ → session_agent
                                      ├─(draft written)────→ grounding_check → reviewer
                                      ├─(image plan written)→ executor_image_gen ⏸
                                      ├─(handoff to_preview)→ persist_preview → END
                                      ├─(handoff confirm)───→ ack_confirm → END
                                      └─(inline reply)──────→ END

reviewer:
  ├── fail            → _reviewer_fail_bump → session_agent (revise_draft;
  │                     max_review_retries=2; exceed → review_exhausted → END)
  ├── pass + need_image (first AGENT draft, or revise that changes image)
  │                     → session_agent (plan_image) → interrupt_before
  │                       executor_image_gen
  │                     → (pending script+plan already on the preview row)
  │                     → (user Execute via POST /resume-image; Discard restores)
  │                     → executor_image_gen
  │                     → persist_preview (mode=PREVIEW, SSE) → END
  ├── pass + hold_image_park → hold_locked_plan → executor_image_gen ⏸
  └── pass + copy_only revise
                        → persist_preview (mode=PREVIEW, SSE) → END
```

```mermaid
flowchart TD
  startNode[START] --> fastRules[fast_rule_checker]
  fastRules -->|confirm_intent| ack_confirm --> endAck[END]
  fastRules --> thread_recap --> sessionAgent[session_agent]
  sessionAgent -->|handoff_start| angleGate[angle_gate park]
  angleGate --> sessionAgent
  sessionAgent -->|draft_written| grounding_check --> reviewer
  sessionAgent -->|image_plan_written| interruptWait[interrupt_before_image_gen]
  sessionAgent -->|to_preview| persistPreview[persist_preview_SSE]
  sessionAgent -->|inline_reply| endChat[END]
  reviewer -->|fail| bump[_reviewer_fail_bump] --> sessionAgent
  reviewer -->|cap| review_exhausted --> endFail[END]
  reviewer -->|pass_and_need_image| sessionAgent
  reviewer -->|hold_image_park| holdLocked[hold_locked_plan] --> interruptWait
  reviewer -->|pass_copy_only_revise| persistPreview
  interruptWait -->|user_execute| executor_image_gen --> persistPreview
  persistPreview --> endPreview[END]
```

**Agent routing (`agent_next` whitelist — ADR 0062):** the model's `handoff`
tool only writes whitelisted targets (`angle_gate`, `ack_confirm`,
`persist_preview`); drafts and image plans route as deterministic
post-conditions (`grounding_check` / `executor_image_gen`) the model cannot
skip. An unmarked turn ends with the agent's inline reply.

### Interrupts

- Compile with **`interrupt_before=["angle_gate", "executor_image_gen"]`** ([ADR 0036](./adr/0036-image-direction-new-script.md) — plan runs before the park). Code that asks "is it parked" must check **which** node is next.
- Angle pick ([ADR 0029](./adr/0029-angle-persona-bundled-gate.md) / [ADR 0030](./adr/0030-image-format-in-bundled-gate.md)): after `propose_angles` when `brief.angles` ≥ 1, checkpoint pauses at `angle_gate`. Resume via `POST /sessions/{id}/choose-angle` or a typed `POST /messages` (the only park where a message resumes). Non-matching text re-briefs. `GET /messages` returns `recommended_image_format` at this park **and** at the image park.
- Image OK ([ADR 0004](./adr/0004-stop-discard-and-image-resume.md) / [ADR 0036](./adr/0036-image-direction-new-script.md)): after the image plan, checkpoint pauses before `executor_image_gen`. Resume via `POST /sessions/{id}/resume-image` (format already locked). `POST /messages` while image-parked revises and re-parks (a direction change writes a new script + plan; a caption-only edit keeps the locked plan).
- `POST /stop` while parked discards the turn; Stop mid-resume / mid choose-angle re-parks.
- Copy-only revise that does not need a new image skips the image interrupt and goes to `persist_preview`.

### State

```text
messages              # chat transcript
mode                  # CHAT | AGENT | PREVIEW
company_id, user_id, thread_id
brief                 # propose_angles output (can_do[], cannot_do[], angles, persona)
draft                 # post copy (caption, hashtags, CTA)
image_plan            # structured image prompt / composition
image_url             # store object key or provider/placeholder URL; HTTP/SSE emit fetchable URL (ADR 0024)
revision              # integer revision counter
source_signal_ids     # grounding citations
reviewer_feedback     # last fail reasons (or empty on pass)
review_attempts       # retries toward max_review_retries=2
pending_confirm       # set by ack_confirm; Confirm handler checks this + approval_token
approval_token        # per-revision token written with preview_drafts
need_image            # bool — route reviewer → interrupt vs copy-only persist
image_format          # single | comic_4panel — locked at angle_gate (ADR 0030)
chosen_image_format   # pending format pick; sticky across re-brief; cleared after lock
chosen_angle          # pick locked by angle_gate for draft_post; cleared on the agent's output
angle_feedback        # non-matching pick text → agent re-offers via propose_angles
awaiting_angle_pick   # bool — mirrored into sessions.state when parked at interrupt_before angle_gate
awaiting_image_ok     # bool — mirrored into sessions.state when graph is parked at interrupt_before executor_image_gen (UI hydrate)
```

### Nodes

| Node / tool | Type | Writes | SSE (if any) |
|------|------|--------|--------------|
| `fast_rule_checker` | deterministic (+ cheap semantic gate) | `research_rule_pass`, `confirm_intent`, `research.semantic_route` | — |
| `thread_recap` | LLM (medium, ≥12-msg gap only) | `thread_summary`, `summary_upto` | — |
| `session_agent` | LLM agent loop | reply, `agent_next` handoff, tool state slices | `message.delta` (tokens) → `message.assistant`; `llm.failed` on provider/transport errors; `agent.progress` per tool |
| ↳ `research` tool | LLM (cheap) + deterministic merge | `research.search_queries`, `source_signal_ids`, `signals_trusted` | `signals.updated` |
| ↳ `propose_angles` tool | LLM (medium) | `brief`, `mode=AGENT`, `ranked_signals`, `primary_product` | `agent.progress` → `brief.updated` |
| ↳ `draft_post` / `revise_draft` tools | LLM (medium) | `draft`, clear/adjust `need_image` | `agent.progress` → `draft.copy_updated` |
| ↳ `plan_image` tool | LLM (medium) | `image_plan` | `agent.progress` → `draft.image_plan_updated` |
| `angle_gate` | deterministic | `chosen_angle` / `chosen_persona` / `angle_feedback` / `active_persona` | persist-side `draft.awaiting_angle_pick` on park |
| `executor_image_gen` | async dispatch | `image_url` | `draft.image_pending` → `draft.updated` |
| `grounding_check` | deterministic | pass/fail on `source_signal_ids` | — |
| `reviewer` | LLM (strong) | `reviewer_feedback`, `review_attempts` | `agent.progress` → `review.completed` |
| `ack_confirm` | LLM (cheap) | `pending_confirm=true` | `confirm.pending` |
| *(side-effect)* `persist_preview` | deterministic | `preview_drafts` row, `mode=PREVIEW`, `approval_token`, `revision++` | `preview.updated` |

---

## Tech Stack

| Layer | Choice | Notes |
|-------|--------|-------|
| API | FastAPI + uvicorn | REST + SSE for preview updates |
| Auth | JWT (python-jose) + argon2 | Access/refresh; httpOnly refresh cookie |
| Workers | Python (`cmd/worker`, `cmd/scheduler`) | Postgres `jobs` queue ([ADR 0039](./adr/0039-postgres-job-queue.md)); `cmd.worker serve`; broker only if fan-out ever needs one |
| Agent | LangGraph + LiteLLM | Structured output via Pydantic |
| DB | PostgreSQL 16+ | pgvector for signal similarity (MVP) |
| Cache / queue | Postgres `jobs` table ([ADR 0039](./adr/0039-postgres-job-queue.md)) | SKIP LOCKED claim + `dedupe_key`; Redis stays unprovisioned (rate limits in-process) |
| Media | Local disk default on-prem; optional S3-compatible; AWS S3 in cloud ([ADR 0024](./adr/0024-media-storage-local-and-s3.md)) | Postgres stores object keys; URLs derived at read |
| Frontend | React + Vite + Tailwind + Streamdown | Session UI; Streamdown for streaming MD; shadcn optional later |
| Hot search | pytrends / SerpAPI | Meta Graph API Phase 3 |

---

## Repository Layout (Target)

```
unhinted-marketing/
├── cmd/
│   ├── api/                 # FastAPI entrypoint (public routes under /api)
│   ├── worker/              # `serve` job-queue consumer (ADR 0039) + ops CLI
│   └── scheduler/           # Cron tick → enqueue jobs (hot_search, questions)
├── internal/
│   ├── auth/                # JWT, password, deps, refresh tokens
│   ├── perception/          # hot_search, news_scanner, news_promoter
│   ├── session/             # LangGraph graph, nodes, checkpointer
│   ├── reasoning/           # reviewer helpers, planner (Phase 5 autopilot)
│   ├── tools/               # query_market_trends, publish adapters (stubs → real)
│   ├── memory/              # PG repos, pgvector, persona seed
│   ├── reliability/         # validator, budget breaker, hallucination check
│   └── llm/                 # LiteLLM router, BYOK config
├── schemas/                 # JSON Schema + Pydantic models
├── migrations/              # PostgreSQL (Alembic)
├── web/                     # React dashboard + login panel
└── docs/
    └── ROADMAP.md           # this file
```

---

## PostgreSQL Schema (Core Tables)

| Table | Purpose |
|-------|---------|
| `users` | Auth accounts (email, password_hash, display_name) |
| `organization_members` | User ↔ company RBAC |
| `refresh_tokens` | Rotating refresh token store (hashed) |
| `raw_news_events` | Every ingested item (url, excerpt, url_hash, signal_id) |
| `entities` | brands, topics, personas, campaigns, **companies** (`profile` JSONB) |
| `edges` | MENTIONS, AFFECTS, TARGETS, PERFORMED_ON + source_signal_id |
| `campaigns` | Operational campaign state |
| `sessions` | User session state (mode, company_id, **user_id**, title, pinned) |
| `session_messages` | Chat log (left panel). User rows always; assistant rows for chat / ack / LLM errors — Agent brief/draft are not chat rows |
| `preview_drafts` | Revision chain (copy, image, platform, approval_token) |
| `tool_receipts` | Idempotent execution receipts |
| `byok_providers` / `byok_models` / `byok_routing` | Org BYOK: encrypted provider keys, model registry, per-tier slots ([ADR 0020](./adr/0020-org-byok-keys-models-routing.md)) |
| `recommended_questions` | Cached 12h batch JSON |

---

## Knowledge (PostgreSQL)

All curated marketing knowledge lives in PostgreSQL — no markdown bundle in repo. **Design SSOT:** [knowledge/README.md](./knowledge/README.md) (MODEL · SESSION · COLLECT).

| Store | Contents |
|-------|----------|
| `raw_news_events` | Ingested HK signals (title, excerpt, metrics, provenance) |
| `entities` (type `topic`) | Promoted hot-search topics (`profile` JSONB) |
| `entities` (type `persona`) | Marketing personas (`profile` JSONB; seeded defaults) |
| `edges` | Graph links (`AFFECTS`, etc.) with `source_signal_id` |

Personas are seeded on first question generation; promoted topics are created by the `promote` worker.

## Hot Search Sources (Phased)

| Phase | Source | Method |
|-------|--------|--------|
| MVP | Google Trends HK | pytrends / SerpAPI |
| MVP+ | Tavily web search (session on-demand) | Ingest → `raw_news_events` ([ADR 0009](./adr/0009-research-gate-and-tavily-ingest.md)); optional batch later; not free-browse from chat |
| P3 | Meta trending / insights | Graph API (business account) |

Google News RSS was evaluated and **removed** — poor HK relevance, redirect URLs, not true hot search. No news RSS in future phases.

All metrics stored in PG with provenance before LLM reads them. Session research that needs facts uses **PG ∪ Tavily** (both); Tavily never answers without upsert.

---

## External Tools (Schema-Validated)

1. **`query_market_trends`** (read-only) — background worker + session_agent tool in session  
2. **`publish_social_post`** — called only from Confirm handler, not LangGraph  
3. **`launch_ad_campaign`** — Phase 3, requires `approval_token` + atomic budget cap  

---

## Safety (Immutable Policy)

- Max daily ad spend & publish rate limits  
- Topic/region blocklists  
- `approval_token` required per preview revision before Confirm enabled  
- Read-only degradation when reviewer confidence below threshold  
- Outbound claims must cite verifiable `source_signal_ids`  
- Session endpoints enforce `user_id` ownership  

---

## Phase Plan

### Phase 0 — Project Bootstrap ✅

- [x] Git repository initialized
- [x] `docs/ROADMAP.md`
- [x] User system design (users, org members, JWT auth)
- [x] `.env.example` (dev DB at `192.168.5.20:5434`)
- [x] Python project skeleton (`pyproject.toml`, `cmd/`, `internal/`)
- [x] Auth API: register, login, refresh, logout, me
- [x] Alembic migration: `users`, `organization_members`, `refresh_tokens`
- [x] React login panel (`web/`) — `/login`, `/register`, auth context
- [x] Minimal README (+ GETTING_STARTED for dev setup)

### Phase 1 — Data & Autopilot Backend ✅

**Goal:** Background ingestion + landing-page question cache; no UI yet (CLI/logs).

- [x] PostgreSQL migrations: `raw_news_events`, `entities`, `edges`, `recommended_questions`
- [x] `hot_search_worker` — Google Trends HK → PG
- [x] `question_generator_worker` — company profile + signals → JSON, cache 12h
- [x] LiteLLM BYOK config loader
- [x] Default personas in `entities` (type=persona, seeded on first use)
- [x] `news_promoter` worker — threshold → topic entity + edge in PG

**Exit criteria:** CLI shows top HK signals; cached recommended questions JSON served via API.

### Phase 2 — LangGraph Session + API

**Goal:** Full chat → agent → iterative preview loop; Confirm stubbed. HK signals from Google Trends (Phase 1) until Meta ingest lands in Phase 3.

- [x] Migrations: `sessions`, `session_messages`, `preview_drafts`, `tool_receipts`
- [x] LangGraph graph: CHAT → AGENT → PREVIEW (revise loop) + PostgreSQL checkpointer (`thread_id = session.id`)
- [x] Session graph: `fast_rule_checker`, `thread_recap`, `session_agent` (tools: research / propose_angles / draft_post / revise_draft / plan_image / handoff), `angle_gate`, `executor_image_gen`, `grounding_check`, `reviewer`, `ack_confirm` (+ `persist_preview` side-effect; not a node) — single topology since [ADR 0064](./adr/0064-legacy-topology-cutover.md)
- [x] Graph interrupts: `interrupt_before=["angle_gate", "executor_image_gen"]` ([ADR 0036](./adr/0036-image-direction-new-script.md)); angle pick via `POST /choose-angle` or typed message ([ADR 0029](./adr/0029-angle-persona-bundled-gate.md)); image resume via `POST /resume-image`; Stop discards ([ADR 0004](./adr/0004-stop-discard-and-image-resume.md))
- [x] FastAPI: `POST /sessions`, `POST /messages`, `POST /choose-angle`, `POST /resume-image`, `POST /stop`, `GET /events` (SSE)
- [ ] Image generation worker (`executor_image_gen` dispatches; placeholder/local URL in `preview_drafts` for MVP)
- [x] `POST /sessions/{id}/confirm` — **traditional handler**, stub platform adapter → writes `tool_receipts` row
- [x] Tool schema validators (Pydantic + JSON Schema) for `query_market_trends` / `publish_social_post` / canonical draft + SSE catalog (`schemas/contracts.py`, `schemas/tools.py`; mirrors in `docs/contracts/`). Node wiring to tool adapters remains a follow-up.
- [x] Research gate: `fast_rule_checker` + `research` tool (query-gen + Tavily∪PG ingest) ([ADR 0009](./adr/0009-research-gate-and-tavily-ingest.md)); admin Research tab ([ADR 0007](./adr/0007-admin-trace-viewer.md))

**Exit criteria:** curl/HTTPie flow from question → draft → 3 revisions → confirm → receipt row.

### Phase 3 — React Dashboard + Meta Signals

**Goal:** Session UI with streaming chat + Agent progress; Confirm is a button, not chat. Add Meta Graph API as secondary HK signal source.

**UI build order:** Chat shell → chat token stream → Agent UI → Landing cards → Preview + Confirm.

- [ ] Meta Graph API hot search worker (trending / page insights → `raw_news_events`)
- [x] Vite + React + Tailwind in `web/` (auth + session workspace)
- [x] Protected routes; redirect unauthenticated → `/login`
- [x] Chat UI shell: `useSession` + composer + Streamdown message list (SSE via `fetch` + Bearer)
- [x] Chat token stream: LiteLLM streaming on `chat` node → SSE `message.delta` → final `message.assistant`
- [x] Agent UI: SSE `agent.progress` `{node, model_tier, model}` → in-chat action-record trail (persisted on user message `metadata.agent_actions`; hydrate on reopen) + brief / interrupt cards; snapshot `interrupted` restores Generate-image CTA **or** angle-pick card (`draft.awaiting_angle_pick`, [ADR 0029](./adr/0029-angle-persona-bundled-gate.md)) (no Agent JSON as streamed chat MD)
- [x] Landing: recommended questions cards (poll or SSE refresh)
- [x] Preview Mode: split left chat / right IG mock (resizable leftover) + editable fields; paged Preview push page (canonical draft; SSE `preview.updated` + copy)
- [x] `POST /sessions/{id}/draft` — manual revision (no LLM); sync session.state + graph checkpoint
- [x] Confirm button → dirty auto-flush then `/confirm`; shows stub receipt status
- [x] `GET /sessions` + `GET /sessions/{id}/messages` — history list + hydrate after refresh
- [x] `PATCH /sessions/{id}` + `DELETE /sessions/{id}` — rename / pin / delete (desktop sidebar; mobile Record page)
- [x] LLM call records + platform levels + admin page ([ADR 0005](./adr/0005-platform-levels-and-llm-records.md)): every provider call → `llm_call_records`; `GET /api/admin/llm-calls` gated by `platform_level`; web `/admin` records viewer (filters, detail drawer)
- [x] Admin Trace viewer ([ADR 0007](./adr/0007-admin-trace-viewer.md)): `session_node_steps` + turn correlation; admin tabs Node steps + Session Trace (messages, revisions, signal grounding)
- [x] Mount HTTP API under `/api/…` ([ADR 0006](./adr/0006-api-path-prefix-and-spa-proxy.md)) — SPA `/admin` refresh no longer collides with API
- [x] BYOK settings page (keys / models / routing; editor-only)

**Exit criteria:** End-to-end demo in browser for one platform (TBD: IG / FB / Threads).

### Phase 4 — Live Publish

- [ ] Real Meta/IG Graph API integration in Confirm handler
- [ ] Budget circuit breaker (atomic PG updates)
- [x] Job queue — Postgres `jobs` table + `cmd.worker serve` ([ADR 0039](./adr/0039-postgres-job-queue.md)); Redis/broker deferred unless fan-out needs it
- [x] Media storage: local disk default on-prem; optional S3-compatible; AWS S3 in cloud ([ADR 0024](./adr/0024-media-storage-local-and-s3.md)). Portal-driven local→S3 migrate ([ADR 0025](./adr/0025-db-storage-config-and-portal-migration.md)). Signed/private URLs remain STATUS hardening
- [ ] OAuth providers (Google) for login

### Phase 5 — Autonomous Extensions (Optional)

- [ ] Full `agent_orchestrator` autopilot loop (Scan → Triage → Plan → Review → Execute)
- [ ] `launch_ad_campaign` with approval_token
- [ ] Knowledge export API (optional JSON dump for admin)
- [ ] Dedicated vector DB migration path from pgvector

---

## LLM Task Routing

| Task | Model tier | Runs in |
|------|------------|---------|
| Hot search summarize | cheap | worker |
| Recommended questions (12h) | cheap | worker |
| Session trend search (`research` / `propose_angles`) | cheap | LangGraph |
| Angle brief (`propose_angles`) | medium | LangGraph |
| Brief → post (`draft_post`) | medium | LangGraph |
| Preview edit (`revise_draft`) | medium | LangGraph |
| Reviewer / compliance (`reviewer`) | strong | LangGraph |
| Image plan (`plan_image`) | medium | LangGraph |
| Image render (`executor_image_gen`) | **none** | worker (dispatched from graph) |
| **Confirm / publish** | **none** | **API handler** |

---

## Open Decisions

| # | Question | Default if unset |
|---|----------|------------------|
| 1 | Company profile storage | PG JSON column on `entities` (type=company) |
| 2 | First publish platform | Instagram (Meta Graph API) |
| 3 | Image provider | OpenAI DALL-E 3 |
| 4 | Redis in MVP | **Decided — no broker.** PG `jobs` table is the queue ([ADR 0039](./adr/0039-postgres-job-queue.md)); revisit only for wide fan-out |
| 5 | Secondary HK signal source | Meta Graph API (Phase 3); no news RSS |
| 6 | Migration tool | Alembic (Python-native) |
| 7 | Auth provider (MVP) | Email/password JWT; OAuth Phase 4 |

---

## Definition of Done (MVP)

1. HK hot search ingests automatically without user action  
2. Landing shows ≥5 recommended questions refreshed every ~12h  
3. User can **register, login**, and access protected dashboard  
4. User can chat, get can/cannot recommendation, enter preview  
5. User can revise preview unlimited times; each revision reviewer-gated  
6. Confirm posts via platform API with idempotency + receipt (no LLM)  
7. All claims traceable to `source_signal_ids` in PostgreSQL  

---

## References

- [LangGraph docs](https://langchain-ai.github.io/langgraph/)
- [LiteLLM](https://docs.litellm.ai/)
- [OpenAPI](./openapi.json) — generated; refresh with `python -m scripts.export_contracts`
- [Contract JSON Schemas](./contracts/) — draft / SSE / tools
- [Session TS mirrors](../web/src/features/session/generated/) — generated; refresh with `cd scripts/typescript_gen && npm run generate`
- [ADRs](./adr/) — product decisions
- [AGENTS.md](../AGENTS.md) — portable coding-agent SSOT (not editor-specific rules)
