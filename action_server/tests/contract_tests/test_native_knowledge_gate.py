"""Synthetic gate checks. A passing unit test does not qualify a built Runtime."""

import json
from pathlib import Path

import pytest


@pytest.fixture
def gate(monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).parents[2] / "scripts"))
    import verify_installed_knowledge

    return verify_installed_knowledge


def test_knowledge_gate_checks_bundle_beyond_executable(gate, tmp_path):
    from write_native_artifact_manifest import packaged_tree_sha256

    binary = tmp_path / "action-server"
    binary.write_bytes(b"synthetic executable")
    library = tmp_path / "_internal" / "duckdb.dist-info" / "METADATA"
    library.parent.mkdir(parents=True)
    library.write_text("Version: 1.4.1\n")
    expected = packaged_tree_sha256(tmp_path)
    gate.check_tree(binary, expected)
    library.write_bytes(b"")
    with pytest.raises(gate.AcceptanceFailure, match="bundle_tree_mismatch"):
        gate.check_tree(binary, expected)


def test_knowledge_gate_records_rejection_without_private_paths(gate, tmp_path):
    receipt = tmp_path / "result.json"
    missing = tmp_path / "private-input-name"
    assert (
        gate.main(
            [
                "--build-manifest",
                str(missing),
                "--prepared-rcc",
                str(missing),
                "--source-sha",
                "1" * 40,
                "--receipt",
                str(receipt),
            ]
        )
        == 1
    )
    result = json.loads(receipt.read_bytes())
    assert result["status"] == "FAIL"
    assert str(missing) not in receipt.read_text()


def test_knowledge_gate_requires_success_receipt_and_separate_payload(gate):
    proof = json.dumps({"artifactDigest": "expected", "exitCode": 0}).encode()
    result = json.dumps({"result_json": '{"hits":[]}'}).encode()
    assert (
        gate.results({"proof": proof, "result": result}, "expected", "completed")
        == b'{"hits":[]}'
    )
    for invalid in [
        {"result": result},
        {"proof": proof, "other": proof, "result": result},
        {"proof": proof, "result": result, "extra": result},
        {"proof": proof.replace(b"expected", b"changed"), "result": result},
        {"proof": proof.replace(b": 0", b": false"), "result": result},
    ]:
        with pytest.raises(gate.AcceptanceFailure):
            gate.results(invalid, "expected", "completed")
