# MCP authorization boundary draft

Status: core Runtime MCP resource-server and native exposure primitives are
implemented in source on this branch; **Gate 0 live provider/client
interoperability (Cloudflare Access + ChatGPT Developer Mode + Codex CLI) and
native Windows verification remain OPEN and unverified**.

## Authorization boundary

Action Server Runtime acts as an MCP protected resource, not an authorization
server. External authorization servers own user authentication, consent, and
token issuance; Runtime does not add a client/token datastore as a shortcut.
Action-provider OAuth remains isolated under the local `/oauth2/*` flow and
supplies credentials for outbound Actions rather than authenticating MCP
callers. OpenAPI `server_url` and Runtime `base_url` are never treated as an
authorization issuer, and opaque bearer strings are never accepted without a
configured verifier.

## Implemented in production Runtime source

The following authorization and isolation primitives are implemented in source:

- **Dedicated loopback `ExposureView` listener** (`_exposure_runtime.py` +
  `mcp/_exposure.py`): when started with `--expose --expose-profile <name>`,
  Runtime mounts an isolated loopback ASGI3 listener serving only `/mcp` (plus
  RFC 9728 metadata in `oauth-resource-server` mode). Local Runtime UI,
  `/config`, `/api/*`, `/artifacts`, `/oauth2/*`, `/docs`, `/openapi.json`,
  WebSockets, and native Canvas/Task/Work-Item/Decision methods are excluded.
- **Production JWKS transport and token verifiers** (`_exposure_assertion.py`):
  `make_https_jwks_fetcher` uses the production `httpx2` dependency with
  bounded, redirect-free HTTPS fetches. `AccessAssertionVerifier` verifies
  Cloudflare Access assertions (`Cf-Access-Jwt-Assertion`) against pinned
  issuer, audience, and JWKS with bounded refresh and rotation handling.
  `OAuthBearerVerifier` verifies JWT bearer tokens (`RS256`/`PS256`/`ES256`),
  bound issuer/audience/resource and required scopes, skipping unsupported
  well-formed public JWKs while rejecting any JWK containing private key
  parameters.
- **First-person `AccessEnrollment`** (`mcp/_exposure.py`, `_exposure_cli.py`,
  `_exposure_runtime.py`): operator-opened, time-bounded enrollment supporting
  `open`, `approve`, `revoke`, `reset`, and `seed_subject`, binding a verified
  issuer/subject locally without persisting raw OAuth tokens or assertion
  bytes.
- **RFC 9728 protected-resource metadata and challenges** (`mcp/_exposure.py`,
  `_exposure_runtime.py`): `/.well-known/oauth-protected-resource` and
  `/.well-known/oauth-protected-resource/mcp` plus `401 WWW-Authenticate`
  challenges are served in `oauth-resource-server` mode and **strictly omitted
  in `cloudflare-access` mode**, where Cloudflare Access owns edge discovery
  and challenge behavior.
- **Dedicated per-profile `StaticBearer` and local `/mcp` API-key checks**:
  `StaticBearer` (`mcp/_exposure.py`) validates a dedicated high-entropy
  profile secret (`bearer_secret_ref` in `_exposure_store.py`) in constant
  time, separate from both the local Runtime installation key and tunnel
  connector tokens. Local `/mcp` API-key verification (`_api_action_routes.py`)
  uses constant-time `hmac.compare_digest`.
- **Cloudflare REST API v4 adapter** (`_exposure_cloudflare.py`): production
  `httpx2` client with bounded pagination (`_request_paginated`), ownership
  verification, adopted-tunnel preservation (`config_src=cloudflare`,
  `external_connector=True` default, `exposure-tunnel-<id>` mutex), and
  fail-closed teardown/reconciliation.

## Locked SDK and CIMD boundary (`mcp==2.0.0`)

Action Server locks MCP Python SDK `2.0.0`. Its server-side `AuthSettings`
requires an HTTPS `issuer_url` (except localhost/loopback IPs) without query
strings or fragments. Its server authorization metadata builder emits
authorization-server metadata but does **not** advertise
`client_id_metadata_document_supported`; CIMD URL validation and metadata
selection helpers live only on the SDK client side.

These SDK facts remain checked by `test_pinned_mcp_auth_sdk_contract.py`,
which is an SDK contract probe only. Runtime does **not** falsely claim
server-side CIMD support; whether an external authorization server supports
CIMD, validates metadata documents, and delegates client identity checks
belongs to that external authorization server.

## Gate 0 live verification checklist (OPEN)

Offline unit, loopback ASGI, and real-subprocess tests exercise Runtime
verifiers, listener isolation, store permissions, and Cloudflare API adapter
behavior locally. They do **not** certify a live Cloudflare account, live
Managed OAuth edge, or live third-party MCP hosts.

Before claiming live managed-OAuth or ChatGPT/Codex interoperability, execute
an owner-authorized Gate 0 verification against a real Cloudflare account and
real clients, recording entitlement, registration, callbacks, versions, and
cleanup for each item:

1. **RFC 9207 `iss` behavior on Cloudflare Access**: verify whether Cloudflare
   Access Managed OAuth emits consistent authorization-server issuer metadata
   and RFC 9207 `iss` parameters accepted by ChatGPT and Codex.
2. **Live Managed OAuth `Cf-Access-Jwt-Assertion` human claim shape**: observe
   the exact signed claims (issuer, audience, `sub`, `email`, expiry) emitted
   on live human login and confirm compatibility with `AccessAssertionVerifier`
   and `AccessEnrollment`.
3. **Live `PUT /cfd_tunnel/{id}/configurations` catch-all acceptance**: confirm
   the live Cloudflare API accepts the hostname ingress rule paired with the
   terminal HTTP 404 catch-all rule (without a hostname) on both dedicated and
   adopted tunnels.
4. **ChatGPT shared-egress WAF / `Origin` / `GET /mcp` 405 behavior**: confirm
   Cloudflare WAF/Access rules, `Origin` handling, and Streamable HTTP `GET`
   responses work end-to-end with ChatGPT Developer Mode shared egress.
5. **Live dogfood coexistence and full lifecycle**: demonstrate ChatGPT
   Developer Mode and Codex CLI login, a harmless tool call, token refresh,
   unauthorized denial, scoped revocation, safe coexistence with unrelated
   ingress rules on an adopted tunnel, and clean teardown/reconciliation.
6. **Platform parity**: run native Windows verification separately from Linux
   offline/subprocess gates.

If any Gate 0 requirement fails on Cloudflare Access Managed OAuth, compare an
external OAuth issuer + `oauth-resource-server` mode against any alternative
before relaxing Runtime trust invariants.
