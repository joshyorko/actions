"""Exercise installed-vertical RCC admission without downloads or host mutation."""

import base64
import csv
import hashlib
import importlib.util
import io
import os
import shutil
import subprocess
import sys
import tomllib
import zipfile
from pathlib import Path

import pytest


def _preparation_module():
    path = Path(__file__).with_name("prepare_internal_child_real_vertical_rcc.py")
    spec = importlib.util.spec_from_file_location("vertical_preparation_test", path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def _write_core_wheel(path: Path, version: str, package_bytes: bytes) -> None:
    dist_info = f"actions_core-{version}.dist-info"
    members = {
        "actions/__init__.py": package_bytes,
        f"{dist_info}/METADATA": (
            f"Metadata-Version: 2.1\nName: actions-core\nVersion: {version}\n\n"
        ).encode(),
        f"{dist_info}/WHEEL": b"Wheel-Version: 1.0\n",
    }
    rows = []
    for name, content in members.items():
        digest = base64.urlsafe_b64encode(
            hashlib.sha256(content).digest()
        ).decode().rstrip("=")
        rows.append((name, "sha256=" + digest, str(len(content))))
    record_name = f"{dist_info}/RECORD"
    rows.append((record_name, "", ""))
    record = io.StringIO()
    csv.writer(record, lineterminator="\n").writerows(rows)
    with zipfile.ZipFile(path, "w") as archive:
        for name, content in members.items():
            archive.writestr(name, content)
        archive.writestr(record_name, record.getvalue())


def test_source_bound_core_version_excludes_published_release():
    from packaging.specifiers import SpecifierSet
    from packaging.version import Version

    module = _preparation_module()
    candidate_hash = "0123456789abcdef" + "0" * 48
    version = module._source_bound_test_version("1.1.1", candidate_hash)
    exact = SpecifierSet("==" + version)
    assert Version(version) in exact
    assert Version("1.1.1") not in exact
    assert version == "1.1.1." + str(1 + int(candidate_hash[:15], 16))
    assert 0 < int(version.rsplit(".", 1)[1]) < 2**64 - 1
    maximum_hash = "f" * 64
    maximum_version = module._source_bound_test_version("1.1.1", maximum_hash)
    assert maximum_version == "1.1.1." + str(1 + int("f" * 15, 16))
    assert int(maximum_version.rsplit(".", 1)[1]) < 2**64 - 1
    with pytest.raises(ValueError, match="SHA-256"):
        module._source_bound_test_version("1.1.1", "not-a-digest")


def test_generated_exact_pin_passes_compiler_and_rejects_published_version(tmp_path):
    module = _preparation_module()
    candidate_hash = "0123456789abcdef" + "0" * 48
    repository = Path(__file__).parents[2]
    core_project = tomllib.loads((repository / "actions/pyproject.toml").read_text())
    core_version = core_project["tool"]["poetry"]["version"]
    version = module._source_bound_test_version(core_version, candidate_hash)

    project = tomllib.loads(
        (repository / "action_server/pyproject.toml").read_text()
    )
    runtime_range = project["tool"]["poetry"]["dependencies"]["actions-core"][
        "version"
    ]
    runtime_wheel = tmp_path / "runtime-requirement-fixture.whl"
    try:
        with zipfile.ZipFile(runtime_wheel, "w") as archive:
            archive.writestr(
                "actions_runtime-0.dist-info/METADATA",
                "Metadata-Version: 2.1\nName: actions-runtime\nVersion: 0\n"
                f"Requires-Dist: actions-core ({runtime_range})\n\n",
            )
        script = Path(__file__).with_name("run_internal_child_vertical_ci.sh").read_text()
        marker = (
            '"$host_venv/bin/python" - "$core_version" "$core_test_version" '
            '"$runtime_wheel" <<\'PY\'\n'
        )
        check_block = script.split(marker, 1)[1].split("\nPY", 1)[0]
        subprocess.run(
            [sys.executable, "-", core_version, version, str(runtime_wheel)],
            input=check_block,
            text=True,
            check=True,
            capture_output=True,
        )
    finally:
        runtime_wheel.unlink(missing_ok=True)


def test_binary_inputs_are_read_without_platform_text_translation(tmp_path, monkeypatch):
    module = _preparation_module()
    payload = b"PK\r\n\x1a\x00end"
    wheel = tmp_path / "fixture.whl"
    wheel.write_bytes(payload)
    real_open = os.open
    binary_flag = getattr(os, "O_BINARY", 1 << 28)

    def open_binary(path, flags):
        assert flags & binary_flag
        return real_open(path, flags if os.name == "nt" else flags & ~binary_flag)

    monkeypatch.setattr(os, "O_BINARY", binary_flag, raising=False)
    monkeypatch.setattr(os, "open", open_binary)
    assert module._read_regular(wheel, byte_limit=len(payload)) == payload
    with pytest.raises(ValueError, match="bounded input"):
        module._read_regular(wheel, byte_limit=len(payload) - 1)


def test_source_bound_core_wheel_preserves_payload_and_record(tmp_path):
    module = _preparation_module()
    candidate = tmp_path / "candidate.whl"
    _write_core_wheel(candidate, "1.1.1", b"candidate package bytes")
    candidate_hash = hashlib.sha256(candidate.read_bytes()).hexdigest()
    test_version = module._source_bound_test_version("1.1.1", candidate_hash)
    test_candidate = tmp_path / f"actions_core-{test_version}-py3-none-any.whl"
    _write_core_wheel(test_candidate, test_version, b"candidate package bytes")
    assert (
        module._verify_test_candidate_wheel(
            candidate.read_bytes(), test_candidate.read_bytes(), candidate_hash
        )
        == test_version
    )
    staged_directory = tmp_path / "action-role"
    staged_directory.mkdir()
    staged_candidate = staged_directory / test_candidate.name
    shutil.copyfile(test_candidate, staged_candidate)
    module._verify_staged_test_wheel(
        test_candidate,
        staged_candidate,
        hashlib.sha256(test_candidate.read_bytes()).hexdigest(),
    )
    _write_core_wheel(test_candidate, test_version, b"changed package bytes")
    with pytest.raises(ValueError, match="changed candidate package bytes"):
        module._verify_test_candidate_wheel(
            candidate.read_bytes(), test_candidate.read_bytes(), candidate_hash
        )


@pytest.mark.parametrize("embedded", [b"current built Canvas", b"stale Canvas"])
def test_vertical_rejects_stale_embedded_canvas(tmp_path, embedded):
    script = Path(__file__).with_name("run_internal_child_vertical_ci.sh").read_text()
    guard = script.split("<<'CANVAS'\n", 1)[1].split("\nCANVAS", 1)[0]
    canvas = tmp_path / "canvas.html"
    canvas.write_bytes(b"current built Canvas")
    wheel = tmp_path / "runtime.whl"
    with zipfile.ZipFile(wheel, "w") as archive:
        archive.writestr(
            "actions/server/_static_contents.py",
            "FILE_CONTENTS = " + repr({"canvas.html": embedded}),
        )
    result = subprocess.run(
        [sys.executable, "-", str(wheel), str(canvas)],
        input=guard,
        capture_output=True,
        text=True,
    )
    assert (result.returncode == 0) == (embedded == canvas.read_bytes())
    if result.returncode:
        assert "embedded Canvas differs" in result.stderr


@pytest.mark.skipif(
    sys.platform != "linux", reason="installed RCC preparation is Linux-only"
)
def test_preparation_uses_stable_private_rcc_home(tmp_path):
    path = Path(__file__).with_name("prepare_internal_child_real_vertical_rcc.py")
    spec = importlib.util.spec_from_file_location("vertical_home_preparation", path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    role = module._make_role(tmp_path, "action", b"dependencies: {}\n")
    assert role.environment["HOME"] == str(role.robocorp_home)
    assert role.environment["ROBOCORP_HOME"] == str(role.robocorp_home)
    assert role.robocorp_home.stat().st_mode & 0o777 == 0o700


@pytest.mark.parametrize("status", [0, 124])
def test_supervised_rcc_retains_diagnostics_before_reporting_result(tmp_path, status):
    path = Path(__file__).with_name("prepare_internal_child_real_vertical_rcc.py")
    spec = importlib.util.spec_from_file_location("vertical_preparation", path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    home, temporary = tmp_path / "robocorp-home", tmp_path / "tmp"
    home.mkdir()
    temporary.mkdir()

    def supervised(*args, **kwargs):
        return status, b"owned RCC stdout", b"owned RCC stderr"

    def run():
        return module._run_supervised(
            supervised,
            ["rcc", "env", "acquire"],
            {"ROBOCORP_HOME": str(home), "TMPDIR": str(temporary)},
            "acquire",
            120,
            10803773440,
        )

    if status:
        with pytest.raises(RuntimeError, match="status 124"):
            run()
    else:
        assert run() == b"owned RCC stdout"
    assert (tmp_path / "rcc-acquire.stdout.log").read_bytes() == b"owned RCC stdout"
    assert (tmp_path / "rcc-acquire.stderr.log").read_bytes() == b"owned RCC stderr"


@pytest.mark.skipif(sys.platform != "linux", reason="Linux installed vertical shell")
@pytest.mark.parametrize(
    "existing",
    ["absent", "matching", "different", "symlink", "directory", "not-executable"],
)
def test_vertical_preserves_and_verifies_existing_rcc(tmp_path, existing):
    root = Path(__file__).parents[2]
    script = (root / "developer/tests/run_internal_child_vertical_ci.sh").read_text()
    admission = script.split('runtime_rcc="$repo_root/', 1)[1]
    admission = (
        'runtime_rcc="$repo_root/'
        + admission.split('\ncd "$repo_root/action_server"', 1)[0]
    )
    source = tmp_path / "pinned-rcc"
    source.write_bytes(b"exact pinned executable fixture")
    source.chmod(0o700)
    target = tmp_path / "action_server/src/actions/server/bin/rcc-18.20.0"
    target.parent.mkdir(parents=True)
    if existing == "symlink":
        target.symlink_to(source)
    elif existing == "directory":
        target.mkdir()
    elif existing != "absent":
        target.write_bytes(
            b"wrong bytes" if existing == "different" else source.read_bytes()
        )
        target.chmod(0o600 if existing == "not-executable" else 0o700)
    before = target.lstat() if existing != "absent" else None
    environment = os.environ.copy()
    environment.update(
        repo_root=str(tmp_path),
        rcc=str(source),
        rcc_sha256=hashlib.sha256(source.read_bytes()).hexdigest(),
    )
    result = subprocess.run(
        ["bash", "-e", "-u", "-o", "pipefail", "-c", admission],
        env=environment,
        capture_output=True,
        text=True,
    )
    assert (result.returncode == 0) == (
        existing in {"absent", "matching"}
    ), result.stderr
    if before is not None:
        after = target.lstat()
        assert (after.st_ino, after.st_mode, after.st_mtime_ns, after.st_ctime_ns) == (
            before.st_ino,
            before.st_mode,
            before.st_mtime_ns,
            before.st_ctime_ns,
        )
    if existing in {"absent", "matching"}:
        assert target.read_bytes() == source.read_bytes()
