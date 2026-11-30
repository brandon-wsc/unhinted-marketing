# ADR 0070 — Invite preview masks the bound email

- **Status:** Accepted
- **Date:** 2026-12-01
- **Amends:** [ADR 0014](./0014-invite-public-preview.md) (preview payload: masked email replaces the raw bound email; login/register no longer prefill or lock it)

## Context

[ADR 0014](./0014-invite-public-preview.md) made `GET /api/invites/{token}` return the full bound email so the SPA could prefill and lock it on login/register. Its reasoning was that the token is already the capability secret, so hiding the email "does not add meaningful protection".

That reasoning missed the exploit chain, because registration never verifies mailbox ownership:

1. An invite link leaks. Invites get forwarded, pasted into chat, or copied into the wrong thread. This is routine, not exotic.
2. The attacker reads the bound email from the public preview. This is the only secret the chain is missing.
3. The attacker registers a new account under the victim's email. On-prem this requires the invite token, which the leaked link already carries. In cloud mode registration is open. Either way nothing checks that the registrant controls the mailbox.
4. The attacker accepts the invite. The email matches because they registered with it. They are now a member of the victim's org.

The email is the only piece of knowledge the attacker lacks, and the preview hands it over at zero cost.

## Decision

The preview keeps the `email` field but returns it **masked**: first character of the local part, then `***`, then the full domain (`j***@acme.com.hk`). The domain is not masked. It typically repeats what `company_name` already reveals, and the invitee needs it to recognise which of their addresses the invite went to.

What changes downstream:

- Login and register no longer prefill or lock the email field. The invitee types their own address, which they know. The register "company name" field is still hidden in the invite flow, because that flow joins an existing org.
- The invite-accept page drops its client-side email-match pre-check. The authenticated accept already refuses a mismatch with 403, and that path renders the same mismatch screen one click later. Deleting the check beats adding a server-side match oracle.
- Accept rules are unchanged: still email-bound, still authenticated.

The masked value is syntactically valid under `EmailStr` (`*` is valid atext), so the wire type does not change and no client type regenerates differently. The schema field keeps the name `email`; this ADR records the semantic change.

## Limits

Masking does not fully close the chain. A determined attacker who knows the victim works at a small company can guess `firstname@company.com` patterns, and each guess costs only a rate-limited registration attempt. What masking does defeat is the common case: an opportunistic finder who has the link but no idea which mailbox it was sent to, especially personal mailboxes where the local part is unguessable.

The full fix is mailbox verification at registration, which is a product feature of its own and explicitly out of scope here.

## Consequences

- Schema: `OrgInvitePreviewResponse` in `schemas/company.py` unchanged in shape; the masking lives in `mask_invite_email` in `internal/auth/invites.py`.
- Tests: API preview asserts the masked form and that the raw email appears nowhere in the response body; unit tests cover the mask. Web tests no longer pin prefill/lock behavior.
- Web: `login.tsx` / `register.tsx` type-their-own-email; `invite-accept.tsx` relies on the 403 mismatch path.
- A leaked link is no longer sufficient on its own for the opportunistic case. Targeted guessing against corporate addresses remains possible until mailbox verification exists.
