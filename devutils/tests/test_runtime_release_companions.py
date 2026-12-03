import importlib.util
import os
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
GATE = "needs.resolve.outputs.publication_enabled == 'false'"


@pytest.fixture(scope="module")
def workflow():
    path = ROOT / ".github/workflows/_gen_workflows.py"
    spec = importlib.util.spec_from_file_location("runtime_workflows", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.ActionServerUnifiedRuntimeRelease()


@pytest.mark.parametrize("job", ["build_sdist_steps", "build_wheel_steps"])
def test_companions_are_built_from_resolved_checkout_only_for_dry_runs(workflow, job):
    steps = getattr(workflow, job)()
    producer = next(s for s in steps if s["name"] == "Build dry-run companion wheels")
    assert producer["if"] == GATE
    assert steps[0]["with"]["ref"] == "${{ needs.resolve.outputs.source_sha }}"
    for package, candidate in (
        ("actions", "core"),
        ("actions-http-helper", "helper"),
        ("work-items", "sdk"),
    ):
        assert f"{package} " in producer["run"]
        assert f"candidate-{candidate}-wheelhouse" in producer["run"]


@pytest.mark.parametrize("enabled", ["true", "false"])
def test_sdist_smoke_install_selects_exact_companions(workflow, tmp_path, enabled):
    smoke = next(
        s for s in workflow.build_sdist_steps() if "Install and smoke-test" in s["name"]
    )
    assert (
        smoke["env"]["PUBLICATION_ENABLED"]
        == "${{ needs.resolve.outputs.publication_enabled }}"
    )
    (tmp_path / "dist").mkdir()
    (tmp_path / "dist/runtime.tar.gz").touch()
    candidates = []
    for label in ("core", "helper", "sdk"):
        name = f"candidate-{label}-wheelhouse/{label}.whl"
        (tmp_path / name).parent.mkdir()
        (tmp_path / name).touch()
        candidates.append(name)
    # Run the generated shell through its install step, recording uv's arguments.
    install = smoke["run"].split('\n(\n  cd "$RUNNER_TEMP"', 1)[0]
    result = subprocess.run(
        [
            shutil.which("bash") or pytest.skip("Bash required for workflow shell"),
            "-c",
            'uv() { printf "%s\\n" "$@"; }\n' + install,
        ],
        cwd=tmp_path,
        env={
            **os.environ,
            "RUNNER_TEMP": str(tmp_path),
            "PUBLICATION_ENABLED": enabled,
        },
        capture_output=True,
        check=True,
        text=True,
    )
    args = result.stdout.splitlines()
    assert "dist/runtime.tar.gz" in args
    assert set(args).intersection(candidates) == (
        set(candidates) if enabled == "false" else set()
    )


def test_cibuildwheel_and_rcc_switch_together(workflow):
    steps = workflow.build_wheel_steps()
    environment = next(
        s["env"] for s in steps if s["name"] == "Build and clean-test exact wheels"
    )
    assert GATE in environment["CIBW_BEFORE_TEST"]
    assert "install_candidate_core.py" in environment["CIBW_BEFORE_TEST"]
    assert GATE in environment["CIBW_TEST_COMMAND"]
    assert "--candidate-core-wheelhouse" in environment["CIBW_TEST_COMMAND"]
    assert "--candidate-sdk-wheelhouse" in environment["CIBW_TEST_COMMAND"]
    rcc = next(
        s["run"]
        for s in steps
        if s["name"] == "Qualify exact ARM64 wheels in an RCC environment"
    )
    assert (
        "needs.resolve.outputs.publication_enabled == 'true' && '--published-dependencies'"
        in rcc
    )
