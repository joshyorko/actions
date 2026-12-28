import sys
from pathlib import Path
from unittest.mock import patch

import pytest
import yaml

TOOLKIT_ROOT = Path(__file__).parents[1]
REPOSITORY_ROOT = TOOLKIT_ROOT.parent
sys.path.insert(0, str(TOOLKIT_ROOT))
import toolkit  # noqa: E402


def test_combined_invoice_ci_requires_all_real_gates():
    workflow = yaml.safe_load(
        (REPOSITORY_ROOT / ".github/workflows/developer_toolkit.yml").read_text()
    )
    step = next(
        step
        for step in workflow["jobs"]["toolkit"]["steps"]
        if step.get("name") == "Invoice combined acceptance (Linux primary)"
    )
    assert step["if"] == "runner.os == 'Linux' && matrix.lane == 'invoice'"
    entries = workflow["jobs"]["toolkit"]["strategy"]["matrix"]["include"]
    assert any(e["lane"] == "invoice" and e["os"] == "ubuntu-24.04" for e in entries)
    for name in ("BROWSER", "WORKER", "GENERATED", "EFFECTS"):
        assert step["env"]["ACTIONS_INVOICE_" + name] == "1"
    assert "-t InvoiceQueryTest" in step["run"]
    assert "--workers 2" in step["run"]


def test_invoice_browser_prepares_renderer_before_verifier(tmp_path, monkeypatch):
    monkeypatch.setenv("ACTIONS_INVOICE_EVIDENCE_DIR", str(tmp_path))
    monkeypatch.setenv("ACTIONS_INVOICE_BROWSER", "1")
    monkeypatch.setenv("ACTIONS_INVOICE_GENERATED", "1")
    calls = []
    monkeypatch.setattr(toolkit, "poetry", lambda *args: None)
    monkeypatch.setattr(
        toolkit, "run", lambda command, *args, **kwargs: calls.append(command)
    )
    toolkit.invoice_query_test()
    assert ["npm", "run", "build:canvas"] in calls[:-1]
    assert ["npx", "playwright", "install", "chromium"] in calls[:-1]
    assert "--browser" in calls[-1] and "--generated" in calls[-1]


def test_manifest_defines_cross_platform_developer_tasks() -> None:
    manifest = yaml.safe_load((TOOLKIT_ROOT / "toolkit.yaml").read_text())

    assert set(manifest["devTasks"]) == {
        "Doctor",
        "Bootstrap",
        "Test",
        "ToolkitTest",
        "Lint",
        "Typecheck",
        "Docs",
        "CheckAll",
        "Coverage",
        "FrontendTest",
        "InstallCommunity",
        "InvoiceQueryTest",
        "InvoiceReconciliationDemo",
        "FencedWorkItemsTest",
    }
    assert manifest["ignoreFiles"] == ["../.gitignore"]
    assert manifest["environmentConfigs"] == [
        "setup_windows_amd64.yaml",
        "setup.yaml",
    ]


def test_windows_toolchain_uses_available_jq_distribution() -> None:
    windows_setup = yaml.safe_load(
        (TOOLKIT_ROOT / "setup_windows_amd64.yaml").read_text()
    )
    generic_setup = yaml.safe_load((TOOLKIT_ROOT / "setup.yaml").read_text())

    assert windows_setup["channels"] == generic_setup["channels"]
    assert windows_setup["dependencies"] == [
        "m2w64-jq=1.6" if dependency == "jq=1.7.1" else dependency
        for dependency in generic_setup["dependencies"]
    ]


def test_toolkit_workflow_cache_tracks_all_environment_configs() -> None:
    workflow = (
        REPOSITORY_ROOT / ".github" / "workflows" / "developer_toolkit.yml"
    ).read_text()

    assert "'developer/setup_windows_amd64.yaml'" in workflow


def test_toolkit_workflow_pins_primary_previous_and_legacy_rcc_assets() -> None:
    workflow_text = (
        REPOSITORY_ROOT / ".github/workflows/developer_toolkit.yml"
    ).read_text()
    workflow = yaml.safe_load(workflow_text)
    entries = workflow["jobs"]["toolkit"]["strategy"]["matrix"]["include"]
    assert all(entry["os"] != "macos-26" for entry in entries)

    # The paused rows remain pinned and ready to restore, but cannot be scheduled.
    disabled_rows = []
    for line in workflow_text.splitlines():
        if line.startswith(("          # - lane:", "          #   ")):
            disabled_rows.append(line.removeprefix("          # "))
    suspended = yaml.safe_load("\n".join(disabled_rows))
    assert len(suspended) == 2
    assert {entry["os"] for entry in suspended} == {"macos-26"}
    entries = entries + suspended
    assert (
        "ACTIONS_TOOLKIT_EXPECTED_RCC_VERSION: v${{ matrix.rcc_version }}"
        in (
            REPOSITORY_ROOT / ".github" / "workflows" / "developer_toolkit.yml"
        ).read_text()
    )

    assert {
        (entry["lane"], entry["os"], entry["asset"], entry["rcc_version"]): entry[
            "sha256"
        ]
        for entry in entries
    } == {
        (
            "primary",
            "ubuntu-22.04",
            "rcc-linux64",
            "18.19.8",
        ): "ea8dc96e66d7a81536b03a344b4eaf44bbd94122585954e70290bd466f5de4b6",
        (
            "invoice",
            "ubuntu-24.04",
            "rcc-linux64",
            "18.19.8",
        ): "ea8dc96e66d7a81536b03a344b4eaf44bbd94122585954e70290bd466f5de4b6",
        (
            "primary",
            "macos-26",
            "rcc-macosarm64",
            "18.19.8",
        ): "bf11dcee5a1e009a3f5b456bc8a24eb8f3f5d064eb7962c5e90956f13d4dfcba",
        (
            "primary",
            "windows-2022",
            "rcc-windows64.exe",
            "18.19.8",
        ): "f5e868af05382731f6675d98ed6ead7c7e95b250466bc5fee054b41817280a89",
        (
            "n-1",
            "ubuntu-22.04",
            "rcc-linux64",
            "18.19.7",
        ): "f8e0394be7f47ee84d6f4cd734822b87b492a4d6102f977f6a18f29453703d48",
        (
            "legacy",
            "ubuntu-22.04",
            "rcc-linux64",
            "18.19.3",
        ): "7e588c01751ca2ae15ba13ef67f2f4b7567697a5a8389737059a73936f509428",
        (
            "legacy",
            "macos-26",
            "rcc-macosarm64",
            "18.19.3",
        ): "778402ccdb7c10e10fbdad7baa7c27b44563c1a90a9527e096101a21178e0266",
        (
            "legacy",
            "windows-2022",
            "rcc-windows64.exe",
            "18.19.3",
        ): "523a6be8ad92235fbe0a4e4732699f2cd66f9ef6ad57e045df434257c46112e4",
    }


def test_rcc_toolchain_includes_external_test_utilities() -> None:
    setup = yaml.safe_load((TOOLKIT_ROOT / "setup.yaml").read_text())

    assert "jq=1.7.1" in setup["dependencies"]


def test_toolchain_node_version_satisfies_frontend_engine() -> None:
    package = yaml.safe_load(
        (REPOSITORY_ROOT / "action_server" / "frontend" / "package.json").read_text()
    )
    setup = yaml.safe_load((TOOLKIT_ROOT / "setup.yaml").read_text())
    windows_setup = yaml.safe_load(
        (TOOLKIT_ROOT / "setup_windows_amd64.yaml").read_text()
    )

    assert package["engines"]["node"] == ">=20.19.0"
    assert "nodejs=20.19.3" in setup["dependencies"]
    assert "nodejs=20.19.3" in windows_setup["dependencies"]


def test_ci_verifies_bootstrap_environment_isolation() -> None:
    workflow = (
        REPOSITORY_ROOT / ".github" / "workflows" / "developer_toolkit.yml"
    ).read_text()

    bootstrap = workflow.index("- name: Bootstrap toolkit (Linux)")
    isolation = workflow.index("- name: Verify isolated package environments (Linux)")
    package_smoke = workflow.index("- name: Package task smoke (Linux)")
    assert bootstrap < isolation < package_smoke
    assert 'test -x "${package}/.venv/bin/python"' in workflow
    assert (
        "rcc run -r developer/toolkit.yaml --dev -t ToolkitTest" in workflow[isolation:]
    )


def test_ci_builds_and_launches_community_binary_on_linux() -> None:
    workflow = (
        REPOSITORY_ROOT / ".github" / "workflows" / "developer_toolkit.yml"
    ).read_text()

    assert "- name: Build and verify community binary (Linux)" in workflow
    assert "rcc run -r developer/toolkit.yaml --dev -t InstallCommunity" in workflow
    assert "Build" + "Community" not in workflow
    assert "build-" + "community" not in workflow


def test_release_pr_descriptor_probe_is_isolated_and_explicit() -> None:
    workflow = yaml.safe_load(
        (
            REPOSITORY_ROOT / ".github" / "workflows" / "developer_toolkit.yml"
        ).read_text()
    )
    job = workflow["jobs"]["rcc_descriptor"]
    assert "pull_request" in job["if"] and "release/" in job["if"]
    assert job["permissions"] == {"contents": "read"}
    assert job["runs-on"] == "ubuntu-24.04"
    checkout, install, probe, receipt = job["steps"]
    assert checkout["with"]["persist-credentials"] is False
    assert (
        "b771816ae1f051528867ea4f9ee4fbdc1f47220203b79f083e7b7dc2e22fb72b"
        in install["run"]
    )
    assert probe["env"]["ACTIONS_REAL_RCC_FD_TEST"] == "1"
    assert "test_rcc_env_exec_fd_real.py" in probe["run"]
    assert (
        receipt["if"] == "always()" and receipt["with"]["if-no-files-found"] == "error"
    )


def test_installed_child_job_uses_step_scoped_runner_context() -> None:
    workflow = yaml.safe_load(
        (
            REPOSITORY_ROOT / ".github" / "workflows" / "developer_toolkit.yml"
        ).read_text()
    )
    job = workflow["jobs"]["installed_internal_child_vertical"]
    assert "github.base_ref == 'community'" in job["if"]
    assert "startsWith(github.base_ref, 'release/')" in job["if"]
    assert "runner." not in str(job.get("env", {}))
    assert job["permissions"] == {"contents": "read"}
    assert job["steps"][0]["with"]["persist-credentials"] is False
    run = next(
        step
        for step in job["steps"]
        if step.get("name") == "Run installed Action to Robot vertical"
    )
    assert "runner.temp" in run["env"]["UV_CACHE_DIR"]
    assert "minimum_free_bytes=10_803_773_440" in run["run"]
    script = (
        REPOSITORY_ROOT / "developer/tests/run_internal_child_vertical_ci.sh"
    ).read_text()
    assert "test_real_mcp_action_submits_detached_rcc_robot[sqlite]" in script
    assert "test_real_child_live_cancellation_probe[sqlite]" in script
    assert (
        "test_real_failed_robot_is_not_automatically_retried_after_host_restart[sqlite]"
        in script
    )
    assert (
        "test_real_crashed_robot_launch_requires_explicit_reconciliation[sqlite]"
        in script
    )
    assert "{case.get('name') for case in cases} != expected" in script


def test_bootstrap_launchers_download_pinned_rcc_and_run_toolkit() -> None:
    shell = (REPOSITORY_ROOT / "devutils" / "bin" / "develop.sh").read_text()
    batch = (REPOSITORY_ROOT / "devutils" / "bin" / "develop.bat").read_text()

    for launcher in (shell, batch):
        assert "v18.19.8" in launcher
        assert "joshyorko/rcc/releases/download" in launcher
        assert "developer" in launcher
        assert "toolkit.yaml" in launcher
    assert "brew tap joshyorko/tools" in shell
    assert "brew install --cask joshyorko/tools/rcc" in shell
    assert "powershell.exe" in batch


def test_dispatcher_resolves_repository_root() -> None:
    assert toolkit.REPOSITORY_ROOT == REPOSITORY_ROOT
    assert toolkit.RCC_VERSION == "v18.19.8"
    assert toolkit.PACKAGES == (
        "actions",
        "actions-http-helper",
        "devutils",
        "work-items",
        "inbound-email",
        "robot-utils",
        "action_server",
    )
    assert toolkit.COMMANDS.keys() >= {
        "doctor",
        "bootstrap",
        "test",
        "toolkit-test",
        "lint",
        "typecheck",
        "docs",
        "check-all",
        "coverage",
        "frontend-test",
        "install-community",
    }


def test_coverage_task_passes_its_rcc_python_to_action_server_wheel_tests() -> None:
    with patch("toolkit.run") as run:
        toolkit.coverage()

    assert run.call_args.args == ([sys.executable, "developer/coverage_gate.py"],)
    assert run.call_args.kwargs == {
        "env_overrides": {"ACTIONS_RUNTIME_TEST_PYTHON": sys.executable}
    }


def test_doctor_accepts_the_explicit_n_minus_one_matrix_version() -> None:
    with (
        patch.dict(
            "os.environ",
            {
                "RCC_VERSION": "v18.19.3",
                "ACTIONS_TOOLKIT_EXPECTED_RCC_VERSION": "v18.19.3",
            },
        ),
        patch("toolkit.shutil.which", return_value="/usr/bin/tool"),
        patch("toolkit.run"),
    ):
        toolkit.doctor()


def test_run_isolates_package_poetry_from_rcc_and_host_environments() -> None:
    with (
        patch.dict(
            "os.environ",
            {
                "VIRTUAL_ENV": "/host/venv",
                "POETRY_ACTIVE": "1",
                "CONDA_PREFIX": "/rcc/holotree",
                "CONDA_DEFAULT_ENV": "rcc",
                "CONDA_PROMPT_MODIFIER": "(rcc)",
                "CONDA_SHLVL": "1",
                "CONDA_EXE": "/rcc/micromamba",
                "_CE_CONDA": "1",
                "_CE_M": "1",
                "PYTHONHOME": "/host/python",
                "PYTHONPATH": "/host/pythonpath",
                "PYTHON_EXE": "/rcc/holotree/bin/python3",
                "ROBOT_ARTIFACTS": "/rcc/artifacts",
                "ROBOT_ROOT": "/rcc/robot",
            },
        ),
        patch("toolkit.subprocess.run") as run,
    ):
        toolkit.run(["python", "--version"])

    assert "shell" not in run.call_args.kwargs
    environment = run.call_args.kwargs["env"]
    for name in (
        "VIRTUAL_ENV",
        "POETRY_ACTIVE",
        "CONDA_PREFIX",
        "CONDA_DEFAULT_ENV",
        "CONDA_PROMPT_MODIFIER",
        "CONDA_SHLVL",
        "CONDA_EXE",
        "_CE_CONDA",
        "_CE_M",
        "PYTHONHOME",
        "PYTHONPATH",
        "PYTHON_EXE",
        "ROBOT_ARTIFACTS",
        "ROBOT_ROOT",
    ):
        assert name not in environment
    assert environment["POETRY_VIRTUALENVS_CREATE"] == "true"
    assert environment["POETRY_VIRTUALENVS_IN_PROJECT"] == "true"
    assert environment["POETRY_VIRTUALENVS_OPTIONS_SYSTEM_SITE_PACKAGES"] == "false"


def test_run_puts_package_virtualenv_first_on_path(tmp_path: Path) -> None:
    (tmp_path / "pyproject.toml").touch()
    scripts = tmp_path / ".venv" / ("Scripts" if sys.platform == "win32" else "bin")

    with (
        patch.dict("os.environ", {"PATH": "/rcc/holotree/bin"}),
        patch("toolkit.subprocess.run") as run,
    ):
        toolkit.run(["python", "--version"], cwd=tmp_path)

    assert run.call_args.kwargs["env"]["PATH"].split(toolkit.os.pathsep)[0] == str(
        scripts
    )


def test_install_community_builds_installs_and_verifies() -> None:
    executable = (
        "action-server.exe" if toolkit.sys.platform == "win32" else "action-server"
    )
    target = Path("/custom/bin") / executable
    with (
        patch.object(toolkit, "poetry") as poetry,
        patch.object(toolkit, "run") as run,
        patch.object(toolkit, "resolve_install_target", return_value=target) as resolve,
        patch.object(toolkit, "install_executable") as install,
    ):
        toolkit.install_community()

    assert [call.args for call in poetry.call_args_list] == [
        ("action_server", "run", "invoke", "build-frontend"),
        (
            "action_server",
            "run",
            "invoke",
            "build-executable",
            "--go-wrapper",
            "--version",
            "community-local",
        ),
    ]
    run.assert_any_call(
        [
            str(REPOSITORY_ROOT / "action_server" / "dist" / "final" / executable),
            "new",
            "--help",
        ],
        REPOSITORY_ROOT / "action_server",
    )
    resolve.assert_called_once_with()
    install.assert_called_once_with(
        REPOSITORY_ROOT / "action_server" / "dist" / "final" / executable, target
    )
    assert run.call_args_list[-2].args == ([str(target), "version"],)
    assert run.call_args_list[-1].args == ([str(target), "new", "--help"],)


def test_resolve_install_target_uses_existing_executable(tmp_path: Path) -> None:
    executable = tmp_path / "action-server"
    with patch.object(
        toolkit.shutil,
        "which",
        return_value=str(executable),
    ):
        assert toolkit.resolve_install_target() == executable.resolve()


def test_resolve_install_target_uses_posix_fallback_on_path(tmp_path: Path) -> None:
    install_directory = tmp_path / ".local" / "bin"
    with (
        patch.object(toolkit.shutil, "which", return_value=None),
        patch.object(toolkit.sys, "platform", "linux"),
        patch.object(toolkit.Path, "home", return_value=tmp_path),
        patch.dict(
            "os.environ",
            {"PATH": toolkit.os.pathsep.join((str(install_directory), str(tmp_path)))},
        ),
    ):
        assert toolkit.resolve_install_target() == install_directory / "action-server"


def test_resolve_install_target_uses_windows_fallback_on_path() -> None:
    local_app_data = Path("/local/appdata")
    with (
        patch.object(toolkit.shutil, "which", return_value=None),
        patch.object(toolkit.sys, "platform", "win32"),
        patch.dict(
            "os.environ",
            {
                "LOCALAPPDATA": str(local_app_data),
                "PATH": str(local_app_data / "Programs" / "Actions" / "bin"),
            },
        ),
    ):
        assert toolkit.resolve_install_target() == Path(
            "/local/appdata/Programs/Actions/bin/action-server.exe"
        )


def test_resolve_install_target_rejects_fallback_directory_not_on_path(
    tmp_path: Path,
) -> None:
    install_directory = tmp_path / ".local" / "bin"
    with (
        patch.object(toolkit.shutil, "which", return_value=None),
        patch.object(toolkit.sys, "platform", "linux"),
        patch.object(toolkit.Path, "home", return_value=tmp_path),
        patch.dict("os.environ", {"PATH": str(tmp_path / "elsewhere")}),
    ):
        error = pytest.raises(SystemExit, toolkit.resolve_install_target)

    assert str(install_directory) in str(error.value)


def test_install_executable_atomically_replaces_target(tmp_path: Path) -> None:
    source = tmp_path / "source"
    target = tmp_path / "target"
    source.write_bytes(b"new")
    target.write_bytes(b"old")
    target.chmod(0o755)

    toolkit.install_executable(source, target)

    assert target.read_bytes() == b"new"
    if sys.platform != "win32":
        assert target.stat().st_mode & 0o111
    assert list(tmp_path.glob(f".{target.name}.*")) == []


def test_install_executable_creates_missing_target_directory(tmp_path: Path) -> None:
    source = tmp_path / "source"
    target = tmp_path / ".local" / "bin" / "action-server"
    source.write_bytes(b"new")

    toolkit.install_executable(source, target)

    assert target.read_bytes() == b"new"


def test_install_executable_preserves_old_target_on_replace_failure(
    tmp_path: Path,
) -> None:
    source = tmp_path / "source"
    target = tmp_path / "target"
    source.write_bytes(b"new")
    target.write_bytes(b"old")

    with patch.object(toolkit.os, "replace", side_effect=PermissionError("denied")):
        error = pytest.raises(SystemExit, toolkit.install_executable, source, target)

    assert target.read_bytes() == b"old"
    assert str(target) in str(error.value)
    assert list(tmp_path.glob(f".{target.name}.*")) == []


def test_typecheck_uses_only_package_configured_gates() -> None:
    with patch.object(toolkit, "poetry") as poetry:
        toolkit.typecheck()

    assert [call.args for call in poetry.call_args_list] == [
        ("actions", "run", "invoke", "typecheck"),
        ("actions-http-helper", "run", "invoke", "typecheck"),
        ("work-items", "run", "mypy"),
        ("inbound-email", "run", "mypy"),
        ("robot-utils", "run", "mypy"),
        ("action_server", "run", "invoke", "typecheck"),
    ]


def test_lint_uses_package_configured_gates() -> None:
    with patch.object(toolkit, "poetry") as poetry:
        toolkit.lint()

    assert [call.args for call in poetry.call_args_list] == [
        ("actions", "run", "invoke", "lint"),
        ("actions-http-helper", "run", "invoke", "lint"),
        ("devutils", "run", "ruff", "check", "src", "tests"),
        ("work-items", "run", "ruff", "check", "src", "tests"),
        ("inbound-email", "run", "ruff", "check", "src", "tests"),
        ("robot-utils", "run", "ruff", "check", "src", "tests"),
        ("action_server", "run", "invoke", "lint"),
    ]


def test_test_uses_package_configured_gates() -> None:
    with (
        patch.object(toolkit, "toolkit_test"),
        patch.object(toolkit, "poetry") as poetry,
    ):
        toolkit.test()

    assert [call.args for call in poetry.call_args_list] == [
        ("actions", "run", "invoke", "test"),
        ("actions-http-helper", "run", "invoke", "test"),
        ("devutils", "run", "pytest", "tests"),
        (
            "work-items",
            "run",
            "pytest",
            "tests",
            "-m",
            "not persistent_backend_service",
        ),
        ("inbound-email", "run", "pytest", "tests"),
        ("robot-utils", "run", "pytest", "tests"),
        ("action_server", "run", "invoke", "test-not-integration"),
    ]


def test_copilot_setup_uses_primary_rcc_and_isolated_toolkit_bootstrap() -> None:
    workflows = REPOSITORY_ROOT / ".github" / "workflows"
    reference = yaml.safe_load((workflows / "developer_toolkit.yml").read_text())
    primary = next(
        entry
        for entry in reference["jobs"]["toolkit"]["strategy"]["matrix"]["include"]
        if entry["lane"] == "primary" and entry["asset"] == "rcc-linux64"
    )
    workflow = yaml.safe_load((workflows / "copilot-setup-steps.yml").read_text())
    job = workflow["jobs"]["copilot-setup-steps"]
    assert job["permissions"] == {"contents": "read"}
    steps = job["steps"]
    installer = next(step for step in steps if "RCC_SHA256" in step.get("env", {}))
    assert str(installer["env"]["RCC_VERSION"]) == primary["rcc_version"]
    assert installer["env"]["RCC_SHA256"] == primary["sha256"]
    install = installer["run"]
    assert "https://github.com/joshyorko/rcc/releases/download/" in install
    assert install.index("sha256sum --check") < install.index("chmod +x")
    for marker in (
        "GITHUB_PATH",
        "GITHUB_ENV",
        "ROBOCORP_HOME",
        "ACTIONS_TOOLKIT_EXPECTED_RCC_VERSION",
    ):
        assert marker in install
    commands = "\n".join(step.get("run", "") for step in steps)
    ordered = [
        "rcc robot diagnostics -r developer/toolkit.yaml --json",
        "rcc run -r developer/toolkit.yaml --dev -t Doctor",
        "rcc run -r developer/toolkit.yaml --dev -t Bootstrap",
        'test -x "${package}/.venv/bin/python"',
        "rcc run -r developer/toolkit.yaml --dev -t ToolkitTest",
    ]
    positions = [commands.index(command) for command in ordered]
    assert positions == sorted(positions)
    assert " ".join(toolkit.PACKAGES) in commands
    for step in steps:
        assert not step.get("continue-on-error", False)
    for bypass in (
        "downloads.robocorp.com",
        "/latest/",
        "pip install",
        "npm install",
        "||",
        "InstallCommunity",
    ):
        assert bypass not in commands
