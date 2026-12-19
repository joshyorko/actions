import hashlib
import importlib.util
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).parents[2]
SCRIPT = ROOT / "action_server" / "scripts" / "runtime_release.py"


def load_release():
    spec = importlib.util.spec_from_file_location("runtime_release", SCRIPT)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def sha256(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def create_checkout(tmp_path, runtime_version="1.4.0"):
    checkout = tmp_path / "checkout"
    checkout.mkdir()
    subprocess.run(
        ["git", "init", "--quiet", "-b", "community"], cwd=checkout, check=True
    )
    subprocess.run(
        ["git", "config", "user.name", "Release Test"], cwd=checkout, check=True
    )
    subprocess.run(
        ["git", "config", "user.email", "release@example.invalid"],
        cwd=checkout,
        check=True,
    )

    metadata = {
        "action_server/pyproject.toml": """[tool.poetry]
name = "actions-runtime"
version = "1.4.0"
""",
        "action_server/src/actions/server/__init__.py": '__version__ = "1.4.0"\n',
        "action_server/scripts/verify_published_runtime_floor.py": 'RELEASE_RUNTIME = "1.4.0"\n',
        "action_server/docs/ACTIONS_RUNTIME_CHANGELOG.md": "## actions-runtime-1.4.0\n",
        "actions/pyproject.toml": '[tool.poetry]\nname = "actions-core"\nversion = "1.2.0"\n',
        "actions-http-helper/pyproject.toml": '[tool.poetry]\nname = "actions-http-helper"\nversion = "1.1.0"\n',
        "work-items/pyproject.toml": '[project]\nname = "actions-work-items"\nversion = "0.7.0"\n',
        ".github/workflows/actions_runtime_pypi_release.yml": "cibuildwheel==2.23.4\n",
        "action_server/scripts/_download_rcc.py": 'RCC_VERSION = "18.20.0"\n',
    }
    for relative, contents in metadata.items():
        path = checkout / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(contents.replace("1.4.0", runtime_version))
    subprocess.run(["git", "add", "."], cwd=checkout, check=True)
    subprocess.run(
        ["git", "commit", "--quiet", "-m", "release metadata"], cwd=checkout, check=True
    )
    return checkout


def installed_decisions_receipt(platform, source_sha, binary_digest, run_id, attempt):
    return {
        "platform": platform,
        "status": "PASS",
        "source_sha": source_sha,
        "binary_sha256": binary_digest,
        "machine": "x86_64" if platform == "linux-x64" else "aarch64",
        "run_id": run_id,
        "run_attempt": attempt,
        "default_off": "PASS",
        "canvas_authoring": "PASS",
        "generic_managed_queue": "PASS",
        "typed_review_only_receipt": "PASS",
        "restart_replay": "PASS",
        "malformed_foreign_stale_revoked": "PASS",
    }


def write_evidence(release, artifacts_dir, plan):
    source_sha = plan["source_sha"]
    evidence = artifacts_dir / "evidence"
    evidence.mkdir()
    producer = {
        "source_sha": source_sha,
        "run_id": plan["producer"]["run_id"],
        "run_attempt": plan["producer"]["run_attempt"],
        "toolchain": plan["toolchain"],
        "receipts": {
            "flat": {
                "toolchain": {
                    "python": "3.12.15",
                    "poetry": plan["toolchain"]["poetry"],
                    "cibuildwheel": plan["toolchain"]["cibuildwheel"],
                    "node": "20.19.3",
                    "rcc": plan["toolchain"]["rcc"],
                }
            }
        },
    }
    (evidence / "producer.json").write_text(json.dumps(producer))

    platforms = {}
    smoke = {"artifacts": [], "decisions": []}
    signing = {"native": {}}
    for platform in plan["platforms"]:
        platform_id = platform["id"]
        platforms[platform_id] = {
            "status": "success",
            "source_sha": source_sha,
            "run_id": plan["producer"]["run_id"],
            "run_attempt": plan["producer"]["run_attempt"],
        }
        signing["native"][platform_id] = (
            "unsigned" if platform_id.startswith("linux-") else "signed"
        )
    (evidence / "platform-results.json").write_text(
        json.dumps({"platforms": platforms, "source_sha": source_sha})
    )

    for artifact in plan["artifacts"]:
        path = artifacts_dir / artifact["basename"]
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(artifact["basename"].encode())
        if artifact["kind"] == "native" and artifact["platform"].startswith("linux-"):
            smoke["decisions"].append(
                installed_decisions_receipt(
                    artifact["platform"],
                    source_sha,
                    sha256(path),
                    plan["producer"]["run_id"],
                    plan["producer"]["run_attempt"],
                )
            )
        smoke["artifacts"].append(
            {
                "slot": artifact["slot"],
                "basename": artifact["basename"],
                "status": "success",
                "source_sha": source_sha,
                "sha256": sha256(path),
                "run_id": plan["producer"]["run_id"],
                "run_attempt": plan["producer"]["run_attempt"],
            }
        )
    (evidence / "smoke.json").write_text(json.dumps(smoke))
    (evidence / "signing.json").write_text(json.dumps(signing))
    return evidence


def write_downloaded_workflow_artifacts(artifacts_dir, plan):
    source_sha = plan["source_sha"]
    run_id = plan["producer"]["run_id"]
    run_attempt = plan["producer"]["run_attempt"]
    tree = plan["source"]["tree"]
    plan_dir = artifacts_dir / "runtime-release-plan"
    plan_dir.mkdir(parents=True)
    (plan_dir / "release-plan.json").write_text(json.dumps(plan))

    smoke_receipts = {}
    source_receipts = {}
    for artifact in plan["artifacts"]:
        platform = artifact["platform"]
        if artifact["kind"] == "sdist":
            artifact_dir = artifacts_dir / "runtime-sdist"
            receipt_dir = artifacts_dir / "runtime-build-source-sdist"
            smoke_dir = artifacts_dir / "runtime-sdist-smoke"
            source_name = "runtime-build-source.json"
            smoke_name = "sdist-smoke.json"
        elif artifact["kind"] == "wheel":
            artifact_dir = artifacts_dir / f"runtime-wheels-{platform}"
            receipt_dir = artifacts_dir / f"runtime-build-source-{platform}"
            smoke_dir = artifacts_dir / f"runtime-wheel-smoke-{platform}"
            source_name = "runtime-build-source.json"
            smoke_name = "wheel-smoke.json"
        elif artifact["kind"] == "native":
            artifact_dir = artifacts_dir / f"runtime-native-{platform}"
            receipt_dir = artifacts_dir / f"runtime-native-source-{platform}"
            smoke_dir = artifacts_dir / f"runtime-native-smoke-{platform}"
            source_name = "native-build-source.json"
            smoke_name = "native-smoke.json"
        else:
            continue
        artifact_dir.mkdir(parents=True, exist_ok=True)
        receipt_dir.mkdir(parents=True, exist_ok=True)
        smoke_dir.mkdir(parents=True, exist_ok=True)
        original_name = (
            "action-server.exe"
            if artifact["kind"] == "native" and platform == "windows-x64"
            else "action-server"
            if artifact["kind"] == "native"
            else artifact["basename"]
        )
        path = artifact_dir / original_name
        path.write_bytes(artifact["basename"].encode())
        source_receipts.setdefault(
            receipt_dir,
            {
                "source_sha": source_sha,
                "tree": tree,
                "run_id": run_id,
                "run_attempt": run_attempt,
                "version": plan["runtime_version"],
                "toolchain": {
                    "python": "3.12.15",
                    "poetry": plan["toolchain"]["poetry"],
                    "cibuildwheel": plan["toolchain"]["cibuildwheel"],
                    "node": "20.19.3",
                    "rcc": plan["toolchain"]["rcc"],
                },
                "files": {},
            },
        )["files"][original_name] = sha256(path)
        if artifact["kind"] == "native":
            source_receipts[receipt_dir].update(
                {
                    "platform": platform,
                    "signing": "unsigned"
                    if platform.startswith("linux-")
                    else "signed",
                    "producer_run_id": run_id,
                    "producer_run_attempt": run_attempt,
                    "toolchain": {
                        **source_receipts[receipt_dir]["toolchain"],
                        "go": "1.23.6",
                    },
                }
            )
            receipt = {
                "slot": artifact["slot"],
                "basename": artifact["basename"],
                "status": "success",
                "source_sha": source_sha,
                "sha256": sha256(path),
                "run_id": run_id,
                "run_attempt": run_attempt,
            }
        else:
            receipt = {
                "slot": artifact["slot"],
                "basename": artifact["basename"],
                "status": "success",
                "source_sha": source_sha,
                "sha256": sha256(path),
                "run_id": run_id,
                "run_attempt": run_attempt,
            }
        smoke_receipts.setdefault(smoke_dir, {"artifacts": []})["artifacts"].append(
            receipt
        )
        (receipt_dir / source_name).touch()
        (smoke_dir / smoke_name).touch()

    for directory, payload in source_receipts.items():
        receipt = next(directory.glob("*.json"))
        receipt.write_text(json.dumps(payload))
    for directory, payload in smoke_receipts.items():
        receipt = next(directory.glob("*.json"))
        receipt.write_text(json.dumps(payload))

    for platform in ("linux-x64", "linux-arm64"):
        decisions = artifacts_dir / f"runtime-native-decisions-{platform}"
        decisions.mkdir()
        binary = artifacts_dir / f"runtime-native-{platform}" / "action-server"
        (decisions / "installed-decisions.json").write_text(
            json.dumps(
                installed_decisions_receipt(
                    platform, source_sha, sha256(binary), run_id, run_attempt
                )
            )
        )


def make_bundle(tmp_path, release=None, runtime_version="1.4.0"):
    release = release or load_release()
    checkout = create_checkout(tmp_path, runtime_version)
    plan_path = tmp_path / "release-plan.json"
    assert release.resolve_plan(checkout, plan_path) == plan_path
    plan = json.loads(plan_path.read_text())
    artifacts = tmp_path / "artifacts"
    artifacts.mkdir()
    write_evidence(release, artifacts, plan)
    bundle = tmp_path / "release-bundle"
    release.assemble_bundle(plan_path, artifacts, bundle)
    return release, checkout, plan, bundle


def test_resolve_derives_full_matrix_from_checkout_metadata(tmp_path):
    release = load_release()
    checkout = create_checkout(tmp_path)
    plan_path = tmp_path / "release-plan.json"

    release.resolve_plan(checkout, plan_path)
    plan = json.loads(plan_path.read_text())

    assert (
        plan["source_sha"]
        == subprocess.run(
            ["git", "-C", str(checkout), "rev-parse", "HEAD"],
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()
    )
    assert plan["runtime_version"] == "1.4.0"
    assert plan["companion_versions"] == {
        "actions-core": "1.2.0",
        "actions-http-helper": "1.1.0",
        "actions-work-items": "0.7.0",
    }
    assert {row["id"] for row in plan["platforms"]} == {
        "linux-x64",
        "linux-arm64",
        "windows-x64",
    }
    package_slots = {
        artifact["slot"]
        for artifact in plan["artifacts"]
        if artifact["destination"] == "pypi"
    }
    assert "sdist" in package_slots
    assert len([slot for slot in package_slots if slot.startswith("wheel-cp")]) == 6
    assert {
        artifact["python"]
        for artifact in plan["artifacts"]
        if artifact["kind"] == "wheel"
    } == {"3.12", "3.13"}
    wheels = {
        item["basename"]
        for item in plan["artifacts"]
        if item["slot"] == "wheel-cp312-linux-x64"
    }
    assert (
        "actions_runtime-1.4.0-cp312-cp312-manylinux_2_17_x86_64."
        "manylinux_2_5_x86_64.manylinux1_x86_64.manylinux2014_x86_64.whl" in wheels
    )


@pytest.mark.parametrize(
    "wheel,builder_installed", [(False, False), (True, True), (True, False)]
)
def test_build_source_receipt_measures_installed_wheel_builder(
    tmp_path, wheel, builder_installed
):
    package = tmp_path / "action_server"
    scripts = package / "scripts"
    source = package / "dist"
    module = package / "src/actions/server"
    scripts.mkdir(parents=True)
    source.mkdir()
    module.mkdir(parents=True)
    script = ROOT / "action_server/scripts/write_runtime_build_source.py"
    (scripts / script.name).write_bytes(script.read_bytes())
    (package / "pyproject.toml").write_text(
        '[tool.poetry]\nname = "actions-runtime"\nversion = "1.4.0"\n'
    )
    (module / "_download_rcc.py").write_text('RCC_VERSION = "18.20.0"\n')
    if wheel:
        (source / "actions_runtime-1.4.0-py3-none-any.whl").write_bytes(b"wheel")
    else:
        (source / "actions_runtime-1.4.0.tar.gz").write_bytes(b"sdist")
    if builder_installed:
        dist_info = scripts / "cibuildwheel-2.23.4.dist-info"
        dist_info.mkdir()
        (dist_info / "METADATA").write_text("Name: cibuildwheel\nVersion: 2.23.4\n")
    event = tmp_path / "event.json"
    event.write_text("{}")
    subprocess.run(
        ["git", "init", "--quiet", "-b", "community"],
        cwd=tmp_path,
        check=True,
    )
    subprocess.run(
        ["git", "config", "user.email", "test@example.invalid"],
        cwd=tmp_path,
        check=True,
    )
    subprocess.run(
        ["git", "config", "user.name", "Release Test"],
        cwd=tmp_path,
        check=True,
    )
    subprocess.run(["git", "add", "."], cwd=tmp_path, check=True)
    subprocess.run(
        ["git", "commit", "--quiet", "-m", "fixture"],
        cwd=tmp_path,
        check=True,
    )
    env = os.environ.copy()
    env.update(
        GITHUB_EVENT_PATH=str(event),
        GITHUB_SHA="a" * 40,
        GITHUB_RUN_ID="123",
        GITHUB_RUN_ATTEMPT="1",
        PATH=str(Path(os.environ["PATH"].split(os.pathsep)[0])),
    )
    git = shutil.which("git")
    assert git
    env["PATH"] = str(Path(git).parent)
    result = subprocess.run(
        [sys.executable, "-E", "-S", str(scripts / script.name), "dist"],
        cwd=package,
        env=env,
        capture_output=True,
        text=True,
    )
    receipt_path = package / "runtime-build-source.json"
    if wheel and not builder_installed:
        assert result.returncode != 0
        assert "PackageNotFoundError" in result.stderr
        assert "cibuildwheel" in result.stderr
        assert not receipt_path.exists()
        return
    result.check_returncode()
    receipt = json.loads(receipt_path.read_text())
    assert receipt["toolchain"]["cibuildwheel"] == ("2.23.4" if wheel else None)
    assert receipt["toolchain"]["rcc"] is None


def test_resolve_allows_legacy_source_only_as_qualification(tmp_path):
    release = load_release()
    checkout = create_checkout(tmp_path)
    pyproject = checkout / "action_server/pyproject.toml"
    pyproject.write_text(
        pyproject.read_text().replace('version = "1.4.0"', 'version = "1.3.0"')
    )
    init = checkout / "action_server/src/actions/server/__init__.py"
    init.write_text('__version__ = "1.3.0"\n')
    changelog = checkout / "action_server/docs/ACTIONS_RUNTIME_CHANGELOG.md"
    changelog.write_text("## actions-runtime-1.3.0\n")
    subprocess.run(["git", "add", "."], cwd=checkout, check=True)
    subprocess.run(
        ["git", "commit", "--quiet", "-m", "legacy source"], cwd=checkout, check=True
    )
    plan_path = tmp_path / "legacy-plan.json"

    release.resolve_plan(checkout, plan_path)
    plan = json.loads(plan_path.read_text())

    assert plan["publication"] == {"enabled": False, "reason": "legacy-1.3.0"}


def test_assemble_accepts_exact_namespaced_workflow_downloads(tmp_path, monkeypatch):
    monkeypatch.setenv("GITHUB_RUN_ID", "123")
    monkeypatch.setenv("GITHUB_RUN_ATTEMPT", "1")
    release = load_release()
    checkout = create_checkout(tmp_path)
    plan_path = tmp_path / "release-plan.json"
    release.resolve_plan(checkout, plan_path)
    plan = json.loads(plan_path.read_text())
    artifacts = tmp_path / "artifacts"
    artifacts.mkdir()
    write_downloaded_workflow_artifacts(artifacts, plan)

    bundle = tmp_path / "release-bundle"
    release.assemble_bundle(plan_path, artifacts, bundle)

    manifest = json.loads((bundle / release.BUNDLE_NAME).read_text())
    assert len([name for name in manifest["files"] if name.startswith("pypi/")]) == 7
    assert len([name for name in manifest["files"] if name.startswith("native/")]) == 4
    assert {name for name in manifest["files"] if name.startswith("evidence/")} == {
        "evidence/producer.json",
        "evidence/platform-results.json",
        "evidence/smoke.json",
        "evidence/signing.json",
    }


@pytest.mark.parametrize("layout", ["flat", "workflow"])
@pytest.mark.parametrize(
    "field,value",
    [("machine", "x86_64"), ("canvas_authoring", "FAIL"), ("restart_replay", None)],
)
def test_linux_arm64_requires_complete_native_decisions_receipt(
    tmp_path, monkeypatch, layout, field, value
):
    monkeypatch.setenv("GITHUB_RUN_ID", "123")
    monkeypatch.setenv("GITHUB_RUN_ATTEMPT", "1")
    release = load_release()
    plan_path = release.resolve_plan(create_checkout(tmp_path), tmp_path / "plan.json")
    plan = json.loads(plan_path.read_text())
    artifacts = tmp_path / "artifacts"
    artifacts.mkdir()
    if layout == "workflow":
        write_downloaded_workflow_artifacts(artifacts, plan)
        path = (
            artifacts / "runtime-native-decisions-linux-arm64/installed-decisions.json"
        )
        receipt = payload = json.loads(path.read_text())
    else:
        write_evidence(release, artifacts, plan)
        path = artifacts / "evidence/smoke.json"
        payload = json.loads(path.read_text())
        receipt = next(
            row for row in payload["decisions"] if row["platform"] == "linux-arm64"
        )
    if value is None:
        del receipt[field]
    else:
        receipt[field] = value
    path.write_text(json.dumps(payload))
    with pytest.raises(release.ReleaseError, match="installed Decisions"):
        release.assemble_bundle(plan_path, artifacts, tmp_path / "bad")


def test_rerun_combines_completed_rows_with_matching_retried_producer(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("GITHUB_RUN_ID", "123")
    monkeypatch.setenv("GITHUB_RUN_ATTEMPT", "1")
    release = load_release()
    plan_path = release.resolve_plan(create_checkout(tmp_path), tmp_path / "plan.json")
    artifacts = tmp_path / "artifacts"
    artifacts.mkdir()
    write_downloaded_workflow_artifacts(artifacts, json.loads(plan_path.read_text()))
    monkeypatch.setenv("GITHUB_RUN_ATTEMPT", "2")
    source = artifacts / "runtime-build-source-sdist/runtime-build-source.json"
    source.write_text(json.dumps(dict(json.loads(source.read_text()), run_attempt="2")))
    with pytest.raises(release.ReleaseError, match="run"):
        release.assemble_bundle(plan_path, artifacts, tmp_path / "mixed")
    smoke = artifacts / "runtime-sdist-smoke/sdist-smoke.json"
    payload = json.loads(smoke.read_text())
    payload["artifacts"][0]["run_attempt"] = "2"
    smoke.write_text(json.dumps(payload))
    bundle = release.assemble_bundle(plan_path, artifacts, tmp_path / "retry")
    evidence = json.loads((bundle / "evidence/producer.json").read_text())
    assert str(evidence["receipts"]["sdist"]["run_attempt"]) == "2"
    assert str(evidence["receipts"]["wheels-linux-x64"]["run_attempt"]) == "1"


def test_assemble_accepts_reordered_manylinux_platform_tags(tmp_path, monkeypatch):
    monkeypatch.setenv("GITHUB_RUN_ID", "123")
    monkeypatch.setenv("GITHUB_RUN_ATTEMPT", "1")
    release = load_release()
    checkout = create_checkout(tmp_path)
    plan_path = tmp_path / "release-plan.json"
    release.resolve_plan(checkout, plan_path)
    plan = json.loads(plan_path.read_text())
    artifacts = tmp_path / "artifacts"
    artifacts.mkdir()
    write_downloaded_workflow_artifacts(artifacts, plan)
    old = next(
        item for item in plan["artifacts"] if item["slot"] == "wheel-cp312-linux-x64"
    )["basename"]
    reordered = old.replace(
        "manylinux_2_17_x86_64.manylinux_2_5_x86_64."
        "manylinux1_x86_64.manylinux2014_x86_64",
        "manylinux_2_5_x86_64.manylinux1_x86_64."
        "manylinux2014_x86_64.manylinux_2_17_x86_64",
    )
    wheel_dir = artifacts / "runtime-wheels-linux-x64"
    (wheel_dir / old).rename(wheel_dir / reordered)
    receipt = json.loads(
        (
            artifacts / "runtime-build-source-linux-x64/runtime-build-source.json"
        ).read_text()
    )
    receipt["files"][reordered] = receipt["files"].pop(old)
    (artifacts / "runtime-build-source-linux-x64/runtime-build-source.json").write_text(
        json.dumps(receipt)
    )
    smoke_path = artifacts / "runtime-wheel-smoke-linux-x64/wheel-smoke.json"
    smoke = json.loads(smoke_path.read_text())
    for item in smoke["artifacts"]:
        if item["basename"] == old:
            item["basename"] = reordered
    smoke_path.write_text(json.dumps(smoke))

    bundle = tmp_path / "reordered-bundle"
    release.assemble_bundle(plan_path, artifacts, bundle)
    manifest = json.loads((bundle / release.BUNDLE_NAME).read_text())
    assert any(Path(name).name == reordered for name in manifest["files"])


def test_legacy_plan_verifies_locally_without_remote_publication(tmp_path, monkeypatch):
    release, _, _, bundle = make_bundle(tmp_path, runtime_version="1.3.0")
    monkeypatch.setattr(
        release,
        "pypi_project_files",
        lambda *args: pytest.fail("qualification attempted registry access"),
    )
    monkeypatch.setattr(
        release,
        "client_list_files",
        lambda *args: pytest.fail("qualification attempted PyPI access"),
    )
    monkeypatch.setattr(
        release,
        "client_github_state",
        lambda *args: pytest.fail("qualification attempted GitHub access"),
    )
    release.verify_bundle(bundle, qualification_only=True)
    manifest_path = bundle / release.BUNDLE_NAME
    manifest = json.loads(manifest_path.read_text())
    manifest["publication"] = {"enabled": True, "reason": "post-1.3.0"}
    manifest_path.write_text(json.dumps(manifest))
    with pytest.raises(release.ReleaseError, match="publication mode"):
        release.publish_bundle(bundle)


@pytest.mark.parametrize(
    "mutation",
    [
        "missing-artifact",
        "wrong-digest",
        "wrong-version",
        "smoke-failure",
        "source-mismatch",
        "run-mismatch",
        "duplicate-artifact",
        "partial-state",
        "signing-bad",
        "missing-platform",
    ],
)
def test_assemble_rejects_adversarial_inventory_and_receipts(tmp_path, mutation):
    release = load_release()
    checkout = create_checkout(tmp_path)
    plan_path = tmp_path / "release-plan.json"
    release.resolve_plan(checkout, plan_path)
    plan = json.loads(plan_path.read_text())
    artifacts = tmp_path / "artifacts"
    artifacts.mkdir()

    write_evidence(release, artifacts, plan)
    target = next(item for item in plan["artifacts"] if item["kind"] == "wheel")
    if mutation == "missing-artifact":
        (artifacts / target["basename"]).unlink()
    elif mutation == "wrong-digest":
        (artifacts / target["basename"]).write_bytes(b"mutated")
    elif mutation == "wrong-version":
        (artifacts / target["basename"]).rename(
            artifacts / "actions_runtime-9.9.9-py3-none-any.whl"
        )
    elif mutation == "smoke-failure":
        smoke = json.loads((artifacts / "evidence" / "smoke.json").read_text())
        smoke["artifacts"][0]["status"] = "failed"
        (artifacts / "evidence" / "smoke.json").write_text(json.dumps(smoke))
    elif mutation == "source-mismatch":
        producer = json.loads((artifacts / "evidence" / "producer.json").read_text())
        producer["source_sha"] = "b" * 40
        (artifacts / "evidence" / "producer.json").write_text(json.dumps(producer))
    elif mutation == "run-mismatch":
        plan["producer"]["run_id"] = 123
        plan["producer"]["run_attempt"] = 2
        plan_path.write_text(json.dumps(plan))
        producer = json.loads((artifacts / "evidence" / "producer.json").read_text())
        producer["run_id"] = 124
        (artifacts / "evidence" / "producer.json").write_text(json.dumps(producer))
    elif mutation == "duplicate-artifact":
        (artifacts / ("copy-" + target["basename"])).write_bytes(b"duplicate")
    elif mutation == "partial-state":
        for receipt in (artifacts / "evidence").glob("*.json"):
            if receipt.name == "platform-results.json":
                receipt.write_text("{}")
    elif mutation == "signing-bad":
        signing = json.loads((artifacts / "evidence" / "signing.json").read_text())
        signing["native"]["linux-x64"] = "partial"
        (artifacts / "evidence" / "signing.json").write_text(json.dumps(signing))
    elif mutation == "missing-platform":
        platforms = json.loads(
            (artifacts / "evidence" / "platform-results.json").read_text()
        )
        platforms["platforms"].pop("linux-x64")
        (artifacts / "evidence" / "platform-results.json").write_text(
            json.dumps(platforms)
        )

    with pytest.raises(release.ReleaseError):
        release.assemble_bundle(plan_path, artifacts, tmp_path / "release-bundle")


def test_assemble_rejects_symlinks_hardlinks_and_traversal(tmp_path):
    release, _, plan, _ = make_bundle(tmp_path)
    (tmp_path / "other").mkdir()
    checkout = create_checkout(tmp_path / "other")
    plan_path = tmp_path / "other-plan.json"
    release.resolve_plan(checkout, plan_path)
    plan = json.loads(plan_path.read_text())
    artifacts = tmp_path / "unsafe"
    artifacts.mkdir()
    write_evidence(release, artifacts, plan)
    outside = tmp_path / "outside"
    outside.write_text("outside")
    (artifacts / "linked.whl").symlink_to(outside)
    with pytest.raises(release.ReleaseError):
        release.assemble_bundle(plan_path, artifacts, tmp_path / "unsafe-bundle")

    (artifacts / "linked.whl").unlink()
    target = next(item for item in plan["artifacts"] if item["kind"] == "wheel")
    os.link(artifacts / target["basename"], artifacts / "hardlink.whl")
    with pytest.raises(release.ReleaseError):
        release.assemble_bundle(plan_path, artifacts, tmp_path / "unsafe-bundle")


def test_verify_read_only_and_confirm_exact_published_state(tmp_path, monkeypatch):
    release, _, plan, bundle = make_bundle(tmp_path)
    pypi = release.PyPIClient()
    github = release.GitHubClient()

    monkeypatch.setattr(release, "pypi_files", lambda version: [])
    monkeypatch.setattr(
        release,
        "pypi_project_files",
        lambda distribution, version: [
            {
                "filename": f"{distribution.replace('-', '_')}-{version}-py3-none-any.whl",
                "packagetype": "bdist_wheel",
            }
        ],
    )
    monkeypatch.setattr(
        release,
        "github_state",
        lambda version: {"release": None, "tag_sha": None, "tag_ref": None},
    )
    release.verify_bundle(
        bundle, pypi_client=pypi, github_client=github, expect_unpublished=True
    )

    manifest = json.loads((bundle / "release-bundle.json").read_text())
    pypi_existing = []
    for name, item in manifest["files"].items():
        if name.startswith("pypi/"):
            pypi_existing.append(
                {
                    "filename": Path(name).name,
                    "size": item["size"],
                    "digests": {"sha256": item["sha256"]},
                }
            )
    native_assets = []
    for name, item in manifest["files"].items():
        if name.startswith("native/"):
            native_assets.append(
                {
                    "name": Path(name).name,
                    "size": item["size"],
                    "digest": "sha256:" + item["sha256"],
                    "state": "uploaded",
                }
            )
    release_obj = {
        "tag_name": "actions-runtime-" + plan["runtime_version"],
        "target_commitish": plan["source_sha"],
        "draft": False,
        "body": manifest["approval_summary"]["body"],
        "assets": native_assets,
    }
    monkeypatch.setattr(release, "pypi_files", lambda version: pypi_existing)
    monkeypatch.setattr(
        release,
        "github_state",
        lambda version: {
            "release": release_obj,
            "tag_sha": plan["source_sha"],
            "tag_ref": "tag",
        },
    )
    release.confirm_bundle(bundle, pypi_client=pypi, github_client=github)


def test_publish_is_missing_only_idempotent_and_never_overwrites(tmp_path, monkeypatch):
    release, _, plan, bundle = make_bundle(tmp_path)
    manifest = json.loads((bundle / "release-bundle.json").read_text())
    pypi_calls = []
    github_calls = []

    class MockPyPI:
        def __init__(self):
            self.files = []

        def list_files(self, version):
            return list(self.files)

        def upload(self, version, paths):
            for path in paths:
                name = Path(path).name
                item = next(
                    item
                    for key, item in manifest["files"].items()
                    if key.startswith("pypi/") and Path(key).name == name
                )
                self.files.append(
                    {
                        "filename": name,
                        "size": item["size"],
                        "digests": {"sha256": item["sha256"]},
                    }
                )
                pypi_calls.append(name)

    class MockGitHub:
        def __init__(self):
            self.release = None
            self.tag_sha = None

        def state(self, version):
            return {
                "release": self.release,
                "tag_sha": self.tag_sha,
                "tag_ref": "tag" if self.tag_sha else None,
            }

        def ensure_release(self, version, source_sha, body):
            if self.release is None:
                self.release = {
                    "id": 77,
                    "tag_name": "actions-runtime-" + version,
                    "target_commitish": source_sha,
                    "draft": True,
                    "body": body,
                    "assets": [],
                }
            return self.release

        def upload_asset(self, release_id, name, path, digest, size):
            item = next(
                item
                for key, item in manifest["files"].items()
                if key.startswith("native/") and Path(key).name == name
            )
            if digest != "sha256:" + item["sha256"] or size != item["size"]:
                raise release.ReleaseError("wrong upload bytes")
            self.release["assets"].append(
                {
                    "name": name,
                    "size": size,
                    "digest": digest,
                    "state": "uploaded",
                }
            )
            github_calls.append(name)

        def ensure_tag(self, version, source_sha):
            assert self.tag_sha is None, "completed retry tried to write the tag"
            self.tag_sha = source_sha
            return source_sha

        def publish_release(self, release_id):
            assert self.release["draft"], "completed retry tried to republish"
            self.release["draft"] = False

    pypi = MockPyPI()
    github = MockGitHub()
    original_upload = pypi.upload
    pypi.upload = lambda version, paths: original_upload(version, paths[:2])
    with pytest.raises(release.ReleaseError, match="PyPI inventory is incomplete"):
        release.publish_bundle(bundle, pypi_client=pypi, github_client=github)
    assert github.release["draft"] and github.tag_sha is None
    pypi.upload = original_upload
    release.publish_bundle(bundle, pypi_client=pypi, github_client=github)
    first_pypi = list(pypi_calls)
    first_github = list(github_calls)
    release.publish_bundle(bundle, pypi_client=pypi, github_client=github)

    assert pypi_calls == first_pypi
    assert github_calls == first_github
    assert len(pypi_calls) == 7
    assert len(github_calls) == 4


def test_verify_rejects_existing_mismatched_publication(tmp_path, monkeypatch):
    release, _, plan, bundle = make_bundle(tmp_path)
    monkeypatch.setattr(
        release,
        "pypi_files",
        lambda version: [
            {
                "filename": "actions_runtime-1.4.0.tar.gz",
                "size": 1,
                "digests": {"sha256": "0" * 64},
            }
        ],
    )
    monkeypatch.setattr(
        release,
        "github_state",
        lambda version: {"release": None, "tag_sha": None, "tag_ref": None},
    )
    with pytest.raises(release.ReleaseError):
        release.verify_bundle(
            bundle, pypi_client=release.PyPIClient(), expect_unpublished=True
        )


def test_verify_requires_every_exact_companion_version(tmp_path, monkeypatch):
    release, _, plan, bundle = make_bundle(tmp_path)
    monkeypatch.setattr(release, "pypi_files", lambda version: [])
    monkeypatch.setattr(
        release,
        "pypi_project_files",
        lambda distribution, version: [
            {
                "filename": f"{distribution.replace('-', '_')}-{version}-py3-none-any.whl",
                "packagetype": "bdist_wheel",
            }
        ],
    )
    monkeypatch.setattr(
        release,
        "github_state",
        lambda version: {"release": None, "tag_sha": None, "tag_ref": None},
    )
    monkeypatch.setattr(
        release,
        "pypi_project_files",
        lambda distribution, version: (
            [] if distribution == "actions-work-items" else [{"filename": "ok.whl"}]
        ),
    )

    with pytest.raises(release.ReleaseError, match="actions-work-items==0.7.0"):
        release.verify_bundle(bundle, expect_unpublished=True)

    # Sdist-only or yanked-only companion files must not satisfy wheel availability.
    for bad_files in (
        [{"filename": "actions_work_items-0.7.0.tar.gz", "packagetype": "sdist"}],
        [
            {
                "filename": "actions_work_items-0.7.0-py3-none-any.whl",
                "packagetype": "bdist_wheel",
                "yanked": True,
            }
        ],
    ):
        monkeypatch.setattr(
            release,
            "pypi_project_files",
            lambda distribution, version, bad=bad_files: (
                bad if distribution == "actions-work-items" else [{"filename": "ok.whl"}]
            ),
        )
        with pytest.raises(release.ReleaseError, match="actions-work-items==0.7.0"):
            release.verify_bundle(bundle, expect_unpublished=True)


def test_github_missing_ref_does_not_hide_transport_failures(tmp_path, monkeypatch):
    release = load_release()

    class Result:
        returncode = 1
        stdout = b""
        stderr = b"network unavailable"

    monkeypatch.setattr(release.subprocess, "run", lambda *args, **kwargs: Result())
    with pytest.raises(release.ReleaseError, match="GitHub API GET failed"):
        release.github_api("repos/joshyorko/actions/git/ref/tags/missing", missing=True)


def test_preflight_stops_builds_for_missing_companions_or_existing_release(
    tmp_path, monkeypatch
):
    release = load_release()
    path = release.resolve_plan(create_checkout(tmp_path), tmp_path / "plan.json")
    plan = json.loads(path.read_text())
    monkeypatch.setattr(
        release, "github_api", lambda endpoint: {"protection_rules": []}
    )
    with pytest.raises(release.ReleaseError, match="required reviewer"):
        release.preflight(plan)
    monkeypatch.setattr(
        release,
        "github_api",
        lambda endpoint: {
            "protection_rules": [
                {
                    "type": "required_reviewers",
                    "reviewers": [{"type": "User", "reviewer": {"login": "joshyorko"}}],
                }
            ]
        },
    )
    monkeypatch.setattr(release, "pypi_project_files", lambda project, version: [])
    with pytest.raises(release.ReleaseError, match="companion"):
        release.preflight(plan)
    monkeypatch.setattr(
        release,
        "pypi_project_files",
        lambda project, version: [
            {"filename": f"{project.replace('-', '_')}-{version}-py3-none-any.whl"}
        ],
    )
    monkeypatch.setattr(
        release, "github_state", lambda version: {"release": None, "tag_ref": None}
    )
    with pytest.raises(release.ReleaseError, match="resume its original release run"):
        release.preflight(plan)
    monkeypatch.setattr(release, "pypi_files", lambda version: [])
    release.preflight(plan)


@pytest.mark.parametrize(
    "state,login,environment",
    [
        ("approved", "joshyorko", "pypi"),
        ("rejected", "joshyorko", "pypi"),
        ("approved", "joshyorko", "staging"),
        ("approved", "another-user", "pypi"),
    ],
)
def test_protected_job_requires_owner_approval_for_this_run(
    monkeypatch, state, login, environment
):
    release = load_release()
    monkeypatch.setenv("GITHUB_RUN_ID", "987")

    def api(endpoint):
        assert endpoint == "repos/joshyorko/actions/actions/runs/987/approvals"
        return [
            {
                "state": state,
                "user": {"login": login},
                "environments": [{"name": environment}],
            }
        ]

    monkeypatch.setattr(release, "github_api", api)
    if (state, login, environment) == ("approved", "joshyorko", "pypi"):
        release.require_owner_approval()
    else:
        with pytest.raises(release.ReleaseError, match="approval"):
            release.require_owner_approval()


def test_github_state_resolves_annotated_tag_objects(monkeypatch):
    release = load_release()

    def api(endpoint, **kwargs):
        if "/releases?" in endpoint:
            return []
        if endpoint.endswith("/git/ref/tags/actions-runtime-1.4.0"):
            return {"object": {"type": "tag", "sha": "tag-object"}}
        if endpoint.endswith("/git/tags/tag-object"):
            return {"object": {"type": "commit", "sha": "a" * 40}}
        raise AssertionError(endpoint)

    monkeypatch.setattr(release, "github_api", api)
    assert release.github_state("1.4.0")["tag_sha"] == "a" * 40


def test_release_draft_identity_depends_on_exact_bundle(tmp_path):
    release, _, plan, bundle = make_bundle(tmp_path)
    plan_path = tmp_path / "release-plan.json"
    artifacts = tmp_path / "artifacts"
    binary = next(row for row in plan["artifacts"] if row["slot"] == "native-linux-x64")
    (artifacts / binary["basename"]).write_bytes(b"second build")
    smoke = artifacts / "evidence/smoke.json"
    receipts = json.loads(smoke.read_text())
    next(row for row in receipts["artifacts"] if row["slot"] == binary["slot"])[
        "sha256"
    ] = sha256(artifacts / binary["basename"])
    next(row for row in receipts["decisions"] if row["platform"] == binary["platform"])[
        "binary_sha256"
    ] = sha256(artifacts / binary["basename"])
    smoke.write_text(json.dumps(receipts))
    other = release.assemble_bundle(plan_path, artifacts, tmp_path / "other-bundle")
    assert (
        release.load_bundle(bundle)["approval_summary"]["body"]
        != release.load_bundle(other)["approval_summary"]["body"]
    )


def test_verify_bundle_checks_companions_via_pypi_client(tmp_path):
    release, _, _, bundle = make_bundle(tmp_path, runtime_version="1.4.0")

    class MissingCompanionPyPI(release.PyPIClient):
        def list_files(self, version):
            return []

        def list_project_files(self, distribution, version):
            if distribution == "actions-work-items":
                return [
                    {
                        "filename": f"actions_work_items-{version}.tar.gz",
                        "packagetype": "sdist",
                    }
                ]
            return [
                {
                    "filename": f"{distribution.replace('-', '_')}-{version}-py3-none-any.whl",
                    "packagetype": "bdist_wheel",
                }
            ]

    class EmptyGitHub(release.GitHubClient):
        def state(self, version):
            return {"release": None, "tag_sha": None, "tag_ref": None}

    with pytest.raises(
        release.ReleaseError,
        match="required companion is unavailable from PyPI: actions-work-items",
    ):
        release.verify_bundle(
            bundle,
            pypi_client=MissingCompanionPyPI(),
            github_client=EmptyGitHub(),
            expect_unpublished=True,
        )
