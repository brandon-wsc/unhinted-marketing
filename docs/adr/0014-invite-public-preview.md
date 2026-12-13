# ADR 0014 — Public invite preview (company name + masked email)

- **Date:** 2026-08-15

## Context

ADR 0010 binds accept to the invited email (mismatch → 403) and has no anonymous accept. The SPA therefore told people to register or log in with that email, but **did not pre-fill it** — there was no public preview API, by design (token in the URL was treated as opaque).

The invitee needs to recognise which company invited them and which mailbox the invite targets, without re-typing the address. A public preview of the company name and a masked email gives them that. The token stays the capability secret (single-use, 7-day, hash-stored); the full address never appears in a forwarded link ([ADR 0070](./0070-invite-preview-masks-email.md)).

## Decision

`GET /api/invites/{token}` is **public** (no auth). For a **pending** invite (not expired, revoked, or accepted) it returns:

```text
{ email, company_name }
```

The email is **masked**: first character of the local part, then `***`, then the full domain (`j***@acme.com.hk`). The field keeps the name `email` ([ADR 0070](./0070-invite-preview-masks-email.md)).

It does **not** return `role`, `company_id`, inviter identity, or the raw token. Invalid / expired / revoked / used tokens → **400** with the same generic detail as accept (`Invalid or expired invite`) — no extra enumeration.

Accept rules are unchanged: still email-bound (403), still auth-required `POST …/accept`. Preview exists so the invite-accept page can show which address the invite is bound to; login and register do not prefill or lock it. The register "company name" field is still omitted when `?next=/invite/:token` (bootstrap org is created server-side and replaced on accept per [ADR 0013](./0013-invite-accept-replaces-bootstrap-org.md)).

Token in the URL remains the secret; preview does not weaken hash-at-rest.

## Consequences

- Schema: `OrgInvitePreviewResponse` in `schemas/company.py`; OpenAPI refresh via `python -m scripts.export_contracts`.
- UI spec: [knowledge/UI.md](../knowledge/UI.md) (logged-out invite-accept page). This payload is the only public company-name preview.
- Tests: API coverage for 200 (no auth), 400 (unknown / expired / revoked / used); the raw email never appears in the response body.
- Later: do not grow this payload (no roster, no role) without a new ADR.
