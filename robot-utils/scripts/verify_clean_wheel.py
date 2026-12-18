#!/usr/bin/env python3
"""Verify that the actions-robot-utils wheel works in clean isolated installs.

Exercises both:
1. Base wheel installation (no actions-work-items installed, namespace-safe).
2. Optional ``[work-items]`` extra installation (using PyPI or an explicit
   ``--work-items-wheel`` candidate wheel for pre-release qualification).
"""

from __future__ import annotations

import argparse
import os
import subprocess
import tempfile
import venv
import zipfile
from email.parser import BytesParser
from pathlib import Path

TIMEOUT_SECONDS = 90


def _run(argv: list[str], cwd: Path, env: dict[str, str]) -> subprocess.CompletedProcess[str]:
    try:
        result = subprocess.run(
            argv,
            cwd=cwd,
            env=env,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=TIMEOUT_SECONDS,
        )
    except subprocess.TimeoutExpired as error:
        raise RuntimeError(
            f"command timed out: argv={argv!r}, cwd={cwd}, "
            f"stdout={error.stdout!r}, stderr={error.stderr!r}"
        ) from error
    if result.returncode:
        raise RuntimeError(
            f"command failed: argv={argv!r}, cwd={cwd}, "
            f"returncode={result.returncode}, stdout={result.stdout!r}, "
            f"stderr={result.stderr!r}"
        )
    return result


def _venv_python(venv_dir: Path) -> Path:
    bin_dir = venv_dir / ("Scripts" if os.name == "nt" else "bin")
    return bin_dir / ("python.exe" if os.name == "nt" else "python")


def _clean_env(python: Path) -> dict[str, str]:
    environment = os.environ.copy()
    environment.pop("PYTHONPATH", None)
    environment.pop("VIRTUAL_ENV", None)
    environment["PATH"] = os.pathsep.join([str(python.parent), environment.get("PATH", "")])
    return environment


def inspect_wheel(wheel: Path) -> str:
    """Validate wheel metadata and namespace boundaries before installing."""
    wheel = wheel.resolve()
    if wheel.suffix != ".whl" or not wheel.is_file():
        raise ValueError(f"expected an existing wheel: {wheel}")
    with zipfile.ZipFile(wheel) as archive:
        names = archive.namelist()
        if "actions/__init__.py" in names:
            raise ValueError("actions-robot-utils wheel must not ship root actions/__init__.py")
        if "actions/robot_utils/__init__.py" not in names:
            raise ValueError("actions-robot-utils wheel is missing actions/robot_utils/__init__.py")
        metadata_paths = [name for name in names if name.endswith(".dist-info/METADATA")]
        if len(metadata_paths) != 1:
            raise ValueError("expected exactly one wheel METADATA file")
        metadata = BytesParser().parsebytes(archive.read(metadata_paths[0]))
        if metadata["Name"] != "actions-robot-utils" or not metadata["Version"]:
            raise ValueError("expected actions-robot-utils wheel metadata")
        return str(metadata["Version"])


def _verify_base_install(wheel: Path, expected_version: str, root: Path) -> None:
    venv_dir = root / "venv-base"
    work_dir = root / "work-base"
    work_dir.mkdir()
    venv.EnvBuilder(with_pip=True, clear=True).create(venv_dir)
    python = _venv_python(venv_dir)
    env = _clean_env(python)

    _run([str(python), "-m", "pip", "install", str(wheel)], root, env)
    _run([str(python), "-m", "pip", "check"], root, env)

    probe = f"""
import importlib.metadata as m
import json
import sys
from pathlib import Path
from actions.robot_utils import ProgressTracker, Redactor, RobotLog, mask_id, runtime_logging

dist = m.distribution("actions-robot-utils")
assert dist.version == {expected_version!r}, dist.version
direct = dist.read_text("direct_url.json")
if direct:
    assert not json.loads(direct).get("dir_info"), direct

try:
    m.distribution("actions-work-items")
except m.PackageNotFoundError:
    pass
else:
    raise AssertionError("base install unexpectedly pulled actions-work-items")

import actions.robot_utils as ru
installed_root = Path(sys.prefix).resolve()
assert Path(ru.__file__).resolve().is_relative_to(installed_root), ru.__file__

emitted = []
redactor = Redactor(keys=["customer_id"])
assert redactor.payload({{"customer_id": "secret-123", "count": 2}}) == {{
    "customer_id": "[REDACTED]",
    "count": 2,
}}
assert mask_id("abcd1234", visible=4) == "****1234"
logger = RobotLog(redactor)
with runtime_logging():
    tracker = ProgressTracker("Check", 2, interval_percent=50, emit=emitted.append)
    tracker.update(1)
    tracker.update(2)
    logger.info("Checked %s", {{"customer_id": "secret-123"}})
assert len(emitted) == 2, emitted
"""
    _run([str(python), "-c", probe], work_dir, env)


def _verify_work_items_extra(
    wheel: Path, expected_version: str, root: Path, work_items_wheel: Path | None
) -> None:
    venv_dir = root / "venv-work-items"
    work_dir = root / "work-items-probe"
    work_dir.mkdir()
    venv.EnvBuilder(with_pip=True, clear=True).create(venv_dir)
    python = _venv_python(venv_dir)
    env = _clean_env(python)

    if work_items_wheel is not None:
        sdk_wheel = work_items_wheel.resolve()
        if sdk_wheel.suffix != ".whl" or not sdk_wheel.is_file():
            raise ValueError(f"expected an existing work-items wheel: {sdk_wheel}")
        _run(
            [str(python), "-m", "pip", "install", str(sdk_wheel), f"{wheel}[work-items]"],
            root,
            env,
        )
    else:
        _run([str(python), "-m", "pip", "install", f"{wheel}[work-items]"], root, env)
    _run([str(python), "-m", "pip", "check"], root, env)

    probe = f"""
import importlib.metadata as m
import sys
import tempfile
from pathlib import Path
from actions import workitems
from actions.robot_utils.work_items import require_payload, translate_errors
from actions.work_items import ApplicationException, BusinessException, EmptyQueue
from actions.work_items._fencing import ClaimRejected

assert m.version("actions-robot-utils") == {expected_version!r}
installed_root = Path(sys.prefix).resolve()
assert Path(workitems.__file__).resolve().is_relative_to(installed_root), workitems.__file__

for signal_cls in (EmptyQueue, ClaimRejected):
    signal = signal_cls("queue-signal")
    try:
        with translate_errors(Exception, code="OTHER"):
            raise signal
    except signal_cls as caught:
        assert caught is signal
    else:
        raise AssertionError(f"{{signal_cls.__name__}} was not preserved")

with tempfile.TemporaryDirectory() as td:
    base = Path(td)
    for adapter in (
        workitems.SQLiteAdapter(db_path=str(base / "q.db"), files_dir=str(base / "files")),
        workitems.FileAdapter(input_path=str(base / "in"), output_path=str(base / "out")),
    ):
        workitems.init(adapter)
        workitems.seed_input(payload={{"id": 0}})
        workitems.seed_input(payload={{}})
        states = []
        for item in workitems.inputs:
            with item:
                try:
                    data = require_payload(item.payload, "id")
                    with translate_errors(TimeoutError, code="TIMEOUT"):
                        if data["id"] == 0:
                            workitems.outputs.create(payload={{"ok": True}})
                except (BusinessException, ApplicationException):
                    workitems.outputs.create(payload={{"ok": False}})
                    raise
            states.append(item.state.value)
        assert states == ["COMPLETED", "FAILED"], states
        assert len(workitems.outputs) == 2
"""
    _run([str(python), "-c", probe], work_dir, env)


def verify(wheel: Path, *, work_items_wheel: Path | None = None) -> None:
    expected_version = inspect_wheel(wheel)
    with tempfile.TemporaryDirectory(prefix="actions-robot-utils-clean-") as temporary:
        root = Path(temporary)
        _verify_base_install(wheel.resolve(), expected_version, root)
        _verify_work_items_extra(wheel.resolve(), expected_version, root, work_items_wheel)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("wheel", type=Path)
    parser.add_argument(
        "--work-items-wheel",
        type=Path,
        default=None,
        help="Optional local actions-work-items wheel to test instead of resolving from PyPI",
    )
    args = parser.parse_args()
    verify(args.wheel, work_items_wheel=args.work_items_wheel)
    print(f"verified clean actions-robot-utils wheel: {args.wheel.resolve()}")


if __name__ == "__main__":
    main()
