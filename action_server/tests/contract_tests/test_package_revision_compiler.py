"""Contract tests for immutable package-revision compiler inputs."""

from __future__ import annotations

import hashlib
import importlib.util
import json
import os
import subprocess
import sys
import tomllib
from dataclasses import replace
from pathlib import Path

import pytest
from jsonschema import Draft202012Validator

from actions.server.deployments import canonical, source_manifest
from actions.server.deployments.package_revision_compiler import (
    PackageCompilationPolicy,
    PinnedRccPackageBuildExecutor,
    PreparedRccEnvironment,
    RccBuildIdentity,
    TrustedDeveloperExecutionAdmission,
    _extract_json_object,
    _parse_rcc_exec_result,
    _validate_package_inputs,
    compile_generated_python_action,
    load_prepared_rcc_environment,
    snapshot_source_entries,
    stage_source_snapshot,
    verify_compilation_outcome,
    verify_compiled_package_revision,
)

REPOSITORY_ROOT = Path(__file__).resolve().parents[3]
PACKAGE_SCHEMA = REPOSITORY_ROOT / "docs/design/package-revision-v1.schema.json"


def _entry(path: str, content: bytes) -> source_manifest.SuppliedSourceEntry:
    return source_manifest.SuppliedSourceEntry(path, "file", content, 0o644)


def _canonical_digest(value: object) -> str:
    payload = canonical.canonicalize_json(
        json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode()
    )
    return "sha256:" + hashlib.sha256(payload).hexdigest()


def _generated_action_entries(action_source: bytes | None = None) -> list:
    if action_source is None:
        action_source = (
            b"from actions import action\n\n"
            b"@action\n"
            b"def generated_echo(value: str) -> str:\n"
            b"    return value\n"
        )
    return [
        _entry(
            "package.yaml",
            b"name: generated-fixture\n"
            b"description: One synthetic generated Action\n"
            b"dependencies:\n"
            b"  conda-forge:\n"
            b"    - python=3.12\n"
            b"  pypi:\n"
            b"    - actions-core=1.0.2\n",
        ),
        _entry("generated_actions.py", action_source),
        _entry(
            "tests/test_generated_action.py",
            b"import unittest\n"
            b"from generated_actions import generated_echo\n\n"
            b"class GeneratedActionTest(unittest.TestCase):\n"
            b"    def test_echo(self):\n"
            b"        self.assertEqual(generated_echo(value='synthetic'), 'synthetic')\n",
        ),
    ]


def test_vertical_exact_pin_passes_compiler_and_rejects_published_version():
    helper_path = (
        REPOSITORY_ROOT / "developer/tests/prepare_internal_child_real_vertical_rcc.py"
    )
    spec = importlib.util.spec_from_file_location(
        "vertical_preparation_compiler_test", helper_path
    )
    assert spec and spec.loader
    helper = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = helper
    spec.loader.exec_module(helper)

    candidate_hash = "0123456789abcdef" + "0" * 48
    core_project = tomllib.loads(
        (REPOSITORY_ROOT / "actions/pyproject.toml").read_text()
    )
    core_version = core_project["tool"]["poetry"]["version"]
    version = helper._source_bound_test_version(core_version, candidate_hash)
    manifest = (
        "name: actions340-real-vertical-action\n"
        "description: Actions 340 real child vertical Action\n"
        "dependencies:\n"
        "  conda-forge:\n"
        "    - python=3.12.15\n"
        "    - pip=24\n"
        "  pypi:\n"
        f"    - actions-core={version}\n"
    ).encode()

    helper._validate_action_manifest(manifest, version)
    with pytest.raises(ValueError, match="exactly pin"):
        helper._validate_action_manifest(manifest, core_version)


class _FakeCompilerExecutor:
    rcc_version = "v18.20.0"

    def __init__(self, fail_phase: str | None = None) -> None:
        self.fail_phase = fail_phase
        self.calls: list[str] = []

    def _fail_if(self, phase: str) -> None:
        self.calls.append(phase)
        if self.fail_phase == phase:
            raise RuntimeError(f"synthetic {phase} failure at /private/worktree")

    def build_environment(
        self, package_yaml: Path, workspace: Path
    ) -> RccBuildIdentity:
        self._fail_if("build")
        return RccBuildIdentity(
            specification_digest="sha256:" + "a" * 64,
            artifact_digest="sha256:" + "b" * 64,
        )

    def import_action(
        self, build: RccBuildIdentity, package_dir: Path, workspace: Path
    ) -> dict:
        self._fail_if("import")
        return {
            "actions_spec_version": "v2",
            "actions": [
                {
                    "name": "generated_echo",
                    "file": str(package_dir / "generated_actions.py"),
                    "input_schema": {
                        "type": "object",
                        "properties": {"value": {"type": "string"}},
                        "required": ["value"],
                    },
                    "output_schema": {"type": "string"},
                }
            ],
        }

    def run_tests(
        self, build: RccBuildIdentity, package_dir: Path, workspace: Path
    ) -> None:
        self._fail_if("test")


def _compilation_policy() -> PackageCompilationPolicy:
    return PackageCompilationPolicy(
        package_id="generated-fixture",
        logical_name="Generated fixture",
        actions_runtime_range=">=1.0.3,<2.0.0",
        actions_core_range=">=1.0.2,<2.0.0",
    )


def _compile_with_fake(
    *, fail_phase: str | None = None, action_source: bytes | None = None
):
    executor = _FakeCompilerExecutor(fail_phase)
    outcome = compile_generated_python_action(
        _generated_action_entries(action_source),
        _compilation_policy(),
        protected_input_names=["package.yaml"],
        admission=TrustedDeveloperExecutionAdmission.TRUSTED,
        executor=executor,
    )
    return outcome, executor


def test_source_snapshot_digest_is_order_independent_and_idempotent() -> None:
    entries = [
        _entry("action.py", b"def generated_action():\n    return 'synthetic'\n"),
        _entry("package.yaml", b"spec-version: v2\n"),
    ]

    first = snapshot_source_entries(entries, protected_input_names=["package.yaml"])
    replay = snapshot_source_entries(
        reversed(entries), protected_input_names=["package.yaml"]
    )

    assert first.inventory.canonical_json == replay.inventory.canonical_json

    assert first.digest == replay.digest
    assert first.digest == (
        "sha256:" + hashlib.sha256(first.inventory.canonical_json).hexdigest()
    )
    assert [(file.path, file.mode, file.content) for file in first.files] == [
        ("action.py", 0o644, b"def generated_action():\n    return 'synthetic'\n"),
        ("package.yaml", 0o644, b"spec-version: v2\n"),
    ]


def test_managed_compiler_rejects_guarded_development_dependencies():
    entries = _generated_action_entries()
    entries[0] = _entry(
        "package.yaml",
        b"spec-version: v2\nname: fixture\ndescription: fixture\n"
        b"dependencies: rcc-provider-plan-v1\n"
        b"rcc:\n  schema-version: 1\n"
        b"  package-managers: {conda: uv-runtime, pypi: uv}\n"
        b"  dependencies: {conda-forge: [python=3.12.11], pypi: [example==1.0]}\n"
        b"  dev-dependencies: {pypi: [pytest==8.4.0]}\n",
    )
    snapshot = snapshot_source_entries(entries, protected_input_names=["package.yaml"])
    with pytest.raises(ValueError, match="reject development dependencies"):
        _validate_package_inputs(snapshot)


def test_managed_compiler_retains_guarded_provider_plan_identity():
    provider_package = (
        b"spec-version: v2\n"
        b"name: generated-fixture\n"
        b"description: One synthetic generated Action\n"
        b"dependencies: rcc-provider-plan-v1\n"
        b"rcc:\n"
        b"  schema-version: 1\n"
        b"  layers:\n"
        b"    - provider: uv-runtime\n"
        b"      packages: [python=3.12.11]\n"
        b"    - provider: uv\n"
        b"      packages: [actions_core==1.1.0]\n"
    )
    entries = _generated_action_entries()
    entries[0] = _entry("package.yaml", provider_package)
    snapshot = snapshot_source_entries(entries, protected_input_names=["package.yaml"])

    requirements = _validate_package_inputs(snapshot)

    assert requirements == (
        {
            "kind": "python-package",
            "name": "actions-core",
            "constraint": "==1.1.0",
            "provider": "uv",
        },
        {
            "kind": "python-version",
            "name": "python",
            "constraint": "==3.12.11",
            "provider": "uv-runtime",
        },
    )


def test_managed_compile_preserves_provider_and_channel_in_runtime_plan():
    entries = _generated_action_entries()
    entries[0] = _entry(
        "package.yaml",
        b"spec-version: v2\n"
        b"name: generated-fixture\n"
        b"description: One synthetic generated Action\n"
        b"dependencies: rcc-provider-plan-v1\n"
        b"rcc:\n"
        b"  schema-version: 1\n"
        b"  layers:\n"
        b"    - provider: rattler\n"
        b"      channels: [approved-default]\n"
        b"      packages: [python=3.12.15, zlib=1.3.2]\n"
        b"    - provider: uv\n"
        b"      packages: [actions-core==1.1.0]\n",
    )

    outcome = compile_generated_python_action(
        entries,
        _compilation_policy(),
        protected_input_names=["package.yaml"],
        admission=TrustedDeveloperExecutionAdmission.TRUSTED,
        executor=_FakeCompilerExecutor(),
    )

    assert outcome.compiled_package is not None, repr(outcome.receipt)
    verify_compiled_package_revision(outcome.compiled_package)
    manifest = json.loads(outcome.compiled_package.manifest_json)
    Draft202012Validator(json.loads(PACKAGE_SCHEMA.read_text())).validate(manifest)
    requirements = manifest["runtimePlans"][0]["environmentRequirements"]
    assert {
        "kind": "python-version",
        "name": "python",
        "constraint": "==3.12.15",
        "provider": "rattler",
        "channels": ["approved-default"],
    } in requirements
    assert {
        "kind": "python-package",
        "name": "actions-core",
        "constraint": "==1.1.0",
        "provider": "uv",
    } in requirements


@pytest.mark.parametrize(
    "rcc_layer,changed_layer",
    [
        (
            "    - provider: rattler\n      channels: [approved-default]\n      packages: [python=3.12.15, zlib=1.3.2]\n    - provider: uv\n      packages: [actions-core==1.1.0]\n",
            "    - provider: rattler\n      channels: [unrelated-channel]\n      packages: [python=3.12.15, zlib=1.3.2]\n    - provider: uv\n      packages: [actions-core==1.1.0]\n",
        ),
        (
            "    - provider: micromamba\n      channels: [conda-forge]\n      packages: [python=3.12.15]\n    - provider: pip\n      packages: [actions-core==1.1.0]\n",
            "    - provider: micromamba\n      channels: [conda-forge]\n      packages: [python=3.12.15]\n    - provider: pip\n      packages: [actions-core==1.1.1]\n",
        ),
    ],
)
def test_managed_provider_channel_and_pin_changes_change_normalized_identity(
    tmp_path, rcc_layer, changed_layer
):
    from actions.server._rcc_runtime_adapter import environment_spec_fingerprint

    def write(name: str, layer: str) -> Path:
        path = tmp_path / name
        path.write_text(
            "spec-version: v2\ndependencies: rcc-provider-plan-v1\nrcc:\n"
            "  schema-version: 1\n  layers:\n" + layer
        )
        return path

    current = write("current.yaml", rcc_layer)
    changed = write("changed.yaml", changed_layer)

    assert environment_spec_fingerprint(current) != environment_spec_fingerprint(
        changed
    )


def test_prepared_rcc_metadata_keeps_18_19_12_rollback_readable(tmp_path):
    prepared = PreparedRccEnvironment(
        robocorp_home=tmp_path.resolve(),
        package_yaml_digest="sha256:" + "a" * 64,
        build_identity=RccBuildIdentity(
            specification_digest="sha256:" + "b" * 64,
            artifact_digest="sha256:" + "c" * 64,
        ),
        rcc_version="v18.19.12",
    )

    assert prepared.rcc_version == "v18.19.12"


def test_source_snapshot_digest_changes_when_selected_bytes_change() -> None:
    first = snapshot_source_entries(
        [_entry("action.py", b"def generated_action(): return 'one'\n")],
        protected_input_names=[],
    )
    changed = snapshot_source_entries(
        [_entry("action.py", b"def generated_action(): return 'two'\n")],
        protected_input_names=[],
    )

    assert first.digest != changed.digest


@pytest.mark.parametrize(
    "path", ["../action.py", "/action.py", "nested\\action.py", "a//action.py"]
)
def test_source_snapshot_rejects_traversal_and_invalid_paths(path: str) -> None:
    with pytest.raises(ValueError):
        snapshot_source_entries(
            [_entry(path, b"def generated_action(): pass\n")],
            protected_input_names=[],
        )


def test_source_snapshot_requires_protected_inputs_to_be_selected() -> None:
    with pytest.raises(ValueError, match="protected input"):
        snapshot_source_entries(
            [_entry("action.py", b"def generated_action(): pass\n")],
            protected_input_names=["package.yaml"],
        )


def test_source_snapshot_bounds_protected_input_names() -> None:
    with pytest.raises(
        ValueError, match="protected input names exceed the entry limit"
    ):
        snapshot_source_entries(
            [_entry("action.py", b"def generated_action(): pass\n")],
            protected_input_names=["action.py"] * 33,
        )


def test_compiler_emits_schema_conformant_immutable_package_and_plan() -> None:
    outcome, _executor = _compile_with_fake()

    assert outcome.compiled_package is not None
    manifest = json.loads(outcome.compiled_package.manifest_json)
    Draft202012Validator(json.loads(PACKAGE_SCHEMA.read_text())).validate(manifest)
    assert manifest["schemaVersion"] == "actions.package-revision/v1-draft"
    assert manifest["capabilities"][0]["kind"] == "action"
    assert manifest["capabilities"][0]["id"] == "action.generated_echo"
    assert manifest["capabilities"][0]["mode"] == "none"
    assert manifest["capabilities"][0]["allowOutputs"] is False
    assert manifest["runtimePlans"][0]["runtimeKind"] == "rcc"
    assert manifest["sourceArtifact"]["mediaType"] == (
        "application/vnd.actions.package-source+zip"
    )
    compiled = outcome.compiled_package
    expected_source_artifact_digest = (
        "sha256:" + hashlib.sha256(compiled.source_archive).hexdigest()
    )
    assert compiled.source_artifact_digest == expected_source_artifact_digest
    assert manifest["sourceArtifact"]["digest"] == expected_source_artifact_digest
    assert manifest["sourceArtifact"]["byteLength"] == len(compiled.source_archive)
    assert compiled.source_inventory_digest.startswith("sha256:")
    assert (
        compiled.runtime_plan_header.plan_digest.root
        == manifest["runtimePlans"][0]["digest"]
    )
    assert b"/private/worktree" not in compiled.manifest_json
    assert (
        manifest["identity"]["compilerNormalizationVersion"]
        == "actions-foundry-normalizer/v1-draft"
    )

    runtime_plan = manifest["runtimePlans"][0]
    runtime_plan_without_digest = dict(runtime_plan)
    runtime_plan_without_digest.pop("digest")
    assert runtime_plan["digest"] == _canonical_digest(
        ["actions.runtime-plan/v1-draft", runtime_plan_without_digest]
    )
    assert json.loads(compiled.runtime_plan_payload) == runtime_plan_without_digest

    package_preimage = json.loads(compiled.manifest_json)
    package_revision_digest = package_preimage["identity"].pop("revisionDigest")
    assert package_revision_digest == _canonical_digest(
        ["actions.package-revision/v1-draft", package_preimage]
    )
    assert compiled.package_revision_id.root == package_revision_digest

    adapter_payload = json.loads(compiled.adapter_specification_payload)
    assert adapter_payload["entrypoint"] == {
        "module": "generated_actions",
        "actionName": "generated_echo",
    }
    assert runtime_plan["adapterSpecification"]["payloadDigest"] == (
        "sha256:" + hashlib.sha256(compiled.adapter_specification_payload).hexdigest()
    )
    assert json.loads(compiled.input_schema_payload)["type"] == "object"
    assert json.loads(compiled.output_schema_payload)["type"] == "string"
    assert verify_compilation_outcome(outcome) is compiled


def test_capability_execution_mode_and_output_policy_are_revision_preimage() -> None:
    outcome, _executor = _compile_with_fake()
    assert outcome.compiled_package is not None
    compiled = outcome.compiled_package
    baseline = json.loads(compiled.manifest_json)
    expected = baseline["identity"].pop("revisionDigest")
    assert expected == compiled.package_revision_id.root
    assert expected == _canonical_digest(
        ["actions.package-revision/v1-draft", baseline]
    )

    for field, replacement in (("mode", "automatic"), ("allowOutputs", True)):
        changed = json.loads(compiled.manifest_json)
        preimage = json.loads(compiled.manifest_json)
        recorded = preimage["identity"].pop("revisionDigest")
        changed["capabilities"][0][field] = replacement
        changed_preimage = json.loads(
            canonical.canonicalize_json(
                json.dumps(changed, ensure_ascii=False, separators=(",", ":")).encode()
            )
        )
        changed_digest = changed_preimage["identity"].pop("revisionDigest")
        assert recorded == expected
        assert (
            _canonical_digest(["actions.package-revision/v1-draft", changed_preimage])
            != expected
        )
        tampered = replace(
            compiled,
            manifest_json=canonical.canonicalize_json(
                json.dumps(changed, ensure_ascii=False, separators=(",", ":")).encode()
            ),
        )
        assert changed_digest == expected
        with pytest.raises(ValueError, match="integrity check failed"):
            verify_compiled_package_revision(tampered)


def test_compiled_package_verifier_rejects_source_archive_tampering() -> None:
    outcome, _executor = _compile_with_fake()
    assert outcome.compiled_package is not None

    tampered = replace(
        outcome.compiled_package,
        source_archive=outcome.compiled_package.source_archive + b"tampered",
    )
    with pytest.raises(ValueError, match="integrity check failed"):
        verify_compiled_package_revision(tampered)


def test_compiled_package_verifier_rejects_runtime_plan_payload_tampering() -> None:
    outcome, _executor = _compile_with_fake()
    assert outcome.compiled_package is not None

    tampered = replace(
        outcome.compiled_package,
        runtime_plan_payload=outcome.compiled_package.runtime_plan_payload + b" ",
    )
    with pytest.raises(ValueError, match="integrity check failed"):
        verify_compiled_package_revision(tampered)


def test_compilation_outcome_verifier_requires_all_success_phases() -> None:
    outcome, _executor = _compile_with_fake()
    assert outcome.compiled_package is not None
    incomplete = replace(
        outcome,
        receipt=replace(outcome.receipt, test_status="not-run"),
    )

    with pytest.raises(ValueError, match="all compiler phases"):
        verify_compilation_outcome(incomplete)


def test_prepared_rcc_receipt_round_trips_and_binds_exact_manifest(
    tmp_path: Path,
) -> None:
    package_yaml = _generated_action_entries()[0].content
    prepared = PreparedRccEnvironment(
        robocorp_home=tmp_path / "prepared-home",
        package_yaml_digest="sha256:" + hashlib.sha256(package_yaml).hexdigest(),
        build_identity=RccBuildIdentity(
            specification_digest="sha256:" + "a" * 64,
            artifact_digest="sha256:" + "b" * 64,
        ),
    )
    receipt_path = tmp_path / "prepared-rcc.json"
    receipt_path.write_bytes(prepared.to_receipt_bytes())

    assert load_prepared_rcc_environment(receipt_path) == prepared

    changed_yaml = tmp_path / "changed-package.yaml"
    changed_yaml.write_bytes(package_yaml + b"# changed\n")
    with pytest.raises(RuntimeError, match="manifest identity mismatch"):
        PinnedRccPackageBuildExecutor(prepared).build_environment(
            changed_yaml, tmp_path / "workspace"
        )


def test_prepared_rcc_child_environment_stays_sanitized(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HTTPS_PROXY", "http://proxy.example.invalid:8080")
    monkeypatch.setenv("RCC_ACCOUNT", "synthetic-account")
    prepared = PreparedRccEnvironment(
        robocorp_home=tmp_path / "prepared-home",
        package_yaml_digest="sha256:" + "c" * 64,
        build_identity=RccBuildIdentity(
            specification_digest="sha256:" + "a" * 64,
            artifact_digest="sha256:" + "b" * 64,
        ),
    )
    executor = PinnedRccPackageBuildExecutor(prepared)
    executor._rcc_home = prepared.robocorp_home

    child_environment = executor._child_environment(tmp_path)

    assert child_environment["RCC_NO_BUILD"] == "1"
    assert child_environment["HOME"] == str(prepared.robocorp_home)
    if sys.platform.startswith("linux"):
        child_path = child_environment["PATH"].split(os.pathsep)
        assert "/usr/sbin" in child_path
        assert "/sbin" in child_path
    assert not any("proxy" in name.casefold() for name in child_environment)
    assert not any("account" in name.casefold() for name in child_environment)


def test_compiler_uses_windows_bundle_filename(monkeypatch):
    import sys

    monkeypatch.setattr(sys, "platform", "win32")
    assert PinnedRccPackageBuildExecutor()._rcc_binary.name == "rcc-18.20.0.exe"


def test_provider_build_transport_settings_are_scoped_to_rcc_publish(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("RCC_ENDPOINT_CONDA", "https://channel.example/repository")
    monkeypatch.setenv("HTTPS_PROXY", "http://proxy.example.invalid:8080")
    monkeypatch.setenv("RCC_ACCOUNT", "synthetic-account")
    executor = PinnedRccPackageBuildExecutor()
    executor._rcc_home = tmp_path / "rcc-home"

    child_environment = executor._child_environment(tmp_path)
    build_environment = executor._provider_build_environment(tmp_path)

    assert "HTTPS_PROXY" not in child_environment
    assert (
        build_environment["RCC_ENDPOINT_CONDA"] == "https://channel.example/repository"
    )
    assert build_environment["HTTPS_PROXY"] == "http://proxy.example.invalid:8080"
    assert "RCC_ACCOUNT" not in build_environment


def test_provider_build_rejects_tls_downgrade(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("CONDA_SSL_VERIFY", "false")
    executor = PinnedRccPackageBuildExecutor()
    executor._rcc_home = tmp_path / "rcc-home"

    with pytest.raises(ValueError, match="disabled TLS verification"):
        executor._provider_build_environment(tmp_path)


@pytest.mark.parametrize("phase", ["import", "test"])
def test_compiler_helpers_restore_private_home_before_user_import(
    tmp_path, monkeypatch, phase
):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    cache = tmp_path / "cache"
    cache.mkdir()
    executor = PinnedRccPackageBuildExecutor()
    executor._rcc_home = cache
    executor._create_execution_dirs(workspace)
    package = workspace / "package"
    package.mkdir()
    private_home = workspace / "home"
    prefix = (
        "import os\n"
        "from pathlib import Path\n"
        f"assert Path(os.environ['HOME']) == Path({str(private_home)!r})\n"
        "(Path(os.environ['HOME']) / 'user-imported').write_text('private')\n"
    ).encode()
    for entry in _generated_action_entries():
        target = package / entry.path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(
            prefix + entry.content
            if entry.path == "generated_actions.py"
            else entry.content
        )

    def execute(build, package_dir, directory, command):
        subprocess.run(
            [sys.executable, *command[1:]],
            env=executor._child_environment(directory),
            check=True,
            timeout=30,
        )

    monkeypatch.setattr(executor, "_run_exec", execute)
    build = RccBuildIdentity("sha256:" + "a" * 64, "sha256:" + "b" * 64)
    if phase == "import":
        executor.import_action(build, package, workspace)
    else:
        executor.run_tests(build, package, workspace)
    assert (private_home / "user-imported").read_text() == "private"
    assert not (cache / "user-imported").exists()


def test_prepared_rcc_keeps_pinned_artifact_when_live_cache_changes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    package_yaml = tmp_path / "package.yaml"
    package_yaml.write_bytes(_generated_action_entries()[0].content)
    home = tmp_path / "prepared-home"
    home.mkdir()
    (home / "runtime-created-cache").write_bytes(b"benign runtime cache")
    build = RccBuildIdentity(
        specification_digest="sha256:" + "a" * 64,
        artifact_digest="sha256:" + "b" * 64,
    )
    prepared = PreparedRccEnvironment(
        robocorp_home=home,
        package_yaml_digest="sha256:"
        + hashlib.sha256(package_yaml.read_bytes()).hexdigest(),
        build_identity=build,
    )
    executor = PinnedRccPackageBuildExecutor(prepared)
    publications = []

    def run(argv, workspace, *, timeout):
        if argv[-1] == "--version":
            return b"v18.20.0"
        publications.append(argv)
        return json.dumps(
            {
                "specificationDigest": build.specification_digest,
                "artifactDigest": "sha256:" + "c" * 64,
            }
        ).encode()

    monkeypatch.setattr(executor, "_run", run)
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    assert executor.build_environment(package_yaml, workspace) == build
    assert publications == []


def test_prepared_rcc_exec_rejects_changed_artifact_identity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    build = RccBuildIdentity(
        specification_digest="sha256:" + "a" * 64,
        artifact_digest="sha256:" + "b" * 64,
    )
    prepared = PreparedRccEnvironment(
        robocorp_home=tmp_path / "prepared-home",
        package_yaml_digest="sha256:" + "c" * 64,
        build_identity=build,
    )
    prepared.robocorp_home.mkdir()
    executor = PinnedRccPackageBuildExecutor(prepared)
    executor._rcc_home = prepared.robocorp_home

    def run(argv, workspace, *, timeout):
        assert "--no-build" in argv
        assert argv[argv.index("--artifact") + 1] == build.artifact_digest
        return json.dumps(
            {"exitCode": 0, "artifactDigest": "sha256:" + "d" * 64}
        ).encode()

    monkeypatch.setattr(executor, "_run", run)
    with pytest.raises(RuntimeError, match="different artifact identity"):
        executor._run_exec(build, tmp_path, tmp_path, ["python", "-V"])


def test_compiler_outputs_are_idempotent_and_changed_source_changes_identity() -> None:
    first, _first_executor = _compile_with_fake()
    replay, _replay_executor = _compile_with_fake()
    changed, _changed_executor = _compile_with_fake(
        action_source=(
            b"from actions import action\n\n"
            b"@action\n"
            b"def generated_echo(value: str) -> str:\n"
            b"    return value + ' changed'\n"
        )
    )

    assert first.compiled_package is not None
    assert replay.compiled_package is not None
    assert changed.compiled_package is not None
    assert first.compiled_package.manifest_json == replay.compiled_package.manifest_json
    assert (
        first.compiled_package.source_archive == replay.compiled_package.source_archive
    )
    assert first.receipt.to_bytes() == replay.receipt.to_bytes()
    assert b'"sourceInventoryDigest":"sha256:' in first.receipt.to_bytes()
    assert b'"sourceArtifactDigest":"sha256:' in first.receipt.to_bytes()
    assert (
        first.compiled_package.package_revision_id
        != changed.compiled_package.package_revision_id
    )


@pytest.mark.parametrize(
    ("phase", "failure_code"),
    [
        ("build", "rcc_build_failed"),
        ("import", "action_import_failed"),
        ("test", "action_tests_failed"),
    ],
)
def test_compiler_failures_emit_deterministic_sanitized_receipts(
    phase: str, failure_code: str
) -> None:
    first, _first_executor = _compile_with_fake(fail_phase=phase)
    replay, _replay_executor = _compile_with_fake(fail_phase=phase)

    assert first.compiled_package is None
    assert first.receipt.failure_code == failure_code
    assert first.receipt.to_bytes() == replay.receipt.to_bytes()
    expected_phases = {
        "build": ("failed", "not-run", "not-run"),
        "import": ("passed", "failed", "not-run"),
        "test": ("passed", "passed", "failed"),
    }
    assert (
        first.receipt.build_status,
        first.receipt.import_status,
        first.receipt.test_status,
    ) == expected_phases[phase]
    assert b"/private/worktree" not in first.receipt.to_bytes()
    assert b"timestamp" not in first.receipt.to_bytes()


def test_compiler_requires_explicit_trusted_developer_execution_admission() -> None:
    executor = _FakeCompilerExecutor()
    outcome = compile_generated_python_action(
        _generated_action_entries(),
        _compilation_policy(),
        protected_input_names=["package.yaml"],
        admission=None,
        executor=executor,
    )

    assert outcome.compiled_package is None
    assert outcome.receipt.failure_code == "trusted_execution_not_admitted"
    assert executor.calls == []


def test_compiler_rejects_dependency_urls_before_rcc_execution() -> None:
    entries = _generated_action_entries()
    package_yaml = entries[0].content.replace(
        b"actions-core=1.0.2", b"https://example.invalid/actions-core.whl"
    )
    entries[0] = _entry("package.yaml", package_yaml)
    executor = _FakeCompilerExecutor()
    outcome = compile_generated_python_action(
        entries,
        _compilation_policy(),
        protected_input_names=["package.yaml"],
        admission=TrustedDeveloperExecutionAdmission.TRUSTED,
        executor=executor,
    )

    assert outcome.compiled_package is None
    assert outcome.receipt.failure_code == "package_input_invalid"
    assert executor.calls == []


def test_compiler_rejects_wildcard_dependency_pins_before_rcc_execution() -> None:
    entries = _generated_action_entries()
    package_yaml = entries[0].content.replace(
        b"actions-core=1.0.2", b"actions-core=1.0.*"
    )
    entries[0] = _entry("package.yaml", package_yaml)
    executor = _FakeCompilerExecutor()
    outcome = compile_generated_python_action(
        entries,
        _compilation_policy(),
        protected_input_names=["package.yaml"],
        admission=TrustedDeveloperExecutionAdmission.TRUSTED,
        executor=executor,
    )

    assert outcome.compiled_package is None
    assert outcome.receipt.failure_code == "package_input_invalid"
    assert executor.calls == []


def test_compiler_rejects_duplicate_package_yaml_keys_before_rcc_execution() -> None:
    entries = _generated_action_entries()
    entries[0] = _entry(
        "package.yaml",
        b"name: generated-fixture\n"
        b"name: overwritten-fixture\n"
        b"description: Invalid duplicate mapping key\n"
        b"dependencies: {}\n",
    )
    executor = _FakeCompilerExecutor()
    outcome = compile_generated_python_action(
        entries,
        _compilation_policy(),
        protected_input_names=["package.yaml"],
        admission=TrustedDeveloperExecutionAdmission.TRUSTED,
        executor=executor,
    )

    assert outcome.compiled_package is None
    assert outcome.receipt.failure_code == "package_input_invalid"
    assert executor.calls == []


def test_rcc_json_parser_ignores_progress_text_around_result() -> None:
    payload = {
        "specificationDigest": "sha256:" + "a" * 64,
        "artifactDigest": "sha256:" + "b" * 64,
    }
    encoded = json.dumps(payload).encode("utf-8")

    assert (
        _extract_json_object(
            b"Progress: publish started\n" + encoded + b"\nProgress: done\n",
            required_keys=("specificationDigest", "artifactDigest"),
        )
        == payload
    )


def test_rcc_exec_parser_accepts_one_result_with_nested_artifact_identity() -> None:
    payload = {
        "artifactDigest": "sha256:" + "a" * 64,
        "exitCode": 0,
        "verification": {"artifactDigest": "sha256:" + "a" * 64},
    }

    assert _parse_rcc_exec_result(json.dumps(payload).encode()) == payload


@pytest.mark.skipif(
    not os.environ.get("ACTIONS_PACKAGE_COMPILER_PREPARED_RCC_RECEIPT"),
    reason=(
        "set ACTIONS_PACKAGE_COMPILER_PREPARED_RCC_RECEIPT to an exact-manifest "
        "trusted-host cache receipt for the pinned RCC proof"
    ),
)
def test_genuine_generated_action_rcc_build_import_and_test(tmp_path: Path) -> None:
    prepared = load_prepared_rcc_environment(
        Path(os.environ["ACTIONS_PACKAGE_COMPILER_PREPARED_RCC_RECEIPT"])
    )
    outcome = compile_generated_python_action(
        _generated_action_entries(),
        _compilation_policy(),
        protected_input_names=["package.yaml"],
        admission=TrustedDeveloperExecutionAdmission.TRUSTED,
        executor=PinnedRccPackageBuildExecutor(prepared),
        execution_root=tmp_path,
    )

    assert outcome.compiled_package is not None, repr(outcome.receipt)
    manifest = json.loads(outcome.compiled_package.manifest_json)
    Draft202012Validator(json.loads(PACKAGE_SCHEMA.read_text())).validate(manifest)
    assert outcome.receipt.status == "succeeded"
    assert outcome.receipt.failure_code is None
    assert verify_compilation_outcome(outcome) is outcome.compiled_package


@pytest.mark.skipif(sys.platform != "linux", reason="confined staging requires Linux")
def test_staged_source_snapshot_preserves_exact_selected_bytes(tmp_path: Path) -> None:
    source = tmp_path / "source"
    source.mkdir()
    action_bytes = b"def generated_action():\n    return 'synthetic'\n"
    package_bytes = b"spec-version: v2\n"
    (source / "action.py").write_bytes(action_bytes)
    (source / "package.yaml").write_bytes(package_bytes)

    destination = tmp_path / "staged"
    destination.mkdir(mode=0o700)
    destination.chmod(0o700)
    source_fd = os.open(source, os.O_RDONLY | getattr(os, "O_DIRECTORY"))
    destination_fd = os.open(destination, os.O_RDONLY | getattr(os, "O_DIRECTORY"))
    try:
        snapshot = stage_source_snapshot(
            source_fd,
            destination_fd,
            [_entry("action.py", action_bytes), _entry("package.yaml", package_bytes)],
            selected_file_names=["action.py", "package.yaml"],
            protected_input_names=["package.yaml"],
        )
    finally:
        os.close(source_fd)
        os.close(destination_fd)

    assert snapshot.digest.startswith("sha256:")
    assert (destination / "action.py").read_bytes() == action_bytes
    assert (destination / "package.yaml").read_bytes() == package_bytes


@pytest.mark.skipif(sys.platform != "linux", reason="confined staging requires Linux")
def test_staged_source_snapshot_rejects_bytes_that_differ_from_the_input(
    tmp_path: Path,
) -> None:
    source = tmp_path / "source"
    source.mkdir()
    (source / "action.py").write_bytes(b"def generated_action(): return 'actual'\n")
    destination = tmp_path / "staged"
    destination.mkdir(mode=0o700)
    destination.chmod(0o700)
    source_fd = os.open(source, os.O_RDONLY | getattr(os, "O_DIRECTORY"))
    destination_fd = os.open(destination, os.O_RDONLY | getattr(os, "O_DIRECTORY"))
    try:
        with pytest.raises(ValueError, match="staged source"):
            stage_source_snapshot(
                source_fd,
                destination_fd,
                [_entry("action.py", b"def generated_action(): return 'expected'\n")],
                selected_file_names=["action.py"],
                protected_input_names=[],
            )
    finally:
        os.close(source_fd)
        os.close(destination_fd)


@pytest.mark.parametrize(
    "mode,outputs",
    [
        ("optional", False),
        ("required-input", False),
        ("consumer", True),
        ("producer", True),
    ],
)
def test_explicit_work_item_declaration_changes_immutable_manifest(mode, outputs):
    from actions.server.deployments.foundry_values import WorkItemDeclaration

    baseline, _ = _compile_with_fake()
    outcome = compile_generated_python_action(
        _generated_action_entries(),
        replace(
            _compilation_policy(),
            work_items=WorkItemDeclaration(mode=mode, allow_outputs=outputs),
        ),
        protected_input_names=["package.yaml"],
        admission=TrustedDeveloperExecutionAdmission.TRUSTED,
        executor=_FakeCompilerExecutor(),
    )
    compiled = outcome.compiled_package
    assert compiled is not None and baseline.compiled_package is not None
    manifest = json.loads(compiled.manifest_json)
    Draft202012Validator(json.loads(PACKAGE_SCHEMA.read_text())).validate(manifest)
    assert manifest["capabilities"][0]["mode"] == mode
    assert manifest["capabilities"][0]["allowOutputs"] is outputs
    verify_compiled_package_revision(compiled)
    assert compiled.package_revision_id != baseline.compiled_package.package_revision_id
    assert (
        compiled.runtime_plan_payload == baseline.compiled_package.runtime_plan_payload
    )
    assert compiled.source_archive == baseline.compiled_package.source_archive

    # A declaration cannot turn a runner without canonical Work Item outputs
    # into a queue worker. No execution or synthetic Work Item is admitted here.
    from types import SimpleNamespace

    from actions.server.foundry.rcc_execution import GeneratedRccExecution
    from actions.server.run_outputs.service import AccessDenied

    runner = object.__new__(GeneratedRccExecution)
    package = object()
    snapshot = SimpleNamespace(
        capability_authority="package-revision",
        capability=SimpleNamespace(
            package_revision=package,
            capability_id=SimpleNamespace(root=manifest["capabilities"][0]["id"]),
        ),
        runtime_plan=SimpleNamespace(
            package_revision=package,
            plan_digest=compiled.runtime_plan_header.plan_digest,
        ),
    )
    runner.registry = SimpleNamespace(
        selection_for=lambda capability, runtime_plan: SimpleNamespace(
            package_revision=package,
            capability=capability,
            runtime_plan=runtime_plan,
            compiled=compiled,
        ),
        evidence=lambda ref: SimpleNamespace(ready=True),
    )
    with pytest.raises(AccessDenied, match="not executable"):
        runner._verified_selection(snapshot)


def test_default_work_item_declaration_preserves_manifest_golden():
    import hashlib

    compiled = _compile_with_fake()[0].compiled_package
    assert compiled is not None
    assert (
        hashlib.sha256(compiled.manifest_json).hexdigest()
        == "882422b638c287738e3f12227fc49422d50dc0b2f417c28f4c3bc9e26b65f248"
    )


@pytest.mark.parametrize(
    "mode,outputs",
    [("none", True), ("producer", False), ("automatic", False), (None, True)],
)
def test_package_schema_rejects_contradictory_work_item_declaration(mode, outputs):
    from jsonschema.exceptions import ValidationError

    compiled = _compile_with_fake()[0].compiled_package
    manifest = json.loads(compiled.manifest_json)
    capability = manifest["capabilities"][0]
    if mode is None:
        capability.pop("mode")
    else:
        capability["mode"] = mode
    capability["allowOutputs"] = outputs
    with pytest.raises(ValidationError):
        Draft202012Validator(json.loads(PACKAGE_SCHEMA.read_text())).validate(manifest)


@pytest.mark.parametrize("mode", ["optional", "required-input", "consumer", "producer"])
def test_non_none_schema_requires_explicit_output_declaration(mode):
    from jsonschema.exceptions import ValidationError

    compiled = _compile_with_fake()[0].compiled_package
    manifest = json.loads(compiled.manifest_json)
    manifest["capabilities"][0]["mode"] = mode
    manifest["capabilities"][0].pop("allowOutputs")
    with pytest.raises(ValidationError):
        Draft202012Validator(json.loads(PACKAGE_SCHEMA.read_text())).validate(manifest)
