# Architecture Decision Records

Active product and architecture decisions only. Superseded or obsolete ADRs are deleted; git history is the archive. STATUS may summarize, but **ADRs are the durable record** of the product decisions.

IDs are permanent and never reused. A gap can mean the decision was never written, was replaced, or was pruned; the next ADR takes one past the highest number in use.

| ID | Title |
|----|-------|
| [0001](./0001-preview-canonical-draft.md) | Preview Mode canonical draft |
| [0002](./0002-rest-source-of-truth-sse-enhancement.md) | REST is source of truth; SSE is enhancement |
| [0003](./0003-confirm-without-llm.md) | Confirm / publish without LLM |
| [0004](./0004-stop-discard-and-image-resume.md) | Stop discards turn; image resume is explicit |
| [0005](./0005-platform-levels-and-llm-records.md) | Platform privilege levels + LLM call records |
| [0006](./0006-api-path-prefix-and-spa-proxy.md) | API path prefix vs SPA same-origin proxy |
| [0007](./0007-admin-trace-viewer.md) | Admin Trace viewer (node-steps + session) |
| [0008](./0008-preview-images-append-only.md) | Append-only preview images + draft media_ids |
| [0009](./0009-research-gate-and-tavily-ingest.md) | Unified intent + research gate; Tavily ingest alongside PG |
| [0010](./0010-org-membership-invites-and-shared-assets.md) | Org membership management, invite links, shared-asset scope |
| [0011](./0011-knowledge-commit-without-llm.md) | Knowledge commit without LLM (K6 Approvals) |
| [0013](./0013-invite-accept-replaces-bootstrap-org.md) | Invite accept replaces bootstrap solo org |
| [0014](./0014-invite-public-preview.md) | Public invite preview (company name + masked email) |
| [0015](./0015-invite-rehome-solo-products.md) | Solo-org invite accept rehomes products to Mine |
| [0016](./0016-queue-send-while-turn-in-flight.md) | Queue send while a turn is in flight |
| [0017](./0017-session-fork.md) | Session fork (branch a chat at an assistant message) |
| [0018](./0018-recommended-questions-worker-graph.md) | Recommended questions worker graph + fill contract |
| [0020](./0020-org-byok-keys-models-routing.md) | Org BYOK: provider keys, model registry, per-tier routing |
| [0021](./0021-org-byok-native-gemini.md) | Org BYOK: native Gemini + Vertex Express |
| [0022](./0022-real-publish-instagram.md) | Real publish: Instagram adapter, org social accounts, receipt status machine |
| [0023](./0023-deployment-mode-flag.md) | Deployment mode flag (cloud vs on-prem), baked at build/start |
| [0024](./0024-media-storage-local-and-s3.md) | Media storage: local default on-prem (optional S3-compatible), AWS S3 in cloud |
| [0025](./0025-db-storage-config-and-portal-migration.md) | DB-backed storage config and portal-driven local→S3 migration |
| [0026](./0026-onprem-first-run-setup.md) | On-prem first-run setup, invite-only register, DB instance settings |
| [0027](./0027-docker-deploy-packages.md) | Docker deployment packages: all-in-one vs external-DB compose |
| [0029](./0029-angle-persona-bundled-gate.md) | Bundled angle + persona gate |
| [0030](./0030-image-format-in-bundled-gate.md) | Image format rides the bundled angle gate |
| [0032](./0032-meta-oauth-byo-and-relay.md) | On-prem Meta OAuth: BYO-app default + opt-in hosted relay |
| [0033](./0033-meta-live-mode-platform-callbacks.md) | Meta Live mode: deauthorize + data-deletion callbacks |
| [0034](./0034-relay-per-install-shared-secret.md) | Relay per-install shared secret (ticket + event signing) |
| [0035](./0035-queue-then-interrupt.md) | Empty Enter interrupts a queued in-flight turn |
| [0036](./0036-image-direction-new-script.md) | Image direction change is a new script, then Discard or Execute |
| [0037](./0037-demo-local-cd.md) | Demo / local CD tracks `main`; customer installs stay on Releases |
| [0038](./0038-preview-source-signals.md) | Resolved source signals on preview payloads |
| [0039](./0039-postgres-job-queue.md) | Postgres-backed job queue; `worker` becomes a long-running service |
| [0040](./0040-signal-keyed-product-retrieve.md) | Signal-keyed product retrieve (newsjacking path) |
| [0041](./0041-member-usage-limits-and-publish-approval.md) | Member platform-key usage limits and publish approval |
| [0042](./0042-invite-monthly-token-limit.md) | Per-invite monthly token limit |
| [0043](./0043-publish-image-public-url.md) | Publish image public URL: precondition gate, admin surface, provider-URL persist |
| [0044](./0044-azure-aca-demo.md) | Hosted Azure demo: azd + Container Apps + external Postgres |
| [0045](./0045-honest-citations-preview-identity-sse-h2.md) | Honest citations, org preview identity, SSE HTTP/2 hardening |
| [0046](./0046-account-settings-profile.md) | Account settings page + self-service profile |
| [0047](./0047-session-file-attachments.md) | Session file attachments (chat import + document retrieve) |
| [0048](./0048-scanned-pdf-ocr-transcript.md) | Scanned-PDF OCR via client transcript |
| [0049](./0049-browser-ocr-client-path.md) | Browser OCR client path for `needs_ocr` attachments |
| [0050](./0050-ingest-schedule-instance-settings.md) | Ingest schedule knobs in instance settings |
| [0051](./0051-remote-mcp-server.md) | Remote MCP server for consumer AI apps |
| [0052](./0052-ui-locales-independent-of-draft-voice.md) | UI locales zh-TW / zh-CN; UI locale independent of draft voice |
| [0053](./0053-mcp-cimd-loopback-redirect.md) | Advertise CIMD; allow any port on http loopback redirects |
| [0054](./0054-comic-line-default-image-scene-logic.md) | Comic-line default image style; product scene logic |
| [0055](./0055-self-service-change-password.md) | Self-service change password (verify current first) |
| [0056](./0056-mcp-personal-access-tokens.md) | Personal access tokens for headless MCP clients |
| [0057](./0057-thread-recap-summary.md) | Rolling thread recap for long sessions |
| [0058](./0058-service-wake-hints.md) | Service wake hints: LISTEN/NOTIFY + HTTP kick; polls demoted to backstop sweeps |
| [0059](./0059-release-branches-demo-track-split.md) | Release branches off `main`; hosted demo on releases, NAS/local on `main` |
| [0060](./0060-langchain-inner-harness.md) | LangChain inner harness |
| [0061](./0061-create-agent-inner-loop.md) | `create_agent` inner loop |
| [0062](./0062-session-main-agent.md) | Session main agent: collapse the cognition pipeline |
| [0064](./0064-legacy-topology-cutover.md) | Legacy session topology cutover: delete the route_intent pipeline |
| [0065](./0065-shared-state-backends.md) | Shared-state backends: optional Redis behind an in-process default |
| [0066](./0066-short-lived-db-transactions.md) | Short-lived DB transactions: never hold a Postgres connection across external I/O |
| [0067](./0067-multi-replica-coordination.md) | Multi-replica coordination: Postgres session leases and Redis pub/sub event bus |
| [0068](./0068-job-queue-abstraction.md) | Job queue abstraction: Postgres default + portable high-concurrency seam |
| [0069](./0069-kick-shared-secret.md) | Kick listener shared-secret token |
| [0070](./0070-invite-preview-masks-email.md) | Invite preview masks the bound email |
| [0071](./0071-cloud-email-verification.md) | Cloud email verification before session issuance |
| [0072](./0072-job-completion-commit-ordering.md) | Job completion commit ordering |
| [0073](./0073-durable-job-ledger.md) | Durable job ledger |
| [0074](./0074-deterministic-voice-lint-before-reviewer.md) | Deterministic voice lint before reviewer |
| [0075](./0075-outbound-knowledge-sources-via-mcp.md) | Outbound Knowledge Sources via read-only MCP |
| [0076](./0076-turn-in-flight-visibility-and-sse-stall-recovery.md) | In-flight turn visibility and SSE stall recovery |
| [0077](./0077-session-context-continuity.md) | Session context continuity: persist park replies, native history, wider recap |
| [0078](./0078-official-signal-pipeline-and-safety-incidents.md) | Official signal pipeline, safety incidents, and live questions |
| [0079](./0079-parallel-humor-draft-harness.md) | Parallel humor draft harness and 30-word anti-cringe gate |
| [0080](./0080-hybrid-primitive-tools-and-save-draft-gate.md) | Hybrid primitive tools and deterministic `save_draft` ReAct gate |

## Format

Each ADR: Context → Decision → Considered Options (only when a real alternative was weighed, including the approach a newer ADR replaced) → Consequences.

- **Refine a decision:** rewrite the affected sections in place.
- **Replace a decision:** write a new `NNNN-<slug>.md`, record the dropped approach under `## Considered Options`, delete the old ADR, and update every link to it.
- **Obsolete or below the bar:** delete the ADR.

Do not add a `Status` field, a superseded archive, or appended amendment blocks. Git holds history.
