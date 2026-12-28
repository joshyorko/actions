"""Cross-platform RCC developer task dispatcher."""

from __future__ import annotations

import argparse
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path


REPOSITORY_ROOT = Path(__file__).resolve().parent.parent
RCC_VERSION = "v18.19.8"
PACKAGES = ("actions", "actions-http-helper", "devutils", "work-items", "inbound-email", "robot-utils", "action_server")
PYPROJECTS = (
    "actions",
    "actions-http-helper",
    "devutils",
    "work-items",
    "inbound-email",
    "robot-utils",
    "action_server",
)
ACTIVE_ENVIRONMENT_VARIABLES = (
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
)


def package_environment(cwd: Path = REPOSITORY_ROOT) -> dict[str, str]:
    """Keep package Poetry environments separate from RCC's holotree."""
    environment = os.environ.copy()
    for name in ACTIVE_ENVIRONMENT_VARIABLES:
        environment.pop(name, None)
    environment.update(
        {
            "POETRY_VIRTUALENVS_CREATE": "true",
            "POETRY_VIRTUALENVS_IN_PROJECT": "true",
            "POETRY_VIRTUALENVS_OPTIONS_SYSTEM_SITE_PACKAGES": "false",
        }
    )
    if (cwd / "pyproject.toml").is_file():
        scripts = cwd / ".venv" / ("Scripts" if sys.platform == "win32" else "bin")
        environment["PATH"] = os.pathsep.join(
            (str(scripts), environment.get("PATH", ""))
        )
    return environment


def run(
    command: list[str],
    cwd: Path = REPOSITORY_ROOT,
    env_overrides: dict[str, str] | None = None,
) -> None:
    """Run a command without shell parsing so it works on every RCC platform."""
    print("+", " ".join(command), f"(in {cwd})", flush=True)
    environment = package_environment(cwd)
    if env_overrides:
        environment.update(env_overrides)
    subprocess.run(command, cwd=cwd, env=environment, check=True)


def poetry(package: str, *arguments: str) -> None:
    run(["poetry", *arguments], REPOSITORY_ROOT / package)


def doctor() -> None:
    required = ("python", "poetry", "invoke", "node", "go", "git")
    missing = [name for name in required if shutil.which(name) is None]
    if missing:
        raise SystemExit(f"RCC toolkit environment is missing: {', '.join(missing)}")

    active_rcc_version = os.environ.get("RCC_VERSION")
    expected_rcc_version = os.environ.get(
        "ACTIONS_TOOLKIT_EXPECTED_RCC_VERSION", RCC_VERSION
    )
    if active_rcc_version and active_rcc_version != expected_rcc_version:
        raise SystemExit(
            f"RCC toolkit requires {expected_rcc_version}, active RCC is {active_rcc_version}"
        )

    print(f"Python: {sys.version.split()[0]}")
    commands = (
        ("poetry", "--version"),
        ("invoke", "--version"),
        ("node", "--version"),
        ("go", "version"),
    )
    for command in commands:
        run(list(command))

    for package in PYPROJECTS:
        directory = REPOSITORY_ROOT / package
        if not (directory / "pyproject.toml").is_file():
            raise SystemExit(f"Missing pyproject.toml: {directory}")
        if not (directory / "poetry.lock").is_file():
            raise SystemExit(f"Missing poetry.lock: {directory}")
    print("RCC developer toolkit checks passed.")


def bootstrap() -> None:
    run(["invoke", "install"])


def community_executable_name() -> str:
    return "action-server.exe" if sys.platform == "win32" else "action-server"


def resolve_install_target(path_value: str | None = None) -> Path:
    executable = community_executable_name()
    resolved = shutil.which(executable, path=path_value)
    if resolved:
        return Path(resolved).resolve()
    if sys.platform == "win32":
        local_app_data = os.environ.get("LOCALAPPDATA")
        if not local_app_data:
            raise SystemExit("LOCALAPPDATA is required to install Action Server")
        directory = Path(local_app_data) / "Programs" / "Actions" / "bin"
    else:
        directory = Path.home() / ".local" / "bin"
    entries = [
        Path(entry).resolve()
        for entry in (path_value or os.environ.get("PATH", "")).split(os.pathsep)
        if entry
    ]
    if directory.resolve() not in entries:
        raise SystemExit(f"Install directory is not on PATH: {directory}")
    return directory / executable


def install_executable(source: Path, target: Path) -> None:
    temp_path: Path | None = None
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        temporary = tempfile.NamedTemporaryFile(
            dir=target.parent, prefix=f".{target.name}.", delete=False
        )
        temp_path = Path(temporary.name)
        temporary.close()
        shutil.copy2(source, temp_path)
        if sys.platform != "win32":
            temp_path.chmod(temp_path.stat().st_mode | 0o111)
        os.replace(temp_path, target)
    except Exception as error:
        if temp_path is not None:
            temp_path.unlink(missing_ok=True)
        raise SystemExit(f"Unable to install Action Server at {target}: {error}")


def package_task(task: str) -> None:
    for package in PACKAGES:
        if package == "devutils":
            if task == "test":
                poetry(package, "run", "pytest", "tests")
            elif task == "lint":
                poetry(package, "run", "ruff", "check", "src", "tests")
            elif task == "typecheck":
                # devutils has no configured package typecheck gate. Do not
                # invent a stricter command than the package declares.
                continue
            else:
                raise ValueError(f"Unsupported devutils task: {task}")
        elif package in ("work-items", "inbound-email", "robot-utils") and task == "lint":
            poetry(package, "run", "ruff", "check", "src", "tests")
        elif package in ("work-items", "inbound-email", "robot-utils") and task == "typecheck":
            poetry(package, "run", "mypy")
        elif package in ("inbound-email", "robot-utils") and task == "test":
            poetry(package, "run", "pytest", "tests")
        elif package == "work-items" and task == "test":
            poetry(
                package,
                "run",
                "pytest",
                "tests",
                "-m",
                "not persistent_backend_service",
            )
        elif package == "action_server" and task == "test":
            poetry(package, "run", "invoke", "test-not-integration")
        else:
            poetry(package, "run", "invoke", task)


def test() -> None:
    toolkit_test()
    package_task("test")


def toolkit_test() -> None:
    run([sys.executable, "-m", "ruff", "check", "developer"])
    run([sys.executable, "-m", "pytest", "developer/tests"])


def lint() -> None:
    package_task("lint")


def invoice_query_test() -> None:
    """Run the opt-in local provider gate, never deployment/publication."""
    evidence = os.environ.get("ACTIONS_INVOICE_EVIDENCE_DIR")
    if not evidence or not Path(evidence).is_absolute():
        raise SystemExit(
            "ACTIONS_INVOICE_EVIDENCE_DIR must be an absolute retained directory"
        )
    poetry("action_server", "install", "--extras", "data-duckdb")
    if (
        os.environ.get("ACTIONS_INVOICE_BROWSER") == "1"
        or os.environ.get("ACTIONS_INVOICE_GENERATED") == "1"
    ):
        frontend = REPOSITORY_ROOT / "action_server/frontend"
        if not (frontend / "node_modules/.package-lock.json").exists():
            run(["npm", "ci", "--no-audit", "--no-fund"], frontend)
        run(["npm", "run", "build:canvas"], frontend)
        if os.environ.get("ACTIONS_INVOICE_BROWSER") == "1":
            run(["npx", "playwright", "install", "chromium"], frontend)
    command = [
        sys.executable,
        "action_server/scripts/verify_invoice_queries.py",
        "--evidence-dir",
        evidence,
    ]
    image = os.environ.get("ACTIONS_INVOICE_POSTGRES_IMAGE")
    if image:
        command.extend(["--image", image])
    if os.environ.get("ACTIONS_INVOICE_FULL") == "1":
        command.append("--full")
    if os.environ.get("ACTIONS_INVOICE_BROWSER") == "1":
        command.append("--browser")
    if os.environ.get("ACTIONS_INVOICE_WORKER") == "1":
        command.append("--worker")
    if os.environ.get("ACTIONS_INVOICE_GENERATED") == "1":
        command.append("--generated")
    if os.environ.get("ACTIONS_INVOICE_EFFECTS") == "1":
        command.append("--effects")
    runtime = os.environ.get("ACTIONS_INVOICE_WORKER_RUNTIME")
    if runtime:
        command.extend(["--worker-runtime", runtime])
    run(command)


def invoice_reconciliation_demo() -> None:
    """Start only the owned Linux loopback synthetic experiment."""
    state = os.environ.get("ACTIONS_INVOICE_DEMO_DIR")
    if not state or not Path(state).is_absolute():
        raise SystemExit(
            "ACTIONS_INVOICE_DEMO_DIR must be a fresh absolute owned directory"
        )
    poetry("action_server", "install", "--extras", "data-duckdb")
    frontend = REPOSITORY_ROOT / "action_server/frontend"
    if not (frontend / "node_modules/.package-lock.json").exists():
        run(["npm", "ci"], frontend)
    run(["npm", "run", "build:canvas"], frontend)
    command = [
        "run",
        "python",
        "examples/invoice_reconciliation/demo.py",
        "--state",
        state,
        "--port",
        os.environ.get("ACTIONS_INVOICE_DEMO_PORT", "8765"),
    ]
    runtime = os.environ.get("ACTIONS_INVOICE_WORKER_RUNTIME")
    if runtime:
        command.extend(["--runtime", runtime])
    poetry("action_server", *command)


def fenced_work_items_test() -> None:
    """Required SQLite/PostgreSQL fence conformance using an owned local service."""
    evidence = os.environ.get("ACTIONS_FENCED_EVIDENCE_DIR")
    if not evidence or not Path(evidence).is_absolute():
        raise SystemExit(
            "ACTIONS_FENCED_EVIDENCE_DIR must be an absolute retained directory"
        )
    poetry("work-items", "install", "--extras", "postgres")
    command = [
        sys.executable,
        "work-items/scripts/verify_fenced_queues.py",
        "--evidence-dir",
        evidence,
    ]
    if os.environ.get("ACTIONS_FENCED_FULL") == "1":
        command.append("--full")
    run(command)


def typecheck() -> None:
    package_task("typecheck")


def docs() -> None:
    run(["invoke", "docs"])


def check_all() -> None:
    doctor()
    lint()
    typecheck()
    test()


def coverage() -> None:
    """Run the measured monorepo portable-suite coverage gate."""
    run(
        [sys.executable, "developer/coverage_gate.py"],
        env_overrides={"ACTIONS_RUNTIME_TEST_PYTHON": sys.executable},
    )


def frontend_test() -> None:
    run(
        ["npm", "ci", "--no-audit", "--no-fund"],
        REPOSITORY_ROOT / "action_server" / "frontend",
    )
    run(["npm", "run", "test"], REPOSITORY_ROOT / "action_server" / "frontend")


def install_community() -> None:
    # ``build-frontend`` is the community build in the public Action Server
    # task contract; it has no tier option. Keep this wiring explicit so an
    # Invoke CLI option drift is caught by the dispatcher contract test.
    poetry("action_server", "run", "invoke", "build-frontend")
    poetry(
        "action_server",
        "run",
        "invoke",
        "build-executable",
        "--go-wrapper",
        "--version",
        "community-local",
    )
    executable = "action-server.exe" if sys.platform == "win32" else "action-server"
    action_server_root = REPOSITORY_ROOT / "action_server"
    run(
        [
            str(action_server_root / "dist" / "final" / executable),
            "new",
            "--help",
        ],
        action_server_root,
    )
    target = resolve_install_target()
    install_executable(action_server_root / "dist" / "final" / executable, target)
    run([str(target), "version"])
    run([str(target), "new", "--help"])


COMMANDS = {
    "doctor": doctor,
    "bootstrap": bootstrap,
    "test": test,
    "toolkit-test": toolkit_test,
    "invoice-query-test": invoice_query_test,
    "invoice-reconciliation-demo": invoice_reconciliation_demo,
    "fenced-work-items-test": fenced_work_items_test,
    "lint": lint,
    "typecheck": typecheck,
    "docs": docs,
    "check-all": check_all,
    "coverage": coverage,
    "frontend-test": frontend_test,
    "install-community": install_community,
}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("task", choices=sorted(COMMANDS))
    arguments = parser.parse_args()
    COMMANDS[arguments.task]()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
