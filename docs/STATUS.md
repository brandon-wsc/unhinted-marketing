# Unhinted — Project Status

> **Last updated:** 2026-12-01
> **Overall:** Phase 0–1 complete · Phase 2 **soft-complete** (UI-ready) · Phase 3 UI **~80%** · Craft: default HK editor voice + `roast_level` ([VOICE.md](./VOICE.md)) · Company settings Voice + Products + Members + Approvals (K1/K3/K3b/K6) · Preview media append-only ([ADR 0008](./adr/0008-preview-images-append-only.md)) · Security: auth rate limit + confirm user-private idempotency · Observability: LLM call records + platform levels ([ADR 0005](./adr/0005-platform-levels-and-llm-records.md)) · Backend pytest ✅ · Frontend Vitest Tier 1/2 ✅ · CI ✅  
> **Dev DB:** `192.168.5.20:5434` / database `unhinted` · **Test DB:** set `TEST_DATABASE_URL` (e.g. `unhinted_test`) for `pytest tests/api`

This document summarizes **what exists today** vs the [ROADMAP](./ROADMAP.md). For architecture and phase plans, see ROADMAP.

---

## Summary

| Area | Status |
|------|--------|
| Auth backend (JWT, register/login) | ✅ Done |
| Auth DB tables + Alembic | ✅ Done |
| React login / register / dashboard shell | ✅ Done |
| i18n (zh-HK, zh-TW, zh-CN, en) | ✅ Done |
| Dark / light theme (manual switch, no system mode) | ✅ Done |
| App header (logo + user menu — dropdown on desktop, dialog on mobile) | ✅ Done |
| HK hot search ingestion | ✅ Done (Google Trends HK only) |
| Recommended questions cache + API | ✅ Done |
| OKF knowledge scaffold | ➖ Removed — knowledge in PostgreSQL only |
| Company settings (Voice + Products + Members + Approvals) | ✅ K1 / K3 / K3b / org team / K6 — `/settings` |
| LangGraph session / preview / confirm API | ✅ Soft-complete — enough for Phase 3 UI |
| Chat UI shell (`useSession` + Streamdown) | ✅ Done |
| Chat token stream (`message.delta`) | ✅ Done — live deltas via SSE, batched in node |
| Agent Mode UI (`agent.progress` + cards) | ✅ Done — action trail persisted on user-message metadata; in-flight header `幫緊你幫緊你` / `Working` (no live seconds, chevron stays clickable); done header `做咗x秒` / `Worked for`; image + angle-pick interrupt CTAs survive fail / refresh |
| Landing recommended-question cards | ✅ Done — empty-state cards → `sendMessage` |
| Preview Mode (IG mock + draft editor) | ✅ Done — Edit Copy / Edit Image dialogs; multi-image carousel; mobile push pages; Confirm auto-flush |
| Manual draft API `POST …/draft` | ✅ Done — no LLM; revision + approval_token |
| Confirm UI → stub `/confirm` | ✅ Done — published / failed / stubbed receipts; copy-only Confirm gate |
| Chat history (hydrate + Gemini sidebar) | ✅ Done — list / pin / rename / delete; desktop sidebar + mobile record page |
| pgvector on dev DB | ✅ Done (PG 18.4 · `pgvector/pgvector:pg18`; enable with `CREATE EXTENSION vector`) |

**Decision (2026-09-02) — Real publish: Instagram adapter + org social accounts:** → [ADR 0022](./adr/0022-real-publish-instagram.md) · plan: [PUBLISH_PLAN.md](./PUBLISH_PLAN.md)
**Update (2026-09-05) — Meta OAuth connect added:** editor `/settings?tab=instagram` connects via popup + poll; manual token paste removed. Callback URL → `{WEB_BASE_URL}/api/social/oauth/callback`.
**Update (2026-09-06) — Instagram Login:** Business Login for Instagram (`instagram.com/oauth/authorize` + `graph.instagram.com`); Facebook Login / Page lookup removed. Alembic wipe of Facebook-era `social_accounts` rows.

- **Backend shipped** — `social_accounts` + editor HTTP (`GET/PUT/DELETE …/social-accounts`) + `connect-social-account` CLI; Confirm dispatches on `PUBLISH_ADAPTER` (process default `stub`; on-prem compose defaults to `instagram`); `session.snapshot` hydrates the latest confirm receipt
- **UI shipped** — preview receipts (`published` / `failed` / `stubbed`) + copy-only Confirm gate; editor-only `/settings?tab=instagram` (last4 only, never the raw token)
- **`social_accounts` table** — org-scoped IG credentials, Fernet-encrypted (reuses `BYOK_ENCRYPTION_KEY` + `byok_providers` shape)
- **Instagram Login OAuth (2026-09-06)** — auth-code flow via Instagram dialog (no PKCE, no Facebook Page picker); encrypted connect-state + CSRF on the `social_accounts` row; public `/api/social/oauth/callback` recovers the org from `state`; short-lived token exchanged for 60-day token; `ig_user_id` from `GET /me`. Env: `META_APP_ID` / `META_APP_SECRET` (**Instagram** App ID / Secret), `META_OAUTH_SUCCESS_URL`. **Update (2026-09-20, ADR 0032):** creds now live on `instance_settings` (`meta_app_id` + Fernet `meta_app_secret_last4` via `GET/PUT /api/instance/settings`); env seeds on boot only while `meta_app_id` is unset, then the portal wins. `GET …/oauth/status` reports `configured` + `callback_url` + `mode` for the guided BYO card; **Update (2026-09-20, ADR 0032 §3 built):** `meta_oauth_mode=relay` is live — `meta_oauth_relay_url` (env `OAUTH_RELAY_URL` seeds) + auto-generated `meta_oauth_instance_id` on `instance_settings`; browser start hits `{relay}/authorize`, the Cloudflare Worker (`relay/`) exchanges the code against a REGISTRY-verified instance slug and 302s to `/api/social/oauth/relay-finish?ticket&state`, which redeems a one-time 60s KV ticket server-to-server. Callback is `{web_base_url}/api/social/oauth/callback` (no `META_OAUTH_REDIRECT_URI`). Scopes: `instagram_business_basic`, `instagram_business_content_publish`. Failures: `meta_oauth_not_professional`, `meta_oauth_missing_publish`. CLI/PUT seeding still available as fallback. Abandoned connect: 10-minute poll timeout + Cancel (`POST …/oauth/cancel`). Publish host: `graph.instagram.com`. Relay URL is a fixed product endpoint (`HOSTED_OAUTH_RELAY_URL`, hosted Unhinted relay) — read-only: `PUT /api/instance/settings` does not accept it and `OAUTH_RELAY_URL` is authoritative on every boot, so self-hosted/dev relays can switch (or switch back) via env alone. **Update (2026-09-20, [ADR 0034](./adr/0034-relay-per-install-shared-secret.md)):** REGISTRY entries are `{url, secret}` JSON — a per-install shared secret issued at registration (paste into Platform → Instance, Fernet at rest; env `OAUTH_RELAY_SECRET` seeds dev/UAT). Ticket redeem requires `sig=HMAC(secret, "ticket:{id}")` and relayed platform events are HMAC'd with the secret, so the public `instance_id` slug alone proves nothing; registry URLs must be `https:` (loopback excepted), and data-deletion answers 503 instead of a false "completed" when a known install is unreachable.
- **Meta Live-mode platform callbacks (2026-09-20, [ADR 0033](./adr/0033-meta-live-mode-platform-callbacks.md))** — `POST /api/social/meta/deauthorize` + `POST /api/social/meta/data-deletion` verify Meta's `signed_request` (HMAC-SHA256, app secret) and drop `social_accounts` rows by `ig_user_id`; data deletion answers `{url, confirmation_code}` with a stateless HMAC code + `GET …/data-deletion/{code}` status. Relay mode forwards verified events to the owning install via `POST /api/social/meta/relay` (HMAC keyed on `meta_oauth_instance_id`); the Worker keeps a `u:{ig_user_id}` → instance map (90d) and exposes the fixed vendor URLs `/meta/deauthorize` + `/meta/data-deletion`. `oauth/status` + `GET /api/instance/settings` expose all three dashboard URLs for copy-paste.
- **`PUBLISH_ADAPTER=stub|instagram`** — adapter in `internal/tools/publish.py`; IG two-phase container → media_publish. **Update (2026-10-04):** container `status_code` is polled to `FINISHED` (bounded ~45s) before `media_publish` — Meta rejects an immediate publish with code 9007 'Media ID is not available'; coded `OAuthException` 400s no longer classify as `token_expired` (real expiry = code 102/190, HTTP 401, or a code-less OAuthException 400)
- **Copy-only drafts rejected at Confirm** (`400 image_required`); missing IG account → `400 social_account_not_connected`; receipt `stubbed` / `published` / `failed` with optional `permalink` / `error_kind`; failed publish does **not** set `session.status=confirmed`
- **Boundaries unchanged** — Confirm-only publish ([ADR 0003](./adr/0003-confirm-without-llm.md)); per-revision `approval_token`; user/session-scoped idempotency

**Decision (2026-09-12) — Compat image path from catalog shape:** amends [ADR 0020](./adr/0020-org-byok-keys-models-routing.md). `openai_compatible` / custom `api_base` image gen is **not** always OpenAI `/images/generations`. `GET {api_base}/images/models` 200 JSON → `POST {api_base}/images` with the catalog id (Seedream-style clones); body is `{model, prompt}` — do **not** send DALL·E `size=1024x1024` (catalog `size` is `1K`/`2K`/`4K` or omit). 404 / error → LiteLLM `/images/generations`. No `provider_type=openrouter`; env/registry ids stay catalog slugs (`bytedance-seed/seedream-4.5`). Org bases use SSRF; env `LLM_API_BASE` is operator-trusted. Chat `openai/` LiteLLM prefix is unchanged.

**Decision (2026-09-07) — Deployment mode flag (cloud | onprem):** → [ADR 0023](./adr/0023-deployment-mode-flag.md). `DEPLOYMENT_MODE` env (default `onprem`) read once at process start; baked into Docker images via build ARG (`Dockerfile` api, `web/Dockerfile` + nginx SPA). SPA mirror: `VITE_DEPLOYMENT_MODE` build-time via `web/src/lib/deployment.ts`. `GET /api/meta` exposes `{ deployment_mode, app_env, version }` as the runtime source of truth. First behavior branch: media storage ([ADR 0024](./adr/0024-media-storage-local-and-s3.md)).

**Decision (2026-09-09) — Media storage (local default on-prem, optional S3-compatible, AWS S3 in cloud):** → [ADR 0024](./adr/0024-media-storage-local-and-s3.md) · config + migrate: [ADR 0025](./adr/0025-db-storage-config-and-portal-migration.md)

- **Backend family follows `DEPLOYMENT_MODE`** — no `STORAGE_BACKEND` flag. `onprem` defaults to local disk under `MEDIA_ROOT` (`data/media`); `cloud` is S3. Active backend + credentials live in `storage_configs` ([ADR 0025](./adr/0025-db-storage-config-and-portal-migration.md)); env `S3_*` only seeds the first row
- **Postgres stores the object key** — `preview_images.url` / `preview_drafts.image_url` hold `sessions/{id}/r{revision}-{hex}.{ext}` (or leftover provider/`placeholder://` URLs). HTTP/SSE emit a fetchable `url` via `resolve_stored_url` (local: relative `/api/media/{key}`). Confirm / Instagram Graph use `resolve_external_url` (prefixes `WEB_BASE_URL`). Unauthenticated `GET /api/media/{key}` streams local files
- **Always persist real bytes** — uploads and `data:` generation results always write the store; `placeholder` / no-credentials stay mock URLs (not a storage fallback)
- **Eager GC on session delete** — after commit, refcount keys against remaining preview rows (forks share URLs; [ADR 0017](./adr/0017-session-fork.md)); refcount-zero keys deleted best-effort. No sweeper. Signed/private URLs stay hardening
- **Portal local→S3 migrate** — editor HTTP under `/api/companies/{id}/storage` + `/settings?tab=storage`; dual-write so reads/writes never block; human flip gate; rollback free until local cleanup

**Decision (2026-09-10) — DB-backed storage config + portal local→S3 migration:** → [ADR 0025](./adr/0025-db-storage-config-and-portal-migration.md). Supersedes ADR 0024 §1 (env-presence backend). Dual-write from migrate start until cleanup; leased in-process copy; `ready_to_flip` is a human gate. Deployment-wide flip (schema has unused `company_id` for a later per-company bucket ADR).

**Decision (2026-09-13) — On-prem first-run setup + invite-only register:** → [ADR 0026](./adr/0026-onprem-first-run-setup.md)

- **`instance_settings` singleton row** — DB is source of truth for `web_base_url` + email/SMTP delivery; env vars seed on boot then become fallback-only. `setup_completed_at IS NULL` on on-prem = wizard pending; migration marks usered installs complete
- **First user = SUPERADMIN (9)** — `POST /api/setup` (on-prem only, one-shot, row-locked) creates admin + first org owner in one transaction; `GET /api/setup/status` is public; `GET/PUT /api/instance/settings` is admin-read / superadmin-write (**Platform → Instance** tab)
- **On-prem register is invite-only** — `403 setup_required` before setup, `403 invite_required` without a pending invite matching the email; invite accept flow unchanged. Cloud register stays open, but new accounts verify email before session issuance ([ADR 0071](./adr/0071-cloud-email-verification.md))
- **`/setup` wizard** — account+org → instance URL/email → optional org BYOK LLM → done; LLM + SMTP are skippable; login hides register on on-prem unless carrying an invite
- **Consumers moved to the instance snapshot** — invite URLs, Instagram Login callback, Instagram Confirm image fetch, OAuth return origin (sync readers fall back to env on a cold cache)

**Update (2026-09-18) — Local media preview URLs are relative:** `<img src>` is `/api/media/{key}` so it follows the SPA origin (Vite port hop no longer 404s). Instagram Confirm still absolutizes with `WEB_BASE_URL` (`resolve_external_url`).

**Update (2026-09-19) — Instagram OAuth callback derives from the instance URL:** Meta Valid OAuth Redirect URI is `{web_base_url}/api/social/oauth/callback`. Dropped `META_OAUTH_REDIRECT_URI` so it cannot drift from `WEB_BASE_URL` / Platform → Instance.

**Decision (2026-09-20) — On-prem Meta OAuth: BYO-app default + opt-in relay:** → [ADR 0032](./adr/0032-meta-oauth-byo-and-relay.md). Meta Strict Mode exact-match makes a vendor app unserveable on customer domains, so on-prem uses its own Meta app held in `instance_settings` (`meta_app_id` + Fernet `meta_app_secret`, env seeds then portal wins) with guided setup in the Instagram panel (own-brand = Standard Access, no App Review). The opt-in `meta_oauth_mode=relay` ships in the same slice — a Cloudflare Worker (`relay/`) does the exchange vendor-side and fans back out over one-time 60s tickets to REGISTRY-registered destinations only, never a silent default. **Hardened by [ADR 0034](./adr/0034-relay-per-install-shared-secret.md):** per-install shared secret on REGISTRY entries authenticates ticket redemption + relayed events (public slug proves nothing).

**Decision (2026-09-19) — Image format rides the bundled angle gate:** → [ADR 0030](./adr/0030-image-format-in-bundled-gate.md) (extends [ADR 0029](./adr/0029-angle-persona-bundled-gate.md); supersedes its §4 park condition; §6 late switch superseded by [ADR 0036](./adr/0036-image-direction-new-script.md)). The single-vs-comic pick moves from the post-draft image park onto the bundled card: one `POST /choose-angle` submit answers angle + persona + `image_format`, so `executor_post` drafts with the format known (comic captions complement a 4-panel arc). Typed reply while parked stays angle-only; the pick is sticky across re-brainstorm cycles. The gate now parks whenever ≥1 angle is offered — a lone angle still needs confirm and the format question is always asked; only a 0-angle brief drafts immediately. A later format change is a new script, not an image-only redraw.

**Decision (2026-09-19) — Bundled angle + persona gate:** → [ADR 0029](./adr/0029-angle-persona-bundled-gate.md) (supersedes [ADR 0028](./adr/0028-angle-pick-before-draft.md); park condition superseded by [ADR 0030](./adr/0030-image-format-in-bundled-gate.md) §7). Same single park after `brainstormer` when `brief.angles` ≥ 1; the card now submits angle **and** persona in one `POST /choose-angle`. Typed reply still resolves angle only (persona via the card field). Soft chat clarify is unchanged; no LLM-initiated structured park.

**Decision (2026-09-15) — Angle pick parks before drafting:** → [ADR 0028](./adr/0028-angle-pick-before-draft.md) (superseded by [ADR 0029](./adr/0029-angle-persona-bundled-gate.md); park `≥ 2` superseded by [ADR 0030](./adr/0030-image-format-in-bundled-gate.md) §7). `brainstormer → executor_post` no longer runs unattended: `brief.angles` ≥ 1 parks the graph at `angle_gate`; user picks via `POST /sessions/{id}/choose-angle` card or a typed reply (the only park where a message resumes). Non-matching text re-briefs. Stop/discard unchanged (ADR 0004).

**Decision (2026-09-13) — Docker deployment packages (all-in-one vs external-DB):** → [ADR 0027](./adr/0027-docker-deploy-packages.md)

- **`deploy/` holds two production compose shapes** — `docker-compose.yml` (bundled pgvector `db`, one command, no `.env`) and `docker-compose.external-db.yml` (BYO Postgres; `${VAR:?}` requires `DATABASE_URL` + `JWT_SECRET` + `BYOK_ENCRYPTION_KEY` + `WEB_BASE_URL`/`CORS_ORIGINS`)
- **`migrate` one-shot service** — api image runs `alembic upgrade head` before `api`/`scheduler`/`worker` (`service_completed_successfully`); safe for replica scaling
- **`AUTO_SECRETS` entrypoint** (`docker/api-entrypoint.sh`, api image `ENTRYPOINT`) — all-in-one generates + persists JWT/BYOK keys on the `appdata` volume (`/app/data/.secrets.env`); inert on external-DB; `APP_ENV=production` unchanged
- **Images** `ghcr.io/brandon-wsc/unhinted-{api,web}` with `IMAGE_PREFIX`/`IMAGE_TAG` overrides + `build:` fallback; `.github/workflows/release.yml` publishes on `v*` tags (version + floating `onprem` tag) and attaches derived standalone pull-only compose assets (`compose.yaml`, `compose.external-db.yaml`, `env.example`) to the Release. GHCR packages need a one-time public-visibility flip after first publish

**Decision (2026-10-04) — Postgres-backed job queue; `worker` is a service:** → [ADR 0039](./adr/0039-postgres-job-queue.md). `jobs` table + one-statement `claim_next_job` (`UPDATE … FOR UPDATE SKIP LOCKED`, never SELECT-then-UPDATE); scheduler enqueues `hot_search` / `promote_signals` / `questions` instead of running pipelines; `python -m cmd.worker serve` reclaims → claims → dispatches → finishes (backoff retry, 15-min lease, graceful SIGTERM). Questions GET-miss / refresh now enqueue and still answer 202 — `run_id` is `null` until the worker creates `question_runs` on claim. Session turn, SSE bus, and turn registry stay in-process.

**Decision (2026-10-10) — Per-invite monthly token limit:** → [ADR 0042](./adr/0042-invite-monthly-token-limit.md). `POST …/invites` accepts optional `monthly_token_limit` (stored on `org_invites`); on accept an explicit preset wins over `MEMBER_DEFAULT_MONTHLY_TOKEN_LIMIT`, so a member's cap is live from their first turn. Invite form + pending list expose it. Enforcement unchanged (member role only, ADR 0041).

**Decision (2026-10-11) — Publish image public URL:** → [ADR 0043](./adr/0043-publish-image-public-url.md). Resolved publish `image_url` is pre-flight classified — private/unset/non-TLS shapes raise `PublishPreconditionError("media_url_not_public")` on Confirm and approve (fail fast, no failed receipt); provider `https://` image refs are fetched into the store at generation time (stored ref is always our object key — fixes signed-URL expiry breaking preview + publish); admin URL hints + Instagram tab copy teach the public-HTTPS requirement, with a soft warning on private-looking `web_base_url`.

**Decision (2026-10-04) — Member usage limits + publish approval:** → [ADR 0041](./adr/0041-member-usage-limits-and-publish-approval.md). Nullable `organization_members.monthly_token_limit` caps platform-key (`key_source='env'`) tokens per UTC calendar month, enforced at `POST /sessions/{id}/messages` for org `member` role only (403 `usage_limit_exceeded`); BYOK spend never counts, `NULL` = unlimited. Opt-in `member_publish_requires_approval` org policy (default off) parks a member's Confirm as a `pending_approval` `tool_receipts` row — same idempotency key, parked draft `approval_token`; owner/admin approve/reject via `GET/POST /api/companies/{id}/publish-approvals`, executing the same publish path as Confirm.

**Decision (2026-10-04) — Preview payloads carry resolved source signals:** → [ADR 0038](./adr/0038-preview-source-signals.md). `PreviewUpdatedData`, `UpdateDraftResponse`, `PreviewMediaMutationResponse`, and `session.snapshot` emit `source_signals` (`{signal_id, source, title, url, excerpt}`, draft order, missing rows dropped); `signals.updated` stays ids-only. Preview pane renders a read-only Sources block; grounding itself is unchanged ([ADR 0009](./adr/0009-research-gate-and-tavily-ingest.md)).

**Decision (2026-10-11) — Hosted Azure demo track (azd + Container Apps + Neon):** → [ADR 0044](./adr/0044-azure-aca-demo.md). `azure.yaml` + `infra/main.bicep` provision a Consumption ACA environment — `web` (external ingress) → `api` (internal) + singleton `scheduler`/`worker` + Manual `migrate` job — against an external Postgres (`DATABASE_URL`, e.g. Neon free tier) with media on a shared Azure Files volume. Stock GHCR `:onprem` images via `imagePassthrough` (no rebuild); the stock nginx envsubst hook carries the ACA upstream conf. Secrets are ACA secrets, not `AUTO_SECRETS`. Guide: [deploy/azure/README.md](../deploy/azure/README.md). Customer install tracks unchanged (ADR 0027/0037).

**Decision (2026-10-23) — Remote MCP server for consumer AI apps:** → [ADR 0051](./adr/0051-remote-mcp-server.md). Each install is its own OAuth 2.1 authorization server + MCP resource server (`/api/mcp`, JSON-RPC). Client ID Metadata Documents (DCR deprecated upstream); PKCE S256; `/.well-known/oauth-*` at the domain root is the one [ADR 0006](./adr/0006-api-path-prefix-and-spa-proxy.md) exception (nginx + Vite proxy rules added). Grants bind one user + one company + scopes (`knowledge:read`, `drafts:write`, `images:generate`); MCP access tokens are `type=mcp_access`, audience-bound, and checked against the live grant every call — web JWTs cannot call MCP and vice versa. Seven tools adapt to existing session services (`start_post_draft`, `get_post_draft`, `choose_angle`, `approve_image`, `revise_post_draft`, `cancel_post_draft`, `get_brand_context`); no publish/confirm/approve-class tool exists and results never carry `approval_token`. `auto=true` lets the adapter answer the angle + image parks once each deterministically; `recommended_angle_index` ships on the brief and the web angle card preselects it. Sessions carry `origin.kind="mcp"` (source badge in history, "來自 Claude"); Confirm stays UI-only via the `/sessions/{id}` deep link + `/oauth/consent` page; connected apps list/revoke under `/account`. Contract coverage: `tests/api/bdd/features/mcp.feature` (15 scenarios) + `tests/unit/test_mcp_*.py`.

**Decision (2026-10-24) — MCP authorization server advertises CIMD; loopback redirect ports:** → [ADR 0053](./adr/0053-mcp-cimd-loopback-redirect.md). `/.well-known/oauth-authorization-server` sets `client_id_metadata_document_supported: true` next to `token_endpoint_auth_methods_supported: ["none"]` and still has no `registration_endpoint`. Claude and Grok select CIMD from those two signals; missing the flag made them demand Dynamic Client Registration. `redirect_uri` stays an exact string match except an `http` loopback (`localhost`, `127.0.0.1`, `[::1]`), where any port is accepted so Claude Code's portless CIMD (`http://localhost/callback`) covers `http://localhost:<ephemeral>/callback`. Scheme, host, path, and query stay exact; the token request is bound to the authorize-time URI, port included. CIMD fetch SSRF guards are unchanged.

**Decision (2026-10-25) — Self-service change password (verify current first):** → [ADR 0055](./adr/0055-self-service-change-password.md). `POST /api/auth/me/verify-password` + `POST /api/auth/me/password` (bearer, auth-limiter buckets `verify_password` / `change_password`): the server re-verifies the current password on every change (no capability grant between the two UI steps), rejects <8 chars and `new == current`, then re-hashes in place — no migration, existing sessions stay valid. `/account` gets a two-step Password panel next to Profile; wrong current password is a field error, not client-only gating. HTTP-only, outside the session graph.

**Decision (2026-10-25) — Personal access tokens for headless MCP clients:** → [ADR 0056](./adr/0056-mcp-personal-access-tokens.md). `unh_`-prefixed static bearers for agents that cannot run the OAuth dance (Hermes-style `url + headers`, the Grok bot gateway, CI). Minted at `POST /api/auth/me/mcp-tokens` from `/account`: sha256-at-rest, shown once, optional expiry, 20-token cap, one company each, `images:generate` as the same opt-in step-up as consent. A PAT is a self-issued `oauth_grants` row (`client_id` = `urn:unhinted:pat:<id>`), so revoke/membership/`last_used_at`/scopes/provenance are all reuse — `get_mcp_context` just dispatches on the prefix and synthesizes the claims. PATs work at `/api/mcp` and are refused by every other `/api` route. The connect card gains a Hermes/CLI tab with the bearer config shape; the Gemini tab is demoted to a note. DCR still not offered. Contract coverage: `tests/api/test_mcp_personal_tokens.py`.

**Decision (2026-10-26) — Rolling thread recap for long sessions:** → [ADR 0057](./adr/0057-thread-recap-summary.md). New `thread_recap` graph node (`fast_rule_checker → thread_recap → route_intent`) folds messages older than an 8-message raw tail into `thread_summary`, refreshed only once ≥8 new messages have aged out (incremental fold via `summary_upto`, each fold capped at 40 messages; one CHEAP call per ~4 exchanges, none under ~16 msgs). The stale-labeled recap is a separate payload field for `route_intent`, `query_generator`, and `chat` only — their raw window is the unsummarized tail `messages[summary_upto:]` (8–15 msgs), so summary + window cover the whole transcript with no gap — while executor/reviewer/brainstormer never see it, so grounding/craft is unaffected. Recap failures degrade to a no-op; Discard/Stop restores the summary pair with `pre_state`.

**Decision (2026-10-31) — Service wake hints: LISTEN/NOTIFY + HTTP kick; polls → backstop sweeps (Proposed):** → [ADR 0058](./adr/0058-service-wake-hints.md). `enqueue_job` marks the DB session on insert; hooks emit one in-txn `pg_notify` per commit plus fire-and-forget `POST /kick` to `WORKER_KICK_URL` after commit, and instance-settings writes kick `SCHEDULER_KICK_URL` (preserves ADR 0050's ~1min apply without the 60s read — the scheduler's independent keep-awake). Worker runs a dedicated LISTEN conn (always-on PGs) and/or a payload-free `POST /kick` listener (`KICK_PORT`, internal ingress, ≥1s claim rate-limit, no DB conn held) waking one drain loop; poll demotes to a per-env `WORKER_SWEEP_SECONDS` backstop + DB-clock `min(run_after)` due-timer. Neon keep-awake was three clients (worker poll, scheduler snapshot, real work ≥300s/touch) — the ADR addresses all three and states the worst case honestly: lost-hint latency = sweep interval (Neon sweep ≥3600s vs SPA's 7-min questions deadline, accepted + kick retries). ACA **aligns `DATABASE_URL` to the direct endpoint** (0044 §1 — live env drifted to `-pooler`, works empirically but keeps session-state landmines), sets `WORKER_LISTEN_ENABLED=false` (a severed listener's reconnect+probe loop would itself keep the compute awake), and gives worker+scheduler kick ingress: **worker `minReplicas:0` kick-activated** (deferred jobs stall to next kick — accepted; bounded by scheduler tick) while **scheduler stays `minReplicas:1` quiet-mode** (resident to keep ticking; zero DB touches between ticks — ACA scheduled-job cron via `run_scheduler(once=True)` documented as the cheaper exit). Projected ≈35–50 CU-h/mo vs ~100 free cap.

**Decision (2026-11-21) — Session main-agent topology behind `SESSION_MAIN_AGENT`:** → [ADR 0062](./adr/0062-session-main-agent.md). `build_session_graph(main_agent=True)` swaps `route_intent` for a `session_agent` vertex (LangChain `create_agent`) that owns cognition: inline replies, `research` (query-gen sub-agent + deterministic PG∪Tavily merge), `propose_angles` (context → trend rank → product match → BriefOut), `draft_post` / `revise_draft` (DraftOut/EditOut seams unchanged for eval), and `plan_image` (ImagePlanOut). Drafts route to `grounding_check` and plans to the `executor_image_gen` park as deterministic post-conditions — never model markers; `handoff` only writes whitelisted `agent_next` targets (angle park, confirm ack, to_preview skip). Confirm-adjacent PREVIEW wording is intercepted at `fast_rule_checker` before the agent (ADR 0003); reviewer retry-cap, `hold_locked_plan`, both parks, and `persist_preview` stay outer and unchanged. Legacy vertices all still registered — flag-off topology is byte-identical. Eval: `python -m scripts.eval_agent --suite session_agent` grades routing with stubbed tool bodies.

**Decision (2026-11-21) — Session-agent replies land only at END:** → [ADR 0063](./adr/0063-session-agent-end-replies.md). When `session_agent` hands off (`agent_next` set — grounding, either park, preview persist, `ack_confirm`) its reply still streams live via `message.delta` but never appends to `messages`; only an END reply persists. Restores the legacy quiet-pipeline transcript — transitional filler (「寫緊個稿…」) was stacking 3–4 bubbles a turn and leaking pipeline internals.

**Decision (2026-11-22) — Legacy session topology cut over; main-agent is the only graph:** → [ADR 0064](./adr/0064-legacy-topology-cutover.md) completes [ADR 0062](./adr/0062-session-main-agent.md). `SESSION_MAIN_AGENT` and the `main_agent` flag are deleted — `build_session_graph()` wires the single agent topology (`fast_rule_checker → thread_recap → session_agent` + outer guarantees). The legacy vertices (`route_intent`, `query_generator`, `research_ingest`, `load_context`, `trend_searcher`, `product_matcher`, `brainstormer`, `executor_post`, `edit_copy`, `executor_image_plan`, `chat`) and their `route_after_*` helpers are gone; node-eval seams survive as harness calls (`scripts.eval_agent` repoints `query_generator` → `run_research_tool`, `route_intent` cases → `session_agent`). Re-park anchors now target `session_agent` with an `agent_next` marker instead of deleted vertices. `agent.progress` still emits the legacy names so the frontend trail keeps its labels. Rollback = revert this change, not a flag flip.

**Decision (2026-12-01) — Cloud email verification before sessions:** → [ADR 0071](./adr/0071-cloud-email-verification.md) amends [ADR 0026](./adr/0026-onprem-first-run-setup.md). Cloud `POST /api/auth/register` now returns 202 pending verification, sends a background verification email, and issues no cookie or tokens until `POST /api/auth/verify-email` consumes a hashed single-use challenge. Login and refresh reject unverified users with 403 `email_verification_required`; existing users and trusted setup/invite/test provisioning are stamped as satisfying verification. On-prem registration remains 201 `TokenResponse` with a refresh cookie.

**Decision (2026-12-12) — Outbound read-only MCP Knowledge Sources (KS1 + KS2 + KS3 shipped):** → [ADR 0075](./adr/0075-outbound-knowledge-sources-via-mcp.md) · spec: [EXTERNAL_SOURCES_SPEC.md](./knowledge/EXTERNAL_SOURCES_SPEC.md) · test plan: [EXTERNAL_SOURCES_BDD_PLAN.md](./knowledge/EXTERNAL_SOURCES_BDD_PLAN.md). KS1 landed PostgreSQL tables (`knowledge_sources`, `knowledge_source_tools`, `knowledge_grants`, `knowledge_query_audits`), SSRF guard, and generic slice normalizer. KS2 landed the remote MCP client with canonical SHA-256 schema-hash pinning (`drift_suspended` / `needs_reapproval`), OAuth 2.1 PKCE (`Knowledge Grant`), `schemas/knowledge_sources.py`, `/api/companies/{company_id}/knowledge-sources*` + `/api/knowledge-sources/oauth/callback` routes, unit tests, and 8 pytest-bdd HTTP scenarios. KS3 landed the session harness `query_knowledge_source` tool (`MAX_KNOWLEDGE_QUERIES_PER_TURN = 3`, fail-closed, `knowledge_sources` digest hydration, `knowledge.auth_required` reconnect event), turn-local reference-fact citation wiring into `propose_angles` / `draft_post` / `revise_draft` / `grounding_check`, the Settings Knowledge Sources panel (Admin CRUD + Discover/pinning/re-approve + Member OAuth connect/disconnect), and chat reconnect/citation chips.

**Decision (2026-12-01) — Job completion commit ordering:** → [ADR 0072](./adr/0072-job-completion-commit-ordering.md) amends [ADR 0068](./adr/0068-job-queue-abstraction.md). `JobQueue.completion_in_db` separates DB-transactional completion from external broker completion: Postgres still acks inside the atomic handler commit, while Redis/broker workers commit domain writes before the destructive ack. Commit failure therefore leaves broker jobs leased for redelivery instead of silently losing them; wake-hint commits remain best-effort.

**Decision (2026-12-07) — Deterministic voice lint before the reviewer:** → [ADR 0074](./adr/0074-deterministic-voice-lint-before-reviewer.md). `reviewer` scans canonical draft copy (`caption`, `hashtags`, `cta`) after the grounding short-circuit and before the STRONG call. Unambiguous mainland/corporate marketingese, exact PR openings, and every company `forbidden_phrases` entry hard-fail with no LLM call; bare `流量`, context-sensitive buzzwords, and Mandarin syntax markers stay reviewer warnings. No new graph node and no persisted scan state. [VOICE.md](./VOICE.md) remains the human craft SSOT; the registry in `internal/session/voice.py` is the executable subset.

**Decision (2026-12-01): Durable job ledger.** [ADR 0073](./adr/0073-durable-job-ledger.md) amends [ADR 0068](./adr/0068-job-queue-abstraction.md) and refines [ADR 0072](./adr/0072-job-completion-commit-ordering.md). The target design writes every Background Job to the Postgres `jobs` ledger in the same producer transaction. Redis becomes a non-authoritative transport for versioned row references, with leased relay publication, execution fencing, ledger outcome commits before broker acks, and reconciliation for unpublished, stale, or expired-lease rows. Dedupe, retry scheduling, terminal failure, questions-cap enforcement, and recovery move back to Postgres. Redis delayed delivery, retry counters, dedupe keys, and questions gates are transitional compatibility machinery. Redis persistence remains defense in depth, and rollout is phased with legacy adoption before Redis-owned machinery is removed. Jobs already lost by the current post-commit dispatch gap cannot be retroactively recovered.

**Decision (2026-12-01) — Invite preview masks the bound email:** → [ADR 0070](./adr/0070-invite-preview-masks-email.md) amends [ADR 0014](./adr/0014-invite-public-preview.md). `GET /api/invites/{token}` now returns the email masked (`j***@acme.com`) — registration never verifies mailbox ownership, so a leaked invite link plus the raw preview email was a complete org-join chain (preview → victim email → register with it → accept). Login/register no longer prefill or lock the email field (the invitee types the address they know); invite-accept drops the client-side match pre-check and relies on the existing accept-403 mismatch screen. Opportunistic abuse of leaked links is closed; targeted corporate-pattern guessing remains until mailbox verification exists.
**Decision (2026-11-30) — Kick listener shared-secret token (Accepted):** → [ADR 0069](./adr/0069-kick-shared-secret.md) takes the token decision ADR 0058 §5 deferred. Every `POST /kick` must carry `x-kick-token` matching a token derived as `HMAC-SHA256(JWT_SECRET, "unhinted-kick-v1")` — no new env var or deploy wiring, since `JWT_SECRET` already reaches api/worker/scheduler in every deployment path. Missing or wrong token returns 404, uniform with non-kick paths, so the listener never acknowledges the endpoint exists. Verification is `hmac.compare_digest` per request; the endpoint contract is otherwise unchanged (no body, no params, a wake signal, never a control plane).

**Decision (2026-11-30) — Job queue abstraction: Postgres default + portable high-concurrency seam (Proposed):** → [ADR 0068](./adr/0068-job-queue-abstraction.md). Introduces `internal/jobs/` (`JobQueue` protocol, `JobSpec`, `QueuedJob`, `PostgresJobQueue`, `get_job_queue()`) behind `JOB_QUEUE_BACKEND` (`postgres` default). Rewires API routes, `document_ingest`, `question_graph/runner`, `cmd/scheduler`, and `cmd/worker` off direct `repos` / `Job` ORM coupling; `PostgresJobQueue` preserves existing ADR 0039 + 0058 + 0067 behavior unchanged. **Slice 2 shipped:** `RedisJobQueue` (`JOB_QUEUE_BACKEND=redis` + `REDIS_URL`) — Redis Streams + `ZSET` delayed queue + `XPENDING`/`XCLAIM` lease reclaim + `SET NX EX` dedupe + DLQ stream + `ZSET`-gate `QUESTION_RUN_MAX_CONCURRENCY`, all on plain primitives (no Lua); commit-bound dispatch via `wake.mark_redis_enqueue` + kick on commit. `WORKER_CONCURRENCY` spawns parallel drain loops per worker process.

**Decision (2026-11-28) — Multi-replica coordination: Postgres session leases + Redis pub/sub event bus (Accepted):** → [ADR 0067](./adr/0067-multi-replica-coordination.md). Decouples `Deployment Mode` from `Scale Topology`: `REDIS_URL` unset = single API replica (PG-only); `REDIS_URL` set = multi-replica (fail-fast guard on `UVICORN_WORKERS` / `WEB_CONCURRENCY` > 1 without `REDIS_URL`; compose adds `REDIS_URL` pass-through + opt-in `--profile redis` sidecar). **Slice 1 shipped:** `SessionEventBus` delegates to an `EventTransport` protocol (`MemoryEventTransport` default vs multiplexed `RedisEventTransport` using one Pub/Sub connection per replica, fail-open with reconnect). **Slice 2 shipped:** Postgres `session_leases` + `internal/session/leases.py` replace `turn_registry.py` — one active lease per session (Turn / ImageOp / MCP Run / Deleting), 45 s TTL + ~15 s heartbeat, cross-replica `Stop` via `cancel:{session_id}` wakeup + persisted compensation anchor takeover, `lease_id` Tx3 fencing, MCP `GRANT_MAX_CONCURRENT` via per-grant advisory lock + lease count, graceful shutdown lease release (image-op grace window; interrupted MCP Runs persist `mcp_turn_error`). **Slice 3 shipped:** global `QUESTION_RUN_MAX_CONCURRENCY` in `claim_next_job` — advisory-lock-serialized count of live-lease `questions` jobs (shared 15-min lease window; expired claims don't hold slots), non-`questions` kinds always claimable, `due_in` hides capped due rows (no 1s hot-spin), `finish_job`/`reclaim` emit wake hints on slot release, `cap <= 0` pauses questions claims, runner's in-process semaphore removed (Postgres claim is the single cap).

**Decision (2026-11-25) — Short-lived DB transactions; no conn/lock held across external I/O (Proposed):** → [ADR 0066](./adr/0066-short-lived-db-transactions.md). Session turns run Tx1 (user_msg + hydration + BYOK bundle → commit) → `graph.ainvoke` with zero held connections (`context.short_db()` per node/tool op; `session_db` bound session stays as the test seam) → Tx3 persist/compensate. Consequences: `user_msg` is durable at turn start (Discard = compensating delete, not rollback); `awaiting_*` parked flags flip at Tx3 so a crash mid-resume keeps the card; Tavily `raw_news_events` upserts commit on their own session (signals are knowledge-plane facts, not turn-scoped); `regen_session_image` / direction-change `update_session_image_plan` / `upload_session_image` take a new `image_op` registry kind + Tx2 optimistic `expected_revision` (stale → 409) instead of a multi-minute `FOR UPDATE`. `POST /stop` does not cancel `image_op` (409 busy). Confirm/publish and the worker question graph keep their current shape as named follow-ups.

**Decision (2026-11-24) — Shared-state backends: optional Redis behind an in-process default (Proposed):** → [ADR 0065](./adr/0065-shared-state-backends.md). `REDIS_URL` is the only switch — unset keeps in-process memory (on-prem default); set gives every replica shared state. New `internal/cache.py` owns the Redis client plus two protocols: `CacheBackend` (byte TTL store, `unh:cache:` keys) and `RateLimiter` (sorted-set window on the Redis server clock via one MULTI/EXEC — no Lua). Wired now: auth/invite/BYOK-probe rate limits and the MCP §13 per-grant limit (all `enforce_*`/`_check_grant_rate` are `async`), BYOK model-list + compat image-API caches (so `invalidate_model_list_cache` finally invalidates on every replica). Redis is non-authoritative only — failures fail-open / miss; turn registry, SSE bus, MCP pending turns, and the question-run semaphore stay in-process as follow-ups.

**Decision (2026-11-19) — Release branches off `main`; hosted demo on releases, NAS/local on `main`:** → [ADR 0059](./adr/0059-release-branches-demo-track-split.md). `main` stays the sole integration branch — no `develop`. `release/vX.Y` is cut on demand only (hardening or patching a shipped `vX.Y.*` line): `hotfix/*` PRs into it, `vX.Y.Z` tags from it, fixes merged back to `main`. demo.unhinted.hk is explicitly the stable track — `release.yml`'s `demo` job auto-deploys every `v*` tag to ACA and re-runs migrate; the NAS/local track keeps `demo-sync.sh` → `origin/main`. CI now also runs on `release/**` pushes.

**Decision (2026-09-26) — Demo / local CD tracks `main`, separate from customer releases:** → [ADR 0037](./adr/0037-demo-local-cd.md)

- **Demo / local hosts** fast-forward a dedicated checkout to `origin/main` and `docker compose up -d --build` from `deploy/` (`deploy/demo-sync.sh`). Images are built from that commit with `DEPLOYMENT_MODE=onprem` — the same compose shape as a customer install (SPA + API + migrate)
- **Customer installs** stay on GitHub Releases and GHCR version / floating `onprem` tags (`.github/workflows/release.yml`). Release assets and `docker compose pull` are that track. The demo helper does not poll Releases and must not upgrade a versioned install

**Decision (2026-08-31) — Native Gemini + Vertex Express BYOK:** → [ADR 0021](./adr/0021-org-byok-native-gemini.md)

- **Native `provider_type` only when the wire is not Chat Completions + Images.** Enum is `openai` \| `anthropic` \| `openai_compatible` \| `gemini` \| `vertex_ai`. Clones stay `openai_compatible` (DeepSeek, OpenRouter, Groq, …). Vertex **OAuth** / Bedrock / Cohere / Ollama-native / Azure-as-type deferred
- **Gemini = AI Studio API key** — harness `GoogleModel` + `GoogleProvider`; LiteLLM `gemini/` prefix; model list `GET …/v1beta/models` + `x-goog-api-key`; image slot via `aimage_generation` with inline-b64 normalize. Env `GEMINI_API_KEY`
- **Vertex Express = API key only** — distinct type (`vertex_ai`); harness `GoogleCloudProvider(api_key=…)`; `genai.Client(vertexai=True, api_key=…)` for JSON/text/stream/image (not LiteLLM). Probe is `POST …:generateContent?key=` (Express has no ListModels). Env `VERTEX_AI_API_KEY` or `GOOGLE_API_KEY` + `GOOGLE_GENAI_USE_VERTEXAI=true` (never treat `GEMINI_API_KEY` as Express; never set the flag in-process)

**Decision (2026-08-30) — Org BYOK: keys / model registry / per-tier routing:** → [ADR 0020](./adr/0020-org-byok-keys-models-routing.md) · plan: [BYOK_PLAN.md](./BYOK_PLAN.md) · native Gemini + Vertex Express: [ADR 0021](./adr/0021-org-byok-native-gemini.md)

- **Three decoupled layers** — `byok_providers` (Fernet-encrypted keys) / `byok_models` (registry, `chat|image` capability) / `byok_routing` (fixed `cheap/medium/strong/image` FK slots); one model can serve multiple slots. Supersedes ROADMAP's single `byok_config` table
- **One resolver, both LLM paths** — `resolve_llm_model(company_id, tier)` scoped per turn via contextvar; LiteLLM router passes per-call kwargs (no more global mutation on the org path); Pydantic AI harness consumes the same resolution; env behavior bit-identical when no org rows exist
- **Env keys stay as per-slot platform fallback** — NULL slot → platform key for that tier; dev/eval/onboarding unchanged
- **Editor-only** (owner/admin); **two-phase delete** (409 + dependents → `?force=true` cascade); **hybrid model-id fetch** (provider list proxy + `openai`/`openai_compatible` `{base}/images/models` merge; capability from modality metadata; typed id valid if unlisted; inference fallback); **SSRF guard** on user-supplied base URLs; **per-provider-row model-list cache**; **background auto-probe after save**; **add-model dedupe attaches**
- **Settings UI** — editor-only `?tab=models` (old `?tab=api-keys` rewrites). Three unmixed surfaces, no wizard. Add key (Keys heading, key-only dialog) and Add model (Models heading, searchable model-id combobox) each save-and-close; neither offers the next layer. Add model is disabled until a key exists and never creates a key. Routing is the four slot dropdowns on the page — the only place slots are assigned. Credential dialogs do not dismiss on overlay click; their errors render inside the dialog.
- **Slot capability match is app-level** (`PUT /routing` + resolver skip-to-env); enum columns + `openai_compatible` requires `api_base` are CHECK-constrained (`gemini` / `vertex_ai` added in [ADR 0021](./adr/0021-org-byok-native-gemini.md)). Models have no `created_by`/`updated_by`; routing has no `created_at` (intentional)
- **API surface premise** — Chat Completions + Images for `openai` / `anthropic` / `openai_compatible`; compat Images path is catalog-shaped (`{base}/images` when `{base}/images/models` exists, else `/images/generations`); `litellm.drop_params = True` is the compatibility backstop and must not be removed; native Gemini + Vertex Express are the Completions exceptions ([ADR 0021](./adr/0021-org-byok-native-gemini.md)); Responses API adoption is a separate future ADR

**Decision (2026-08-19) — Queue send while turn in-flight:** → [ADR 0016](./adr/0016-queue-send-while-turn-in-flight.md) (supersedes ADR 0004 composer lock; §6 superseded by [ADR 0031](./adr/0031-queue-send-while-image-parked.md)). Composer stays open; Send enqueues in the SPA (max 3); Stop discards the running turn only; drain after idle unless parked at image OK or the angle pick.

**Decision (2026-09-22) — Empty Enter interrupts a queued in-flight turn:** → [ADR 0035](./adr/0035-queue-then-interrupt.md). Enter with text while a turn is in flight still enqueues. Enter on an empty composer with a non-empty queue is `POST /stop` `mode: "interrupt"` — the turn's messages are kept, then drain. Empty Enter with an empty queue does nothing. Image park and angle park do not take this path. The Stop button still discards (`mode: "discard"`, ADR 0004).

**Decision (2026-09-22) — Direction change is a new script, then Discard or Execute:** → [ADR 0036](./adr/0036-image-direction-new-script.md). Supersedes ADR 0030 §6 and ADR 0031. Changing the picture (chat 「唔要／改成」 or an edit-image prompt/format/plan change) writes a new caption and image plan onto a preview revision **before** Execute, and parks before `executor_image_gen`. That version is only Discard (restores the last accepted revision; `POST /stop` returns that preview so the pane paints caption, image, and revision) or Execute (`POST /resume-image` draws the locked plan). No format chips; a different `image_format` on resume is 400. `POST .../media/{id}/regen` only re-samples the current locked plan and refuses while a version is pending. Chat Send while image-parked is that regret cycle, not a queue. A caption-only Send updates the pending caption, keeps the locked plan, and stays parked; it does not accept the version.

**Decision (2026-09-19) — Queue Send while parked at image OK:** → [ADR 0031](./adr/0031-queue-send-while-image-parked.md) (superseded by [ADR 0036](./adr/0036-image-direction-new-script.md)). Angle-park Send stays a typed pick. A format change rewrites the plan **and** the script before Execute so a comic→single switch is not a stamped format on an old 4-panel prompt or an old caption.

**Decision (2026-08-23) — Session switch isolation + composer drafts:** Leave ≠ Stop. In-flight REST apply / `sending` / agent trail are bound to the session on screen. Queue + textarea (incl. mid-edit) save/restore per session in SPA memory; still lost on refresh.

**Decision (2026-08-24) — Session fork (Gemini-style):** → [ADR 0017](./adr/0017-session-fork.md)

- **`POST /api/sessions/{id}/fork`** — copies messages up to the forked assistant message + preview draft/media **as of the fork-point message** (time-aligned by `created_at`; later edits / later-created previews don't travel) into a new session; **fresh `approval_token`** minted (never shared); fork starts `active`, unpinned; `preview_note` in the response flags surprising outcomes (`carried_stale` / `not_carried_later`) for an info toast
- **Lineage** — `sessions.forked_from_session_id` / `forked_from_message_id` / `forked_from_title` snapshot; `GET …/messages` returns session `forked_from` + per-message `forks[]`
- **Naming** — `"(n) base"`, `n` = forks of the direct source + 1, existing `"(n) "` prefix stripped
- **UI** — fork button on assistant messages (copy → fork → time); new chat divider "Forked from {source}"; source message chip "Forked to {title}" / "Forked to {n} chats" → jump menu

**Decision (2026-08-24) — Recommended questions worker graph + fill:** → [ADR 0018](./adr/0018-recommended-questions-worker-graph.md)

- **Not the session graph** — dedicated worker LangGraph; must not `start` / Confirm / upsert org catalog. Clicking a card stays `sendMessage` (optional `source_question_id` handoff warms first-turn research)
- **GET miss fills** — no row: join an in-flight run or enqueue a `questions` job (was: spawn a background task — amended by [ADR 0039](./adr/0039-postgres-job-queue.md); the worker creates `question_runs` on claim, so `run_id` is `null` until then), answer **202 generating immediately** (`status` + optional `run_id`; no in-request wait); last run `failed` → 202 `status: failed` for a retry CTA. Expired cache stays 200 + `is_stale` (no auto-run, no landing refresh). **POST `…/recommended-questions/refresh`** is the empty-state retry after `failed` (and CLI `--force`); scheduler does routine replacement. GET 200 adds `run_status` (`idle` / `running` / `failed`). A `running` row with no live worker (uvicorn reload / crash) is **abandoned** instead of joined. Cache TTL (13h) outlives the 12h tick
- **Pipeline** — `ensure_signals` → `cheap_screen` → `shallow_research` → `filter` → `deep_research` → `product_match` (read-only) → `compose_questions` (voice + roast, real signal refs, text + trend-combo dedupe vs last N days). Timing corpus is **Trends + RSS only** (Tavily still persists for research, but is not next-run recency fuel). `cheap_screen` cluster-caps one topic per IP/entity and does **not** recency-top-up rejected citywide trends. An empty LLM `keep` (or zero keyword overlap) falls back to a cluster-capped corpus slice (`screen_empty_fallback`) instead of wiping the shortlist. `filter` drops no-bridge Latin-IP / celebrity-gossip titles unless the fingerprint matches. Cold-start ladder unchanged (fingerprint → `profile.inferred_category` → diversity fallback, also cluster-capped). **Compose voice ≠ topic gravity** — civic/weather signals stay; questions stay 輕鬆小編 (scene + 出 post), not 時事／政策評論. `deep_research` scene/emotion/products are passed into compose.
- **Trace** — `question_runs` (status `running|succeeded|failed`) + `question_node_steps`; do not overload Session Trace; admin run list aggregates per-run tokens/cost from `llm_call_records`

**Decision (2026-08-29) — Pydantic AI inner harness; graph narrows to mode/lifecycle:** → [ADR 0019](./adr/0019-pydantic-ai-inner-harness.md) (superseded by [ADR 0060](./adr/0060-langchain-inner-harness.md) — inner loop re-vendored to LangChain `BaseChatModel`; boundaries unchanged)

- **Buy the inner loop, keep the graph** — node-internal LLM calls that need a tool loop (chat / research / execute) adopt Pydantic AI (narrow per-stage agents, `output_type` on `schemas/` models, LiteLLM BYOK unchanged); LangGraph is narrowed but **kept** for mode routing, checkpointer, interrupts (`angle_gate` / image), turn lifecycle. Grounding / reviewer stay single-shot
- **Boundaries unchanged** — Confirm / publish / catalog upsert stay HTTP and are never registered as tools; approval stays outside the loop (v1: no harness tool-approval — all in-loop tools are read-only; future gated tool → park → HTTP approve/deny → resume, zero-LLM decision path); documents (later) are `attachment_id` tools returning slices, full text into the existing PG ingest plane
- **Chat spike on this change set** — `chat` node only; validates SSE event mapping (dedupe unchanged), Stop → `aclose` teardown, `TestModel` CI with no live key, allowlist isolation. This ADR locks direction, not a two-PR split
- **Chat `llm_call_records`** — harness wraps `recorder.track` (`kind=chat_text`); one row per chat turn (tool-loop usage aggregated). Correlation still `call_context(node:chat)`
- **Research `query_generator` inner harness** — Pydantic AI agent (`output_type=QueryGenOut`, tools `ingest_web_search` / `query_market_trends`); `research_ingest` still PG persist (agent only calls the existing Tavily∪PG adapter) and skips Tavily when the agent already ingested. Recorder `kind=chat_json`, caller still `node:query_generator`. Graph vertices unchanged.
- **Execute `executor_post` inner harness** — Pydantic AI agent (`output_type=DraftOut`, tool `query_market_trends` only); typed draft only — publish / Confirm stay HTTP. Recorder `kind=chat_json`, caller still `node:executor_post`. Graph vertices unchanged.
- **Revise `edit_copy` inner harness** — Pydantic AI agent (`output_type=EditOut`, tool `query_market_trends` only); typed draft only — publish / Confirm stay HTTP. Recorder `kind=chat_json`, caller still `node:edit_copy`. Graph vertices unchanged.

**Decision (2026-08-08) — Chat research gate + Tavily∪PG:** → [ADR 0009](./adr/0009-research-gate-and-tavily-ingest.md)

- **Unified `route_intent`** — one structured call: `graph_intent` + `research` (`need_facts` / `ambiguous` / `ask_clarify` / `entity_surface`); no separate graph-routing classifier
- **`fast_rule_checker`** — semantic-router + FastEmbed (multilingual MiniLM; e5-small not in FastEmbed registry) with regex fallback; only `need_search` → `research_rule_pass`. Cold encoder load is **background** (API lifespan + first classify); a turn never waits on download. Until the router is ready, the gate uses regex. Chat shows optimistic `route_intent` progress — do not surface “downloading embedding” or `fast_rule_checker` / `persist_preview` in the action trail.
- **`query_generator`** — 1–3 atomic `search_queries` (**one conjunct each** — do not glue `Usagi rabbit food`); follow-up sense-picks rewrite from `recent_thread` so the **set** keeps the prior intent **and** the new sense (do not cheap-path `Chiikawa` → `Chiikawa Hong Kong`, which drops 兔糧); JP entity queries (e.g. `ちいかわ うさぎ`) are OK alongside English food/feed queries; reject spoken clauses and mixed Latin+CJK entity pastes; gloss fallback splits entity vs `兔糧` → `rabbit food` when LLM unavailable
- **Both sources** — research always uses PostgreSQL **and** Tavily; do not skip Tavily on PG hit; both land in `raw_news_events`
- **Act ≠ search** — `start` / revise gated on clear intent (+ clarify if ambiguous), not on Tavily success; **ambiguity does not block research** — searchable phrases search best-effort first; ask_clarify is for drafting, not a quiz instead of search
- **Search ≠ trusted** — soft-fail continues the turn; `research.query_source` (`llm` / `normalize` / `fallback`) + `research.signals_trusted` mark quality for chat/draft/reviewer. Gloss+Tavily still run on parse miss; untrusted signals must not be led as current facts. Reviewer parse miss is fail-closed.
- **Admin** — `GET /api/admin/sessions/{id}/research` + `/admin` Research tab
- **Implementation** — shipped on `feat/session-research-tavily` (`TAVILY_API_KEY`, semantic-router, nodes, admin)

**Decision (2026-08-04) — Default HK social craft + roast_level:** → [VOICE.md](./VOICE.md)

- **Default craft** — HK editor voice (IKEA feel × Duolingo short/sharp): 貼地 · 有鉤 · 有畫面 · 短 · 有邊界
- **Tunable** — `entities.profile.roast_level` 0–3 (missing → 1); injected as `company_context.voice` in `load_context`
- **Prompts** — `BRAINSTORM` / `EXECUTOR_POST` / `EDIT_COPY` share the writer craft block; `REVIEWER` uses the slimmer semantic craft block from ADR 0074; chat stays assistant voice

**Decision (2026-08-22) — zh-HK Traditional Chinese voice (no `yue` locale):** → [VOICE.md](./VOICE.md) · decoupled by [ADR 0052](./adr/0052-ui-locales-independent-of-draft-voice.md)

- **Draft voice** — draft/LLM output stays `zh-HK` 繁體中文（香港）only. Do not ship a separate 廣東話 / `yue` catalog.
- **UI locale** — independent of draft voice: picker ships `zh-HK` (default, spoken 粵語 chrome), `zh-TW`, `zh-CN` (書面語), `en` (ADR 0052).
- **Register** — spoken HK phrasing, 港式英文, and 標語文言 are **voice layers** inside `zh-HK`, not a second language picker.
- **UI copy** — `zh-HK.json` uses that spoken register (chat empty states, tagline); errors / legal stay clear.

**Decision (2026-08-05) — Image visual format (no new graph node):**

- **Formats** — `image_format`: `single` (default) | `comic_4panel` (one PNG strip); still one strip PNG per comic asset
- **Where** — same `executor_image_plan` / `executor_image_gen`; plan schema gains `format` + optional `panels[]`
- **Image format:** `single` (default) or `comic_4panel` via Generate-image chips / `POST /resume-image` body; revise text「4格」also sets format
- **Comic craft:** panels 1–3 situational empathy (no product); panel 4 soft remedy — see [VOICE.md](./VOICE.md) §5 Unhinted Market
- **Visual language (2026-10-25):** both formats default to clean-line HK comic / illustration; photoreal is opt-in; products need a holder (no floating / ground-only props) — [ADR 0054](./adr/0054-comic-line-default-image-scene-logic.md)

**Decision (2026-08-05) — Append-only preview images:** → [ADR 0008](./adr/0008-preview-images-append-only.md)

- **`preview_images`** + **`preview_drafts.media_ids`** `uuid[]`; publishable change → new draft; plan/regen/add → new image row
- Compat: `image_url` / `image_plan` denormalized primary; SSE `preview.updated` includes `media[]`
- **HTTP + Preview UI:** `GET/POST /sessions/{id}/media`, `PATCH .../media/{id}/plan`, `POST .../media/{id}/regen`, `POST .../media/{id}/remove`, `POST .../media/{id}/upload`; Edit Image dialog (Select, uploader, Generate/Regenerate, Delete); Edit Copy dialog from IG mock (caption / hashtags / CTA); multi-image carousel when `media[]` length > 1

**Current user-facing flow:** Register or login → `/` chat → Agent brief/interrupt → Preview Mode (IG mock + Edit Copy / Edit Image) → Confirm (stub receipt). Meta ingest still deferred.

**Decision (2026-07-29):** Remaining Phase 2 items are **held**; start Phase 3 product UI against the existing session APIs.

**Decision (2026-07-29) — Phase 3 UI build order + UX:**

1. ~~Chat UI shell~~
2. ~~Chat token stream~~
3. ~~Agent Mode UI~~
4. ~~Landing recommended-question cards~~
5. ~~Preview (left chat / right draft) + Confirm button~~

**Decision (2026-07-30) — Preview Mode product contract:** → [ADR 0001](./adr/0001-preview-canonical-draft.md)

- **Canonical draft** — shared `{ caption, hashtags, cta, image_url }`; not per-platform copies; not a markdown editor
- **MVP preview skin = Instagram only** — phone-style feed mock; FB/Threads later as chrome swap on the same fields
- **AI + user both edit** — AI via chat `revise` (reviewer-gated); user via right-panel fields → `POST /sessions/{id}/draft` (no LLM)
- **Confirm UX** — Confirm auto-flushes dirty local edits (`POST /draft` then `POST /confirm` with new token); clean path confirms current token. Optional **Apply** saves a revision without publishing
- **Chat “可以出” ≠ publish** — UI Confirm button only (existing `ack_confirm`)
- **Still deferred** — real image gen, Meta Graph publish, multi-platform switcher

**Decision (2026-07-31) — Mobile workspace layout:** *(superseded layout trigger 2026-08-06 — see content-based shell below; UX pages unchanged)*

- **Chat is primary** — default page in paged mode; split mode keeps sidebar + chat + preview side-by-side
- **Three pages when paged** — Record / Chat / Preview as separate full-height views (not stacked)
- **Navigation** — Chat shows top-left history icon → Record; Record / Preview show **上一頁** back to Chat; open Preview from in-chat ready banner (no auto-jump, no bottom tab bar)
- **Still deferred** — history control in the app header top bar (icon currently overlays chat)

**Decision (2026-08-02) — Contracts SSOT entry:** `AGENTS.md` + [ADRs](./adr/) + `schemas/contracts.py` / `schemas/tools.py` + generated `docs/contracts/` + `docs/openapi.json`; FE session types mirror in `web/src/features/session/generated/` via `scripts/typescript_gen`. REST > SSE locked in [ADR 0002](./adr/0002-rest-source-of-truth-sse-enhancement.md); Confirm without LLM in [ADR 0003](./adr/0003-confirm-without-llm.md).

**Decision (2026-08-02) — Graph mock-LLM CI:** Session node unit tests monkeypatch LLM/repos (no API key on GitHub). Opt-in `node_trace_recording()` for step I/O. CI Tier 1b ≥70% on `nodes` + `trace`. Live LLM eval is on-demand (`python -m scripts.eval_agent`), not a PR job and not a nightly gate.

**Decision (2026-08-03) — Platform levels + LLM call records:** → [ADR 0005](./adr/0005-platform-levels-and-llm-records.md)

- **Platform privilege** — numeric `users.platform_level` ladder 0–10 with named rungs + gaps (`MEMBER`=3 default, `ADMIN`=6 read-only records, `SUPERADMIN`=9 full); threshold checks via `require_platform_level`; tenant `organization_members.role` stays separate
- **Bootstrap** — CLI only: `python -m cmd.worker set-platform-role --email … --level superadmin`
- **LLM call records** — every provider call (10 session LLM nodes + `question_generator` worker) persisted to `llm_call_records` with prompts, response, tokens, latency, status, `parse_ok` / `fallback_used`; instrumented at the `internal/llm/router/` choke point; correlation via contextvars; toggle `LLM_RECORD_ENABLED` (default on)
- **Platform ops surface** — `GET /api/admin/llm-calls` (+ `/{id}`), `GET /api/admin/node-steps` (+ `/{id}`), `GET /api/admin/sessions/{id}/trace`, `GET /api/admin/sessions/{id}/research` gated by `require_platform_level(ADMIN)`; web **Platform** at `/system` (UserMenu, level ≥ 6) with tabs: LLM calls | Node steps | Research | Session Trace ([ADR 0007](./adr/0007-admin-trace-viewer.md)). **API path stays `/api/admin/*`** (platform namespace, not tenant admin); SPA `/admin` redirects to `/system` — see decision 2026-08-13 below.

**Decision (2026-08-03) — API `/api` prefix vs SPA proxy collision:** → [ADR 0006](./adr/0006-api-path-prefix-and-spa-proxy.md)

- Same-origin vite proxy + top-level API paths (`/admin`, `/sessions`, …) was a **latent namespace footgun**; became user-visible when SPA `/admin` shared a prefix with the API (refresh → FastAPI `{"detail":"Not Found"}`)
- **Executed 2026-08-04:** all public HTTP routes under `/api/…`; vite single proxy `/api` → API; SPA document routes (`/`, `/login`, `/system`, …) no longer collide with API prefixes

**Decision (2026-08-13) — SPA “System” vs API `/api/admin/*` (intentional split):**

- **User-facing** — UserMenu **Platform** → SPA `/system` (platform ops: LLM trace, research). Legacy `/admin` → redirect `/system` (preserve query).
- **Label update (2026-10-04)** — menu + page title renamed **System → Platform**; route `/system` and tab anchors unchanged.
- **HTTP API** — **unchanged** `/api/admin/*`; `admin` here means **platform-level** routes ([ADR 0005](./adr/0005-platform-levels-and-llm-records.md)), **not** company `organization_members.role` admin/owner.
- **Tenant admin** — Company settings (`/settings`): voice, products, members — separate namespace entirely.
- **Not renaming API to `/api/system`** in this slice — avoids breaking churn; UI label and API path may differ (documented; optional `/api/platform/*` migration later).

**Decision (2026-08-03) — Admin Trace viewer:** → [ADR 0007](./adr/0007-admin-trace-viewer.md)

- Production `session_node_steps` + `turn_id` correlation with `llm_call_records`; admin tabs Node steps / Session Trace

**Decision (2026-08-06) — Frontend UI system (tokens + shadcn layers):**

- **Primitives** — `web/src/components/ui/*` is the only control stack (shadcn); compose in `components/` / `features/`; no parallel Button/Input/Dialog
- **Tokens** — Prefer semantic utilities (`bg-card`, `text-muted-foreground`, …) from `web/src/index.css` `@theme`; avoid `var(--color-*)` in JSX classNames
- **Session shell layout** — `split` vs `paged` from **container width vs content min-widths** (`session-layout.ts`: history + chat [+ preview]), not viewport `lg` / device names; measured via `useContainerWidth` on the chat shell. Split + preview: leftover after history is resizable (default chat 40% / preview 60%, both mins 360px bind; ratio persisted in `localStorage`). Paged remains the overflow valve. **Held:** chat/preview order swap.
- **Agent rule** — [`.agents/skills/web-ui-system`](../.agents/skills/web-ui-system/SKILL.md)
- **Composed helpers** — `FormField`, `IconButton` in `web/src/components/`; menus/confirm via `DropdownMenu` / `AlertDialog`

**Decision (2026-08-09) — Design-in-repo docs first (harness desk proposed, CSS unchanged):**

- Positioning + token proposal under [`docs/design/`](./design/) — reliable shell harnesses unhinged craft; see [BRIEF](./design/BRIEF.md) / [TOKENS](./design/TOKENS.md)
- No Liquid Glass / neon shell; structure stays shadcn

**Decision (2026-08-16) — Portable agent instructions (no harness lock-in):**

- Execution rules (commits, Alembic, web UI, commands) live in [`.agents/skills/`](../.agents/skills/) — portable `SKILL.md` files loaded on demand (moved out of `AGENTS.md` 2026-11-19); [`AGENTS.md`](../AGENTS.md) maps them. Nested [`web/AGENTS.md`](../web/AGENTS.md) / [`migrations/AGENTS.md`](../migrations/AGENTS.md) only point; they are not a second copy.
- Do not keep a parallel copy in harness-specific files (`.cursor/rules/*.mdc`, `CLAUDE.md`, …). Personal tool prefs stay in the operator's home directory, not this repo.

**Decision (2026-08-10) — Harness desk applied to runtime + chrome refresh:**

- `web/src/index.css` carries the harness desk tokens (IBM Plex Sans / Noto Sans HK, ink primary, voice accent); Inter + indigo removed
- Voice accent (`text-voice` / `bg-voice` / `bg-voice-soft` / `border-voice-border`) — craft copy **and** interaction chrome; see 2026-08-20 below. Confirm / primary stay ink.
- **Theme is manual light/dark only** — no system mode; single `UserMenu` module renders a dropdown on desktop and the whole menu as a dialog on mobile
- Composer send/stop are ghost icon buttons (akar send mark; lucide square stop)
- Focus rings standardized to 1px solid `ring` across input / textarea / select / badge / scroll-area
- App header spreads full width (logo hard-left, user menu hard-right) — no centered `max-w-5xl` column

**Decision (2026-08-20) — Voice is the interaction pulse:**

- `ring` aliases `voice` (field / keyboard focus) — not `info` blue. `info` stays status alerts only.
- `accent` / `accent-foreground` alias `voice-soft` / `voice` — hover, selected, queued, ghost/outline button hover.
- `secondary` stays the 6% ink|white **resting** wash (tabs track, read-only, notes).
- Field hover → `border-voice-border`; focus → `ring` / `border-voice`. Queued composer stack → `bg-card` + `border-voice-border` (tuck + icon); row hover → `bg-accent` + `text-accent-foreground`. Do not fill the stack with `voice-soft` (no darker hover stop).
- Composer card stacks textarea then send/stop row below it (not overlaid on the textarea corner); queue tucks above the card ([ADR 0016](./adr/0016-queue-send-while-turn-in-flight.md)).
- Primary / Confirm stay ink. Do not paint solid `bg-voice` on shell chrome.

**Decision (2026-08-10) — Company settings Voice + Products (knowledge K1/K3/K3b):**

- Spec: [`docs/knowledge/`](./knowledge/) (MODEL / SESSION / COLLECT / UI); cover rules locked in COLLECT §2
- **Voice** — `GET/PATCH /api/companies/{id}/voice`; owner/admin edit; persists `roast_level` / locale / forbidden / tone into `entities.profile`
- **Products** — Alembic `1f96a702125c` `products` table; CSV/xlsx import + Mine Add row (optional notes); org covers user on SKU clash for retrieve
- **UI** — UserMenu → Company settings (`/settings`); tabs Voice · Products (Org | Mine) · Members · **Approvals** (owner/admin)
- **K6** — Mine propose → Approvals approve/reject; proposer can cancel pending ([ADR 0011](./adr/0011-knowledge-commit-without-llm.md)); chat scratch still not org KB
- **K1 slim (2026-08-10):** `load_context` → top-level `voice_pack` + `audience_catalog`; LLM nodes get identity-only `company` (no raw `profile` / `personas[]`)
- **K2 (2026-08-10):** `trend_searcher` → top-level `ranked_signals` + `trend_notes` (no longer nested under `company_context`)
- **product_matcher (2026-08-10):** SQL Tier A/B retrieve, org-wins SKU cover; `product_clarify` → chat; primary product into brainstormer / executor / grounding
- **K4 (2026-08-10):** `products.embedding` (pgvector 384) + FastEmbed hybrid retrieve; cross-tenant retrieve test
- **K5 (2026-08-10):** `exemplar_captions` on Voice settings + Confirm promote (`POST …/voice/exemplars`); into `voice_pack`

**Decision (2026-08-11) — Org membership, invites, shared-asset scope:** → [ADR 0010](./adr/0010-org-membership-invites-and-shared-assets.md)

- **Members API** — ✅ `GET/PATCH/DELETE …/members`, `PATCH /api/companies/{id}` rename; sole-owner rules enforced
- **Invites API** — ✅ `POST/GET/DELETE …/invites`, `GET /api/invites/{token}` preview (`email` + `company_name`, [ADR 0014](./adr/0014-invite-public-preview.md)), `POST /api/invites/{token}/accept`; `internal/notify/` (`link` / `smtp` / `console`); invite create rate-limited
- **Team UI** — ✅ Members tab, `/invite/:token`, login `next`; bootstrap solo-org replace on accept ([ADR 0013](./adr/0013-invite-accept-replaces-bootstrap-org.md)); teammate session isolation in `tests/api/test_session_isolation.py` (CI `backend-api`)
- **Email pluggable** — `EMAIL_BACKEND` = `link` (default) / `smtp` / `console`; link building uses `instance_settings.web_base_url` (env `WEB_BASE_URL` seeds it, [ADR 0026](./adr/0026-onprem-first-run-setup.md)); `internal/notify/` seam
- **MVP one user ↔ one org** — invite accept **409** if already in a real team; **bootstrap solo-org is replaced** ([ADR 0013](./adr/0013-invite-accept-replaces-bootstrap-org.md)); products rehome to Mine, voice discarded ([ADR 0015](./adr/0015-invite-rehome-solo-products.md)); no switcher
- **Shared = products + voice only** — sessions/media/drafts stay user-private; revoke cuts company access immediately (per-request membership); confirm stays open to all members (publish-role gate is not part of K6; still [ADR 0010](./adr/0010-org-membership-invites-and-shared-assets.md))
- **Unblocks K6** promote-to-org Approvals — **shipped** ([ADR 0011](./adr/0011-knowledge-commit-without-llm.md))

BYOK / Trace / Meta stay deferred. No full Vercel AI SDK `useChat` — thin `useSession` + custom SSE; markdown via standalone [`streamdown`](https://streamdown.ai/) + `@streamdown/cjk`.

---

## Phase Progress

### Phase 0 — Project Bootstrap · **100%**

| Item | Status | Notes |
|------|--------|-------|
| Git repo | ✅ | |
| `docs/ROADMAP.md` | ✅ | |
| `docs/STATUS.md` | ✅ | This file |
| `.env.example` | ✅ | Includes LLM keys / `LLM_API_BASE` |
| `pyproject.toml` + Python skeleton | ✅ | FastAPI, SQLAlchemy, Alembic, JWT, LangGraph |
| Auth API | ✅ | `/api/auth/register`, `/login`, `/refresh`, `/logout`, `GET/PATCH /me` ([ADR 0046](./adr/0046-account-settings-profile.md); profile UI at `/account`), `POST /me/verify-password` + `POST /me/password` ([ADR 0055](./adr/0055-self-service-change-password.md); two-step change-password panel) |
| Alembic `8791b607d5bc` (auth) | ✅ | `users`, `entities`, `organization_members`, `refresh_tokens` |
| React web app | ✅ | Vite + React 19 + Tailwind v4 |
| README | ✅ | Project intro; setup in GETTING_STARTED |
| `docker-compose.yml` | ✅ | Dev only — local `db` (pgvector) + adminer. Media is on-disk `MEDIA_ROOT` ([ADR 0024](./adr/0024-media-storage-local-and-s3.md)); no object-storage sidecar. Deployment packages live in [`deploy/`](../deploy/) ([ADR 0027](./adr/0027-docker-deploy-packages.md)) |
| Auth rate limiting | ✅ | In-memory sliding window on register/login/refresh (`AUTH_RATE_LIMIT_*`); Redis later |
| Automated tests | ✅ Backend + FE Tier 1/2 + CI + on-demand live eval | BE: `tests/unit` + `tests/api` (`TEST_DATABASE_URL`). FE: `cd web && pnpm test` (Vitest + RTL — lib utils + `session-helpers` / `session-layout` / `useSession` + PasswordBox / UserMenuDropdown). Live LLM: `python -m scripts.eval_agent` (not CI) — per-case latency/ttft/tokens/cache/usd + status counts, suite `models_used`/`elapsed_ms`, committed `reports/eval/baseline.json` + `scripts.eval_diff` regression check (MODEL CHANGED downgrades metric deltas to warnings; `--strict-models`), 35-case pack incl. grounding + safety fixtures; deterministic cases run keyless; prod cost surface `scripts.eval_cost_from_records`. Policy [TESTING.md](./TESTING.md). CI: [`.github/workflows/ci.yml`](../.github/workflows/ci.yml) |

### Phase 1 — Data & Autopilot Backend · **100%**

| Item | Status | Notes |
|------|--------|-------|
| Alembic `5dae474953cd` (signals) | ✅ | `raw_news_events`, `edges`, `recommended_questions` |
| Hot search worker | ✅ | `python -m cmd.worker hot-search` (Google Trends HK + RSS news) |
| Question generator | ✅ | Worker LangGraph (ADR 0018); 13h cache; GET-miss fill; RSS + Trends ingest |
| News promoter | ✅ | Top trends → topic `entities` + `edges` in PG |
| LiteLLM BYOK loader | ✅ | Env-based (`OPENAI_API_KEY` / `ANTHROPIC_API_KEY` / `GEMINI_API_KEY` / `VERTEX_AI_API_KEY` or `GOOGLE_API_KEY`+`GOOGLE_GENAI_USE_VERTEXAI`, model tiers); `LLM_API_BASE` → `openai/` prefix; native Gemini → `gemini/`; Vertex Express → google-genai `vertexai=True` ([ADR 0021](./adr/0021-org-byok-native-gemini.md)) |
| Default personas | ✅ | Seeded in `entities` (type=persona) on first question run |
| Signals API | ✅ | `GET /api/signals/top` |
| Questions API | ✅ | `GET /api/companies/{id}/recommended-questions` (200 cache / 202 fill); `POST …/refresh` |
| Scheduler | ✅ | `python -m cmd.scheduler` — enqueue-only; jobs land in `jobs` ([ADR 0039](./adr/0039-postgres-job-queue.md)) |
| Worker service | ✅ | `python -m cmd.worker serve` — claim → dispatch → finish on the `jobs` queue |
| CLI signals | ✅ | `python -m cmd.worker signals` |

### Phase 2 — LangGraph Session + API · **soft-complete (~65%)**

Backend session loop is **UI-ready**. Graph contract locked in [ROADMAP.md](./ROADMAP.md). Remaining checklist items are **explicitly held** so product UI can ship first.

| Item | Status | Notes |
|------|--------|-------|
| ROADMAP graph contract | ✅ | 13 nodes + `persist_preview`; edges + two interrupts |
| Migrations | ✅ | Alembic `526ca8643303` sessions; `86f20bd3cb7d` title/pinned; `7d7a1918bde7` `preview_images` + `media_ids` ([ADR 0008](./adr/0008-preview-images-append-only.md)) |
| LangGraph graph + interrupt | ✅ | `interrupt_before=["angle_gate", "executor_image_gen"]` ([ADR 0036](./adr/0036-image-direction-new-script.md)); angle pick via `POST /choose-angle` or typed message ([ADR 0028](./adr/0028-angle-pick-before-draft.md)); image resume via `POST /resume-image` ([ADR 0004](./adr/0004-stop-discard-and-image-resume.md)); Stop mid-resume re-parks CTA; Stop while parked discards the pending revision |
| Postgres checkpointer | ✅ | `AsyncPostgresSaver` + pool (`check` / keepalives / idle recycle); `setup()` on API lifespan; `thread_id = session.id` |
| Node logic | ✅ | LiteLLM + structured I/O; heuristic fallbacks; PG load/grounding |
| Session HTTP API | ✅ | `GET/POST /api/sessions`, `PATCH/DELETE /api/sessions/{id}` (delete GCs unreferenced store objects), `/messages`, `/choose-angle`, `/draft`, `/media` (+ plan/regen/remove/upload), `/confirm`; `GET /api/media/{key}` local stream
| SSE `/events` | ✅ | Snapshot + live fan-out; `preview.updated` includes `copy` + `platform` + `media[]`; snapshot hydrates `media` from latest draft; auth + snapshot release the DB pool before streaming (idle tabs cannot exhaust QueuePool); client auto-reconnects (backoff while visible, instant on tab-visible/`online`) + REST resync for missed messages |
| Image generation worker | 🟡 Soft | ``LLM_IMAGE_MODEL`` catalog id; compat bases with ``GET {base}/images/models`` → ``POST {base}/images`` ``{model, prompt}`` (no DALL·E size), else LiteLLM ``aimage_generation``. Chat-only / unset → ``llm.failed``. ``data:`` results always persist to the media store ([ADR 0024](./adr/0024-media-storage-local-and-s3.md)). ``placeholder`` / no credentials → mock URL |
| `query_market_trends` tool schema | ✅ | Pydantic + JSON Schema in `schemas/tools.py` / `docs/contracts/`; wired as an inner-harness tool in chat / research / execute ([ADR 0019](./adr/0019-pydantic-ai-inner-harness.md)) |
| Chat research + Tavily ingest | ✅ | ADR 0009; semantic gate + multi-query + gloss; Tavily adapter; admin Research tab; `TAVILY_API_KEY` for live search |
| Curl exit-criteria script | ⏸ **Held** | Manual/API path works; formal curl checklist later |

**Held Phase 2 work does not block Phase 3 UI.**

### Phase 3 — React Dashboard + Meta Signals · **~80% · IN PROGRESS**

**Focus now:** Meta ingest (core session UI shipped — chat → agent → preview → confirm + history).

| Item | Status | Notes |
|------|--------|-------|
| Auth pages + protected shell | ✅ | Login / register; `/` is now the chat workspace |
| Chat UI shell | ✅ | `web/src/features/session/` — `useSession` + message list / composer; Streamdown + `@streamdown/cjk`; Vite proxies `/api` → API |
| Chat token stream (`message.delta`) | ✅ | `chat` node streams LiteLLM → batched live deltas via event bus; first message waits for SSE open before POST |
| Agent Mode UI | ✅ | `agent.progress` live inside each graph node; Cursor-style action-record trail persisted on the triggering user row as `session_messages.metadata.agent_actions` (hydrate on reopen) plus turn `duration_ms`. In-flight header is `幫緊你幫緊你` / `Working` (no ticking seconds; chevron stays enabled). Completed header is `做咗x秒` / `Worked for`. Node labels: running present-tense + `…`, done past tense. Optimistic `route_intent` while POST/SSE catch up; hide `fast_rule_checker` / `persist_preview`; brief card + interrupt cards (`draft.awaiting_image_ok` / `draft.awaiting_angle_pick` / snapshot `interrupted`); resume image via `POST /resume-image`; angle pick via card or typed reply ([ADR 0028](./adr/0028-angle-pick-before-draft.md)); composer open while in-flight with FE send queue (max 3, holds at either park) and Stop beside Send ([ADR 0016](./adr/0016-queue-send-while-turn-in-flight.md)); Stop mid-image / mid choose-angle re-parks the CTA; Stop while parked discards turn ([ADR 0004](./adr/0004-stop-discard-and-image-resume.md)) |
| Landing: recommended questions cards | ✅ | Empty-state cards from `GET /api/companies/{id}/recommended-questions`; 202 poll on miss; click → `sendMessage` (+ optional `source_question_id`); failed empty → POST refresh retry; scheduler replaces cache |
| Preview Mode (left chat / right preview) | ✅ | Split: IG mock + **Edit Copy dialog** + multi-image carousel; **hover/tap image → Edit image**; chat|preview leftover-relative **resizable**. Paged: Preview push page with **上一頁** (content-width shell, not `lg`) |
| Confirm button → `/confirm` | ✅ | Dirty auto-flush → draft then confirm; stub receipt in panel |
| Manual draft API `POST …/draft` | ✅ | No LLM; bump revision + `approval_token`; caption-only reuses `media_ids` ([ADR 0008](./adr/0008-preview-images-append-only.md)) |
| Preview media APIs | ✅ | `GET/POST …/media`, `PATCH …/media/{id}/plan`, `POST …/media/{id}/regen`, `POST …/media/{id}/remove`, `POST …/media/{id}/upload` — append-only image rows + new draft |
| Chat history hydrate + list | ✅ | `GET /api/sessions`, `GET …/messages`, `PATCH/DELETE …/{id}` (`title`/`pinned`); localStorage last session; desktop Gemini-style sidebar; mobile Record page (history icon → full list; **上一頁** back to Chat). **History search:** `GET /api/sessions?q=` matches everything user-visible — title, message content, brief + current draft (`sessions.state`), all draft revisions (`preview_drafts.copy`) — server-side (ILIKE, user-scoped, flat newest-first) with `matched_snippet` (message → brief → draft fallback); sidebar search box debounces into it (search mode replaces pinned/date groups; clear restores browse list) |
| LLM call records + Platform page | ✅ | [ADR 0005](./adr/0005-platform-levels-and-llm-records.md) — `llm_call_records` + platform levels; `/api/admin/llm-calls` API + web `/system` |
| API `/api` path prefix | ✅ | [ADR 0006](./adr/0006-api-path-prefix-and-spa-proxy.md) — hard cut; SPA `/system` (legacy `/admin` redirect) |
| Admin Trace viewer (node-steps + session) | ✅ | [ADR 0007](./adr/0007-admin-trace-viewer.md) — `session_node_steps` + `turn_id`; admin tabs Node steps / Session Trace |
| Meta Graph API hot search | ⏸ | Next after core UI |
| BYOK settings page | ✅ | Editor-only keys / models / routing tab ([ADR 0020](./adr/0020-org-byok-keys-models-routing.md), native Gemini + Vertex Express [ADR 0021](./adr/0021-org-byok-native-gemini.md)) |
| Storage settings page | ✅ | Editor-only `/settings?tab=storage` — S3 form + migrate copy → flip → rollback → clean ([ADR 0025](./adr/0025-db-storage-config-and-portal-migration.md)) |
| Trace viewer | ✅ | Admin Session Trace tab ([ADR 0007](./adr/0007-admin-trace-viewer.md)) — not end-user UI |

---

## What Works Today

### Backend (`cmd/api`)

- **Health:** `GET /api/health` → `{"status":"ok"}`
- **Media:** `GET /api/media/{key}` — unauthenticated local-store stream; S3 objects use the public/CDN URL ([ADR 0024](./adr/0024-media-storage-local-and-s3.md)). Editor `GET/PUT /api/companies/{id}/storage/config` + migrate/flip/rollback/clean ([ADR 0025](./adr/0025-db-storage-config-and-portal-migration.md))
- **Auth:** Full email/password flow with JWT access token (15 min) + refresh token (7 days, httpOnly cookie on `/api/auth`)
- **Signals:** `GET /api/signals/top` — latest HK market signals from PostgreSQL
- **Questions:** `GET /api/companies/{id}/recommended-questions` — 200 cache / 202 generating (ADR 0018 fill); `POST …/refresh` failed-empty retry (CLI `--force` / scheduler for routine fill)

- **Sessions:** `GET /api/sessions`, `POST /api/sessions`, `PATCH /api/sessions/{id}` (title / pinned), `DELETE /api/sessions/{id}`, `POST /api/sessions/{id}/messages`, `GET /api/sessions/{id}/messages`, `POST /api/sessions/{id}/choose-angle`, `POST /api/sessions/{id}/resume-image`, `POST /api/sessions/{id}/stop`, `POST /api/sessions/{id}/draft`, `GET/POST /api/sessions/{id}/media`, `PATCH /api/sessions/{id}/media/{image_id}/plan`, `POST /api/sessions/{id}/media/{image_id}/regen`, `POST /api/sessions/{id}/media/{image_id}/remove`, `POST /api/sessions/{id}/media/{image_id}/upload`, `GET /api/sessions/{id}/events` (SSE), `POST /api/sessions/{id}/confirm`
- **LangGraph:** Session nodes + Postgres checkpointer; uploads / `data:` persist object keys; `placeholder` / no-credentials stay mock URLs
- **Security:** Argon2 password hashing, refresh token rotation + revoke on logout
- **Multi-tenant bootstrap:** Register auto-creates `entities` (type `company`) + `organization_members` (role `owner`)
- **Platform levels:** `users.platform_level` ladder ([ADR 0005](./adr/0005-platform-levels-and-llm-records.md)); grant via worker CLI `set-platform-role`; `require_platform_level(ADMIN)` gates `/api/admin/*`
- **LLM call records:** Every provider call (session nodes + question worker) → `llm_call_records` (prompts, response, tokens, latency, status, `parse_ok`/`fallback_used`); `LLM_RECORD_ENABLED=false` disables

**Run:**

```bash
source .venv/bin/activate
pip install -e ".[dev]"
alembic upgrade head
uvicorn cmd.api.main:app --reload --host 0.0.0.0 --port 8000
```

API docs: http://localhost:8000/docs

### Workers (`cmd/worker`, `cmd/scheduler`)

```bash
python -m cmd.worker serve         # Job-queue service: claim → dispatch → finish (ADR 0039)
python -m cmd.worker hot-search    # Google Trends HK → PG
python -m cmd.worker signals       # CLI: print top HK signals
python -m cmd.worker questions     # Generate cached questions per company
python -m cmd.worker promote       # Promote signals → topic entities in PG
python -m cmd.worker all           # Full pipeline
python -m cmd.worker reset-signals              # Wipe signal data (destructive)
python -m cmd.worker reset-signals --reingest   # Wipe + hot-search → promote → questions
python -m cmd.worker set-platform-role --email you@x.com --level superadmin   # Grant platform level (ADR 0005)
python -m cmd.scheduler --once     # Enqueue one scheduler cycle
```

Set `OPENAI_API_KEY` (and optional `LLM_API_BASE`) in `.env` for LLM paths; without keys, session/question code uses heuristic/template fallbacks.

### Database (dev)

| Table | Purpose |
|-------|---------|
| `users` | Accounts |
| `entities` | Companies (and future entity types) |
| `organization_members` | User ↔ company RBAC |
| `refresh_tokens` | Hashed refresh token families |
| `raw_news_events` | Ingested HK signals (Google Trends HK + RSS news; Meta API later in Phase 3) |
| `edges` | Graph links (signal → topic entities) |
| `recommended_questions` | 13h cached landing question JSON |
| `question_runs` | Worker graph run status (ADR 0018) |
| `question_node_steps` | Per-node I/O for question runs |
| `jobs` | Postgres job queue: `kind` + `dedupe_key` + lease fields ([ADR 0039](./adr/0039-postgres-job-queue.md)) |
| `sessions` | Chat session (mode, user_id, company_id, title, pinned, state JSONB) |
| `session_messages` | Chat log (user always; assistant for chat / ack / LLM errors — not every Agent node) |
| `preview_drafts` | Revision chain + approval_token + `media_ids` |
| `preview_images` | Append-only image versions (object key or external/`placeholder://` in `url` + plan) ([ADR 0008](./adr/0008-preview-images-append-only.md), [ADR 0024](./adr/0024-media-storage-local-and-s3.md)) |
| `storage_configs` | Active media backend + S3 credentials (Fernet secret) ([ADR 0025](./adr/0025-db-storage-config-and-portal-migration.md)) |
| `storage_migrations` | Local→S3 migrate state machine + lease |
| `instance_settings` | Singleton deployment settings: setup marker, `web_base_url`, email/SMTP (Fernet secret) ([ADR 0026](./adr/0026-onprem-first-run-setup.md)) |
| `migration_done_keys` | Per-key copy truth during a migrate |
| `tool_receipts` | Idempotent Confirm / tool receipts |
| `llm_call_records` | Per-call LLM record: correlation, prompts, response, tokens, latency, status, `parse_ok`/`fallback_used` ([ADR 0005](./adr/0005-platform-levels-and-llm-records.md)) |
| `products` | Org / user product catalog (`owner_scope`, `sku`, `search_document`, `profile` JSONB, `embedding vector(384)`) — Alembic `1f96a702125c` + `12d5c92e3f74` |
| LangGraph checkpoint tables | Owned by `AsyncPostgresSaver.setup()` (not Alembic) |

**pgvector:** Dev DB on Synology NAS runs **`pgvector/pgvector:pg18`** (PostgreSQL **18.4**). PG 18+ Docker images mount data at **`/var/lib/postgresql`** (not `/var/lib/postgresql/data`). After restore/migrate, run `CREATE EXTENSION vector;` on `unhinted`.

### Frontend (`web/`)

| Route | Description |
|-------|-------------|
| `/login` | Email/password login (register link hidden on on-prem unless carrying an invite) |
| `/register` | Sign up + default workspace (on-prem: invite token required after setup) |
| `/setup` | On-prem first-run wizard — first user becomes SUPERADMIN ([ADR 0026](./adr/0026-onprem-first-run-setup.md)) |
| `/` | Protected **chat workspace** — split: history + chat (+ preview); paged: Record / Chat / Preview |
| `/settings` | Company settings — Voice · Products (Org \| Mine) · Members · Approvals · Models · Instagram · Storage |
| `/invite/:token` | Invite accept (public page; POST accept requires auth) |
| `/system` | Platform ops (level ≥ 6) — LLM calls / node steps / session trace / Instance settings (edit ≥ 9); `/admin` redirects here |

**UI system:** shadcn under `components/ui/` + semantic tokens in `index.css`; harness-desk values from [`docs/design/`](./design/) **applied**; layers in [`.agents/skills/web-ui-system`](../.agents/skills/web-ui-system/SKILL.md). Auth composes `ui/*` + `FormField` / `PasswordBox`; app chrome in `components/` (`AppShell`, `AuthLayout`, `IconButton`, `UserMenu`). Session shell uses content-width `split`/`paged` (`session-layout.ts`); split chat|preview is resizable. Lint/format: Biome (`web/biome.json`; `pnpm run lint`).

**UX features:**

- **Header:** Logo + brand name (top-left); user menu (top-right) with language, theme switch, logout — dropdown on desktop, dialog on mobile
- **i18n:** `react-i18next`, locales `zh-HK` (default) / `zh-TW` / `zh-CN` / `en`; UI `zh-HK` follows the Traditional Chinese (Hong Kong) voice in [VOICE.md](./VOICE.md), `zh-TW`/`zh-CN` are 書面語 catalogs — UI locale is independent of draft voice ([ADR 0052](./adr/0052-ui-locales-independent-of-draft-voice.md))
- **Theme:** Light / dark manual switch (no system mode), persisted in `localStorage`
- **Form memory:** Last user email / display name / org name from `localStorage` (not fake placeholders)
- **Auth:** Access token in memory; refresh via cookie; auto-refresh on app load
- **Phase 3 (shipped):** Chat workspace at `/` — `useSession` REST-first + SSE; Streamdown + `@streamdown/cjk`; live `message.delta`; Agent Mode UI (`agent.progress` trail persisted on user-message `metadata.agent_actions`; brief / `draft.awaiting_image_ok` / `draft.awaiting_angle_pick` interrupts; snapshot `interrupted` rehydrates Generate-image CTA or angle-pick card); landing recommended-question cards; IG Preview + Confirm; Gemini-style history; **content-based shell** (`split` vs `paged` from pane min-widths, not viewport `lg`; split chat|preview leftover-relative + resizable); paged Chat primary with history icon + Preview via ready banner / **上一頁**; `llm.failed` inline error + Retry; shell fits `h-dvh` with per-pane scroll; no `useChat`
- **Session client:** `web/src/features/session/` — `api.ts` (REST), `sse.ts` (`@microsoft/fetch-event-source` with Bearer), `use-session.ts` + `session-helpers.ts` + `session-layout.ts`, `session-storage.ts` (per-company last session id), `use-recommended-questions.ts`, `components/chat-panel.tsx` + `angle-pick-card.tsx` + `session-shell.tsx` + `session-history.tsx` + `preview-panel.tsx` + `ig-preview-mock.tsx` + `recommended-questions.tsx`
- **Chat persistence:** Backend writes `session_messages` (user always; assistant for `chat` / `ack_confirm` / LLM failure / review exhausted). Agent turns often **do not** append assistant chat rows — brief/draft live in `sessions.state` + `preview_drafts`. **Agent action trail:** after each turn, `agent.progress` payloads are stored on that turn’s **user** message as `metadata.agent_actions` (`[{node, model_tier, model}, …]`) plus turn wall-clock `metadata.duration_ms`; `GET …/messages` returns `metadata` so refresh rebuilds the trail. In-flight header is `幫緊你幫緊你` / `Working` (static; chevron clickable). After the turn, header is `做咗x秒` / `Worked for`. Chat bubbles themselves have no worked-for row. **Interrupt hydrate:** `sessions.state.awaiting_image_ok` restores the Generate-image card; `awaiting_angle_pick` restores the angle-pick card. `GET /sessions/{id}/messages` returns `recommended_image_format` at **either** park (from `state.image_format`) so a reload shows the locked format for that version (ADR 0036). SSE `session.snapshot.interrupted` is parked at `executor_image_gen` or `angle_gate`, not any in-flight graph `next`. **Hydrate:** `GET /sessions/{id}/messages` + remembered session id in `localStorage`. **History:** split mode left sidebar lists `GET /sessions?company_id=` (pinned group + date groups + search); paged mode opens the same list as a full-page Record view; `PATCH` rename/pin, `DELETE` removes session (+ cascades).

**Run:**

```bash
cd web && pnpm install && pnpm run dev
```

App: https://unhinted.localhost:5173/login (Vite TLS when `web/certs/` pems exist; proxies `/api` → `:8000`; SPA owns `/`, `/login`, `/system`, …)

---

## Repository Layout (actual)

```
unhinted-marketing/
├── cmd/
│   ├── api/              # FastAPI app; public routes under /api (auth, signals, sessions, admin)
│   ├── worker/           # hot-search, questions, promote, signals CLI
│   └── scheduler/        # Periodic ingest + question generation
├── internal/
│   ├── auth/             # JWT, passwords, refresh tokens, org access
│   ├── llm/              # LiteLLM BYOK router
│   ├── memory/           # SQLAlchemy models + repos + persona seed
│   ├── perception/       # hot_search, question_generator, news_promoter
│   ├── session/          # LangGraph graph, nodes, Postgres checkpointer, SSE bus
│   └── config.py
├── schemas/              # Pydantic (auth, perception, session, contracts, tools)
├── scripts/              # export_contracts → docs/openapi.json + docs/contracts/; typescript_gen → FE TS mirrors
├── migrations/           # Alembic (auth → signals → sessions)
├── tests/                # pytest: unit (no DB) + api (TEST_DATABASE_URL)
├── web/                  # React frontend (Phase 3 chat / agent / preview / history UI)
├── .agents/skills/       # execution conventions — portable SKILL.md packs
├── AGENTS.md             # Portable coding-agent SSOT (not editor-specific rules)
└── docs/
    ├── ROADMAP.md
    ├── GETTING_STARTED.md
    ├── TESTING.md            # path-tiered coverage gates
    ├── STATUS.md             # this file
    ├── adr/                  # Architecture Decision Records
    ├── contracts/            # JSON Schema mirrors (generated)
    └── openapi.json          # FastAPI OpenAPI (generated)
```

**Tests:** `tests/unit` (no DB) · `tests/api` (requires `TEST_DATABASE_URL`) · `cd web && pnpm test` (Vitest Tier 1/2) · `python -m scripts.eval_agent` (on-demand live LLM). Policy: [TESTING.md](./TESTING.md).

---

## Environment

| Variable | Purpose |
|----------|---------|
| `TEST_DATABASE_URL` | Isolated Postgres for `pytest tests/api` (skipped if unset) |
| `DATABASE_URL` | Async PG URL → dev DB `192.168.5.20:5434/unhinted` |
| `APP_ENV` | `development` (default) or `production` — production refuses weak JWT and a missing/invalid `BYOK_ENCRYPTION_KEY` |
| `DEPLOYMENT_MODE` | `onprem` (default) or `cloud` — read once at process start ([ADR 0023](./adr/0023-deployment-mode-flag.md)). First behavior branch: media store ([ADR 0024](./adr/0024-media-storage-local-and-s3.md)) |
| `ALLOW_INSECURE_JWT` | Escape hatch for local/tests only (`true` skips JWT secret check) |
| `JWT_SECRET` | Sign access/refresh tokens — **≥32 chars + unique** (prod rejects the published `.env.example` default) |
| `BYOK_ENCRYPTION_KEY` | Fernet KEK for org provider keys **and** Instagram tokens at rest ([ADR 0020](./adr/0020-org-byok-keys-models-routing.md), [ADR 0022](./adr/0022-real-publish-instagram.md)). Required in production; generate with `Fernet.generate_key()` |
| `AUTH_RATE_LIMIT_ENABLED` | Rate-limit `/api/auth/register|login|refresh` (default true) |
| `AUTH_RATE_LIMIT_MAX` | Max requests per client IP per window (default 30) |
| `AUTH_RATE_LIMIT_WINDOW_SECONDS` | Sliding window length (default 60) |
| `REDIS_URL` | Shared-state backend ([ADR 0065](./adr/0065-shared-state-backends.md)): unset = in-process memory (on-prem default); set = Redis for rate-limit windows + TTL caches across replicas. Non-authoritative state only |
| `CORS_ORIGINS` | Default `https://unhinted.localhost:5173` |
| `WEB_BASE_URL` | Invite links + Instagram Login callback (`{WEB_BASE_URL}/api/social/oauth/callback`) + OAuth return origin + Instagram Confirm image fetch. Seeds `instance_settings` on first boot — afterwards the DB row wins, edit via Platform → Instance ([ADR 0026](./adr/0026-onprem-first-run-setup.md)) (default `https://unhinted.localhost:5173`). Local preview `<img>` does **not** use this prefix ([ADR 0024](./adr/0024-media-storage-local-and-s3.md)) |
| `OPENAI_API_KEY` | LLM for questions + session nodes + `python -m scripts.eval_agent` |
| `LLM_API_BASE` | Optional OpenAI-compatible proxy base URL (OpenRouter, DeepSeek, Azure, …). When set, model ids go through the OpenAI-compatible client (`openai/` prefix); OpenRouter `org/model` slugs are kept intact |
| `ANTHROPIC_API_KEY` | Optional alternate provider |
| `GEMINI_API_KEY` | Optional native Gemini / Imagen, AI Studio ([ADR 0021](./adr/0021-org-byok-native-gemini.md)) |
| `VERTEX_AI_API_KEY` | Optional Vertex Express API key — not OAuth ([ADR 0021](./adr/0021-org-byok-native-gemini.md)) |
| `GOOGLE_API_KEY` | Optional Vertex Express key when `GOOGLE_GENAI_USE_VERTEXAI=true` (SDK pair; never treated as AI Studio). Do not set the flag in-process |
| `GOOGLE_GENAI_USE_VERTEXAI` | Read-only: `true` routes env `GOOGLE_API_KEY` as Express. `GEMINI_API_KEY` alone is not Express |
| `LLM_CHEAP_MODEL` / `LLM_MEDIUM_MODEL` / `LLM_STRONG_MODEL` | Provider model ids (e.g. `gpt-4o-mini`, `deepseek/deepseek-v4-flash-0731`) |
| `LLM_IMAGE_MODEL` | Image-capable catalog id (e.g. `dall-e-3`, `bytedance-seed/seedream-4.5`). Unset with credentials → error on gen; `placeholder` = mock URL |
| `MEDIA_ROOT` | On-prem local media directory (default `data/media`). Unused when the active config backend is S3 |
| `S3_BUCKET` / `S3_ENDPOINT_URL` | Seed-only for the first `storage_configs` row ([ADR 0025](./adr/0025-db-storage-config-and-portal-migration.md)). After that, portal config wins. On-prem default is local disk with no S3 row |
| `S3_ACCESS_KEY` / `S3_SECRET_KEY` | Seed-only; stored Fernet-encrypted on the config row. Both set or both omitted (instance role) |
| `S3_PUBLIC_BASE_URL` | Seed-only public/CDN base. Empty → `{endpoint}/{bucket}` (path-style) or AWS virtual-host. Instagram publish needs a Meta-reachable HTTPS URL |
| `PUBLISH_ADAPTER` | Confirm adapter: `stub` or `instagram` ([ADR 0022](./adr/0022-real-publish-instagram.md)). Process default `stub` (dev/CI). On-prem compose defaults to `instagram`; set `stub` in that `.env` to opt out |
| `META_GRAPH_API_VERSION` | Instagram Graph version pin (default `v22.0`) |
| `META_APP_ID` / `META_APP_SECRET` | Seed-only (ADR 0032): Instagram App ID / Secret stored Fernet-encrypted on `instance_settings`; afterwards Platform → Instance wins. Whitelist `{WEB_BASE_URL}/api/social/oauth/callback` as the Valid OAuth Redirect URI |
| `META_OAUTH_SUCCESS_URL` | Optional post-connect SPA URL (defaults to `WEB_BASE_URL` + `/settings?tab=instagram`) |
| `OAUTH_RELAY_URL` | Optional Meta OAuth relay base (ADR 0032 §3): defaults to the hosted `HOSTED_OAUTH_RELAY_URL`; set only for a self-hosted/dev relay. Authoritative on every boot — `meta_oauth_relay_url` is read-only in Platform → Instance |
| `OAUTH_RELAY_SECRET` | Optional relay shared-secret seed (ADR 0034): the secret the relay issues at REGISTRY registration. Seeds `instance_settings` Fernet-encrypted only while unset; afterwards the portal value wins. Dev/UAT convenience — production pastes via Platform → Instance |
| `META_OAUTH_INSTANCE_ID` | Optional pin for the relay REGISTRY slug (`meta_oauth_instance_id`); auto-generated on seed otherwise. Dev/UAT only — production installs let it generate |
| `LLM_TIMEOUT_SECONDS` | LiteLLM call timeout (default 45) |
| `LLM_RECORD_ENABLED` | Persist every LLM call to `llm_call_records` (default true; [ADR 0005](./adr/0005-platform-levels-and-llm-records.md)) |
| `QUESTION_CACHE_TTL_HOURS` | Recommended questions cache (default 12) |

**Company profile (JSONB on `entities`):** optional `roast_level` `0`–`3` (default `1`) — see [VOICE.md](./VOICE.md).

See `.env.example`. Local `.env` is gitignored.

---

## Known Gaps / Next Steps

### High-priority risks

| ID | Risk | Status |
|----|------|--------|
| **H1** | Auth rate limit + known-default / weak `JWT_SECRET` | ✅ **Mitigated on this branch** — in-memory limit on register/login/refresh; `APP_ENV=production` refuses insecure JWT |
| **H2** | Interrupt resume ignores user intent (`ainvoke(None)`) | ✅ **Mitigated** — [ADR 0004](./adr/0004-stop-discard-and-image-resume.md) + [ADR 0016](./adr/0016-queue-send-while-turn-in-flight.md) + [ADR 0028](./adr/0028-angle-pick-before-draft.md): Stop discards parked turns; FE queue while in-flight and at either park; image resume `POST /resume-image` only; angle pick via `POST /choose-angle` or typed `/messages`; `/messages` 409 while busy or image-parked; chat/JSON completions stream + `aclose` on cancel (best-effort upstream abort) |
| **H3** | `use-session.ts` correctness concentrated & untested | ✅ **Mitigated** — pure helpers in `session-helpers.ts` (+ Tier 1 cov gate); `use-session.test.ts` covers restore / send / queue-while-in-flight / optimistic `route_intent` / confirm / SSE merge / SSE reconnect + resync / switch isolation + composer draft save/restore |
| **I1** | Confirm idempotency key global (cross-user receipt leak) | ✅ **Mitigated** — foreign key → 409; same session/user only replays |
| **H4** | CIMD client-metadata fetch can DNS-rebind — `_host_is_public` resolves once at validation, httpx re-resolves on connect | ⏸ **Held** — SSRF guard (https-only, no private ranges, redirects refused, size/time caps) ships in [ADR 0051](./adr/0051-remote-mcp-server.md) `internal/mcp/clients.py`; a hostile DNS answer could still change between check and fetch. Fix = pin the resolved peer IP for the request |

### Other gaps

1. **Phase 3 UI:** Core chat → agent action records (DB-backed on user-message metadata) → preview → confirm stub + history (desktop sidebar / mobile Record–Chat–Preview push pages) shipped. Agent path still rarely writes assistant chat bubbles (brief/preview are side-channel UI). Interrupt Generate-image + angle-pick CTAs rehydrate from graph/SSE after fail or refresh.
2. **Phase 2 soft / held:** Image gen via `LLM_IMAGE_MODEL` (bytes always persist to the media store; [ADR 0024](./adr/0024-media-storage-local-and-s3.md)); formal curl exit-criteria script still later.
3. **Phase 3 later:** Meta Graph API ingest, BYOK settings page; FB/Threads preview skins. LLM call **records** + admin Trace viewer landed ([ADR 0005](./adr/0005-platform-levels-and-llm-records.md), [ADR 0007](./adr/0007-admin-trace-viewer.md)) — ops guide: [PROMPT_TUNING.md](./PROMPT_TUNING.md). Next: retention/purge policy. `/api` prefix shipped ([ADR 0006](./adr/0006-api-path-prefix-and-spa-proxy.md)).
4. **Knowledge:** Settings through **K6 Approvals** shipped ([docs/knowledge/](./knowledge/), [ADR 0011](./adr/0011-knowledge-commit-without-llm.md)). Chat scratch still not org KB.
5. **Hardening:** ~~Auth rate limits + JWT secret guard~~ + ~~confirm idempotency user/session scope~~; ~~basic API tests~~ + ~~frontend Vitest Tier 1/2~~ + ~~CI~~ ([TESTING.md](./TESTING.md), [`.github/workflows/ci.yml`](../.github/workflows/ci.yml)); ~~contracts SSOT~~ ([AGENTS.md](../AGENTS.md), [adr/](./adr/), [contracts/](./contracts/)); ~~mock-LLM graph node tests + CI Tier 1b~~; ~~interrupt Stop / resume-image ([ADR 0004](./adr/0004-stop-discard-and-image-resume.md))~~; ~~persist LLM call records ([ADR 0005](./adr/0005-platform-levels-and-llm-records.md))~~; ~~`/api` path prefix ([ADR 0006](./adr/0006-api-path-prefix-and-spa-proxy.md))~~; ~~on-demand live eval CLI (`python -m scripts.eval_agent`)~~; ~~single-process concurrency guards: confirm claims `idempotency_key` before the external publish, draft/media mutations + `DELETE /sessions` refuse while a turn is in flight (delete: 409; mutations: 400), session-row `FOR UPDATE` serializes draft revisions, REST turns run detached so client disconnect no longer discards the turn, auth rate limiter honors `X-Forwarded-For` and evicts dead keys, turns + image ops hold zero DB connections across LLM/image/S3 waits ([ADR 0066](./adr/0066-short-lived-db-transactions.md))~~; ~~multi-worker turn registry + MCP pending turns + question-run semaphore~~ ([ADR 0067](./adr/0067-multi-replica-coordination.md) — Postgres `session_leases` carry turn/MCP ownership and `jobs` carries the global question-run cap; rate limits + TTL caches via [ADR 0065](./adr/0065-shared-state-backends.md) and SSE fan-out now share over `REDIS_URL`); media private/signed URLs; re-check org membership on session access after revoke; enable branch protection requiring CI checks.

---

## Definition of Done (MVP) — checklist

From ROADMAP; current completion:

1. HK hot search ingests automatically — ✅ (worker + scheduler)  
2. Landing shows ≥5 recommended questions (~12h cache) — ✅ API; ✅ UI (Phase 3 empty-state cards)  
3. User can register, login, access protected dashboard — ✅  
4. Chat → can/cannot recommendation → preview — ✅ API; ✅ chat/brief/preview UI  
5. Unlimited preview revisions + reviewer gate — ✅ API (AI revise); ✅ UI + manual `POST /draft`  
6. Confirm posts via platform API + receipt — ✅ Instagram adapter + org `social_accounts` + receipts + `/settings?tab=instagram` shipped ([ADR 0022](./adr/0022-real-publish-instagram.md)); real publish needs a connected IG account  
7. Claims traceable to `source_signal_ids` — ✅ session grounding in graph; ✅ Sources block on preview ([ADR 0038](./adr/0038-preview-source-signals.md))  

---

## References

- [ROADMAP.md](./ROADMAP.md) — full architecture & phase plan
- [GETTING_STARTED.md](./GETTING_STARTED.md) — local setup & run commands
- [TESTING.md](./TESTING.md) — test tiers & path coverage gates
- [README.md](../README.md) — project intro
