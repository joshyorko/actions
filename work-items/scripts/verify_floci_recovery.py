"""Disposable Floci provisioning probe; standalone DocumentDB is a hard recovery stop.

This lane uses only local synthetic credentials and task-owned Docker resources.
It never configures a real AWS endpoint. Floci currently starts one standalone
MongoDB container per DocumentDB cluster, so transaction recovery cases are not
run unless the discovered server proves replica-set transaction support.
"""

from __future__ import annotations

import argparse
import hashlib
import ipaddress
import json
import os
import platform
import re
import signal
import subprocess
import sys
import time
import urllib.parse
import xml.etree.ElementTree as ET
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from uuid import uuid4

FLOCI_IMAGES = {
    "x86_64": "docker.io/floci/floci@sha256:a65fabf970a29acbb207df43153335c3b8eb6bd44bd524f2b7758ca3b7c51f2f",
    "aarch64": "docker.io/floci/floci@sha256:036f7034a394e45e87996ec101de682e220d08d1e97e089f16f690c330c2d9d0",
}
MONGO_IMAGES = {
    "x86_64": "docker.io/library/mongo@sha256:b0a2eaadfed52aa4dab7b84d324f8d7ca3c6989793695aa9e05c81fe282642b0",
    "aarch64": "docker.io/library/mongo@sha256:73833ef4e14bb6838e0225c081ce83c38f6d9e604fc608929010ccd54a0a0818",
}
CLUSTER_RE = re.compile(r"[a-z][a-z0-9-]{0,62}\Z")


def validate_endpoint(host: str, port: int, owned_ips: set[str]) -> str:
    """Require a private address observed on the owned Mongo fixture."""
    if not isinstance(port, int) or not 1 <= port <= 65535:
        raise ValueError("discovered DocumentDB port is invalid")
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        raise ValueError("discovered endpoint must be a literal IP address") from None
    if not address.is_private or str(address) not in owned_ips:
        raise ValueError("discovered endpoint is outside the owned private fixture")
    return str(address)


def supports_transactions(hello: dict) -> bool:
    """Match the recovery adapter requirement for a writable transaction-capable replica set."""
    return bool(
        hello.get("setName")
        and hello.get("isWritablePrimary", hello.get("ismaster"))
        and hello.get("maxWireVersion", 0) >= 7
        and hello.get("logicalSessionTimeoutMinutes") is not None
    )


def run(*args: str, capture: bool = True, timeout: int = 60) -> str:
    if args[0] == "docker":
        args = ("docker", "--host", "unix:///var/run/docker.sock", *args[1:])
    result = subprocess.run(args, text=True, capture_output=capture, check=True, timeout=timeout)
    return result.stdout.strip() if capture else ""


def docker_json(*args: str):
    return json.loads(run("docker", *args))


def mongo_command(container: str, host: str, port: int, js: str):
    password = urllib.parse.quote("floci-synthetic-only-94!x", safe="")
    uri = (
        f"mongodb://synthetic:{password}@{host}:{port}/admin?authSource=admin&directConnection=true"
    )
    output = run("docker", "exec", container, "mongosh", uri, "--quiet", "--eval", js)
    return json.loads(output)


def fixture_ips(db: dict, *, network: str, cluster: str, namespace: str) -> set[str]:
    """Validate Floci's exact resource labels and return its owned network IPs."""
    labels = db["Config"].get("Labels", {})
    networks = db["NetworkSettings"]["Networks"]
    if (
        set(networks) != {network}
        or bool(db.get("HostConfig", {}).get("PortBindings"))
        or labels.get("io.floci") != "aws"
        or labels.get("io.floci.service") != "docdb"
        or labels.get("io.floci.resource-id") != cluster
        or labels.get("io.floci.account") != "000000000000"
        or labels.get("io.floci.region") != "us-east-1"
        or labels.get("floci_namespace") != namespace
    ):
        raise RuntimeError("DocumentDB container is not owned by this attempt")
    ips = {entry.get("IPAddress") for entry in networks.values()}
    ips.discard("")
    ips.discard(None)
    return ips


def floci_ip(info: dict, *, network: str, attempt: str) -> str:
    """Require the Floci API container to be on its private owned network."""
    if info["Config"].get("Labels", {}).get("actions.floci.attempt") != attempt:
        raise RuntimeError("Floci API container is not owned by this attempt")
    networks = info["NetworkSettings"]["Networks"]
    if set(networks) != {network} or info.get("HostConfig", {}).get("PortBindings"):
        raise RuntimeError("Floci API container left the owned network")
    addresses = {entry.get("IPAddress") for entry in networks.values()}
    addresses.discard("")
    addresses.discard(None)
    if len(addresses) != 1:
        raise RuntimeError("Floci API container has an unexpected network address set")
    address = next(iter(addresses))
    return validate_endpoint(address, 4566, addresses)


def client(endpoint: str):
    import boto3
    from botocore.config import Config

    return boto3.session.Session(
        aws_access_key_id="test", aws_secret_access_key="test", region_name="us-east-1"
    ).client(
        "docdb",
        endpoint_url=endpoint,
        config=Config(
            proxies={},
            retries={"total_max_attempts": 1},
            connect_timeout=2,
            read_timeout=60,
        ),
    )


def discover(endpoint: str, cluster: str):
    response = client(endpoint).describe_db_clusters(DBClusterIdentifier=cluster)
    rows = [row for row in response["DBClusters"] if row.get("DBClusterIdentifier") == cluster]
    if len(rows) != 1 or rows[0].get("Status") != "available":
        raise RuntimeError("owned cluster is not available")
    return rows[0]["Endpoint"], rows[0]["Port"]


def sdk_probe(uri: str, supported: bool, evidence: Path):
    from actions.work_items._adapters import DocumentDBAdapter
    from actions.work_items.recovery import open_recovery_queue

    with TemporaryDirectory() as files:
        with patch.dict(
            os.environ,
            {
                "DOCDB_URI": uri,
                "DOCDB_DATABASE": "synthetic_recovery",
                "RC_WORKITEM_QUEUE_NAME": "qualification",
                "RC_WORKITEM_FILES_DIR": files,
                "RC_WORKITEM_OUTPUT_QUEUE_NAME": "qualification_output",
            },
        ):
            adapter = DocumentDBAdapter()
            try:
                payload = {"fixture": "local"}
                item = adapter.create_output(None, payload)
                if adapter.load_payload(item) != payload:
                    raise RuntimeError("SDK output readback failed")
                try:
                    open_recovery_queue(adapter)
                except NotImplementedError as exc:
                    if not supported and "writable replica-set primary" in str(exc):
                        return "REFUSED_STANDALONE"
                    raise
                if not supported:
                    raise RuntimeError("recovery accepted an unsupported topology")
            finally:
                adapter._client.close()
    suite = (
        Path(__file__).resolve().parents[1] / "tests/work_items_tests/test_recovery_conformance.py"
    )
    junit = evidence / "mongodb.xml"
    subprocess.run(
        [sys.executable, "-m", "pytest", str(suite), "-k", "mongodb", "-q", f"--junitxml={junit}"],
        env={**os.environ, "TEST_MONGODB_URI": uri, "ACTIONS_RECOVERY_SERVICES": "owned"},
        timeout=240,
        check=True,
    )
    cases = ET.parse(junit).findall(".//testcase")
    if len(cases) != 4 or any(c.find("skipped") is not None for c in cases):
        raise RuntimeError("incomplete MongoDB conformance suite")
    return "PASS"


def main() -> int:
    from importlib.metadata import distribution

    from actions.work_items import __file__ as sdk_origin

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--evidence-dir", type=Path, required=True)
    parser.add_argument("--wheel", type=Path, required=True)
    parser.add_argument("--pull-images", action="store_true")
    args = parser.parse_args()
    digest = hashlib.sha256(args.wheel.read_bytes()).hexdigest()
    dist = distribution("actions-work-items")
    origin = json.loads(dist.read_text("direct_url.json"))
    if (
        origin["archive_info"]["hashes"]["sha256"] != digest
        or Path(sdk_origin).resolve()
        != dist.locate_file("actions/work_items/__init__.py").resolve()
        or not Path(sdk_origin).resolve().is_relative_to(Path(sys.prefix))
    ):
        raise RuntimeError("SDK does not come from the selected wheel")
    if not args.evidence_dir.is_absolute():
        parser.error("absolute evidence directory required")

    arch = platform.machine()
    if arch not in FLOCI_IMAGES or arch not in MONGO_IMAGES:
        parser.error(f"no verified image digest for Docker host architecture {arch}")
    attempt = uuid4().hex
    cluster = "actions" + attempt[:16]
    if not CLUSTER_RE.fullmatch(cluster):
        parser.error("generated cluster identifier invalid")
    evidence = args.evidence_dir / attempt
    evidence.mkdir(parents=True, exist_ok=False)
    network = "actions-floci-" + attempt[:12]
    volume = "actions-floci-data-" + attempt[:12]
    floci_name = "actions-floci-" + attempt[:12]
    receipt = {
        "status": "FAIL",
        "attempt": attempt,
        "wheel": {"name": args.wheel.name, "sha256": digest, "version": dist.version},
        "head": run("git", "-C", str(Path(__file__).resolve().parents[2]), "rev-parse", "HEAD"),
        "images": {"floci": FLOCI_IMAGES[arch], "mongodb": MONGO_IMAGES[arch]},
        "synthetic_credentials": True,
        "real_aws_used": False,
        "recovery_conformance": "NOT_RUN",
        "resources": {
            "network": network,
            "volume": volume,
            "floci": floci_name,
            "cluster": cluster,
        },
    }
    return_code = 1

    def terminate(signum, frame):
        raise InterruptedError("fixture termination requested")

    signal.signal(signal.SIGTERM, terminate)
    created_cluster = False
    endpoint_url = ""
    try:
        run(
            "docker",
            "network",
            "create",
            "--internal",
            "--label",
            "actions.floci.attempt=" + attempt,
            network,
        )
        run("docker", "volume", "create", "--label", "actions.floci.attempt=" + attempt, volume)
        # Refuse all implicit pulls: the two immutable images must be explicitly available.
        for image in (FLOCI_IMAGES[arch], MONGO_IMAGES[arch]):
            if args.pull_images:
                run("docker", "pull", image, timeout=300)
            run("docker", "image", "inspect", image)
        run(
            "docker",
            "run",
            "--detach",
            "--pull=never",
            "--name",
            floci_name,
            "--label",
            "actions.floci.attempt=" + attempt,
            "--network",
            network,
            "--volume",
            "/var/run/docker.sock:/var/run/docker.sock",
            "--volume",
            volume + ":/data",
            "--env",
            "FLOCI_STORAGE_MODE=persistent",
            "--env",
            "FLOCI_STORAGE_PERSISTENT_PATH=/data",
            "--env",
            "FLOCI_STORAGE_PRUNE_VOLUMES_ON_DELETE=true",
            "--env",
            "FLOCI_DOCKER_RESOURCE_NAMESPACE=" + attempt[:12],
            "--env",
            "FLOCI_SERVICES_DOCDB_DOCKER_NETWORK=" + network,
            "--env",
            "FLOCI_SERVICES_DOCDB_DEFAULT_IMAGE=" + MONGO_IMAGES[arch],
            FLOCI_IMAGES[arch],
        )
        floci_address = ""
        deadline = time.monotonic() + 90
        while time.monotonic() < deadline:
            info = docker_json("inspect", floci_name)[0]
            floci_address = floci_ip(info, network=network, attempt=attempt)
            endpoint_url = f"http://{floci_address}:4566/"
            try:
                client(endpoint_url).describe_db_clusters()
                break
            except Exception:
                time.sleep(1)
        else:
            raise TimeoutError("Floci API did not become ready on its owned private address")
        receipt["floci_endpoint"] = {"host": floci_address, "port": 4566, "network": network}
        created_cluster = True  # creation can commit even if its acknowledgment is lost
        client(endpoint_url).create_db_cluster(
            DBClusterIdentifier=cluster,
            Engine="docdb",
            EngineVersion="5.0.0",
            MasterUsername="synthetic",
            MasterUserPassword="floci-synthetic-only-94!x",
        )
        host, db_port = discover(endpoint_url, cluster)
        # Find the cluster container by its exact generated identifier. Floci adds
        # account, region and optional namespace components to the resource name.
        listing = run("docker", "ps", "--all", "--format", "{{json .}}")
        candidates = [json.loads(line) for line in listing.splitlines() if line]
        matches = [
            row["Names"] for row in candidates if row.get("Names", "").endswith("-" + cluster)
        ]
        if len(matches) != 1:
            raise RuntimeError("could not uniquely identify the provisioned DocumentDB container")
        db = docker_json("inspect", matches[0])[0]
        if db["Image"] != docker_json("image", "inspect", MONGO_IMAGES[arch])[0]["Id"]:
            raise RuntimeError("provisioned MongoDB image differs from the selected digest")
        ips = fixture_ips(db, network=network, cluster=cluster, namespace=attempt[:12])
        address = validate_endpoint(host, db_port, ips)
        receipt["discovered_endpoint"] = {
            "host": address,
            "port": db_port,
            "owned_ips": sorted(ips),
        }
        receipt["provisioning"] = "PASS"

        # Connect to the discovered endpoint from the owned Mongo container via
        # mongosh; no client package or external container is installed by this lane.
        hello = mongo_command(
            matches[0],
            address,
            db_port,
            "JSON.stringify(db.adminCommand({hello: 1}))",
        )
        receipt["topology"] = {
            key: hello.get(key) for key in ("setName", "msg", "logicalSessionTimeoutMinutes")
        }
        marker = {"attempt": attempt, "payload": "synthetic-persistence-probe"}
        mongo_command(
            matches[0],
            address,
            db_port,
            "JSON.stringify(db.getSiblingDB('actions_floci_probe').restart.insertOne("
            + json.dumps(marker)
            + ").acknowledged)",
        )

        # Verify Floci's documented persistent mode by restarting only its owned
        # container, rediscovering the endpoint, and reading back the exact marker.
        run("docker", "restart", floci_name)
        deadline = time.monotonic() + 90
        while time.monotonic() < deadline:
            try:
                info = docker_json("inspect", floci_name)[0]
                floci_address = floci_ip(info, network=network, attempt=attempt)
                endpoint_url = f"http://{floci_address}:4566/"
                host, db_port = discover(endpoint_url, cluster)
                break
            except Exception:
                time.sleep(1)
        else:
            raise TimeoutError("Floci did not return after its owned-container restart")
        listing = run("docker", "ps", "--all", "--format", "{{json .}}")
        candidates = [json.loads(line) for line in listing.splitlines() if line]
        matches = [
            row["Names"] for row in candidates if row.get("Names", "").endswith("-" + cluster)
        ]
        if len(matches) != 1:
            raise RuntimeError("could not uniquely identify restarted DocumentDB container")
        db = docker_json("inspect", matches[0])[0]
        if db["Image"] != docker_json("image", "inspect", MONGO_IMAGES[arch])[0]["Id"]:
            raise RuntimeError("provisioned MongoDB image differs from the selected digest")
        ips = fixture_ips(db, network=network, cluster=cluster, namespace=attempt[:12])
        address = validate_endpoint(host, db_port, ips)
        persisted = mongo_command(
            matches[0],
            address,
            db_port,
            "JSON.stringify(db.getSiblingDB('actions_floci_probe').restart.findOne("
            + json.dumps({"attempt": attempt})
            + "))",
        )
        if persisted is None or any(persisted.get(key) != item for key, item in marker.items()):
            raise RuntimeError("synthetic MongoDB marker did not survive Floci restart")
        receipt["persistent_restart"] = "PASS"
        password = urllib.parse.quote("floci-synthetic-only-94!x", safe="")
        uri = f"mongodb://synthetic:{password}@{address}:{db_port}/admin?authSource=admin&directConnection=true"
        result = sdk_probe(uri, supports_transactions(hello), evidence)
        receipt["recovery_conformance"] = result
        receipt["status"] = (
            "PROVISIONED_RECOVERY_UNSUPPORTED" if result == "REFUSED_STANDALONE" else "PASS"
        )
        return_code = 0
    except Exception as exc:
        receipt["error"] = type(exc).__name__
        if isinstance(exc, RuntimeError | TimeoutError | ValueError):
            receipt["error"] += ": " + str(exc)
        try:
            (evidence / "floci.log").write_text(run("docker", "logs", "--timestamps", floci_name))
        except subprocess.CalledProcessError:
            pass
        return_code = 1
    else:
        if receipt["status"] != "PROVISIONED_RECOVERY_UNSUPPORTED":
            return_code = 0
    finally:
        if receipt["status"] != "PROVISIONED_RECOVERY_UNSUPPORTED":
            receipt["status"] = "PASS" if return_code == 0 else "FAIL"
        cleanup_errors = []
        if created_cluster and endpoint_url:
            try:
                client(endpoint_url).delete_db_cluster(
                    DBClusterIdentifier=cluster, SkipFinalSnapshot=True
                )
            except Exception as exc:
                cleanup_errors.append(f"cluster API delete: {type(exc).__name__}")
        # Remove only DB containers matching the exact resource identity and
        # namespace Floci stamps on resources created by this attempt.
        try:
            db_ids = run(
                "docker",
                "ps",
                "--all",
                "--quiet",
                "--filter",
                "label=io.floci.service=docdb",
                "--filter",
                "label=io.floci.resource-id=" + cluster,
                "--filter",
                "label=floci_namespace=" + attempt[:12],
            ).splitlines()
        except Exception as exc:
            db_ids = []
            cleanup_errors.append(f"DB container discovery: {type(exc).__name__}")
        for db_id in db_ids:
            try:
                info = docker_json("inspect", db_id)[0]
                fixture_ips(info, network=network, cluster=cluster, namespace=attempt[:12])
                run("docker", "rm", "--force", "--volumes", db_id)
            except Exception as exc:
                cleanup_errors.append(f"DB container cleanup: {type(exc).__name__}")
        try:
            info = docker_json("inspect", floci_name)[0]
            receipt["floci_state"] = info.get("State", {})
            try:
                (evidence / "floci.log").write_text(
                    run("docker", "logs", "--timestamps", floci_name)
                )
            except subprocess.CalledProcessError:
                pass
            if info["Config"].get("Labels", {}).get("actions.floci.attempt") == attempt:
                run("docker", "rm", "--force", "--volumes", floci_name)
        except subprocess.CalledProcessError:
            pass
        except Exception as exc:
            cleanup_errors.append(f"Floci container cleanup: {type(exc).__name__}")
        try:
            volumes = run(
                "docker",
                "volume",
                "ls",
                "--quiet",
                "--filter",
                "label=floci_namespace=" + attempt[:12],
            ).splitlines()
            expected_prefix = "floci-aws-" + attempt[:12] + "-docdb-"
            for volume_name in volumes:
                info = docker_json("volume", "inspect", volume_name)[0]
                labels = info.get("Labels") or {}
                if (
                    volume_name.startswith(expected_prefix)
                    and labels.get("floci_namespace") == attempt[:12]
                    and labels.get("floci_emulator") == "floci-aws"
                ):
                    run("docker", "volume", "rm", volume_name)
            info = docker_json("volume", "inspect", volume)[0]
            if info.get("Labels", {}).get("actions.floci.attempt") == attempt:
                run("docker", "volume", "rm", volume)
        except subprocess.CalledProcessError:
            pass
        except Exception as exc:
            cleanup_errors.append(f"volume cleanup: {type(exc).__name__}")
        try:
            info = docker_json("network", "inspect", network)[0]
            if info.get("Labels", {}).get("actions.floci.attempt") == attempt:
                run("docker", "network", "rm", network)
        except subprocess.CalledProcessError:
            pass
        except Exception as exc:
            cleanup_errors.append(f"network cleanup: {type(exc).__name__}")
        try:
            for resource, selector in (
                (("ps", "-aq"), "label=actions.floci.attempt=" + attempt),
                (("ps", "-aq"), "label=io.floci.resource-id=" + cluster),
                (("volume", "ls", "-q"), "name=" + attempt[:12]),
                (("network", "ls", "-q"), "label=actions.floci.attempt=" + attempt),
            ):
                if run("docker", *resource, "--filter", selector):
                    cleanup_errors.append("retained " + resource[0])
        except subprocess.CalledProcessError:
            cleanup_errors.append("could not verify cleanup")
        if cleanup_errors:
            receipt["cleanup"] = "FAIL: " + ", ".join(cleanup_errors)
            receipt["status"] = "FAIL"
            return_code = 1
        else:
            receipt["cleanup"] = "PASS"
        (evidence / "receipt.json").write_text(json.dumps(receipt, indent=2) + "\n")
    print(json.dumps({"status": receipt["status"], "evidence": str(evidence)}))
    return return_code


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--evidence-dir", type=Path, required=True)
    parser.add_argument(
        "--wheel", type=Path, help="verify this exact candidate, or build one with Poetry"
    )
    parser.add_argument("--pull-images", action="store_true")
    args = parser.parse_args()
    evidence = args.evidence_dir.resolve()
    evidence.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=evidence) as scratch:
        temp = Path(scratch)
        wheel = args.wheel.resolve() if args.wheel else None
        if wheel is None:
            subprocess.run(
                ["poetry", "build", "-f", "wheel", "-o", str(temp)],
                check=True,
                cwd=Path(__file__).resolve().parents[1],
            )
            (wheel,) = temp.glob("actions_work_items-*.whl")
        run(sys.executable, "-m", "venv", str(temp / "venv"))
        python = str(temp / "venv/bin/python")
        run(
            python,
            "-m",
            "pip",
            "install",
            "--disable-pip-version-check",
            f"{wheel}[docdb]",
            "pymongo==4.19.0",
            "boto3==1.40.0",
            "pytest==7.4.4",
            timeout=240,
            capture=False,
        )
        env = {
            k: v
            for k, v in os.environ.items()
            if not k.startswith(("AWS_", "BOTO_", "DOCDB_", "RC_WORKITEM_"))
        }
        env.update(
            AWS_CONFIG_FILE=os.devnull,
            AWS_SHARED_CREDENTIALS_FILE=os.devnull,
            BOTO_CONFIG=os.devnull,
            AWS_EC2_METADATA_DISABLED="true",
        )
        cmd = [
            python,
            "-I",
            "-c",
            "import runpy,sys; s=sys.argv.pop(1); sys.exit(runpy.run_path(s)['main']())",
            str(Path(__file__).resolve()),
            "--wheel",
            str(wheel),
            "--evidence-dir",
            str(evidence),
        ]
        if args.pull_images:
            cmd.append("--pull-images")
        raise SystemExit(subprocess.run(cmd, env=env, cwd=temp).returncode)
