import importlib.util
from pathlib import Path

import yaml


ROOT = Path(__file__).parents[2]
WORKFLOWS = ROOT / ".github" / "workflows"
GENERATOR = WORKFLOWS / "_gen_workflows.py"
UNIFIED = WORKFLOWS / "runtime-release.yml"


def load_workflow_generator():
    spec = importlib.util.spec_from_file_location(
        "unified_workflow_generator", GENERATOR
    )
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_unified_workflow_is_generated_from_the_canonical_generator(tmp_path):
    generator = load_workflow_generator()
    workflow = generator.ActionServerUnifiedRuntimeRelease()
    original_dir = generator.CURDIR
    try:
        generator.CURDIR = tmp_path
        workflow.generate()
    finally:
        generator.CURDIR = original_dir

    assert (tmp_path / "runtime-release.yml").read_bytes() == UNIFIED.read_bytes()


def test_unified_workflow_has_one_dispatch_and_one_protected_approval():
    text = UNIFIED.read_text()
    workflow = yaml.safe_load(text)
    dispatch = workflow["on"]["workflow_dispatch"]

    assert dispatch == {}
    assert workflow["permissions"] == {"contents": "read", "actions": "read"}
    assert "prepare" not in text.lower()
    assert "preparation_run_id" not in text
    assert "qualification_sha" not in text
    assert "workflow_dispatch:\n    inputs:" not in text
    assert "expected_version:" not in text
    assert "manifest_sha256:" not in text

    approval_jobs = [
        job for job in workflow["jobs"].values() if job.get("environment") is not None
    ]
    assert len(approval_jobs) == 1
    assert approval_jobs[0]["environment"] == "pypi"
    assert approval_jobs[0]["permissions"] == {
        "contents": "write",
        "actions": "read",
    }
    assert workflow["concurrency"]["cancel-in-progress"] is False
    assert workflow["concurrency"]["group"] == "runtime-release-community"


def test_unified_workflow_calls_the_agreed_controller_contract_in_order():
    text = UNIFIED.read_text()
    normalized = " ".join(text.split())
    workflow = yaml.safe_load(text)
    resolve_job = workflow["jobs"]["resolve"]
    assemble_job = workflow["jobs"]["assemble"]
    verify_job = workflow["jobs"]["verify"]
    publish_job = workflow["jobs"]["publish"]

    resolve_steps = [step.get("run", "") for step in resolve_job["steps"]]
    assemble_steps = [step.get("run", "") for step in assemble_job["steps"]]
    verify_steps = [step.get("run", "") for step in verify_job["steps"]]
    publish_steps = [step.get("run", "") for step in publish_job["steps"]]

    assert resolve_job["steps"][0]["name"] == "Verify community dispatch"
    assert "resolve --root . --output release-plan.json" in normalized
    assert any(
        "assemble --plan release-plan.json --artifacts artifacts --output release-bundle"
        in run
        for run in assemble_steps
    )
    assert any(
        "verify --bundle release-bundle --expect-unpublished" in run
        for run in verify_steps
    )
    assert "publish --bundle release-bundle" in normalized
    assert "confirm --bundle release-bundle" in normalized

    assert any("runtime_release.py resolve" in run for run in resolve_steps)
    assert any("runtime_release.py assemble" in run for run in assemble_steps)
    assert any("runtime_release.py verify" in run for run in verify_steps)
    assert any("runtime_release.py publish" in run for run in publish_steps)
    assert any("runtime_release.py confirm" in run for run in publish_steps)
    controller_steps = resolve_steps + assemble_steps + verify_steps + publish_steps
    for run in controller_steps:
        if "runtime_release.py " in run:
            assert "--with packaging==25.0" in run

    assert publish_job["needs"] == ["resolve", "verify"]
    assert publish_job["if"] == ("needs.resolve.outputs.publication_enabled == 'true'")
    assert assemble_job["needs"] == [
        "resolve",
        "build-sdist",
        "build-wheels",
        "build-native",
    ]
    assert verify_job["needs"] == ["resolve", "assemble"]
    assert "--preflight" in next(
        run for run in resolve_steps if "runtime_release.py resolve" in run
    )
    assert (
        verify_job["outputs"]["bundle_digest"]
        == "${{ steps.verified.outputs.manifest_sha256 }}"
    )
    for job, source in ((verify_job, "assemble"), (publish_job, "verify")):
        expected = "${{ needs." + source + ".outputs.bundle_digest }}"
        step = next(
            step for step in job["steps"] if expected in step.get("env", {}).values()
        )
        assert "sha256sum --check --strict" in step["run"]


def test_unified_workflow_preserves_full_platform_and_python_coverage():
    text = UNIFIED.read_text()
    normalized = " ".join(text.split())
    workflow = yaml.safe_load(text)

    assert workflow["jobs"]["build-sdist"]["timeout-minutes"] == 45
    assert workflow["jobs"]["build-wheels"]["timeout-minutes"] == 75
    assert workflow["jobs"]["build-native"]["timeout-minutes"] == 75

    wheel_matrix = workflow["jobs"]["build-wheels"]["strategy"]["matrix"]
    native_matrix = workflow["jobs"]["build-native"]["strategy"]["matrix"]

    assert wheel_matrix["name"] == [
        "linux-x64",
        "linux-arm64",
        "windows-x64",
    ]
    assert native_matrix["name"] == [
        "linux-x64",
        "linux-arm64",
        "windows-x64",
    ]
    assert wheel_matrix["include"] == [
        {"name": "linux-x64", "os": "ubuntu-22.04", "python": "3.12"},
        {
            "name": "linux-arm64",
            "os": "ubuntu-24.04-arm",
            "python": "3.12.15",
        },
        {"name": "windows-x64", "os": "windows-2022", "python": "3.12"},
    ]
    assert native_matrix["include"] == wheel_matrix["include"]
    assert "macos" not in text.lower()
    for job_name in ("build-wheels", "build-native"):
        node = next(
            step
            for step in workflow["jobs"][job_name]["steps"]
            if step.get("name") == "Setup node"
        )
        assert "20.19.3" in node["with"]["node-version"]
    assert any(
        "1.23.6" in step["with"]["go-version"]
        for step in workflow["jobs"]["build-native"]["steps"]
        if step.get("name") == "Setup go"
    )
    assert "${{ matrix.python }}" not in "\n".join(
        step.get("run", "")
        for job_name, job in workflow["jobs"].items()
        if "matrix" not in job.get("strategy", {})
        for step in job.get("steps", [])
    )
    assert "cp312-" in text
    assert "cp313-" in text
    assert "Build sdist" in text
    assert "poetry build -f sdist" in text
    assert any(
        "python -m cibuildwheel --output-dir wheelhouse" in step.get("run", "")
        for step in workflow["jobs"]["build-wheels"]["steps"]
    )
    assert "build-executable --sign --go-wrapper" in normalized
    assert "build-executable --go-wrapper" in normalized
    assert "verify_installed_decisions.py" in text
    assert "verify_published_runtime_floor.py" in text
    assert "runtime-build-source" in text
    assert "runtime-wheel-smoke-" in text
    assert "runtime-sdist-smoke" in text
    assert "runtime-native-smoke-" in text
    assert "GITHUB_RUN_ID" in text
    assert "GITHUB_RUN_ATTEMPT" in text


def test_unified_workflow_rejects_partial_signing_and_retries_missing_state():
    text = UNIFIED.read_text()
    normalized = " ".join(text.split())
    workflow = yaml.safe_load(text)
    signing_runs = [
        step.get("run", "")
        for job in workflow["jobs"].values()
        for step in job.get("steps", [])
        if "signing" in step.get("name", "").lower()
    ]
    signing_text = " ".join(signing_runs)

    assert "linux rows must never sign" in signing_text
    assert "require complete Windows signing credentials" in signing_text
    assert "--expect-unpublished" in normalized
    assert "missing" in text.lower()
    assert "duplicate" in text.lower()
    assert "mismatched" in text.lower()
    assert "partial" in text.lower()
    verify_job = workflow["jobs"]["verify"]
    verify_step = next(
        step
        for step in verify_job["steps"]
        if "runtime_release.py verify" in step.get("run", "")
    )
    assert verify_step["env"]["GH_TOKEN"] == "${{ github.token }}"
    publish_job = workflow["jobs"]["publish"]
    publish_step = next(
        step
        for step in publish_job["steps"]
        if "runtime_release.py publish" in step.get("run", "")
    )
    assert publish_step["env"]["PYPI_TOKEN_ACTIONS_RUNTIME"] == (
        "${{ secrets.PYPI_TOKEN_ACTIONS_RUNTIME }}"
    )
    signing_step = next(
        step
        for step in workflow["jobs"]["build-native"]["steps"]
        if step.get("name") == "Check signing availability"
    )
    signing_env = signing_step["env"]
    assert signing_env["VAULT_URL"] == (
        "${{ matrix.name == 'windows-x64' && "
        "secrets.WIN_SIGN_AZURE_KEY_VAULT_URL_ACTIONS_RUNTIME || '' }}"
    )
    assert "require complete Windows signing credentials" in signing_step["run"]
    assert "linux rows must never sign" in signing_step["run"]


def test_release_producers_use_the_package_and_prepared_interpreter():
    jobs = yaml.safe_load(UNIFIED.read_text())["jobs"]
    native = jobs["build-native"]["steps"]
    assert any("Get-AuthenticodeSignature" in step.get("run", "") for step in native)
    for step in native:
        if "inv build-executable" in step.get("run", ""):
            assert step.get("working-directory") == "action_server"
    for name in (
        "Smoke-test exact native artifact",
        "Record exact native producer evidence",
    ):
        run = next(step["run"] for step in native if step.get("name") == name)
        assert "uv run --no-project --python" in run
    wheels = jobs["build-wheels"]["steps"]
    arm = next(
        step
        for step in wheels
        if step.get("name") == "Qualify exact ARM64 wheels in an RCC environment"
    )
    assert (
        arm["env"]["ACTIONS_EXPECTED_RUNTIME_VERSION"]
        == "${{ needs.resolve.outputs.runtime_version }}"
    )


def test_unified_workflow_pins_actions_and_checkouts_and_has_clear_statuses():
    text = UNIFIED.read_text()
    workflow = yaml.safe_load(text)

    for job in workflow["jobs"].values():
        assert job.get("timeout-minutes") is not None
        for step in job.get("steps", []):
            action = step.get("uses")
            if action:
                assert "@v" not in action

    resolve_checkout = next(
        step
        for step in workflow["jobs"]["resolve"]["steps"]
        if step.get("uses", "").startswith("actions/checkout@")
    )
    assert resolve_checkout["with"]["ref"] == "${{ github.sha }}"
    assert resolve_checkout["with"]["fetch-depth"] == 1
    assert resolve_checkout["with"]["persist-credentials"] is False

    for job_name in ("build-sdist", "build-wheels", "build-native"):
        checkout = next(
            step
            for step in workflow["jobs"][job_name]["steps"]
            if step.get("uses", "").startswith("actions/checkout@")
        )
        assert checkout["with"]["ref"] == "${{ needs.resolve.outputs.source_sha }}"
        assert checkout["with"]["fetch-depth"] == 1
        assert checkout["with"]["persist-credentials"] is False

    assert "GITHUB_STEP_SUMMARY" in text
    assert "source" in text.lower()
    assert "versions" in text.lower()
    assert "platform" in text.lower()
    assert "checksums" in text.lower()
    assert "destination" in text.lower()
    summary_step = next(
        step
        for step in workflow["jobs"]["verify"]["steps"]
        if step.get("name") == "Write qualification or approval summary"
    )
    assert "release-bundle.json" in summary_step["run"]
    assert "platform-results.json" in summary_step["run"]
    assert "signing.json" in summary_step["run"]
    assert 'manifest["artifacts"]' in summary_step["run"]
    assert "qualification-only dry run" in summary_step["run"]
    assert "publication_enabled" in summary_step["run"]


def test_legacy_prepare_and_publish_workflows_remain_manual_and_separate():
    prepare = (WORKFLOWS / "runtime-release-prepare.yml").read_text()
    publish = (WORKFLOWS / "runtime-release-publish.yml").read_text()

    assert "inputs:" in prepare
    assert "qualification_sha:" in prepare
    assert "preparation_run_id:" in publish
    assert "manifest_sha256:" in publish


def test_retry_admits_retained_artifacts_without_overwrite():
    jobs = yaml.safe_load(UNIFIED.read_text())["jobs"]
    resolve = jobs["resolve"]["steps"]
    assemble = jobs["assemble"]["steps"]
    for steps, label in ((resolve, "plan"), (assemble, "bundle")):
        lookup = next(s for s in steps if s.get("name") == f"Find retained {label}")
        assert "runtime_release_retry.py lookup" in lookup["run"]
        upload = next(
            s
            for s in steps
            if s.get("with", {}).get("name") == f"runtime-release-{label}"
            and s.get("uses", "").startswith("actions/upload-artifact")
        )
        assert upload["if"] == "${{ steps.retained.outputs.found == 'false' }}"
        assert "overwrite" not in upload["with"]
    assert any("reuse-plan" in s.get("run", "") for s in resolve)
    assert any("compare-bundle" in s.get("run", "") for s in assemble)


def test_producer_artifacts_are_attempt_qualified_and_never_overwritten():
    jobs = yaml.safe_load(UNIFIED.read_text())["jobs"]
    for name in ("build-sdist", "build-wheels", "build-native"):
        uploads = [
            step
            for step in jobs[name]["steps"]
            if step.get("uses", "").startswith("actions/upload-artifact@")
        ]
        assert uploads
        for upload in uploads:
            assert upload["with"]["name"].endswith("-attempt-${{ github.run_attempt }}")
            assert "overwrite" not in upload["with"]
