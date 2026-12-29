# Action Server builds

Action Server owns its build implementation under
`action_server/src/actions/server/_build_common/`. `action_server/tasks.py`
loads those helpers for `build-executable`, `clean`, RCC download, and Go-wrapper
tasks. The root-level `build_common/` package was retired; its old README was
removed because it named a different distribution and documented obsolete
Sema4AI signing secrets. Its changelog and lockfile are retained as historical
records under `docs/archive/` and are not build inputs.

## Build and packaging path

The repository's RCC developer toolkit prepares the pinned toolchain and package
environments. From `action_server/`, `inv build-executable --go-wrapper` runs the
owned PyInstaller workflow. The checked-in `action-server.spec` includes the
MCP runtime modules and bundled RCC data; `_download_rcc.py` downloads the
version-pinned RCC release asset and verifies its expected SHA-256 before the
spec packages it. PyInstaller currently builds an onedir distribution.

When the build environment includes the `data-duckdb` extra, keep the
DuckDB distribution metadata in the frozen bundle. DuckDB 1.4.1 looks up
its version during import. A bundle with the Python modules and native
extension can still fail `providers-local` Knowledge provisioning. Check
the metadata collected by `pyinstaller-hooks/hook-duckdb.py` in
`test_frozen_duckdb_supplies_its_import_time_distribution_version` and
exercise provisioning with the actual packaged executable.
The hook test skips when the extra is absent. It cannot establish hook
discovery in a built directory. Record the pre- and post-execution package
tree digests with `scripts/verify_installed_knowledge.py`.
Use `tests/contract_tests/test_native_knowledge_gate.py` to verify that
changing only an internal metadata file invalidates the measured tree
even if the executable is unchanged.

When requested, the Go wrapper packages the PyInstaller output with version and
asset metadata and produces the final wrapper executable. Native release
workflows are generated from `.github/workflows/_gen_workflows.py`; the
generated `actions_runtime_binary_release.yml` runs frontend and OAuth config
builds, then the executable build with the Go wrapper.

Signing requirements depend on the release controller. Linux builds are
unsigned. Verify Windows signing from the selected producer's receipt. A
partially configured signing set blocks publication. Never remove credentials
or change environment protections to select a different route.

The unified workflow builds native executables for Linux x64, Linux ARM64, and Windows x64.
It reuses the existing `inv build-executable --sign --go-wrapper` and unsigned
`inv build-executable --go-wrapper` paths; it must not add a credential-free
fallback on a platform whose signing inputs are partial. Native and wheel smoke
receipts are produced from the exact resolved community SHA and retained beside
the assembled bundle before protected publication.

## Active vendor boundaries and legacy references

- `action_server/src/actions/server/_download_rcc.py:54` builds the RCC
  `18.20.0` URL under `joshyorko/rcc/releases`; lines 35 and 67–82 verify the
  pinned asset digest before use. `action_server/tasks.py:502–509` exposes the
  download task and `action-server.spec:26` consumes RCC bundle metadata. This
  is an intentional, maintained build dependency. Safe upgrades change the
  version and trusted digest together after reviewing the matching release
  asset.
- `action_server/src/actions/server/_build_common/signing.py:220–232` installs
  `AzureSignTool` version `3.0.0` with `dotnet tool install` only on the Windows
  signing path; lines 243–260 invoke it and DigiCert's RFC 3161 timestamp
  service. Keep the version explicit and review the tool release before
  upgrading it. No signing action occurs unless the build selects the Windows
  signing path.
- `.github/workflows/_gen_workflows.py:551–590` maps platform secrets ending in
  `_ACTIONS_RUNTIME` to generic signing environment names; lines 607–622 fail
  on partial credentials and select an unsigned build when credentials are
  absent. This is active release configuration, not a stale Sema4AI secret
  contract.
- `SEMA4AI_INTEGRATION_TEST_ACTION_SERVER_EXECUTABLE` and
  `SEMA4AI_INTEGRATION_TEST_GO_WRAPPER` remain active native-test selectors in
  `action_server/tasks.py:587`, `action_server/src/actions/server/_selftest.py:116,467–469`,
  `action_server/scripts/frozen_wrapper_acceptance_plugin.py:38,126`, and
  generated native acceptance workflows. They select the executable under
  test; they are not signing credentials. Preserve this compatibility contract
  unless a separate migration updates its producers and consumers together.
- `action_server/scripts/qualify_consumer_inventory_327.py:15–18` names
  `sema4ai-http-helper` and `sema4ai-common` as forbidden legacy distributions;
  the qualification reader rejects them at lines 22–28. This is an active
  negative control, not a dependency declaration. `action_server/tests/build_system_tests/test_tree_shaker.py:160`
  likewise tests rejection of legacy Sema4AI imports. Keep these checks until
  their retired-import contract changes.
- `devutils.invoke_utils.build_common_tasks` is a separate shared task factory
  used by package task files. Its `build_common` name does not import or depend
  on the retired top-level Python package.

The old `build_common/README.md` was the only tracked source of the
`sema4ai-build-common` import examples and `*_SEMA4AI` signing-secret examples.
Do not revive those imports or secret names. The remaining legacy variables are
outside this build-common cleanup and remain unchanged:

- `SEMA4AI_OPTIMIZE_FOR_CONTAINER` still affects runtime behavior in
  `action_server/src/actions/server/_server.py:1017`, `_rcc.py:302`, and the Go
  wrapper. `SEMA4AI_GO_WRAPPER_DEBUG` is an active wrapper debug switch, and
  `SEMA4AI_SKIP_UPDATE_CHECK` remains an update-check compatibility alias, both
  in `action_server/go-wrapper/main.go:35,322,339`.
- `SEMA4AI_AGENTS_SERVICE_URL` and `SEMA4AI_FILE_MANAGEMENT_URL` remain API
  endpoint compatibility settings in `actions/src/actions/agent/_client.py:40,48`
  and `actions/src/actions/chat/_client.py:13,22,33`.
- `SEMA4AI_HOME` remains in the RCC test harness at
  `devutils/src/devutils/rcc.py:182,205`; `SEMA4AI_BUILD_TIER` occurs in the
  Action Server active-contract test fixture. Neither is a build dependency.
- `SEMA4AI_ACTION_SERVER_POST_RUN_*` appears in the historical guide
  `action_server/docs/guides/13-post-run-script.md:7,22–28` and changelog
  entries at `action_server/docs/CHANGELOG.md:334–373`; the guide says the
  current Runtime has no post-run contract. The old RCC timeout name appears
  only in `action_server/docs/CHANGELOG.md:77`; current source uses
  `ACTIONS_RUNTIME_RCC_DOWNLOAD_TIMEOUT`. Preserve these historical records,
  but do not treat them as active contracts.

The same preservation rule applies to historical release-evidence inventories.

## Post-1.3.0 Runtime release controller

Select one controller before dispatch. Reconcile tags, authenticated GitHub
releases including drafts, PyPI files, preparation attempts, backups and
publication runs for the exact version. If a preparation or publication
already exists, inspect its receipts before taking any further action.

- With a complete Windows signer, the unified `runtime-release.yml` uses
  `action_server/scripts/runtime_release.py`. Its publishable Windows row
  requires valid Authenticode. A failed signing check is a stop condition.
- With every native signing input absent, the authorized
  [two-phase Linux and Windows route](repository-operations.md#qualify-and-publish-the-runtime)
  uses `runtime_release_button.py`. Its preparation workflow checks credential
  absence itself and consumes the exact qualifying PR's artifacts. It requires
  matching complete Git trees and merged ancestry for the PR and source SHAs.
  The [1.5.0 preparation](https://github.com/joshyorko/actions/actions/runs/50656765016)
  and [publication](https://github.com/joshyorko/actions/actions/runs/50659203058)
  are a verified example. Check current policy and inventory for every release.

For either route, verify the exact public companion versions, wheel hashes
and non-yanked status before publication. Local smoke tests do not replace
producer artifacts, the protected `pypi` approval or public byte verification.

### Unified controller

The controller can also qualify the current 1.3.0 source as a nonpublishing
dry run. `resolve` marks that plan `publication.enabled=false`; local `verify
--qualification-only` performs the complete build/bundle/evidence admission but
does not reconcile or mutate PyPI/GitHub, and the protected publication job is
skipped. A future source version greater than 1.3.0 gets one real protected
publication approval.

For the 1.3.0 dry run, source and wheel producers build Core, HTTP Helper and
Work Items wheels from the resolved checkout. The clean sdist install takes all
three wheel paths directly. The cibuildwheel and ARM64 RCC consumers install
the same job's candidates before installing the Runtime wheel. A publishable
dispatch installs the declared companions from the package index. An unavailable
companion on the index therefore blocks publishing even if a dry run passed.

```sh
python action_server/scripts/runtime_release.py resolve --root . --output release-plan.json
python action_server/scripts/runtime_release.py assemble --plan release-plan.json \
  --artifacts artifacts --output release-bundle
python action_server/scripts/runtime_release.py verify --bundle release-bundle \
  --expect-unpublished
python action_server/scripts/runtime_release.py publish --bundle release-bundle
python action_server/scripts/runtime_release.py confirm --bundle release-bundle
```

`resolve` reads only the clean checkout. It derives the pinned source SHA,
Runtime `actions-runtime` version, and `actions-core`,
`actions-http-helper`, and `actions-work-items` versions from Poetry metadata.
It emits no operator SHA, version, run-ID, checksum, or destination fields:
the GitHub and PyPI destinations are fixed by the repository contract. A
resolved plan covers Linux x64, Linux ARM64, and Windows x64. It contains one
sdist, six wheels (CPython 3.12 and 3.13 for each platform), three native
binaries, and their checksum file. The 1.3.0 dry run uses the same inventory.

`assemble` accepts either the canonical flat bundle inputs or the exact
per-artifact directories downloaded by the generated workflow. The latter form
is not flattened with a permissive multi-artifact merge: it retains every
producer, source-receipt and smoke-receipt namespace so duplicate or omitted
files cannot overwrite one another. Assembly maps raw `action-server` binaries
to their versioned release names, preserves cibuildwheel's composite manylinux
platform tags, derives the native checksum file, and writes canonical
`evidence/producer.json`, `evidence/platform-results.json`,
`evidence/smoke.json`, and `evidence/signing.json`.

Producer evidence binds source SHA, run and attempt, and toolchain. Platform
evidence requires every row to report success. Smoke evidence requires a
success and exact SHA-256 for every wheel, sdist, and native artifact; Linux
requires an installed Decisions receipt for each binary, with matching machine,
digest, source, and producer attempt. Each receipt must pass default-off,
Canvas authoring, managed queue, typed review, restart replay, and rejection
checks. The Robot plan retains the Linux machine tag through authoring,
validation and execution. A retained x86-64 plan can be inspected on ARM64,
but only a matching interpreter can validate or execute it. The wheel probe
imports the installed Work Items distribution. Signing evidence requires a
per-native platform `signed` or `unsigned` status; `failed`, `partial`, `bad`,
or missing status is rejected. Linux builds are unsigned. Windows publication requires a
valid Authenticode signature. For the 1.3.0 dry run, five Windows signing
credentials select a signed build. Zero select an unsigned build. A partial set
fails before building. The Windows producer checks the final executable for
`Valid` or `NotSigned` and records that status for assembly. Linux fails if it
receives signing credentials. Native and distribution producers measure
`poetry --version` using the build CLI on PATH. From `action_server/`,
`python -m poetry` imports the local `build.py` in place of Poetry’s build
dependency and fails to import `BuildBackendException`. Wheel producers record
the installed cibuildwheel distribution version from the build interpreter via
`importlib.metadata.version("cibuildwheel")`. A missing distribution fails the
wheel producer immediately. The sdist producer can omit this tool. The
output is `release-bundle.json` plus exact copied artifacts and evidence. Its
JSON is sorted and contains only stable identities, sizes, and SHA-256 digests.

Assembly rejects path traversal, symlinks, hardlinks, nonregular members,
duplicate basenames or slots, missing or extra artifacts, wrong versions,
missing evidence or smoke results, wrong smoke digests or sources, bad
producer/run/toolchain identities, and invalid signing states. Package wheel
and sdist parsing reuse `publish_verified_runtime.py`; bundle inventory and
remote reconciliation remain distinct publish-time checks.

Wheel identity is its parsed distribution/version/interpreter/ABI/platform-tag
set, not the textual order of equivalent manylinux platform tags. Producer
receipt and downloaded filenames must map one-to-one to the plan's wheel slots
but may retain any valid cibuildwheel tag ordering. Every distribution source
receipt records measured tool versions; unavailable tools on non-owning rows
are recorded as `null` rather than failing the row (for example, the sdist job
does not install cibuildwheel). Wheel admission requires cibuildwheel from the build interpreter.
Distribution receipts leave RCC unset. Every native producer hashes the RCC
inside its frozen distribution and checks it against the platform's release
checksum. The native build runs from `action_server/`; the wrapper must report
the resolved Runtime version, and signed wrappers pass the native platform's
signature verifier before the receipt is written. Smoke and installed native receipts record their
producing run and attempt; the controller rejects invented plan-only
provenance.

`verify --expect-unpublished` is read-only. It verifies every local member and
the exact companion Core, HTTP Helper and Work Items versions on PyPI, then
fails if PyPI or GitHub already has the Runtime version. `publish` reconciles the
actual PyPI and GitHub state and uploads only exact missing files. Unexpected,
duplicate, mismatched, or published-partial assets fail closed and are never
overwritten or retried as uncertain writes. The first successful state is a
manifest-bound draft; reruns reuse that identity and add only missing exact
files, then create or retain the exact source-bound tag. `confirm` readbacks all
PyPI and GitHub files/digests and requires exact tag and native release
provenance.

The protected approval summary is rendered only after bundle verification and
reads the retained manifest plus platform, smoke and signing evidence. It must
show verified per-platform status/signing and the exact artifact basename,
size, smoke status and SHA-256. Planned matrix metadata is not a substitute
for verified results.

Configure `joshyorko` as a required reviewer on the repository's `pypi`
environment before dispatching a publishable version. A named environment
alone permits a job to start without review. Preflight reads its protection
rules before building. Before the first write, the publish command checks the
current run's deployment review history for the owner's approval of `pypi`.
The 1.3.0 qualification path requires neither a review nor publication access.

For recovery, retain the assembled bundle and evidence; do not rebuild or
substitute artifacts. Re-run `verify` and then `publish` only after correcting
the recorded mismatch if the bundle itself fails admission. Runner-not-assigned,
smoke-failed, and publication-failed states are separate operational outcomes:
resume only the uncompleted stage or file set. Re-run the failed publication
job with its original retained bundle after a partial external write; do not
dispatch a fresh release or rebuild artifacts. The protected job checks the approved manifest SHA-256 before its first
registry operation. The private draft body binds the inventory of artifact
and evidence digests, including on a retry from the same source commit.
The tag and public release require complete readback from both destinations.
A complete matching retry performs no writes.

Producer uploads retain attempt-qualified names. Never overwrite prior
evidence. For first assembly use the highest observed attempt per producer
row only when all members and their source, digest and smoke receipts agree.
An incomplete latest row blocks assembly. Retain earlier rows for diagnosis.

On retry, inspect the same run's plan and bundle by immutable artifact ID.
The fresh plan must match apart from its original producing attempt. A
retained bundle fixes the original producer attempt for every row, even
when a later rerun built identical bytes. Reassemble from those exact rows
and compare all manifest bytes before reuse. Refuse duplicate, missing,
expired or ambiguous evidence. Retry an absent canonical upload only when
prior job records prove that upload never started.

After partial publication rerun the failed publish job only. A new dispatch
or rerun of preflight still rejects existing publication state. Job timeouts
start after runner assignment. Local tests do not qualify queue deadlines,
hosted reruns, protected approval or publication.

### Verify the embedded admin and Canvas assets

The native browser jobs install Chromium into a job-specific
`PLAYWRIGHT_BROWSERS_PATH` before running any acceptance steps. Keep this
absolute path when isolating the Runtime's home for the history check.
The browser profile and Runtime data still belong to the individual test.

After `npm ci` in the prepared frontend environment, run
`poetry run invoke build-frontend --no-install` in `action_server`.
Compare both entries in `_static_contents.FILE_CONTENTS` byte for byte with
`frontend/dist/index.html` and `frontend/dist-canvas/index.html`. Validate
the installed wheel again after embedding. A successful Vite build alone
can leave the Runtime serving the earlier tracked HTML.
Save the two HTML digests immediately after `npm run test:product-evidence`
and compare them again after embedding. The browser gate and the Invoke
task each rebuild the entrypoints. An exact match ties the screenshots
to the HTML packaged in the Runtime.

Preserve the original frozen directory inventory before exercising an
ordinary Action. Its worker can create bytecode under
`_internal/actions/server/_preload_actions/__pycache__`. Record additions
and compare all original entries separately. A later directory digest
including those files cannot be reported as the original build digest.

For history acceptance, open `/runs` on an isolated Runtime with more than
two pages of synthetic Runs and large result canaries. Load an older page,
then search for a Run outside the loaded rows. Inspect network requests and
response bytes. Each summary must contain at most 200 rows, omit the canaries
and avoid detail requests until explicit inspection.

Use `npm run test` or `npm exec -- vitest run sbom-determinism.test.ts`
for the SBOM regression. Its child process invokes the package scripts
through `npm_execpath`, which direct Vitest execution can leave unset.

### Private connector feasibility checks

The Linux-only checked connector requires an independently trusted digest,
version and ELF architecture. It seals snapshots of locally owned executable
and credential bytes and passes a token-file descriptor to a child with a
scrubbed environment. Run `test_exposure_connector.py` for permission,
substitution, timeout, cancellation, pipe and secret-boundary checks.
Its synthetic executable and ELF parser checks cannot establish actual
cloudflared acceptance, remote origin targeting or non-Linux behavior.
The connector has no automatic installation or service-registration path.

Test the embedded Artifacts console and the read-only Canvas query view
after rebuilding. A host denial must clear prior rows even if an error
response carries result metadata. The presence of the static asset alone
does not exercise that protocol path.

### Same-version native candidates

Compare the wrapper and its extracted child with the same build manifest
before dispatching a probe. A version string alone cannot identify the
executable. A non-local wrapper refuses an existing same-version extraction
whose archive marker differs. Preserve that installation and use a fresh
private home for an independent candidate. Never delete a shared installation
to force the comparison to pass. Run `TestRejectStaleReleaseExtraction` and
repeat the conflicting-home check with the built executable.
The native Work Items consumer test uses a private `HOME` on POSIX or
`LOCALAPPDATA` on Windows for wrapper extraction. Changing only
`DAKOTA_WORKITEMS_RCC_HOME` selects a different RCC cache and leaves
the wrapper's same-version conflict in place.

A skipped upload can also indicate reuse of an earlier artifact.
Require first-attempt job history. In completed, non-skipped jobs check the
lookup succeeded, the by-ID download was skipped and the upload never ran.
A retained download or a missing step record blocks recreation even when
the current artifact listing is empty.

For private exposure probes, `test_exposure_owner_loss.py` exercises
process contention and loss of a Linux owner. An active journal alone
cannot prove the connector is owned by the reader. A foreign observer
reports `owner_unverified` without claiming the owner died. After the
recorded expiry it also reports `cleanup_pending`. Neither observation
allows a new process to destroy resources or claim the connector stopped.
A locally owned connector retains its cleanup handle after its process exits;
`connector_running` reports its observed state separately from ownership. A
dead or unverifiable process closes admission and marks cleanup pending until
the watcher or explicit stop completes. The local subprocess regression does
not establish remote provider revocation or public listener behavior.
