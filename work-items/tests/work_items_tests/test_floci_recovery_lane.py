"""Safety gates for the optional Floci DocumentDB recovery lane."""

import importlib.util
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "verify_floci_recovery.py"
SPEC = importlib.util.spec_from_file_location("verify_floci_recovery", SCRIPT)
assert SPEC and SPEC.loader
LANE = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(LANE)


@pytest.mark.parametrize(
    "host,owned,expected",
    [
        ("127.0.0.1", {"127.0.0.1"}, "127.0.0.1"),
        ("10.20.0.4", {"10.20.0.4"}, "10.20.0.4"),
        ("172.22.0.8", {"172.22.0.8"}, "172.22.0.8"),
    ],
)
def test_endpoint_must_be_loopback_or_owned_private_ip(host, owned, expected):
    assert LANE.validate_endpoint(host, 27017, owned) == expected


@pytest.mark.parametrize(
    "host,port,owned",
    [
        ("example.invalid", 27017, set()),
        ("127.0.0.1", 27017, set()),
        ("8.8.8.8", 27017, {"8.8.8.8"}),
        ("10.20.0.4", 27017, set()),
        ("10.20.0.4", 0, {"10.20.0.4"}),
        ("10.20.0.4", 65536, {"10.20.0.4"}),
    ],
)
def test_endpoint_refuses_unowned_public_or_invalid_targets(host, port, owned):
    with pytest.raises(ValueError):
        LANE.validate_endpoint(host, port, owned)


@pytest.mark.parametrize(
    "hello",
    [
        {},
        {"isWritablePrimary": True, "logicalSessionTimeoutMinutes": 30},
        {"setName": "standalone", "isWritablePrimary": True},
    ],
)
def test_transaction_gate_rejects_standalone_topology(hello):
    assert not LANE.supports_transactions(hello)


@pytest.mark.parametrize(
    "hello",
    [
        {
            "setName": "rs0",
            "maxWireVersion": 17,
            "isWritablePrimary": True,
            "logicalSessionTimeoutMinutes": 30,
        },
    ],
)
def test_transaction_gate_accepts_writable_replica_set_capability(hello):
    assert LANE.supports_transactions(hello)


def test_fixture_ip_requires_exact_namespace_identity_and_private_network():
    db = {
        "Config": {
            "Labels": {
                "io.floci": "aws",
                "io.floci.service": "docdb",
                "io.floci.resource-id": "cluster-1",
                "io.floci.account": "000000000000",
                "io.floci.region": "us-east-1",
                "floci_namespace": "attempt-1",
            }
        },
        "NetworkSettings": {"Networks": {"owned-net": {"IPAddress": "172.22.0.7"}}},
    }
    assert LANE.fixture_ips(
        db, network="owned-net", cluster="cluster-1", namespace="attempt-1"
    ) == {"172.22.0.7"}
    with pytest.raises(RuntimeError, match="not owned"):
        LANE.fixture_ips(
            dict(db, HostConfig={"PortBindings": {"27017/tcp": [{}]}}),
            network="owned-net",
            cluster="cluster-1",
            namespace="attempt-1",
        )
    with pytest.raises(RuntimeError, match="not owned"):
        LANE.fixture_ips(db, network="other-net", cluster="cluster-1", namespace="attempt-1")
    with pytest.raises(RuntimeError, match="not owned"):
        LANE.fixture_ips(db, network="owned-net", cluster="cluster-1", namespace="other-attempt")


def test_floci_api_ip_requires_owned_container_and_private_network():
    info = {
        "Config": {"Labels": {"actions.floci.attempt": "attempt-1"}},
        "NetworkSettings": {"Networks": {"owned-net": {"IPAddress": "172.22.0.9"}}},
    }
    assert LANE.floci_ip(info, network="owned-net", attempt="attempt-1") == "172.22.0.9"
    with pytest.raises(RuntimeError, match="not owned"):
        LANE.floci_ip(info, network="owned-net", attempt="other")
    with pytest.raises(RuntimeError, match="left the owned network"):
        LANE.floci_ip(info, network="other", attempt="attempt-1")


def test_discovery_requires_unique_available_cluster(monkeypatch):
    from types import SimpleNamespace

    row = {
        "DBClusterIdentifier": "cluster",
        "Status": "available",
        "Endpoint": "172.20.0.7",
        "Port": 31579,
    }
    response = {"DBClusters": [row]}

    def describe(**kwargs):
        assert kwargs == {"DBClusterIdentifier": "cluster"}
        return response

    monkeypatch.setattr(
        LANE, "client", lambda endpoint: SimpleNamespace(describe_db_clusters=describe)
    )
    assert LANE.discover("http://172.20.0.2:4566", "cluster") == ("172.20.0.7", 31579)
    response["DBClusters"].append(row)
    with pytest.raises(RuntimeError, match="not available"):
        LANE.discover("http://172.20.0.2:4566", "cluster")
