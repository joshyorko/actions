import json
import os
import shutil
import subprocess

import pytest

from test_runtime_release_dispatch import (
    create_checkout,
    load_release,
    write_downloaded_workflow_artifacts,
)
from test_unified_runtime_release_workflow import load_workflow_generator


@pytest.mark.parametrize(
    "enabled, credential_count, expected",
    [
        ("false", 0, "false"),
        ("false", 1, None),
        ("false", 5, "true"),
        ("true", 0, None),
        ("true", 1, None),
        ("true", 5, "true"),
    ],
)
def test_windows_native_signing_decision(tmp_path, enabled, credential_count, expected):
    workflow = load_workflow_generator().ActionServerUnifiedRuntimeRelease()
    step = workflow.build_unified_action_server_binary()[0]
    keys = ["VAULT_URL", "CLIENT_ID", "TENANT_ID", "CLIENT_SECRET", "CERTIFICATE_NAME"]
    env = {key: value for key, value in os.environ.items() if key not in keys}
    env.update(dict.fromkeys(keys[:credential_count], "fixture"))
    env.update(
        SIGNING_PLATFORM="windows-x64", PUBLICATION_ENABLED=enabled, GITHUB_OUTPUT="out"
    )
    bash = shutil.which("bash")
    assert bash
    result = subprocess.run([bash, "-c", step["run"]], cwd=tmp_path, env=env)
    if expected is None:
        assert result.returncode
        assert not (tmp_path / "out").exists()
    else:
        assert result.returncode == 0
        assert (tmp_path / "out").read_text().strip() == f"signed={expected}"


@pytest.mark.parametrize(
    "version, signing, accepted",
    [
        ("1.3.0", "unsigned", True),
        ("1.3.0", "partial", False),
        ("1.4.0", "unsigned", False),
        ("1.4.0", "signed", True),
    ],
)
def test_native_receipt_admission(tmp_path, version, signing, accepted, monkeypatch):
    monkeypatch.setenv("GITHUB_RUN_ID", "123")
    monkeypatch.setenv("GITHUB_RUN_ATTEMPT", "1")
    release = load_release()
    checkout = create_checkout(tmp_path, version)
    plan = release.resolve_plan(checkout, tmp_path / "plan.json")
    artifacts = tmp_path / "artifacts"
    artifacts.mkdir()
    write_downloaded_workflow_artifacts(artifacts, json.loads(plan.read_text()))
    receipt = artifacts / "runtime-native-source-windows-x64/native-build-source.json"
    receipt.write_text(
        json.dumps(dict(json.loads(receipt.read_text()), signing=signing))
    )
    bundle = tmp_path / "bundle"
    if accepted:
        release.assemble_bundle(plan, artifacts, bundle)
        assert (
            json.loads((bundle / "evidence/signing.json").read_text())["native"][
                "windows-x64"
            ]
            == signing
        )
    else:
        with pytest.raises(release.ReleaseError, match="native signing"):
            release.assemble_bundle(plan, artifacts, bundle)
