# Architecture Decision Records

Immutable-ish product/architecture decisions. STATUS may summarize; **ADRs are the durable record**.

| ID | Title | Status |
|----|-------|--------|
| [0001](./0001-preview-canonical-draft.md) | Preview Mode canonical draft | Accepted |
| [0002](./0002-rest-source-of-truth-sse-enhancement.md) | REST SSOT; SSE enhancement | Accepted |
| [0003](./0003-confirm-without-llm.md) | Confirm / publish without LLM | Accepted |
| [0004](./0004-stop-discard-and-image-resume.md) | Stop discards turn; explicit image resume | Accepted (§1 superseded by 0016) |
| [0005](./0005-platform-levels-and-llm-records.md) | Platform levels + LLM call records | Accepted |
| [0006](./0006-api-path-prefix-and-spa-proxy.md) | API `/api` prefix vs SPA same-origin proxy | Accepted (executed; well-known exception 0051) |
| [0007](./0007-admin-trace-viewer.md) | Admin Trace viewer (node-steps + session) | Accepted |
| [0008](./0008-preview-images-append-only.md) | Append-only preview images + draft `media_ids` | Accepted (`url` storage amended by 0024) |
| [0009](./0009-research-gate-and-tavily-ingest.md) | Unified intent + research gate; Tavily∪PG ingest | Accepted |
| [0010](./0010-org-membership-invites-and-shared-assets.md) | Org membership, invite links, shared-asset scope | Accepted (§4 amended by 0013; §2 by 0014) |
| [0011](./0011-knowledge-commit-without-llm.md) | Knowledge commit without LLM (K6 Approvals) | Accepted |
| [0013](./0013-invite-accept-replaces-bootstrap-org.md) | Invite accept replaces bootstrap solo org | Accepted (amended by 0015) |
| [0014](./0014-invite-public-preview.md) | Public invite preview (email + company name) | Accepted (email masked by 0070) |
| [0015](./0015-invite-rehome-solo-products.md) | Solo-org invite accept rehomes products to Mine | Accepted |
| [0016](./0016-queue-send-while-turn-in-flight.md) | Queue send while a turn is in flight | Accepted (§6 superseded by 0031) |
| [0017](./0017-session-fork.md) | Session fork (branch a chat at an assistant message) | Accepted (shared media keys: 0024 GC) |
| [0018](./0018-recommended-questions-worker-graph.md) | Recommended questions worker graph + fill contract | Accepted |
| [0019](./0019-pydantic-ai-inner-harness.md) | Pydantic AI inner harness; session graph narrows to mode/lifecycle | Superseded by 0060 |
| [0020](./0020-org-byok-keys-models-routing.md) | Org BYOK: provider keys, model registry, per-tier routing | Accepted (enum + Completions-only surface amended by 0021; compat image path 2026-09-12) |
| [0021](./0021-org-byok-native-gemini.md) | Org BYOK: native Gemini + Vertex Express | Accepted |
| [0022](./0022-real-publish-instagram.md) | Real publish: Instagram adapter, org social accounts, receipt status | Accepted (Confirm image URL amended by 0024; external URL 2026-09-18; OAuth callback from `web_base_url` 2026-09-19; public-URL precondition gate 0043 §1) |
| [0023](./0023-deployment-mode-flag.md) | Deployment mode flag (cloud vs on-prem) | Accepted (first behavior branch: 0024) |
| [0024](./0024-media-storage-local-and-s3.md) | Media storage: local default on-prem (optional S3-compatible), AWS S3 in cloud | Accepted (§1 superseded by 0025; local browser URLs relative 2026-09-18; provider URL pass-through superseded by 0043 §2) |
| [0025](./0025-db-storage-config-and-portal-migration.md) | DB-backed storage config + portal local→S3 migration | Accepted |
| [0026](./0026-onprem-first-run-setup.md) | On-prem first-run setup, invite-only register, DB instance settings | Accepted |
| [0027](./0027-docker-deploy-packages.md) | Docker deployment packages (all-in-one vs external-DB) | Accepted |
| [0028](./0028-angle-pick-before-draft.md) | Angle pick parks before drafting | Superseded by 0029 |
| [0029](./0029-angle-persona-bundled-gate.md) | Bundled angle + persona gate | Accepted (gate may be answered via MCP: 0051) |
| [0030](./0030-image-format-in-bundled-gate.md) | Image format rides the bundled angle gate | Accepted (§6 superseded by 0036; gate via MCP: 0051) |
| [0031](./0031-queue-send-while-image-parked.md) | Queue Send while parked at image OK | Superseded by 0036 |
| [0036](./0036-image-direction-new-script.md) | Image direction change is a new script, then Discard or Execute | Accepted |
| [0032](./0032-meta-oauth-byo-and-relay.md) | On-prem Meta OAuth: BYO-app default + opt-in relay | Accepted |
| [0033](./0033-meta-live-mode-platform-callbacks.md) | Meta Live mode: deauthorize + data-deletion callbacks | Accepted |
| [0034](./0034-relay-per-install-shared-secret.md) | OAuth relay per-install shared secret | Accepted |
| [0035](./0035-queue-then-interrupt.md) | Empty Enter interrupts a queued in-flight turn (keeps the turn) | Accepted |
| [0037](./0037-demo-local-cd.md) | Demo / local CD tracks `main`; customer installs stay on Releases | Accepted |
| [0038](./0038-preview-source-signals.md) | Resolved source signals on preview payloads | Accepted |
| [0039](./0039-postgres-job-queue.md) | Postgres-backed job queue; `worker` as a service | Accepted |
| [0040](./0040-signal-keyed-product-retrieve.md) | Signal-keyed product retrieve for draft grounding | Accepted |
| [0041](./0041-member-usage-limits-and-publish-approval.md) | Member platform-key usage limits + member publish approval queue | Accepted |
| [0042](./0042-invite-monthly-token-limit.md) | Per-invite monthly token limit preset at invite create | Accepted |
| [0043](./0043-publish-image-public-url.md) | Publish image public URL: precondition gate, admin surface, provider-URL persist | Accepted |
| [0044](./0044-azure-aca-demo.md) | Hosted Azure demo: azd + Container Apps + external Postgres | Accepted |
| [0045](./0045-honest-citations-preview-identity-sse-h2.md) | Honest citations, org preview identity, SSE HTTP/2 hardening | Accepted |
| [0046](./0046-account-settings-profile.md) | Account settings page (`/account`) + self-service profile (`PATCH /api/auth/me`) | Accepted |
| [0047](./0047-session-file-attachments.md) | Session file attachments (chat import + document retrieve) | Proposed (§10 amended by 0048) |
| [0048](./0048-scanned-pdf-ocr-transcript.md) | Scanned-PDF OCR via client transcript (`needs_ocr` + transcript contract) | Proposed |
| [0049](./0049-browser-ocr-client-path.md) | Browser OCR client path (pdf.js + tesseract.js behind engine seam) | Proposed |
| [0050](./0050-ingest-schedule-instance-settings.md) | Ingest schedule knobs in instance settings | Accepted |
| [0051](./0051-remote-mcp-server.md) | Remote MCP server for consumer AI apps (OAuth grants, auto gates, Confirm stays UI) | Accepted (§2 amended by 0053) |
| [0052](./0052-ui-locales-independent-of-draft-voice.md) | UI locales zh-TW / zh-CN; UI locale independent of draft voice | Accepted |
| [0053](./0053-mcp-cimd-loopback-redirect.md) | MCP authorization server advertises CIMD; http loopback redirect may use any port | Accepted |
| [0054](./0054-comic-line-default-image-scene-logic.md) | Comic-line default image style (photoreal opt-in); product scene logic | Accepted |
| [0055](./0055-self-service-change-password.md) | Self-service change password (verify current first, two-step UI) | Accepted |
| [0056](./0056-mcp-personal-access-tokens.md) | Personal access tokens for headless MCP clients | Accepted |
| [0057](./0057-thread-recap-summary.md) | Rolling thread recap for long sessions | Accepted |
| [0058](./0058-service-wake-hints.md) | Service wake hints: LISTEN/NOTIFY + HTTP kick; polls → backstop sweeps | Proposed (§5 token decision taken by 0069) |
| [0059](./0059-release-branches-demo-track-split.md) | Release branches off `main` on demand; hosted demo on releases, NAS/local on `main` | Accepted |
| [0060](./0060-langchain-inner-harness.md) | LangChain inner harness; supersedes the Pydantic AI loop | Accepted (§1 no-nested-graph clause superseded by 0061) |
| [0061](./0061-create-agent-inner-loop.md) | `create_agent` inner loop — leaf graph, ToolStrategy, closure deps | Accepted |
| [0062](./0062-session-main-agent.md) | Session main agent — collapse cognition pipeline; graph keeps guarantees | Accepted (rollout flag removed by 0064) |
| [0063](./0063-session-agent-end-replies.md) | Session agent replies land only at END; continuation replies stream live-only | Accepted |
| [0064](./0064-legacy-topology-cutover.md) | Legacy session topology cutover — delete the `route_intent` pipeline | Accepted |
| [0065](./0065-shared-state-backends.md) | Shared-state backends — optional Redis behind an in-process default | Proposed |
| [0066](./0066-short-lived-db-transactions.md) | Short-lived DB transactions — no conn/lock held across external I/O | Proposed |
| [0067](./0067-multi-replica-coordination.md) | Multi-replica coordination — Postgres session leases and Redis pub/sub event bus | Proposed |
| [0068](./0068-job-queue-abstraction.md) | Job queue abstraction — Postgres default + portable high-concurrency seam | Proposed (§1 amended by 0072; Redis state ownership amended by 0073) |
| [0069](./0069-kick-shared-secret.md) | Kick listener shared-secret token — amends 0058's deferred optional token | Accepted |
| [0070](./0070-invite-preview-masks-email.md) | Invite preview masks the bound email | Accepted |
| [0071](./0071-cloud-email-verification.md) | Cloud email verification before session issuance | Accepted |
| [0072](./0072-job-completion-commit-ordering.md) | Job completion commit ordering | Accepted (refined by 0073) |
| [0073](./0073-durable-job-ledger.md) | Durable job ledger | Accepted |
| [0074](./0074-deterministic-voice-lint-before-reviewer.md) | Deterministic voice lint before reviewer | Accepted |
| [0075](./0075-outbound-knowledge-sources-via-mcp.md) | Outbound Knowledge Sources via read-only MCP | Proposed |

## Format

Each ADR: Context → Decision → Consequences. To reverse a decision, add a new ADR that **supersedes** the old one; do not silently rewrite history.
