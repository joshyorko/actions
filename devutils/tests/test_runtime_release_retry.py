import importlib.util
import json
import shutil
from pathlib import Path
from types import SimpleNamespace

import pytest

from test_runtime_release_dispatch import create_checkout, make_bundle


@pytest.fixture(autouse=True)
def first_attempt(monkeypatch):
    monkeypatch.setenv("GITHUB_RUN_ATTEMPT", "1")


ROOT = Path(__file__).parents[2]
SCRIPT = ROOT / "action_server/scripts/runtime_release_retry.py"


def load_retry():
    spec = importlib.util.spec_from_file_location("runtime_release_retry", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_plan_retry_preserves_original_producer_and_rejects_mismatch(
    tmp_path, monkeypatch
):
    retry = load_retry()
    monkeypatch.setenv("GITHUB_RUN_ID", "123")
    monkeypatch.setenv("GITHUB_RUN_ATTEMPT", "1")
    monkeypatch.setenv("GITHUB_WORKFLOW", "Actions Runtime Release")
    checkout = create_checkout(tmp_path)
    old = tmp_path / "old.json"
    current = tmp_path / "current.json"
    retry.release.resolve_plan(checkout, old)
    monkeypatch.setenv("GITHUB_RUN_ATTEMPT", "2")
    retry.release.resolve_plan(checkout, current)
    retry.reuse_plan(current, old)
    assert current.read_bytes() == old.read_bytes()
    value = json.loads(current.read_text())
    value["producer"]["run_attempt"] = 2
    value["source_sha"] = "a" * 40
    current.write_text(json.dumps(value))
    with pytest.raises(retry.release.ReleaseError):
        retry.reuse_plan(current, old)


def test_bundle_retry_rejects_changed_manifest_and_members(tmp_path, monkeypatch):
    retry = load_retry()
    monkeypatch.setenv("GITHUB_RUN_ID", "123")
    monkeypatch.setenv("GITHUB_RUN_ATTEMPT", "1")
    _, _, _, bundle = make_bundle(tmp_path, release=retry.release)
    retained = tmp_path / "retained"
    shutil.copytree(bundle, retained)
    retry.compare_bundle(bundle, retained)
    path = next((bundle / "pypi").iterdir())
    path.write_bytes(b"wrong")
    with pytest.raises(retry.release.ReleaseError):
        retry.compare_bundle(bundle, retained)


@pytest.mark.parametrize(
    "records,expected",
    [([], None), ([{"id": 3, "name": "runtime-release-plan", "expired": False}], 3)],
)
def test_artifact_lookup_only_accepts_exact_single_live_match(
    monkeypatch, records, expected
):
    retry = load_retry()
    monkeypatch.setenv("GITHUB_REPOSITORY", "joshyorko/actions")
    monkeypatch.setenv("GITHUB_RUN_ID", "123")
    monkeypatch.setattr(
        retry.subprocess,
        "run",
        lambda *a, **k: SimpleNamespace(
            returncode=0, stdout=json.dumps([{"artifacts": records}]), stderr=""
        ),
    )
    assert retry.find_artifact("runtime-release-plan") == expected


@pytest.mark.parametrize(
    "records",
    [
        [{"id": 3, "name": "runtime-release-plan", "expired": True}],
        [{"id": 3, "name": "runtime-release-plan", "expired": False}] * 2,
    ],
)
def test_artifact_lookup_rejects_expired_and_duplicate(monkeypatch, records):
    retry = load_retry()
    monkeypatch.setenv("GITHUB_REPOSITORY", "joshyorko/actions")
    monkeypatch.setenv("GITHUB_RUN_ID", "123")
    monkeypatch.setattr(
        retry.subprocess,
        "run",
        lambda *a, **k: SimpleNamespace(
            returncode=0, stdout=json.dumps([{"artifacts": records}]), stderr=""
        ),
    )
    with pytest.raises(retry.release.ReleaseError):
        retry.find_artifact("runtime-release-plan")


def test_artifact_lookup_rejects_transport_and_malformed_listing(monkeypatch):
    retry = load_retry()
    monkeypatch.setenv("GITHUB_REPOSITORY", "joshyorko/actions")
    monkeypatch.setenv("GITHUB_RUN_ID", "123")
    for code, output in ((1, "[]"), (0, "{}"), (0, '[{"artifacts":null}]')):
        monkeypatch.setattr(
            retry.subprocess,
            "run",
            lambda *a, **k: SimpleNamespace(returncode=code, stdout=output, stderr=""),
        )
        with pytest.raises(retry.release.ReleaseError):
            retry.find_artifact("runtime-release-bundle")


def test_retained_plan_refuses_other_run_and_future_attempt(tmp_path, monkeypatch):
    retry = load_retry()
    monkeypatch.setenv("GITHUB_RUN_ID", "123")
    monkeypatch.setenv("GITHUB_RUN_ATTEMPT", "1")
    checkout = create_checkout(tmp_path)
    old = tmp_path / "old.json"
    current = tmp_path / "current.json"
    retry.release.resolve_plan(checkout, old)
    monkeypatch.setenv("GITHUB_RUN_ATTEMPT", "2")
    retry.release.resolve_plan(checkout, current)
    original = json.loads(old.read_text())
    for field, value in (("run_id", 124), ("run_attempt", 2), ("run_attempt", 3)):
        changed = json.loads(json.dumps(original))
        changed["producer"][field] = value
        old.write_text(json.dumps(changed))
        with pytest.raises(retry.release.ReleaseError):
            retry.reuse_plan(current, old)


def test_namespaced_reassembly_reuses_original_manifest_and_rejects_bad_smoke(
    tmp_path, monkeypatch
):
    from test_runtime_release_dispatch import write_downloaded_workflow_artifacts

    retry = load_retry()
    monkeypatch.setenv("GITHUB_RUN_ID", "123")
    monkeypatch.setenv("GITHUB_RUN_ATTEMPT", "1")
    checkout = create_checkout(tmp_path)
    plan_path = tmp_path / "release-plan.json"
    retry.release.resolve_plan(checkout, plan_path)
    plan = json.loads(plan_path.read_text())
    artifacts = tmp_path / "artifacts"
    artifacts.mkdir()
    write_downloaded_workflow_artifacts(artifacts, plan)
    original = tmp_path / "original"
    retry.release.assemble_bundle(plan_path, artifacts, original)
    monkeypatch.setenv("GITHUB_RUN_ATTEMPT", "2")
    rebuilt = tmp_path / "rebuilt"
    retry.release.assemble_bundle(plan_path, artifacts, rebuilt)
    retry.compare_bundle(rebuilt, original)
    smoke_path = artifacts / "runtime-sdist-smoke" / "sdist-smoke.json"
    receipt = json.loads(smoke_path.read_text())
    receipt["artifacts"][0]["sha256"] = "0" * 64
    smoke_path.write_text(json.dumps(receipt))
    with pytest.raises(retry.release.ReleaseError):
        retry.release.assemble_bundle(plan_path, artifacts, tmp_path / "bad")


@pytest.mark.parametrize(
    "conclusion,allowed",
    [("skipped", True), ("success", False), ("failure", False), ("cancelled", False)],
)
def test_missing_retry_artifact_requires_proof_upload_never_started(
    monkeypatch, conclusion, allowed
):
    retry = load_retry()
    monkeypatch.setenv("GITHUB_REPOSITORY", "joshyorko/actions")
    monkeypatch.setenv("GITHUB_RUN_ID", "123")
    monkeypatch.setenv("GITHUB_RUN_ATTEMPT", "2")

    def api(command, **kwargs):
        if "/artifacts?" in command[-1]:
            payload = [{"artifacts": []}]
        else:
            payload = [
                {
                    "jobs": [
                        {
                            "name": "resolve",
                            "status": "completed",
                            "steps": [
                                {"name": "Find retained plan", "conclusion": "success"},
                                {
                                    "name": "Download retained plan by ID",
                                    "conclusion": "skipped",
                                },
                                {
                                    "name": "Upload artifact: release-plan.json",
                                    "conclusion": conclusion,
                                },
                            ],
                        }
                    ]
                }
            ]
        return SimpleNamespace(returncode=0, stdout=json.dumps(payload), stderr="")

    monkeypatch.setattr(retry.subprocess, "run", api)
    if allowed:
        assert retry.find_artifact("runtime-release-plan") is None
    else:
        with pytest.raises(retry.release.ReleaseError):
            retry.find_artifact("runtime-release-plan")


def test_producer_attempts_select_only_latest_complete_coherent_row(
    tmp_path, monkeypatch
):
    from test_runtime_release_dispatch import write_downloaded_workflow_artifacts

    retry = load_retry()
    monkeypatch.setenv("GITHUB_RUN_ID", "123")
    monkeypatch.setenv("GITHUB_RUN_ATTEMPT", "1")
    checkout = create_checkout(tmp_path)
    plan_path = tmp_path / "plan.json"
    retry.release.resolve_plan(checkout, plan_path)
    plan = json.loads(plan_path.read_text())
    artifacts = tmp_path / "artifacts"
    artifacts.mkdir()
    write_downloaded_workflow_artifacts(artifacts, plan)
    for path in list(artifacts.iterdir()):
        if path.name != "runtime-release-plan":
            path.rename(artifacts / f"{path.name}-attempt-1")
    monkeypatch.setenv("GITHUB_RUN_ATTEMPT", "2")
    retained = tmp_path / "retained"
    retry.release.assemble_bundle(
        plan_path, artifacts, retained, require_attempt_names=True
    )
    groups = ("runtime-sdist", "runtime-build-source-sdist", "runtime-sdist-smoke")
    shutil.copytree(
        artifacts / f"{groups[0]}-attempt-1", artifacts / f"{groups[0]}-attempt-2"
    )
    with pytest.raises(retry.release.ReleaseError):
        retry.release.assemble_bundle(plan_path, artifacts, tmp_path / "partial")
    for group in groups[1:]:
        shutil.copytree(
            artifacts / f"{group}-attempt-1", artifacts / f"{group}-attempt-2"
        )
    with pytest.raises(retry.release.ReleaseError):
        retry.release.assemble_bundle(plan_path, artifacts, tmp_path / "mismatched")
    source_path = artifacts / f"{groups[1]}-attempt-2" / "runtime-build-source.json"
    source = json.loads(source_path.read_text())
    source["run_attempt"] = "2"
    source_path.write_text(json.dumps(source))
    smoke_path = artifacts / f"{groups[2]}-attempt-2" / "sdist-smoke.json"
    smoke = json.loads(smoke_path.read_text())
    smoke["artifacts"][0]["run_attempt"] = "2"
    smoke_path.write_text(json.dumps(smoke))
    bundle = tmp_path / "selected"
    retry.release.assemble_bundle(plan_path, artifacts, bundle)
    receipts = json.loads((bundle / "evidence/producer.json").read_text())["receipts"]
    assert str(receipts["sdist"]["run_attempt"]) == "2"
    assert str(receipts["wheels-linux-x64"]["run_attempt"]) == "1"
    assert all((artifacts / f"{group}-attempt-1").is_dir() for group in groups)

    # Even a complete new attempt may not change an immutable approval input.
    recovered = tmp_path / "recovered"
    retry.release.assemble_bundle(
        plan_path,
        artifacts,
        recovered,
        require_attempt_names=True,
        retained_bundle=retained,
    )
    retry.compare_bundle(recovered, retained)
    shutil.rmtree(artifacts / f"{groups[0]}-attempt-1")
    with pytest.raises(retry.release.ReleaseError):
        retry.release.assemble_bundle(
            plan_path,
            artifacts,
            tmp_path / "no-rebind",
            require_attempt_names=True,
            retained_bundle=retained,
        )


def test_workflow_strict_attempt_names_reject_legacy_unqualified_inputs(
    tmp_path, monkeypatch
):
    from test_runtime_release_dispatch import write_downloaded_workflow_artifacts

    retry = load_retry()
    monkeypatch.setenv("GITHUB_RUN_ID", "123")
    monkeypatch.setenv("GITHUB_RUN_ATTEMPT", "1")
    plan_path = tmp_path / "plan.json"
    retry.release.resolve_plan(create_checkout(tmp_path), plan_path)
    artifacts = tmp_path / "artifacts"
    artifacts.mkdir()
    write_downloaded_workflow_artifacts(artifacts, json.loads(plan_path.read_text()))
    with pytest.raises(retry.release.ReleaseError):
        retry.release.assemble_bundle(
            plan_path, artifacts, tmp_path / "legacy", require_attempt_names=True
        )
    for path in list(artifacts.iterdir()):
        if path.name != "runtime-release-plan":
            path.rename(artifacts / f"{path.name}-attempt-1")
    retry.release.assemble_bundle(
        plan_path, artifacts, tmp_path / "admitted", require_attempt_names=True
    )


def test_native_retry_requires_coherent_attempt_and_retains_prior_receipts(
    tmp_path, monkeypatch
):
    from test_runtime_release_dispatch import write_downloaded_workflow_artifacts

    retry = load_retry()
    monkeypatch.setenv("GITHUB_RUN_ID", "123")
    monkeypatch.setenv("GITHUB_RUN_ATTEMPT", "1")
    plan_path = tmp_path / "plan.json"
    retry.release.resolve_plan(create_checkout(tmp_path), plan_path)
    artifacts = tmp_path / "artifacts"
    artifacts.mkdir()
    write_downloaded_workflow_artifacts(artifacts, json.loads(plan_path.read_text()))
    for path in list(artifacts.iterdir()):
        if path.name != "runtime-release-plan":
            path.rename(artifacts / f"{path.name}-attempt-1")
    monkeypatch.setenv("GITHUB_RUN_ATTEMPT", "2")
    retained = tmp_path / "retained"
    retry.release.assemble_bundle(
        plan_path, artifacts, retained, require_attempt_names=True
    )
    groups = [
        f"runtime-native{suffix}-linux-x64"
        for suffix in ("", "-source", "-smoke", "-decisions")
    ]
    for group in groups:
        shutil.copytree(
            artifacts / f"{group}-attempt-1", artifacts / f"{group}-attempt-2"
        )
    source_path = next((artifacts / f"{groups[1]}-attempt-2").iterdir())
    source = json.loads(source_path.read_text())
    source["run_attempt"] = "2"
    source["producer_run_attempt"] = "1"
    source_path.write_text(json.dumps(source))
    for group in groups[2:]:
        path = next((artifacts / f"{group}-attempt-2").iterdir())
        receipt = json.loads(path.read_text())
        if "artifacts" in receipt:
            receipt["artifacts"][0]["run_attempt"] = "2"
        else:
            receipt["run_attempt"] = "2"
        path.write_text(json.dumps(receipt))
    with pytest.raises(retry.release.ReleaseError):
        retry.release.assemble_bundle(
            plan_path, artifacts, tmp_path / "ambiguous", require_attempt_names=True
        )
    source["producer_run_attempt"] = "2"
    source_path.write_text(json.dumps(source))
    retry.release.assemble_bundle(
        plan_path, artifacts, tmp_path / "admitted", require_attempt_names=True
    )
    assert all((artifacts / f"{group}-attempt-1").is_dir() for group in groups)

    # Even a complete new attempt may not change an immutable approval input.
    recovered = tmp_path / "recovered"
    retry.release.assemble_bundle(
        plan_path,
        artifacts,
        recovered,
        require_attempt_names=True,
        retained_bundle=retained,
    )
    retry.compare_bundle(recovered, retained)
    shutil.rmtree(artifacts / f"{groups[0]}-attempt-1")
    with pytest.raises(retry.release.ReleaseError):
        retry.release.assemble_bundle(
            plan_path,
            artifacts,
            tmp_path / "no-rebind",
            require_attempt_names=True,
            retained_bundle=retained,
        )


@pytest.mark.parametrize("kind", ["plan", "bundle"])
@pytest.mark.parametrize(
    "unknown", ["missing-first", "reused", "uncertain-lookup", "missing-steps"]
)
def test_skipped_upload_cannot_erase_retained_identity(monkeypatch, kind, unknown):
    retry = load_retry()
    monkeypatch.setenv("GITHUB_RUN_ATTEMPT", "3")
    job, upload = (
        ("resolve", "Upload artifact: release-plan.json")
        if kind == "plan"
        else ("assemble", "Upload artifact: release-bundle/")
    )

    def api(command, **kwargs):
        first = "/attempts/1/" in command[-1]
        steps = [
            {"name": f"Find retained {kind}", "conclusion": "success"},
            {"name": f"Download retained {kind} by ID", "conclusion": "skipped"},
            {"name": upload, "conclusion": "skipped"},
        ]
        if not first:
            if unknown == "reused":
                steps[1]["conclusion"] = "success"
            elif unknown == "uncertain-lookup":
                steps[0]["conclusion"] = "cancelled"
            elif unknown == "missing-steps":
                steps = steps[2:]
        jobs = [{"name": job, "status": "completed", "steps": steps}]
        if first and unknown == "missing-first":
            jobs = []
        return SimpleNamespace(
            returncode=0, stdout=json.dumps([{"jobs": jobs}]), stderr=""
        )

    monkeypatch.setattr(retry.subprocess, "run", api)
    with pytest.raises(retry.release.ReleaseError):
        retry.require_prior_upload_skipped(
            "joshyorko/actions", "123", f"runtime-release-{kind}"
        )
