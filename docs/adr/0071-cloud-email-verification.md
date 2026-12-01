# ADR 0071 - Cloud email verification

- **Status:** Accepted
- **Date:** 2026-12-01
- **Amends:** [ADR 0026](./0026-onprem-first-run-setup.md) (cloud self-serve registration no longer receives a session immediately)
- **Follows:** [ADR 0070](./0070-invite-preview-masks-email.md) (mailbox verification closes the registration half of the leaked-invite chain)

## Context

Cloud self-serve registration accepted any email address and immediately issued access and refresh tokens. An attacker could register an address they did not control, then combine that account with a guessed or leaked invite. ADR 0070 removed the raw email from the invite preview, but registration still did not prove mailbox ownership.

Cloud deployment and production mail provisioning are not imminent. This decision covers the complete local and testable product path, not deployment configuration.

## Decision

`users.email_verified_at` is the only source of truth for whether the verification requirement has been satisfied. `NULL` means the user cannot hold a session. Existing users are grandfathered by backfilling `email_verified_at` from `created_at`.

Trusted provisioning paths stamp `email_verified_at` when they create a user. This includes first-run setup, invite-gated on-prem registration, and the shared `register_user` service used by tests. The stamp means the verification requirement is satisfied through a trusted channel. It does not claim cryptographic proof of mailbox control for those paths.

Cloud open registration changes shape:

1. `POST /api/auth/register` creates or reuses an unverified user and returns `202 {"status":"pending_verification","email":"..."}`. It does not issue tokens or set a refresh cookie.
2. A verified duplicate email still returns 409. An unverified duplicate registration is idempotent. It updates the password hash and display name, supersedes the older challenge subject to a 60-second resend cooldown, and returns the same 202 response.
3. Verification mail is sent in a FastAPI background task. Delivery failures are logged and never turn registration into a 500.
4. If registration carries an invite token, the server builds the verification URL with `next=/invite/{invite_token}`. Clients cannot supply an arbitrary `next`.

Verification challenges live in `email_verification_tokens`. The raw token is `secrets.token_urlsafe(48)`, appears only in the email link, and only its SHA-256 hash is stored. A challenge expires after 24 hours and has `consumed_at` and `revoked_at` lifecycle fields. A partial unique index permits at most one open row per user. Issuing a challenge locks the user row, revokes every open older row, including expired rows, and inserts the replacement in the same transaction.

A pure lifecycle classifier returns exactly one verdict: `consumable`, `already_verified`, `expired`, or `invalid`. Missing rows, inactive users, consumed rows, and superseded rows are invalid. A verified user is `already_verified` before row state is considered, so replay stays friendly.

`POST /api/auth/verify-email` locks the token row. On first success it consumes the token, stamps the user, inserts the refresh-token row, and commits those writes in one transaction. The response is `200 TokenResponse` with the refresh cookie, matching registration's previous auto-login behavior. A replay or otherwise already-verified user returns `200 {"status":"already_verified"}` with no tokens. An expired token returns 400 `verification_token_expired`. Invalid, consumed, superseded, missing, and inactive-user tokens return 400 `verification_token_invalid`.

`POST /api/auth/verify-email/resend` accepts exactly one of `email` or `token`. It always returns 200 `{"message":"ok"}`. Unknown, verified, inactive, and cooldown-suppressed cases send nothing and look identical. Resend by token exists so the expired-link page can request a replacement without asking the user to type the address again.

`login_user` and `refresh_session` reject any user whose `email_verified_at` is NULL with 403 `email_verification_required`. This rule has no deployment-mode branch. On-prem users pass because trusted paths and the migration stamp them.

SMTP delivery moves into a shared notification module used by invite and verification mail. `smtp` sends mail. `console` logs the verification link. `link` degrades to the same logging behavior because verification has no human courier or copy-link UI. The configured `email_from` remains the sender identity when SMTP is provisioned.

## Limits

- An attacker can still squat an unverified email row and cause mail to be sent to the owner. The attacker cannot turn that row into a session without mailbox access. Once the owner verifies the address, later registrations hit the verified-duplicate 409 path.
- There is no password-reset flow in this slice. The unverified re-register credential upsert prevents a typoed password from permanently blocking the pending account.
- There is no stale unverified-account sweep and no verification-token garbage collection.
- There is no HTML mail, production sender provisioning, cloud deployment work, or GUEST enforcement middleware.
- Replacement resend links do not reconstruct `next=/invite/...`. The frontend's same-browser sessionStorage fallback is the mitigation in this slice; a cross-device resend verification lands on `/`.
- The resend response is uniform across account states. The deployment-wide auth rate limiter can still reject abuse with 429 before the handler.
- `UserResponse` does not expose `email_verified`. A caller who can hold a session has already satisfied the requirement.

## Consequences

- On-prem registration keeps its existing 201 `TokenResponse` contract and refresh cookie.
- Cloud registration has a precise 202 contract in OpenAPI. The frontend treats registration as a union outcome instead of assuming that every registration creates a session.
- Older verification links die when a newer challenge is issued. This is deliberate supersede-on-resend behavior.
- Verify-click auto-login makes the link a bearer capability until first use. Replays stop being login capabilities because they return no tokens.
