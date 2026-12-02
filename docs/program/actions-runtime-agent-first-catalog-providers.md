# Actions Runtime feature release candidate

## Checkpoint

Draft [PR #372](https://github.com/joshyorko/actions/pull/372) targets
`community`. Its initial five-lane head was
`1d62ce94c84124c519d953fead431f7c0a56ca7e`. Owner approval remains required
for merge and publication.

2026-12-01. At dispatch, GitHub `community` and the initial clean integration checkout both pointed to `cd5615d913772afea518f0a13ed0593cde284147` (tree `b9144d63348b6098b1585b6869e97c4a2201a5d1`). The branch was local and no matching PR existed at that checkpoint.

All five implementation worktrees start from that commit. T3 reports Codex `gpt-6-luna` with `reasoningEffort=high` for each dispatch. Each works locally. The coordinator owns all integration, shared version metadata, dependency locks, and PR writes. Review each immutable lane diff before cherry-picking. Reconcile shared CLI, settings, release receipts and guide hunks on the integration branch.

## Implementation and review

| Lane | Owned boundary | T3 task ID | Status | Local commit |
|---|---|---|---|---|
| [#370](https://github.com/joshyorko/actions/issues/370) | RCC pin, adapters, provider manifests and templates | `node:delegated-task:command%3Amcp%3A77a633ff-6ce3-43a2-a0fe-5ca99b886242%3Adelegate-task%3Aactions-rc-cd5615d-lane-370` | Integrated after review. Public Linux cold and warm template checks passed. Private-channel and platform qualification remain open. | `ec0ccbef956ccaa72d30b38f985bf91ff9f1d78e` |
| [#371](https://github.com/joshyorko/actions/issues/371) | MCP/HTTP catalog and exact dispatch | `node:delegated-task:command%3Amcp%3A77a633ff-6ce3-43a2-a0fe-5ca99b886242%3Adelegate-task%3Aactions-rc-cd5615d-lane-371` | Reviewed, recheck fixes verified and integrated. | `bb7716756d4b5ada1099f7431aed5fb77904295b` |
| [#359](https://github.com/joshyorko/actions/issues/359) | RCC profile wrapper and env CLI | `node:delegated-task:command%3Amcp%3A77a633ff-6ce3-43a2-a0fe-5ca99b886242%3Adelegate-task%3Aactions-rc-cd5615d-lane-359` | Independently reviewed, Unicode repair verified and integrated. | `8641234495ac04777cc28b200aaf6587047f548d` |
| [#362](https://github.com/joshyorko/actions/issues/362) | Worker lifecycle and timeout settings/start CLI | `node:delegated-task:command%3Amcp%3A77a633ff-6ce3-43a2-a0fe-5ca99b886242%3Adelegate-task%3Aactions-rc-cd5615d-lane-362` | Independently cleared and integrated. | `f2e55b7b56ab60ab212ae60bbe84cb5f9d3e1101` |
| [#365](https://github.com/joshyorko/actions/issues/365) | Core schemas and Runtime consumer regression | `node:delegated-task:command%3Amcp%3A77a633ff-6ce3-43a2-a0fe-5ca99b886242%3Adelegate-task%3Aactions-rc-cd5615d-lane-365` | Independently reviewed, alias repair verified and integrated. | `ad24abec3d76aceb414ef9d334067652484f1d6f` |

The overlapping template work in [#357](https://github.com/joshyorko/actions/issues/357) is limited to directly affected provider templates and their docs. [#350](https://github.com/joshyorko/actions/issues/350) is a consumer of the catalog contract. UI redesign is outside this candidate. [#279](https://github.com/joshyorko/actions/issues/279) has a checked-in repeated-directory startup regression in `action_server/tests/action_server_tests/test_cli_multi_package_sync.py`; rerun it on this candidate along with additive import, rollback and alias ownership controls.

## Release and qualification gates

| Gate | Status | Evidence or required next evidence |
|---|---|---|
| Base provenance | PASS | GitHub community SHA equals clean local HEAD. |
| Runtime version | PASS (selection) | 1.2.0 is valid for the current stable-version parser and is unused. GitHub release/tag and PyPI version endpoints returned 404. The candidate manifest, module, verifier, changelog and invoice example use 1.2.0. Validate this metadata with the integrated suites. |
| Core dependency and release order | PASS (source and local wheel) | Core 1.1.1 fixes the reproduced nested discovery failure. Runtime now requires 1.1.1 and the directory-source lock binds it. Publish and verify Core first through its authorized workflow before official Runtime preparation. Registry and final candidate acceptance remain pending. |
| RCC official assets | PASS (identity) | All five official RCC 18.20.0 executables match the release checksums, sizes and platform headers. The release index matches SHA-256 `c0dac21c482c63e0fc8e1cc02bcce967d17643c364bfa3aad71744250708688b`. Platform execution is tracked separately. |
| Focused regressions and independent lane review | PASS | See the lane and integrated receipts below. |
| Exact-head Astra and Antigravity reviews | PENDING | The bounded models ran and the integrated Astra review findings have focused regressions. See the PR for current-head verdicts. |
| Source suites, SQLite/PostgreSQL, Canvas, managed Work Items | PARTIAL | Combined Linux selection passed at `8eb30213`. PostgreSQL/SQLite, Canvas and managed Work Items passed 180 cases at `e7e41f9b`. Exact-head and live deployment results are tracked in the PR. |
| Installed candidate wheel, native, platform/ARM64 and ABI | PARTIAL | Linux x64 CPython 3.12 installed rollback passed at `a005cbb5`; the Linux frozen showcase passed at `e7e41f9b`. Windows/macOS, native ARM64 and ABI matrix remain open. |
| Templates, user docs and changelog | PARTIAL | Generated provider templates passed Linux source metadata and package build. The Core generated docs check passed. Private channels and cross-platform generation remain open. |
| Hosted CI | PENDING | The initial Python 3.10 Core docs failure was repaired. Follow the check jobs associated with PR #372's current head. |
| Merge, tags, publication and deployment | OWNER APPROVAL REQUIRED | Separate approval. Keep the official protected workflow contract. |

For each evidence-producing run record its exact source/head, command, exit status, runtime identity, skips and artifact SHA-256. Preserve failed or blocked gates alongside successful checks. Add each lane's canonical documentation receipt here when integrating it.

## Baseline evidence

The developer gateway command `rcc run -r developer/toolkit.yaml --dev --space actions-rc-20261201 -t Doctor` exited 0 with a task-owned RCC home. Linux x64 RCC 18.19.8 matched its official release digest `ea8dc96e66d7a81536b03a344b4eaf44bbd94122585954e70290bd466f5de4b6`. The command resolved Python 3.12.15, Poetry 2.1.1, Invoke 2.2.0, Node 20.19.3 and Go 1.23.6. This was a developer toolchain check before integrating any lane.

The following commands used the same toolchain and base plus Runtime 1.2.0 metadata. The prepared `action_server/` diff SHA-256 was `1f661777e3a78f1fadf624152f4958fa99a274d7c53da1b7e1f0b046fcf8aecd`.

| Command | Exit | Result |
|---|---:|---|
| `rcc run -r developer/toolkit.yaml --dev --space actions-rc-20261201 -t Bootstrap` | 0 | Locked package environments installed |
| `rcc run -r developer/toolkit.yaml --dev --space actions-rc-20261201 -t ToolkitTest` | 0 | 247 passed, 5 skipped |
| In `action_server/`: `poetry run pytest -o addopts= -n 0 --basetemp=<owned>/baseline-tests --junitxml=<owned>/baseline-junit.xml tests/action_server_tests/test_cli_multi_package_sync.py tests/action_server_tests/test_invoice_reconciliation.py` | 0 | 10 passed. Repeated directory sync, additive import, failed admission preservation, MCP alias ownership and the invoice pins passed on this Linux source baseline. JUnit SHA-256 `30391215cf2d7abcb41f0ce1026d06497b418dfdf69af53057711dabd581cc98`. |
| In `devutils/`: `poetry run pytest --junitxml=<owned>/publisher-junit.xml tests/test_runtime_release_button.py tests/test_runtime_release_workflows.py` | 0 | 128 passed. JUnit SHA-256 `8fd3e6fca8597dfe76e9ca2d4adfa79f14172023e0b7da3018eb0e09b6d377d0`. |

These checks precede integration. Run the affected gates again on the final candidate. #279 remains open pending that requalification.

The existing Run/claim model at the base SHA was run via PStack `statechart RunLifecycle.tla --config <case>.cfg --view view.mjs --out <case-dir>` for the eight checked-in configs. TLC 1.7.4 JAR SHA-256 is `936a262061c914694dfd669a543be24573c45d5aa0ff20a8b96b23d01e050e88`. Model SHA-256 is `b6a6e8d30f1b911a7f48816aab81142462bc86ce53b870634af8d77d4c5b11a7`. TLC used one worker and a 512 MiB heap.

| Config | Exit | Distinct states | Result |
|---|---:|---:|---|
| safety | 0 | 726 | Safety invariants hold |
| claimed-safety | 0 | 3054 | Claimed safety invariants hold |
| prelaunch-progress | 0 | 285 | Authorized prelaunch recovery progresses |
| claimed-progress | 0 | 625 | Authorized claimed recovery progresses |
| broken-recovery | 1 | 506 | Detects `NoDuplicateExecution` violation |
| broken-publication | 1 | 319 | Detects `NoStalePublication` violation |
| broken-cancel | 1 | 41 | Detects `CancellationRequiresStop` violation |
| retained-launch-progress | 1 | 285 | Confirms existing fail-closed retained-launch gap |

The model bounds are one Run/Work Item, two worker identities, and two Attempt/claim epochs. Candidate catalog authorization, ordinary worker startup and SQL replays require their own exact-head evidence. PStack `poteto-mode`, `interrogate` and `statechart` were found. A separate P-SAC or gstack skill was not found in the available skill locations.

## RCC profiles lane evidence

- The worker returned a patch against `cd5615d913772afea518f0a13ed0593cde284147` without a commit. Its Doctor exited 4 with read-only home state and the wrong outer RCC version. The coordinator applied formatting, fixed missing subcommand validation, and added a guard and regression for invalid RCC profile names before committing in the completed lane worktree.
- Original focused regression against the baseline exited 1 with 6 failures, 2 passes. The new profile-validation regression against the unguarded lane exited 1 with 10 failures. Final focused `python -m pytest -o addopts= -q tests/action_server_tests/test_env_profile.py` in the prepared Runtime environment exited 0 with 18 passes. JUnit SHA-256 `09ef5380f546d57cecf099bfcceed12312dc6d2811a646739bb839c50859b2e7`. Focused Ruff, formatting, import sorting and diff checks passed.
- Linux source CLI smoke via `python -m actions.server env profile …` completed 12 assertions over independent Actions and Robots homes, import without activation, switch, untargeted parent home isolation, rejected switch and malformed file, TLS status, credential omission and missing operation. Bundled RCC v18.19.12 SHA-256 `0a13e78201a71c1bbc19a2ee8ccc86dd60a67ec4ffa8cd3a9a8f254d148849ee`. CLI receipt SHA-256 `6a99412c96b5c80355719147e241e5ad06aea20be0a0c037668356986f1acaf3`.
- Independent review task `node:delegated-task:command%3Amcp%3A77a633ff-6ce3-43a2-a0fe-5ca99b886242%3Adelegate-task%3Aactions-rc-359-review-0ae144b1` requested changes. Native RCC 18.19.12 returned exit 0 and disabled verification when a synthetic revocation-only profile omitted `verify-ssl`. Review also identified native partial activation, inconsistent snapshots, relative homes, raw build diagnostics and a Windows fixture path. Resolve and re-review before integration. Integrated RCC 18.20.0, wheel, frozen and Windows corporate-network acceptance remain unverified.
- Canonical guidance in `docs/skills/repository-operations.md` covers target resolution, profile import validation and secret-free status. The operator guide `action_server/docs/guides/08-clean-tools-caches.md` documents the verified CLI.
- Review fixes require explicit certificate verification for profiles that set certificate options, restore previous settings on a failed mutation, resolve home overrides before changing directories and redact raw certificate errors. Final Linux lane tests passed 23 cases (JUnit retained as `profile-final-review.xml`), and real CLI smoke passed 12 invocations (receipt SHA-256 `a89e5cc407684a504f77735b389cd79ab89abd1afe43ccda59c0b69428cfb5e8`). Recheck task `node:delegated-task:command%3Amcp%3A77a633ff-6ce3-43a2-a0fe-5ca99b886242%3Adelegate-task%3Aactions-rc-359-recheck-82f28c2b`.
- The recheck identified a Unicode filename mismatch in switch and rollback. The coordinator aligned lookup with RCC's per-rune filename normalization. The 23-case focused suite and a 12-invocation live CLI smoke using a Unicode profile passed. JUnit SHA-256 `a1d659ae28e1373f2469a2a9f7e63387f0924fac3446477cf8929b00df8462f9`; CLI receipt SHA-256 `bbc33f45fd9c68cd4246662526f3d16bca71c4dbf70802f4c8aa1bbc383acfbc`. Integration commits `b65bb007d32f620fd1cbe0e6833e780a997e8882`, `7bbd6f7c6606bbf6b3a2654da4ac87c2439a456a` and `cfcde74e95a43169a5a1a01ce30ff983ff6d6856`.

## RCC provider lane evidence

- Verified local official Linux x64 RCC v18.20.0 binary bytes and version. The worker delivered an uncommitted patch. The coordinator regenerated the malformed embedded template bundle, corrected focused tests and producer goldens, and aligned the bundled RCC checks in the developer workflow.
- In `action_server/`, `python -m pytest -o addopts= -q tests/action_server_tests/{test_rcc_provider_plan,test_create_conda_from_package_yaml,test_template_bundle,test_rcc_runtime_adapter,test_logical_binding_checkpoint}.py tests/build_system_tests/test_rcc_platform.py tests/contract_tests/{test_package_revision_compiler,test_foundry_rcc_execution,test_robot_validation}.py -m 'not integration_test'` passed 247 cases, skipped 22, and deselected 2 (exit 0, JUnit SHA-256 `6185c0a8027e95ba5473150e84a8f6e4525de8ca7022ef0eabb12ea62ffd6a88`). The previous two attempts recorded seven and one failures before the repair. The template archive passed `python -m zipfile -t`.
- Review task `node:delegated-task:command%3Amcp%3A77a633ff-6ce3-43a2-a0fe-5ca99b886242%3Adelegate-task%3Aactions-rc-370-review-466e1475`. Cold provider execution and installed/platform qualification remain pending.
- Recheck `node:delegated-task:command%3Amcp%3A77a633ff-6ce3-43a2-a0fe-5ca99b886242%3Adelegate-task%3Aactions-rc-370-recheck-5466129e` verified guarded metadata admission and historical version handling. The coordinator then corrected the Actions-home authority, UV mirror forwarding, and native schema discrepancies. Final Runtime provider/adapter/compiler selection exited 0 (142 passed, 2 skipped, JUnit SHA-256 `4ab96558cd8fa53015f53cfeb1058b44a179c3663db3956191d07ec3cd13c333`). Integrated as `1b39293631245aa306f7900e2ca04c941b746f13`, `15a4552f78a973eaec3c48d6d208a39697e0aaa8`, `f95aa71a2019fff272198315d662c66a9d634219`, and `ce38885b8286630bbe7494e05570fe45f9cd41fa`.
- Real Linux source CLI `package metadata` passed for UV-native with official RCC 18.20.0 after correcting the generated Action docstring (JSON SHA-256 `43fb874b709a2fe8bd6b18508c44314321b7e7bc212047926e63620c5e4a6aa1`). The Rattler/UV public metadata command exited 1 during native environment creation. RCC withheld helper details. Record this as BLOCKED pending a successful native fixture with an approved channel. Installed build, rollback replay and platform receipts remain pending.
- Rattler/UV public `package metadata` passed after the selectable template changed to the existing `conda-forge` channel. Cold creation used RCC 18.20.0 and discovered the typed echo action. Metadata SHA-256 `345ae098b20232a9ad6fb1c4fd114dcb24e395c49542441ed2a570de16d71c54`. A private-channel and installed build remain separate gates.

## Catalog lane evidence

- The original full MCP folder run had ten inventory failures because assertions omitted the newly exposed built-ins. After updating those assertions, the affected selection passed 52 tests, exit 0 (JUnit SHA-256 `ee0439336a5a61a0accfb4699ae591dafb5780f81e154c4efaccd9029dd5f311`). Review task `node:delegated-task:command%3Amcp%3A77a633ff-6ce3-43a2-a0fe-5ca99b886242%3Adelegate-task%3Aactions-rc-371-review-0e16c673` found missing same-descriptor reload fencing and projection boundary bugs. The recheck `node:delegated-task:command%3Amcp%3A77a633ff-6ce3-43a2-a0fe-5ca99b886242%3Adelegate-task%3Aactions-rc-371-recheck-389cdeeb` confirmed caller forwarding and stale-call rejection and found two narrower schema and ranking gaps.
- Final catalog regression command `python -m pytest -o addopts= -q tests/action_server_tests/mcp/test_catalog_projection.py` passed 11 tests, exit 0 (JUnit SHA-256 `450064d3d4aaa1a78e253b5097507313dc2712053f1031d7090b4ef504511ba9`). Integration commits `08e3144e34d7ab00c71c25878d25a47e5072dc44`, `b1e89c4145eb7ac1df3c8e886fabb476fe4d918f`, and `8bbe0d77e800f4ac127fd3fcd35f804e7dd23ac0`.
- The [local benchmark](evidence/actions-runtime-agent-first-catalog-providers/benchmark-389cdeeb.json) and [reproduction script](evidence/actions-runtime-agent-first-catalog-providers/benchmark-catalog.py) measure 1,000 and 10,000 synthetic read-only tools on Linux x86-64. This workload has no MCP Apps or approval-dependent direct tools. Compact listing retains those descriptors when present. Rerun against the final head before using numbers as release evidence.

## Worker timeout and Core evidence

- #362 focused Runtime CLI and worker tests exited 0 (9 passed, 92 deselected) with bundled RCC 18.19.12. In `action_server/` the command was `python -m pytest -o addopts= -q tests/action_server_tests/test_cli.py tests/action_server_tests/test_rcc_runtime_adapter.py -k 'help or startup_timeout or startup_failure or late_connection'`. JUnit SHA-256 `ded154108bddcc5a5ffc3efc14cb6fb72c21d2d09ce8f2f4d8a74a913ca112a7`. Ruff and diff check passed. The lane documents the bounded wait and cleanup. Review task `node:delegated-task:command%3Amcp%3A77a633ff-6ce3-43a2-a0fe-5ca99b886242%3Adelegate-task%3Aactions-rc-362-review-1b30ff16` is running.
- #365 Core CLI discovery failed on baseline as expected with `JsonRefError`. In `actions/`, `python -m pytest -o addopts= -q tests/actions_core_tests/test_collect_tasks.py` passed 9 tests (JUnit SHA-256 `3aae151c7cafdd000e8179e7a6b940baa224c14b6cd86fc91acf2ea470137823`). The Core candidate wheel from `poetry build --format wheel` had SHA-256 `65ea23b5a28f6aacf4efeb6009d99fd80867e692a21c67d0d7e6e20dbb89c3cf`. With that wheel installed, Runtime source discovery, MCP invocation and HTTP validation passed via `python -m pytest -o addopts= -q tests/action_server_tests/test_core_annotated_list_compatibility.py` (JUnit SHA-256 `3082b17f29edd500c218ed00f05ed780a18c14818965cb2b2814d7fc25ec9379`). The original integration fixture used the MCP wire field instead of the pinned SDK field and was corrected. The Runtime environment was restored after the run. This was a disposable Core build with temporary 1.1.0 metadata. Final dependency, managed package, published version and Pydantic floor acceptance remain pending. Review task `node:delegated-task:command%3Amcp%3A77a633ff-6ce3-43a2-a0fe-5ca99b886242%3Adelegate-task%3Aactions-rc-365-review-d14c3a7b` is running.

## Documentation receipts

The first combined Linux run at `1d62ce94c84124c519d953fead431f7c0a56ca7e`
exited 1 (477 passed, 4 failed, 27 skipped, 4 deselected). The four targeted
rechecks passed after refreshing the start-help snapshot and alias expectations,
generating the local OAuth2 module via `python scripts/build_oauth2_config.py`,
and pinning the categorized showcase to published Core 1.1.0, the release with
`@tool(meta=...)` support. Targeted JUnit SHA-256
`05b2bc5449da6b02e7940d70d4ffabc2b064b7674b1c997b1aff903213063eeb`.
Hosted Core Python 3.10 rejected hand-edited generated API docs. The catalog
example now lives in the authored Runtime guide.

At pushed head `8eb30213cc6e0250857b071125ab5aa7bc127b53`, the combined
Linux selection passed 481 tests, skipped 27 and deselected 4 (exit 0,
JUnit SHA-256 `03a84879f5963e2964d9bd360d3fa2a8fee7c0cb49c397b46222550985e88d5c`).
Both templates passed the public Linux source `package build` path.
Rattler/UV ZIP SHA-256 `f080c9356a9553d46f33f4826570df315575838dda527ff2d0c927c437a5b353`.
UV-native ZIP SHA-256 `37314d47c4f3d4e0940a90dde1f5c5238ee1cba7b722dfa903412cf0ef0927cd`.
The Core `invoke docs --check` gate also passed locally.

Whole-branch Astra review of `1d62ce94c84124c519d953fead431f7c0a56ca7e`
reported two functional findings. During artifact import and worker launch
Runtime could inherit the parent RCC home. Core rejected a nested Pydantic
field name that discovery advertised when that field had an alias. The
coordinator reproduced the alias failure through Runtime and applied the
Actions-home binding and nested-name fix. The Core and Runtime focused reruns
passed 21 and 93 tests respectively. The rebuilt Core 1.1.1 wheel SHA-256 is
`09a387b2ee64539f08c6c8a04644e84662dd696ac7f13771586248823b02ce46`.
The Core and Runtime JUnit SHA-256 values are
`418e4608244bf7dbf7402b69bfaebd8701650f990af44ea07ae421db6fa3a64a`
and `f08263f5a548e518233cad390d9f8aad50af4bfd108ef1deff9205c626a745d5`.

On the source follow-up to `8eb30213`, the pinned Poetry 2.1.1 command
`poetry build --format wheel --output <owned>` in `action_server/` exited
0. The CPython 3.12 Linux x64 Runtime 1.2.0 wheel SHA-256 was
`abbc2407d206d299e38f636b255d3971dd69199936de17177de55a91685dd680`.
Installing it with `python -m pip install --no-deps --target <owned> <wheel>`
reused the prepared dependencies and rebuilt local Core 1.1.1.
The installed RCC binary reported 18.20.0 and matched the official Linux x64
digest above. Installed `action-server version` and
`action-server new list-templates --json` exited 0. With inherited proxy
variables unset for loopback, the installed-wheel pytest selection
`test_core_annotated_list_compatibility.py test_catalog_projection.py` exited
0 (12 passed, JUnit SHA-256
`2308f04b53afd0792233202aeadbc3688e306471d9e3dcb3adc6cb1f1f15c912`).
The earlier local-provider artifact vertical exited 1 during acquisition
because RCC rejected the trust attachment. The isolated provider replay used
official RCC 18.20.0 with distinct Actions, Robots and parent RCC homes.
`python -m pytest -o addopts= -q tests/action_server_tests/test_current_candidate_import_rollback.py::test_current_candidate_failed_reload_keeps_last_good_action_usable`
passed in 36.95 seconds (exit 0). Publish, acquire and all nine discovery and
worker `exec` launches selected the Actions home. The last good action ran
after a rejected reload, the repaired action ran, and the server exited
naturally after shutdown. JUnit SHA-256
`003c4d2df9a2b6e7951f45ba7494b77970c941b6b7d7312f4ec51eab6c895796`.
Lifecycle receipt SHA-256
`134f0d8bdbc6396926cbd9b4b7077cbaca516358299cb0c177c35d8b918871b0`.
That receipt records a dirty producer based on `8eb30213`. The later installed
wheel replay used clean commit `a005cbb54bed1d82d1534413ed6a7bd55780874e`.
The wheel SHA-256 was
`097793e4fb781c34c8bd2d4b0226d59133021cc6d2866ecd6c9270713bc26a41`.
The rollback and catalog/Core selection exited 0 (40 passed, JUnit SHA-256
`a344896ee876566a2c2055e8657a8efce4c43b13af8495fb5abdd41bcaafc980`).
Rollback receipt SHA-256
`7a7e12142a0cb241547d3ac737bc54f437abc8d294eb3aa34d906fe652f53014`.

An Astra re-review of `e7e41f9b8c7e9b101415d9ab9e3c57c1d22911dc` cleared the
RCC-home and nested-field defects. It found that datadirs with an existing
ordinary reservation for a new catalog builtin could fail to start. The
follow-up preserves the historical owner, suppresses the conflicting builtin,
and keeps the direct inventory available. The six upgrade regression cases
failed at the reviewed head and passed with the repair. The combined alias
history, projection and repeated-directory CLI tests exited 0 (43 passed,
JUnit SHA-256 `14e1155eb6a41b8a39cc822281c2ed0a6b25337388e634d30d748ec0cb33c7b8`).
The next Astra re-review confirmed clean-wheel rollback and found one further
case. A same-named contender could displace the original owner's bare tool
even while the owner was still active. The regression now covers coexistence
and retirement in both listing modes. The original keeps its exact name while
admitted and the contender keeps its qualified name when the original retires.
The six coexistence cases failed before the repair. The alias-history,
projection, and repeated-directory CLI rerun exited 0 (43 passed, JUnit
SHA-256 `3ca168211fed6a625b01b82e497f8e245196de5df1c47044bae9a0e42bb94216`).

The [invoice CI job on `a005cbb5`](https://github.com/joshyorko/actions/actions/runs/46767288320/job/143071271571)
passed RCC acquisition and the 160-case managed subgate. Four Foundry tests
failed on SQLite and PostgreSQL because the expected inventory omitted the
generic discovery tools. The diagnostic ZIP matched SHA-256
`584120fe67e7cb5a7c9a54670b944578a3c180033d76b9db919010e52daf75ad`.
The tests now assert caller-specific native inventory alongside the builtins,
keep Canvas UI metadata scoped to Canvas tools, and check that anonymous
catalog search returns no Invoice Canvas capability. The affected transport
and wiring selection passed all 15 cases on the configured backends
(exit 0, JUnit SHA-256 `af09a27ecbed6a359a184b4c8ac35fd5bf137ce3d205b211d4cf35a903adec8e`).
The full hosted invoice gate must still run on the updated PR head.

The Astra review of `2f6df212` passed historical MCP ownership and verified
the installed wheel against the commit blobs. It found that an existing Core
regression imported a removed private helper. The test now exercises the
current raw-type conversion and rejection contract alongside the unchanged
public schema golden. In `actions/`, `python -m pytest -o addopts= -p no:cacheprovider -q tests/actions_tests/test_actions_custom_data_models.py tests/actions_core_tests/test_collect_tasks.py`
exited 0 with 27 passes (JUnit SHA-256
`ef9a6edf897e4b6cc672950eeb4664f48507a0237f1a946e75f55927bf0a32f2`).
The full Core suite in the prepared Linux CPython 3.12 environment
(`python -m pytest -o addopts= -p no:cacheprovider -q` in `actions/`)
exited 0 with 486 passes and five skips. JUnit SHA-256
`6abf7aac670a3b49fcaae547659590e5dad3c998b5d6080becfa82b22a9cb6bf`.

The Antigravity reviewer executed Gemini 4 Neon High at `2f6df212` and
verified the wheel and historical ownership. Its HOLD also identified stale
HTTP auth and OpenAPI inventories, release-line metadata, template pins,
native and watched-reload MCP test inventories, and catalog input edge cases.
The HTTP routes are listed under the protected inventory and exercised by
early denial. The invoice and managed audience tests confirm the discovery
tools expose no caller-specific native capability. The follow-up also omits
unencodable projected schemas and gives nonempty punctuation queries exact
matching semantics. The possible RCC staging conflict was reviewed against
the compiler lifecycle. A fresh build creates a private home; prepared
environments skip publication and do not stage provider configuration.
The repaired auth inventory, early-denial, OpenAPI, reload, catalog projection
and active-contract selection passed all 92 tests (exit 0, JUnit SHA-256
`7fcc3c0d8abb6498a58445ae66433a8cacfdbc5b0a8282a3af4cfeb1a7216143`).
This includes clean wheel installation and both uninstall orders.
The Astra review of `ae1fbdd0` verified the Core repair and exact paired
wheels, then found two guarded-provider preflight defects. PyPI equality
pins now use PEP 440 version parsing and only the first layer can supply the
interpreter pin. The pip and UV post-release cases failed before repair.
The provider, template and active-contract selection passed 126 tests with
one skip and one deselection (exit 0, JUnit SHA-256
`f8736d4586564699fa7b3b60d0f99eb915bb92f01055b00c5e4fbc92230f8cb6`).
The Astra re-review of `883fbbc7` verified those cases and found metadata,
shorthand and inherited-lock parity gaps. The next repair covers epoch pins in
both metadata analyzers, a required shorthand owner, downstream UV version
conflicts, and managed shorthand development-dependency rejection. In
`action_server/`, the provider, package conversion, templates and compiler
selection passed 85 tests with one skip (exit 0, JUnit SHA-256
`dba049834a45818367e0ba44a75c891b3bdbbd125939a3700252bed9baa8cc73`).
The Astra review at `acf2c9dd` confirmed those repairs and identified two
remaining RCC 18.20.0 pin-validation mismatches. The follow-up uses the pinned
UV target vocabulary and native version and protocol rules. The provider,
package conversion, template and compiler selection passed 87 cases with one
skip (exit 0, JUnit SHA-256
`7191144b66974b83349a035a88240b38ed200ffe6223644b9440d22d44e05dcd`).
The Neon review at `acf2c9dd` identified failing static gates. The follow-up
passed package-local `inv lint` and `inv typecheck` in both `actions/` and
`action_server/`. Markdown lint was unavailable to the optional local hook.
The Astra review of `c1cb0d41` confirmed static closure and found native platform
pin, bundled Windows filename, and catalog suggestion bounds issues. The
targeted follow-up passed 84 tests and skipped the prepared-receipt RCC case
(exit 0, JUnit SHA-256
`a224f42050a3b9bdb7e3f785a6c46ad046290893de65f59a156446dd04a006b2`).
Runtime lint and typecheck passed. The Windows filename test simulates the
platform and leaves actual Windows execution open.
The Astra review at `40ca83a3` verified those repairs and found a PyPI
identity mismatch. The follow-up canonicalizes guarded PyPI names for
duplicate detection and compiler requirements. Runtime lint and typecheck
passed. The provider and compiler selection passed 70 tests with one
opt-in skip (exit 0, JUnit SHA-256
`7bf875ce9784a79e7b5aa7ca1afe586f506cc9c6ae49d3777de1e060718c56f8`).
At `5e3ab184`, Astra found that pip and UV still admitted duplicate pins
into one interpreter. The follow-up shares the PyPI duplicate key across both
installers and keeps the provider in the emitted requirements. The mixed
installer regression failed before the repair. Runtime lint/typecheck passed
and the focused selection recorded 71 passes and one opt-in skip (exit 0,
JUnit SHA-256 `cff56a82f99254113b049ffd85ede856b5afe441b35533b42189ac17aa617995`).
The release-line selection passed nine tests (exit 0, JUnit SHA-256
`5041f0f7803dca211fb56d30b9f37287321dce7c304e99cf2228fe39ce267908`).

The [bounded catalog selection model](evidence/actions-runtime-agent-first-catalog-providers/catalog-selection/CatalogSelection.tla)
uses one caller, one selection, one pending call, and two generations. Run
`statechart CatalogSelection.tla --config <case>.cfg --out <scratch>`.
TLC checked 11 distinct states in the positive configuration (exit 0).
The stale-selection, direct-only, and replacement negative controls each
exited 1 with the expected invariant violation. Model coverage concerns call
admission and captured generation. Runtime tests separately cover callback
replacement, actual authentication, and schema projection.

Worker recheck `node:delegated-task:command%3Amcp%3A77a633ff-6ce3-43a2-a0fe-5ca99b886242%3Adelegate-task%3Aactions-rc-362-recheck-f2e55b7b` independently cleared both findings with five focused tests. Coordinator verified ten cases after the fixes (JUnit SHA-256 `c8316b3aee6d63f0d8b45d286e0c0f40ae864cd8d610b209a6a473c3334f7c77`). Integration commits are `f88a175fbd7a1ea55d6e0177c29a30086b927e15` and `5c9f9abd907cb90453672a656155ce22e05781de`. Installed managed-worker exit and real Windows restart remain pending.

Core review fixes cover trailing dependence on public field names, bounds at the invocation boundary and reused module/class identity. Two added regression cases failed before the fix. The Core collect, argument and server integration contract modules passed 20 tests (JUnit SHA-256 `746babb035ea44b30a62c4375a3d9731845f2ff1b591782a643c296977329e0f`). Runtime source with the rebuilt local Core wheel passed the MCP/HTTP regression, exit 0 (wheel SHA-256 `681531cf3918dba375906da1df59ec1ff2141cde53e104a80cf93a9deecf32ef`, JUnit SHA-256 `59cbff12f323d45c3b63f6f0cf09f4b857effc23857f0e787b31ee47a14939fd`). Recheck task `node:delegated-task:command%3Amcp%3A77a633ff-6ce3-43a2-a0fe-5ca99b886242%3Adelegate-task%3Aactions-rc-365-recheck-7d0afc7f`.

The Core recheck found that Pydantic aliases rejected the public field advertised by discovery. The coordinator enabled wrapper field-name validation and verified 21 focused cases, including the alias regression, exit 0 (JUnit SHA-256 `7113b2263aefaddbc5594dd33b06de332527866195de5c84f57e9af16db92694`). Integration commits `d02e678f0167ae9974871a06d2b9690f160444f2`, `5bb79a6a2812bcdf53fa5b16dca2658cb0b779f6` and `01a8ea8f2476bb12f0988aeb34391542c4cece23`. Poetry 2.1.1 regenerated the Runtime lock after the floor changed. The Core 1.1.1 candidate wheel SHA-256 is `9f42007ee7042e24d1ee6c59fb4f9bcf0d9658d7c500fe8bf8fe3c22f9d4e0af`. Runtime against that installed Core wheel passed the combined profile, timeout, invoice pin, nested MCP/HTTP and repeated-directory tests (38 passed, 98 deselected, exit 0, JUnit SHA-256 `00dbdf05a95b60f631c8ba619351bea4ea19333dc07120b111dc30a2ced3f7e8`). Still requalify on the final five-lane head.

- Canonical file changed: `docs/skills/repository-operations.md`, Manual Runtime release preparation and publication.
- Durable learning: Check the exact Runtime version on both registries before advancing metadata. Stable minor versions fit the current Runtime controller, with the existing protected workflow gates.
- Evidence: `runtime_release_button.py:validate_version` and `check_source`, plus the GitHub release/tag and PyPI version checks above.
- Stale guidance removed: `docs/BUILD_INSTRUCTIONS.md` now matches the toolkit CI's actual previous-stable 18.19.7 lane.
- Remaining uncertainty: Candidate feature acceptance, exact dependency floor and whole-branch qualification are pending.

Upstream disposition: none.
