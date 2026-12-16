"""Guard the ordinary adapter's independent installed-service release cells."""

import importlib.util
from pathlib import Path

import pytest


def _load():
    path = Path(__file__).resolve().parents[2] / "scripts" / "verify_recovery_services.py"
    spec = importlib.util.spec_from_file_location("owned_recovery_gate", path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_ordinary_wheel_gate_requires_each_legacy_recovery_control_once():
    gate = _load()
    cases = [
        "test_mongodb_service_atomic_fifo_recovery_attachments_routing_cleanup",
        "test_mongodb_ordinary_recovery_reports_only_own_transitions",
        "test_mongodb_ordinary_recovery_enforces_topology_boundary",
    ]
    names = ["work_items_tests.test_persistent_backend_services." + case for case in cases]
    gate.require_ordinary_recovery_cases(names)
    for i in range(len(names)):
        with pytest.raises(RuntimeError, match="ordinary"):
            gate.require_ordinary_recovery_cases(names[:i] + names[i + 1 :])
        with pytest.raises(RuntimeError, match="ordinary"):
            gate.require_ordinary_recovery_cases(names + [names[i]])
    with pytest.raises(RuntimeError, match="ordinary"):
        gate.require_ordinary_recovery_cases(["test_mongo_recovery.test_ordinary"])
