# ADR 0075: Outbound Knowledge Sources via Read-Only MCP

- **Status:** Accepted
- **Date:** 2026-12-12
- **Amends:** [AGENTS.md](../../AGENTS.md) Hard Boundary 3 (PostgreSQL-only) — boundary text amended in KS1, behavior live in KS3; the durable knowledge store stays PostgreSQL
- **Related:** [ADR 0003](./0003-confirm-without-llm.md), [ADR 0011](./0011-knowledge-commit-without-llm.md), [ADR 0023](./0023-deployment-mode-flag.md), [ADR 0047](./0047-session-file-attachments.md), [ADR 0051](./0051-remote-mcp-server.md), [CONTEXT.md](../../CONTEXT.md), [EXTERNAL_SOURCES_SPEC.md](../knowledge/EXTERNAL_SOURCES_SPEC.md)

## Context

Enterprise customers often already operate internal RAG pipelines or ontology / knowledge graph services exposed over MCP. Unhinted currently enforces a strict PostgreSQL-only knowledge boundary (`products`, `voice_pack`, `audience_catalog`, signals, and session attachments) and acts as an **inbound** MCP server ([ADR 0051](./0051-remote-mcp-server.md), **MCP Run** in [CONTEXT.md](../../CONTEXT.md)).

Passing raw customer MCP tools directly into `session_agent` would break Unhinted's structured drafting and grounding guarantees: arbitrary tool outputs can flood context, bypass `product_clarify`, leak untrusted tool descriptions (tool poisoning / rug pull), and create confused-deputy access leaks when an organization shares a single high-privilege credential.

## Decision

### 1. Terminology & Read-Only Scope

Introduce two domain concepts in [CONTEXT.md](../../CONTEXT.md) to stay distinct from inbound **MCP Run**:

- **Knowledge Source**: an organization-registered, read-only external MCP endpoint with an administrator-approved tool allowlist and a short natural-language `usage_hint`.
- **Knowledge Grant**: an individual user's delegated OAuth 2.1 (Authorization Code + PKCE) authorization for a specific Knowledge Source.

All outbound Knowledge Source operations are **strictly read-only**. Write-back, publish, and org-catalog mutation remain outside the LLM loop ([ADR 0003](./0003-confirm-without-llm.md), [ADR 0011](./0011-knowledge-commit-without-llm.md)).

### 2. Enterprise AI Workspace Model (Reference Facts Plane)

For MVP, Knowledge Sources sit as an **on-demand Reference Facts plane** alongside session attachments ([ADR 0047](./0047-session-file-attachments.md)):

- They **do not replace** PostgreSQL `products` (`product_matcher` / `product_clarify` / `Approvals`) or deterministic `voice_pack` / `forbidden_phrases` enforcement ([ADR 0074](./0074-deterministic-voice-lint-before-reviewer.md)).
- Org admins provide a concise `usage_hint` (1–500 characters, roughly 1–3 sentences) per Knowledge Source describing what it contains and when the agent should query it.
- External MCP tools are **never** passed through raw to the LLM. The agent calls a single Unhinted-owned internal tool (e.g., `query_knowledge_source`) backed by a backend adapter.

### 3. Generic Slice Normalization & Bounded Execution

To avoid per-customer ontology schema mapping in MVP:

- The backend adapter normalizes standard MCP `text` and JSON responses into bounded slices (`{ ref, title, text }`), applying best-effort extraction for `title`/`url`/`id` and synthesizing `<source_slug>:<tool>#<idx>` refs otherwise.
- Every turn enforces hard execution bounds: capped calls per turn (e.g., 2–3), max slices per call (e.g., 5), response byte limit, and strict request timeout (e.g., 8s).
- Errors fail closed (return `{ slices: [], error: "..." }`, never raise into the graph). Returned slices are wrapped as untrusted data for `propose_angles`, `draft_post`, and `grounding_check`.

### 4. Governance, Auth & Anti-Rug-Pull

- **Org Admin registration only** (`require_company_settings_editor`): members cannot register arbitrary external MCP URLs.
- **Per-user Knowledge Grant by default**: each member connects via OAuth 2.1 (PKCE) so the customer's RAG/ontology enforces its own RBAC/ACL. An Org Admin may explicitly opt in to an **Org-shared Token** fallback (with an explicit UI warning) for non-sensitive/public knowledge bases that lack an OAuth server.
- **Credentials** are encrypted at rest, write-only at the API (never returned in responses), and never written to `SessionState`, checkpoints, or logs. The adapter selects exactly one credential per source from its `auth_mode`; a per-user grant is never used for an `org_shared_token` source, and the shared token is never used for a `user_oauth` source.
- **Missing or expired Knowledge Grant**: turns **gracefully degrade** (skip the unavailable source and surface a lightweight reconnect prompt) rather than introducing a new parked turn state.
- **Schema-hash pinning**: admin approval pins both tool names and their input/output schema hash. Any detected schema or description drift suspends the tool fail-closed until an Org Admin re-approves.

### 5. Transport & Deployment Mode Network Policy

- Remote **Streamable HTTP / SSE over HTTPS only** — user-supplied local `stdio` commands are never executed.
- Both **Deployment Modes** ([ADR 0023](./0023-deployment-mode-flag.md)) share the same contract, with egress policy governed by Deployment Mode:
  - **Cloud**: block private, loopback, link-local, and cloud-metadata IPs after DNS resolution (with redirect and DNS-rebinding protection) via an egress boundary.
  - **On-premises**: allow administrator-configured private host allowlists for internal VPC/LAN RAG and ontology endpoints.

### 6. Deferred: Cloud Admin Trace Privacy

External slices follow existing `llm_call_records` behavior for now (sessions remain owner-only via `_require_owned_session`). Whether Cloud platform admins (`platform_level >= 6`) should have visibility into user messages and external knowledge payloads is deferred to a separate platform-wide privacy ADR.

## Consequences

- Customers can connect existing RAG/ontology MCP servers without rewriting their server outputs to a custom Unhinted schema.
- Unhinted's existing `product_clarify`, `voice_pack` lint, Stop/Resume state machine, and human-only Confirm/Approvals boundaries remain intact.
- Hard Boundary #3 in `AGENTS.md` ("PostgreSQL only") gains a narrowly scoped, read-only live retrieval exception. The amendment to `AGENTS.md` lands in KS1, ahead of the code, so the boundary text and the implementation never disagree; the durable knowledge store remains PostgreSQL and external MCP slices are turn-scoped reference evidence only.
- Future extensions (optional `always_query` compliance hook or structured external product resolver) can layer onto the same Knowledge Source registry without breaking the MVP contract.
