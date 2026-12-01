# Actions Runtime feature release candidate

## Checkpoint

2026-12-01. GitHub `community` and the initial clean integration checkout both point to `cd5615d913772afea518f0a13ed0593cde284147` (tree `b9144d63348b6098b1585b6869e97c4a2201a5d1`). Integration branch `release/agent-first-catalog-providers` is local. The remote series has no matching branch or open PR. The required destination is one draft PR targeting `community`.

All five implementation worktrees start from that commit. T3 reports Codex `gpt-6-luna` with `reasoningEffort=high` for each dispatch. Each works locally. The coordinator owns all integration, shared version metadata, dependency locks, and PR writes. Review each immutable lane diff before cherry-picking. Reconcile shared CLI, settings, release receipts and guide hunks on the integration branch.

## Implementation and review

| Lane | Owned boundary | T3 task ID | Status | Local commit |
|---|---|---|---|---|
| [#370](https://github.com/joshyorko/actions/issues/370) | RCC pin, adapters, provider manifests and templates | `node:delegated-task:command%3Amcp%3A77a633ff-6ce3-43a2-a0fe-5ca99b886242%3Adelegate-task%3Aactions-rc-cd5615d-lane-370` | Running | Pending |
| [#371](https://github.com/joshyorko/actions/issues/371) | MCP/HTTP catalog and exact dispatch | `node:delegated-task:command%3Amcp%3A77a633ff-6ce3-43a2-a0fe-5ca99b886242%3Adelegate-task%3Aactions-rc-cd5615d-lane-371` | Running | Pending |
| [#359](https://github.com/joshyorko/actions/issues/359) | RCC profile wrapper and env CLI | `node:delegated-task:command%3Amcp%3A77a633ff-6ce3-43a2-a0fe-5ca99b886242%3Adelegate-task%3Aactions-rc-cd5615d-lane-359` | Implemented and verified locally. Independent review running. | `0ae144b10e646bbadec64053cd985be3c0ae14ac` |
| [#362](https://github.com/joshyorko/actions/issues/362) | Worker lifecycle and timeout settings/start CLI | `node:delegated-task:command%3Amcp%3A77a633ff-6ce3-43a2-a0fe-5ca99b886242%3Adelegate-task%3Aactions-rc-cd5615d-lane-362` | Running | Pending |
| [#365](https://github.com/joshyorko/actions/issues/365) | Core schemas and Runtime consumer regression | `node:delegated-task:command%3Amcp%3A77a633ff-6ce3-43a2-a0fe-5ca99b886242%3Adelegate-task%3Aactions-rc-cd5615d-lane-365` | Running | Pending |

The overlapping template work in [#357](https://github.com/joshyorko/actions/issues/357) is limited to directly affected provider templates and their docs. [#350](https://github.com/joshyorko/actions/issues/350) is a consumer of the catalog contract. UI redesign is outside this candidate. [#279](https://github.com/joshyorko/actions/issues/279) has a checked-in repeated-directory startup regression in `action_server/tests/action_server_tests/test_cli_multi_package_sync.py`; rerun it on this candidate along with additive import, rollback and alias ownership controls.

## Release and qualification gates

| Gate | Status | Evidence or required next evidence |
|---|---|---|
| Base provenance | PASS | GitHub community SHA equals clean local HEAD. |
| Runtime version | PASS (selection) | 1.2.0 is valid for the current stable-version parser and is unused. GitHub release/tag and PyPI version endpoints returned 404. The candidate manifest, module, verifier, changelog and invoice example use 1.2.0. Validate this metadata with the integrated suites. |
| Core dependency and release order | NOT TESTED | Decide after the #365 consumer reproduction. If Runtime requires a new Core, stage exact candidate bytes in PR gates and publish Core first through its authorized workflow before the official Runtime preparation/publication sequence. |
| RCC official assets | PARTIAL | GitHub release API lists stable RCC 18.20.0 and its asset digests. Published index bytes match SHA-256 `c0dac21c482c63e0fc8e1cc02bcce967d17643c364bfa3aad71744250708688b` and list the five supported RCC targets under `tested`. Local Linux x64 bytes match `b771816ae1f051528867ea4f9ee4fbdc1f47220203b79f083e7b7dc2e22fb72b`. Build provenance, remaining assets and installed candidate checks are pending #370. |
| Focused regressions and independent lane review | NOT TESTED | Exact lane SHA, commands and exit statuses on receipt. |
| Whole-branch Astra 6.2 High review and bounded verification | NOT TESTED | Review the integrated head and retain reproducible negative controls. See the existing model baseline below. |
| Source suites, SQLite/PostgreSQL, Canvas, managed Work Items | NOT TESTED | Run repository release gates in bounded sequence. |
| Installed candidate wheel, native, platform/ARM64 and ABI | NOT TESTED | Record exact Runtime/Core/RCC versions, artifact hashes, test logs and missed platform cells. |
| Templates, user docs and changelog | NOT TESTED | Qualify generated projects and consistency of release metadata. |
| Hosted CI | NOT TESTED | Link each required check to the exact draft head and run attempt. |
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
- Independent review task `node:delegated-task:command%3Amcp%3A77a633ff-6ce3-43a2-a0fe-5ca99b886242%3Adelegate-task%3Aactions-rc-359-review-0ae144b1` is running against the immutable lane commit. Integrated RCC 18.20.0, wheel, frozen and Windows corporate-network acceptance remain unverified.
- Canonical guidance in `docs/skills/repository-operations.md` covers target resolution, profile import validation and secret-free status. The operator guide `action_server/docs/guides/08-clean-tools-caches.md` documents the verified CLI.

## Documentation receipts

- Canonical file changed: `docs/skills/repository-operations.md`, Manual Runtime release preparation and publication.
- Durable learning: Check the exact Runtime version on both registries before advancing metadata. Stable minor versions fit the current Runtime controller, with the existing protected workflow gates.
- Evidence: `runtime_release_button.py:validate_version` and `check_source`, plus the GitHub release/tag and PyPI version checks above.
- Stale guidance removed: `docs/BUILD_INSTRUCTIONS.md` now matches the toolkit CI's actual previous-stable 18.19.7 lane.
- Remaining uncertainty: Candidate feature acceptance, exact dependency floor and whole-branch qualification are pending.

Upstream disposition: none.
