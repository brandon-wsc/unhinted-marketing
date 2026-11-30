# ADR 0069 — Kick listener shared-secret token

- **Status:** Accepted
- **Date:** 2026-11-30
- **Supersedes:** —
- **Amends:** [ADR 0058](./0058-service-wake-hints.md) §5 (takes the deferred "optional shared token" decision — the token is now mandatory)
- **Related:** [ADR 0034](./0034-relay-per-install-shared-secret.md) (per-install shared-secret precedent), [ADR 0067](./0067-multi-replica-coordination.md)

## Context

ADR 0058 §5 locked the `/kick` listener as a bare wake signal — no body, no
params, no job ids — behind internal-only ingress, and explicitly deferred a
shared token: "an optional shared token (ADR 0034 precedent) is available if
the boundary ever thins". The endpoint contract itself is unchanged here; a
header is neither body nor param.

The boundary is thinner than the original framing in one specific way: the
kick is the actuator that keeps a scale-to-zero worker awake. Azure ACA
(`external: false` ingress) and compose (no published port) keep the port
off the internet, but anything inside the internal network — a compromised
sidecar, or an SSRF path through the app's own outbound fetches — can POST
`/kick` in a loop. Kick-triggered claims are already rate-limited, so the
query cost is bounded; the real cost is that the worker never scales back
to zero, which is a direct compute bill.

## Decision

Every `POST /kick` must carry header `x-kick-token` matching the
deployment's kick token. A missing or wrong token returns **404** — the same
response as any non-kick path — so the listener never acknowledges the
endpoint exists to an unauthenticated caller.

The token is **derived, not configured**:

```text
kick_token = HMAC-SHA256(key=JWT_SECRET, message="unhinted-kick-v1") hex
```

Derivation over a dedicated `KICK_TOKEN` env var, because:

- `JWT_SECRET` already reaches every service that sends or receives kicks
  (api, worker, scheduler) in every deployment path — compose `AUTO_SECRETS`
  writes it once to the shared `appdata` volume, ACA injects it as a shared
  secret. A separate env var would need new wiring in bicep, compose, and
  the entrypoint, with a fail-open-or-break ambiguity when unset.
- HMAC domain separation (`unhinted-kick-v1` label) makes the derived value
  independent of any JWT — a leaked kick token does not mint sessions, and a
  JWT never validates as a kick token.
- Rotation rides on `JWT_SECRET` rotation, which is already a coordinated
  restart of all services, so the derived token never skews within a
  deployment. All services deploy from one image in lockstep, so sender and
  receiver never disagree across versions either.

Verification is `hmac.compare_digest` in the ASGI app; the token is computed
per request (negligible cost at kick rates) so nothing is cached at startup.

The listener's contract is otherwise unchanged: `POST /kick` only, no body,
no params, no job ids — the token proves network membership, it does not
turn the endpoint into a control plane.

## Consequences

- Local dev and tests need no new configuration — `settings.jwt_secret` has
  a development default, and both sides derive the same value.
- A prod deployment running the insecure default secret gains nothing, but
  that deployment is already fully compromised through JWT forgery; the kick
  token adds no marginal exposure.
- SSRF guards on outbound fetches (CIMD, image fetch) remain the primary
  control for the SSRF path; the token is the second line for any fetch
  path that misses an internal-range check.
