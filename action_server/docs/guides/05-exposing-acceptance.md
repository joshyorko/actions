# Native secure MCP exposure acceptance matrix

This matrix maps the native exposure scope in [#383](https://github.com/joshyorko/actions/issues/383) and [#400](https://github.com/joshyorko/actions/issues/400) to current source and reproducible local test commands; [#401](https://github.com/joshyorko/actions/pull/401) is the implementation under review. Source and test definitions are not evidence that a test passed. Local commands do not qualify hosted CI, installed native artifacts, provider accounts, or client interoperability.

## Reproduction commands

Run from `action_server/` with the prepared package interpreter and this checkout's source:

```bash
poetry run pytest -q tests/action_server_tests/test_exposure_e2e_acceptance.py
poetry run pytest -q tests/action_server_tests/test_exposure_runtime_listener.py tests/action_server_tests/test_exposure_reconcile.py tests/action_server_tests/test_exposure_adopted_tunnel.py tests/action_server_tests/test_exposure_startup_recovery.py tests/contract_tests/test_exposure*.py
poetry run pytest -q tests/action_server_tests/mcp/test_exposure_profile.py tests/action_server_tests/mcp/test_exposure_enrollment.py tests/action_server_tests/mcp/test_exposure_listener.py tests/action_server_tests/mcp/test_exposure_compact_catalog.py tests/action_server_tests/mcp/test_exposure_worker_canaries.py tests/action_server_tests/mcp/test_exposure_oauth_resource.py tests/action_server_tests/test_package_build_boundary.py
```

The acceptance file uses a real Runtime CLI/process with synthetic package and test-controlled local OAuth/JWKS/provider fixtures. Its passing result is local subprocess evidence only. The other commands cover focused listener/lifecycle/control-plane/auth/package boundaries; no command below is a live provider/client gate.

## Requirement matrix

| Requirement | Source anchors | Reproducible evidence | Qualification boundary |
| --- | --- | --- | --- |
| **N1 — auth and public surface** (#383, #400) | `mcp/_exposure.py`: `Principal`, `StaticBearer`, `OAuthResourceAuthenticator`, `AccessEnrollment`, `ExposureView`; `_exposure_assertion.py`: `AccessAssertionVerifier`; `_exposure_runtime.py`: `_build_auth_and_metadata`, `prepare_profile_for_start`; `_server.py`: exposure lifespan/listener mounting. | Commands 1–3; listener, enrollment, OAuth resource, worker-canary tests. | Offline verifier/listener evidence does not establish client OAuth interoperability. |
| **N2 — Cloudflare and lifecycle** (#383, #400) | `_exposure_cloudflare.py`: `CloudflareApiClient`, `CloudflareControlPlane`; `_exposure_connector.py`: `ManagedCloudflareConnector`; `_exposure_runtime.py`: `ExposureRuntimeController`; `_exposure_reconcile.py`: `ExposureSession`. | Commands 1–2; adopted-tunnel, reconcile, startup-recovery and listener tests. | Test-controlled provider responses do not qualify a Cloudflare account, entitlement, or edge. |
| **N3 — package boundary** (#383, #400) | `package/private_paths.py`: `private_roots`, `private_member`, `read_member`; `test_package_build_boundary.py` covers ZIP and source-snapshot output. | Command 3. | These tests do not by themselves qualify generated staging outputs or installed distributions. |
| **E5 — MCP client identity and interaction** (#383) | `mcp/_exposure.py`: OAuth resource authenticator; `_exposure_runtime.py`: metadata/auth construction; `test_exposure_e2e_acceptance.py`: `test_e2e_real_runtime_access_enrollment_revocation_and_oauth_discovery`; `mcp/test_exposure_oauth_resource.py`. | Commands 1 and 3. | Local discovery, authorization, enrollment, and revocation tests are not ChatGPT/Codex client results. |
| **E7 — public exposure** (#383) | `_cli_impl.py`: native profile CLI and legacy tunnel CLI; `_server.py`: native listener; `_exposure_runtime.py`: activation/readiness/stop; `_exposure_cloudflare.py`: public endpoint probe. | Commands 1–2; `test_e2e_real_runtime_cli_lifecycle_isolation_and_warm_restart`, listener tests. | Local edge-probe fixtures do not establish live HTTPS provider routing/readiness. |
| **Gate 0** (#383) | `prepare_profile_for_start`, `_build_auth_and_metadata`, `CloudflareControlPlane`, and documented client connection modes in `05-exposing.md`. | No local command satisfies this gate. | Requires separately authorized disposable Cloudflare resources and real ChatGPT Developer Mode plus Codex OAuth discovery, login, harmless call, refresh, denial, revoke, and cleanup. Not run in this lane. |
| **A1 — warm flow** | `_exposure_runtime.py`: saved profile activation; `_exposure_reconcile.py`: `ExposureSession.activate`; E2E acceptance test restart flow. | Command 1. | Local restart fixture; no live-provider reuse claim. |
| **A2 — setup** | `_cli_impl.py`: `expose setup`; `_exposure_runtime.py`: `prepare_profile_for_start`; `_exposure_store.py`: connection/profile records. | Commands 1–2; runtime listener test `test_prepare_profile_for_start_creation_refusals_and_cloudflare_provisioning`. | Local CLI/preflight fixture; no real scopes, domain, entitlement, or native binary setup claim. |
| **A3 — auth** | `_exposure_assertion.py`: `AccessAssertionVerifier`; `mcp/_exposure.py`: authenticators; `_exposure_runtime.py`: auth and metadata construction. | Commands 1 and 3; E2E access/OAuth test and MCP OAuth resource tests. | Fixture-signed tokens and local JWKS only. |
| **A4 — surface** | `mcp/_exposure.py`: `ExposureView.__call__`; `_exposure_runtime.py`: loopback bind and dedicated listener. | Commands 1–2; E2E isolation and `test_dedicated_listener_isolation_control_stop_and_local_survival`. | Local process/socket behavior; native IPv6/platform qualification depends on host test coverage. |
| **A5 — policy** | `mcp/_exposure.py`: `catalog_capability_pins`, `ExposureView._refresh`, `_guard`; `_exposure_runtime.py`: capability selection/drift checks. | Commands 1 and 3; compact-catalog, alias, listener, and E2E tests. | Test-defined cases cover local policy paths; this does not establish arbitrary client behavior. |
| **A6 — enrollment** | `mcp/_exposure.py`: `AccessEnrollment`; `_exposure_runtime.py`: enrollment controls and revocation. | Commands 1 and 3; E2E access/enrollment test and enrollment tests. | Synthetic identities and local state only. |
| **A7 — secrets** | `mcp/_exposure.py`: request guard/context; `_exposure_runtime.py`: secret source and redacted status; `_exposure_store.py`: private secret handling/redaction. | Commands 1 and 3; worker-canary and settings-redaction tests. | Test canaries do not replace an installed artifact or external log pipeline review. |
| **A8 — lease** | `_exposure_runtime.py`: `_resolve_lease`, `ExposureRuntimeController._watch_lease_expiry`, stop; `_exposure_reconcile.py`: expiry/admission. | Commands 1–2; E2E lease/port collision and reconcile tests. | Local clocks/processes; suspend and all supported host behaviors remain platform-dependent. |
| **A9 — ownership** | `_exposure_runtime.py`: bind/control/process ownership; `_exposure_connector.py`: child startup/stop; `_exposure_reconcile.py`: owner journal. | Commands 1–2; runtime listener, connector, owner-loss and reconcile tests. | Local subprocess evidence; native Windows process qualification is separate. |
| **A10 — recovery** | `_exposure_cloudflare.py`: read/compare/create/retire/remove; `_exposure_reconcile.py`: persisted intent, retry and destroy. | Command 2; reconcile, adopted-tunnel, retirement and startup-recovery tests. | Fake/control-plane fixtures do not prove real API semantics or account permissions. |
| **A11 — destroy** | `_exposure_runtime.py`: `stop_remote_exposure`; `_exposure_reconcile.py`: `stop`, `reconcile_cleanup`, `destroy`; `_exposure_cloudflare.py`: retire/remove. | Commands 1–2; E2E lifecycle plus reconcile/retirement tests. | Local cleanup receipts do not prove remote provider cleanup. |
| **A12 — artifacts** | `package/private_paths.py`: private-root resolution and member reads; ZIP/snapshot writers under `package/`. | Command 3; package boundary test. | Verify generated staging and installed artifact bytes separately before claiming A12 complete. |
| **A13 — native/clients** | `_exposure_connector.py`: OS/architecture validation and managed connector; `05-exposing.md`: client modes; E2E acceptance test. | Commands 1–3 provide local source/runtime evidence only. | Requires supported Linux and Windows artifact identities plus real ChatGPT and Codex connect/discover/call/deny/refresh/revoke/stop/reuse/destroy. macOS is a separate cell. Not run in this lane. |

## Evidence record

Record the tested commit, installed binary identity, platform, connector
ownership, and client version separately. For Gate 0, record the unauthenticated
challenge, metadata, interactive login, authenticated list and harmless call,
revocation, restart, and cleanup for each real client. Omit credentials and
application data. A local SDK or T3 session cannot establish ChatGPT behavior.
