# Actions Runtime Changelog

This file is the release-note source for the clean-break `actions-runtime`
distribution, its `actions-runtime-*` tags, and the native Runtime release
workflow. The historical `action_server/docs/CHANGELOG.md` remains the changelog
for the older `action-server-v1.2.x` delivery line and is not used to identify
an Actions Runtime release.

## Unreleased

## actions-runtime-1.6.0

- Complete local OAuth callbacks with either trailing-slash spelling, consume sign-in state once and renew eligible persisted grants across restarts. Expired sessions require a fresh sign-in (#408).
- Let Action Packages opt into ChatGPT composer search and native settings with `mcp-extensions.yaml`. Each MCP endpoint advertises the handlers its catalog admits. Existing exposure grants stay unchanged (#409).
- Local OAuth sessions stay private. Exposed tools still need their own authorized credentials. See the [package example and verification guide](https://github.com/joshyorko/actions/blob/actions-runtime-1.6.0/docs/skills/repository-operations.md#package-search-and-settings-discovery) for both protocol versions.
- Retire expired local sessions and verify UTF-8 grant logs on systems with other default encodings. RCC worker checks distinguish a verified clean exit from a nonzero exit.
- The release targets Linux x86-64, Linux ARM64 and Windows x86-64 with CPython 3.12 and 3.13 wheels. macOS remains paused.

## actions-runtime-1.5.0

- Expose selected MCP capabilities through a dedicated loopback listener with saved profiles, bounded leases, local enrollment, stop and teardown commands (#400, #401).
- Support Cloudflare Access Managed OAuth, external OAuth resource servers and dedicated bearer credentials. Existing local API-key and legacy tunnel workflows remain available.
- Default to an external connector when adopting a named Cloudflare tunnel. Use the exact callback shown by your OAuth client when configuring redirects.
- Publish Linux x86-64, Linux ARM64 and Windows x86-64 builds. macOS remains paused.

## actions-runtime-1.4.0

- This release ships for Linux x86-64, Linux ARM64, and Windows x86-64. macOS binaries and wheels remain paused; previous releases are unchanged.

- Require `actions-work-items>=0.6.1,<0.7.0` for ordinary DocumentDB orphan recovery (`#391`), explicit SQLite reconciliation hardening, and public `ClaimRejected` export.
- Harden Schedule outcome recording, slot consumption, and `/api/runs/{run_id}/schedule-execution` provenance API (registered in protected auth route inventory).
- Wire Cockpit Run cancellation (`RunHistory`, `Logs`, `Robots`), direct SPA `/artifacts/<runId>` links, distinct artifact error states, keyed Robot dispatch (`X-Actions-Robot-Dispatch-Id`), exact Action history drilldown, and `ActionPackage.version` display.
- Fix queued Action cancellation, RCC provider startup reader cleanup, exposure shutdown task/timer cancellation, N3 `oauth2_settings` package-root boundary guard, and fail-fast N1.9 interactive `OAuth2Secret` rejection on exposed MCP endpoints.
- Unify Runtime release dispatch (`runtime-release.yml`) with non-yanked companion `.whl` preflight checks and add the independent `actions-robot-utils` PyPI release workflow (`robot_utils_release.yml`).

## actions-runtime-1.3.0

- This release ships for Linux x86-64, Linux ARM64, and Windows x86-64. macOS binaries and wheels are paused; previous releases are unchanged.

- Enable standalone claimed Decisions with explicit configuration.
- Add durable Work Items recovery and reconciliation across queue backends.
- Harden the Core chat attachment SDK contract.
- Add explicit refresh and offline use of trusted external template catalogs.

## actions-runtime-1.2.0

- Bundle official RCC 18.20.0 and add guarded provider plans, including
  selectable UV-native and Rattler/UV templates.
- Add native catalog search, exact descriptions, and generation-bound calls
  for explicitly read-only, non-destructive tools. Compact listing is opt-in
  and retains direct-only actions, MCP Apps, and native managed tools.
  Upgrades preserve historical tool reservations and keep direct tools visible
  if a reservation suppresses one of the new discovery tools.
- Add `env profile` status, import, and switch commands for the separate
  Actions and Robots RCC homes. Keep certificate verification enabled and
  restore the previous profile files if a Runtime profile operation fails.
- Add `--worker-startup-timeout` with a 30-second default and a clear failure
  message when the worker cannot connect within the configured limit.
- Require Core 1.1.1 for nested Pydantic model discovery and invocation fixes.
  Update an existing RCC package's Core pin and rebuild its worker environment
  to use the fixes.

## actions-runtime-1.1.2

- Add native Ubuntu 24.04 Linux ARM64 standalone and Go-wrapper delivery, with browser, storage and history acceptance. This does not establish Debian 12/Pi standalone compatibility.
- Add CPython 3.12/3.13 manylinux ARM64 wheels with clean installed checks and real RCC-managed synthetic Action execution.
- Pin official RCC v18.19.12 Linux ARM64 bytes and SHA-256 verification; preserve existing Linux x64, Windows x64 and macOS ARM64 gates.
- Require coordinated native, wheel, manifest and checksum inventories before normal protected preparation/publication.
- Retain Canvas, named queries, Knowledge and managed Work Items on SQLite and PostgreSQL.

## actions-runtime-1.1.1

- Prepare complete Linux x86-64, Windows AMD64 and macOS ARM64 delivery,
  including CPython 3.12/3.13 wheels, native executables and their checksums.
- Use macOS 26 ARM builders with measured host identity. Preserve the macOS
  12.0 wheel deployment target, signing policy and pinned RCC 18.19.8.
- Keep Core 1.1.0, Work Items 0.5.0, dependency security floors and backend
  feature/storage behavior from 1.1.0. No celld implementation is added.
- Retain Canvas, named queries, Knowledge and managed Work Items on SQLite and PostgreSQL.
- Preserve every published 1.1.0 file, checksum, tag and preparation identity.

All three platforms require actual qualification before publication. Existing
limits on desktop modes, retained-launch reconciliation, recovery and unsigned
native delivery still apply; a new build host does not prove older-OS execution.
Unknown retained launches stay blocked pending reconciliation. Existing upgrades
still require coordinated database backups for rollback; automatic exactly-once
external effects and universal post-launch recovery are not promised.

## actions-runtime-1.1.0

- Add persistent Canvas authoring with immutable revisions, explicit activation,
  scoped capability discovery, and generated Action/Robot execution through RCC.
- Add bounded named data queries and Knowledge operations with DuckDB and
  PostgreSQL bindings, sealed results, authorized paging and artifact access.
- Add managed Work Items with fenced Run/Attempt ownership, explicit approvals,
  durable outputs, and bounded recovery on SQLite and PostgreSQL.
- Fix Canvas inspection replacing app views, persisted v2 result tables, narrow
  layouts, and app reopening after output retention expires.
- Raise affected TLS/JWT/HTTP dependency floors to patched versions and rebuild
  locked native artifacts. Optional backend security qualification stays separate.
- Use RCC 18.19.8, Core 1.1.0 and Work Items 0.5.0. Preserve the legacy API/import
  aliases; upgraded Runtime databases require coordinated backup for rollback.

Qualification and limits:

- This 1.1.0 release delivers Linux x86-64 and Windows AMD64 only. macOS
  artifacts are absent until a later release; unallocated macOS jobs remain
  unverified, not passed. Included wheel/native provenance and security gates
  still apply.
- Real desktop acceptance covers Codex mode in ChatGPT desktop. Genuine
  ChatGPT-mode E1 and native query-result-before-approval are not qualified.
- Cancellation intent is not terminal process-stop proof. Unknown retained
  launches remain blocked pending explicit reconciliation; automatic exactly-once
  external effects and universal post-launch recovery are not promised.
- celld is not implemented or qualified and is not advertised in this release.
  VS Code extension release and native exact-VSIX acceptance are separate.
- Native release assets are unsigned when the existing credential-free producer
  policy applies. Local/source, installed-wheel and native platform receipts
  retain their individual scope and skips.

## actions-runtime-1.0.4

- Forward ordinary string inputs only through the selected trusted Robot task's
  explicit `inputEnvironment` declaration. Reject undeclared/protected names and
  bounded input failures before Run, counter or artifact admission; retain
  Runtime Work Item controls and private temporary task environments.
- Retain bounded snapshots of the configured Robot `artifactsDir` after task
  success or failure. Preserve workload names, authenticated downloads and HTTP
  ranges, and retrieval after source removal and Runtime database restart.
- Correct Windows pathname/descriptor timestamp comparisons without weakening
  identity, mutation, portable-name, link/reparse, hardlink or collection-limit
  checks. Retain already admitted complete files and private collection errors.
- Carry forward the accepted 1.0.3 static-path namespace and streamed Robot form
  guards. Keep declared dependency floors and bundled RCC 18.19.3 unchanged.

Snapshots require trusted source namespaces and may include pre-existing files;
they do not promise an atomic tree or exclusive invocation attribution.

## actions-runtime-1.0.3

- Add bounded Runtime history handling and load current Work Items in the Runtime UI.
- Tighten browser-origin and authentication handling.
- Harden Robot Framework download and archive handling, and refresh Runtime administration assets.
- Keep the declared Core compatibility floor at `actions-core ^1.0.2`.

## 1.0.2 - 2026-09-07

- Correct author and maintainer metadata to Joshua Yorko and replace legacy
  product branding and download links in the PyPI description.
- Preserve existing Runtime 1.0.1 artifacts and tags.

### Fixes

- The clean-break Runtime release uses RCC `v18.19.3` as its primary bundled
  and execution baseline, with RCC `v18.18.1` retained only for N-1 coverage.
- Runtime release artifacts are named and verified as `actions-runtime` assets;
  the existing `action-server` CDN/S3 paths remain compatibility handoff paths.

## 1.0.1 - 2026-09-07

### First publishable clean-break Runtime release

- Defines the Community Actions Runtime package as `actions-runtime` for its
  first public release.
- Uses the `actions-runtime-1.0.1` tag and the generated Runtime PyPI and
  native-release workflows.
- Retains the existing Action Server binary download, CDN, S3 drop-box, and
  Homebrew handoff paths as compatibility delivery surfaces for this Runtime.
