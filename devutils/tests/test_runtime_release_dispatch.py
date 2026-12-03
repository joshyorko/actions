import hashlib
import importlib.util
import json
import os
import subprocess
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


def create_checkout(tmp_path):
    checkout = tmp_path / "checkout"
    checkout.mkdir()
    subprocess.run(["git", "init", "--quiet", "-b", "community"], cwd=checkout, check=True)
    subprocess.run(["git", "config", "user.name", "Release Test"], cwd=checkout, check=True)
    subprocess.run(["git", "config", "user.email", "release@example.invalid"], cwd=checkout, check=True)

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
        "work-items/pyproject.toml": '[tool.poetry]\nname = "actions-work-items"\nversion = "0.7.0"\n',
        ".github/workflows/actions_runtime_pypi_release.yml": "cibuildwheel==2.23.4\n",
        "action_server/scripts/_download_rcc.py": 'RCC_VERSION = "18.20.0"\n',
    }
    for relative, contents in metadata.items():
        path = checkout / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(contents)
    subprocess.run(["git", "add", "."], cwd=checkout, check=True)
    subprocess.run(["git", "commit", "--quiet", "-m", "release metadata"], cwd=checkout, check=True)
    return checkout


def write_evidence(release, artifacts_dir, plan):
    source_sha = plan["source_sha"]
    evidence = artifacts_dir / "evidence"
    evidence.mkdir()
    producer = {
        "source_sha": source_sha,
        "run_id": plan["producer"]["run_id"],
        "run_attempt": plan["producer"]["run_attempt"],
        "toolchain": plan["toolchain"],
    }
    (evidence / "producer.json").write_text(json.dumps(producer))

    platforms = {}
    smoke = {"artifacts": []}
    signing = {"native": {}}
    for platform in plan["platforms"]:
        platform_id = platform["id"]
        platforms[platform_id] = {
            "status": "success",
            "source_sha": source_sha,
            "run_id": plan["producer"]["run_id"],
            "run_attempt": plan["producer"]["run_attempt"],
        }
        signing["native"][platform_id] = "unsigned"
    (evidence / "platform-results.json").write_text(json.dumps({"platforms": platforms, "source_sha": source_sha}))

    for artifact in plan["artifacts"]:
        path = artifacts_dir / artifact["basename"]
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(artifact["basename"].encode())
        smoke["artifacts"].append({
            "slot": artifact["slot"],
            "basename": artifact["basename"],
            "status": "success",
            "source_sha": source_sha,
            "sha256": sha256(path),
        })
    (evidence / "smoke.json").write_text(json.dumps(smoke))
    (evidence / "signing.json").write_text(json.dumps(signing))
    return evidence


def make_bundle(tmp_path, release=None):
    release = release or load_release()
    checkout = create_checkout(tmp_path)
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

    assert plan["source_sha"] == subprocess.run(
        ["git", "-C", str(checkout), "rev-parse", "HEAD"],
        check=True, capture_output=True, text=True,
    ).stdout.strip()
    assert plan["runtime_version"] == "1.4.0"
    assert plan["companion_versions"] == {
        "actions-core": "1.2.0",
        "actions-http-helper": "1.1.0",
        "actions-work-items": "0.7.0",
    }
    assert {row["id"] for row in plan["platforms"]} == {
        "linux-x64", "linux-arm64", "windows-x64", "macos-arm64",
    }
    package_slots = {
        artifact["slot"]
        for artifact in plan["artifacts"]
        if artifact["destination"] == "pypi"
    }
    assert "sdist" in package_slots
    assert len([slot for slot in package_slots if slot.startswith("wheel-cp")]) == 8


@pytest.mark.parametrize("mutation", [
    "missing-artifact", "wrong-digest", "wrong-version", "smoke-failure",
    "source-mismatch", "run-mismatch", "duplicate-artifact", "partial-state",
    "signing-bad", "missing-platform",
])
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
        (artifacts / target["basename"]).rename(artifacts / "actions_runtime-9.9.9-py3-none-any.whl")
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
        platforms = json.loads((artifacts / "evidence" / "platform-results.json").read_text())
        platforms["platforms"].pop("linux-x64")
        (artifacts / "evidence" / "platform-results.json").write_text(json.dumps(platforms))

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
    monkeypatch.setattr(release, "github_state", lambda version: {"release": None, "tag_sha": None, "tag_ref": None})
    release.verify_bundle(bundle, pypi_client=pypi, github_client=github, expect_unpublished=True)

    manifest = json.loads((bundle / "release-bundle.json").read_text())
    pypi_existing = []
    for name, item in manifest["files"].items():
        if name.startswith("pypi/"):
            pypi_existing.append({
                "filename": Path(name).name,
                "size": item["size"],
                "digests": {"sha256": item["sha256"]},
            })
    native_assets = []
    for name, item in manifest["files"].items():
        if name.startswith("native/"):
            native_assets.append({
                "name": Path(name).name,
                "size": item["size"],
                "digest": "sha256:" + item["sha256"],
                "state": "uploaded",
            })
    release_obj = {
        "tag_name": "actions-runtime-" + plan["runtime_version"],
        "target_commitish": plan["source_sha"],
        "draft": False,
        "body": manifest["approval_summary"]["body"],
        "assets": native_assets,
    }
    monkeypatch.setattr(release, "pypi_files", lambda version: pypi_existing)
    monkeypatch.setattr(release, "github_state", lambda version: {
        "release": release_obj,
        "tag_sha": plan["source_sha"],
        "tag_ref": "tag",
    })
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
                    item for key, item in manifest["files"].items()
                    if key.startswith("pypi/") and Path(key).name == name
                )
                self.files.append({
                    "filename": name,
                    "size": item["size"],
                    "digests": {"sha256": item["sha256"]},
                })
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
                item for key, item in manifest["files"].items()
                if key.startswith("native/") and Path(key).name == name
            )
            if digest != "sha256:" + item["sha256"] or size != item["size"]:
                raise release.ReleaseError("wrong upload bytes")
            self.release["assets"].append({
                "name": name,
                "size": size,
                "digest": digest,
                "state": "uploaded",
            })
            github_calls.append(name)

        def ensure_tag(self, version, source_sha):
            self.tag_sha = source_sha
            return source_sha

        def publish_release(self, release_id):
            self.release["draft"] = False

    pypi = MockPyPI()
    github = MockGitHub()
    release.publish_bundle(bundle, pypi_client=pypi, github_client=github)
    first_pypi = list(pypi_calls)
    first_github = list(github_calls)
    release.publish_bundle(bundle, pypi_client=pypi, github_client=github)

    assert pypi_calls == first_pypi
    assert github_calls == first_github
    assert len(pypi_calls) == 9
    assert len(github_calls) == 5


def test_verify_rejects_existing_mismatched_publication(tmp_path, monkeypatch):
    release, _, plan, bundle = make_bundle(tmp_path)
    monkeypatch.setattr(release, "pypi_files", lambda version: [{
        "filename": "actions_runtime-1.4.0.tar.gz",
        "size": 1,
        "digests": {"sha256": "0" * 64},
    }])
    monkeypatch.setattr(release, "github_state", lambda version: {"release": None, "tag_sha": None, "tag_ref": None})
    with pytest.raises(release.ReleaseError):
        release.verify_bundle(bundle, expect_unpublished=True)
