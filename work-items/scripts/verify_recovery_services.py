#!/usr/bin/env python3
"""Build/install the candidate wheel and run recovery conformance on owned services."""

import argparse
import hashlib
import json
import os
import subprocess
import sys
import tempfile
import time
import uuid
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
TEST = ROOT / "work-items/tests/work_items_tests/test_recovery_conformance.py"
MONGO_TEST = ROOT / "work-items/tests/work_items_tests/test_mongo_recovery.py"
POSTGRES_TEST = ROOT / "work-items/tests/work_items_tests/test_postgres_recovery.py"
ORDINARY_TEST = ROOT / "work-items/tests/work_items_tests/test_persistent_backend_services.py"
IMAGE_DEFAULTS = {
    "redis": "redis@sha256:7f7d30b7fdd09467bac58198a1f166dd69789d348d4fe859cccb20e0cf287fbe",
    "mongodb": "mongo@sha256:41e8195b2791692695e1dc9bd21cd51d0a3af05fff8ace9304a5c1acf94f1ae1",
    "postgresql": (
        "postgres@sha256:f7d23353e1b15400d22ebe31189f4d314b87a4c129cc400c8c2d8d4ca127bf81"
    ),
}


def run(*args, timeout=60, check=True, capture=True, cwd=None):
    result = subprocess.run(
        args,
        text=True,
        stdout=subprocess.PIPE if capture else None,
        stderr=subprocess.STDOUT if capture else None,
        timeout=timeout,
        cwd=cwd,
        check=False,
    )
    if check and result.returncode:
        raise RuntimeError(f"command failed ({result.returncode}): {args[0]}")
    return result


def output(*args, **kwargs):
    return run(*args, **kwargs).stdout.strip()


def sha256(path):
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def wait_for(check, description, seconds=60):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        try:
            if check():
                return
        except Exception:
            pass
        time.sleep(0.5)
    raise TimeoutError(description)


def free_port(container, port):
    binding = output("docker", "port", container, f"{port}/tcp")
    host, separator, port_text = binding.rpartition(":")
    if not separator or host != "127.0.0.1" or not port_text.isdecimal():
        raise RuntimeError("owned fixture must publish only on a loopback ephemeral port")
    return int(port_text)


def require_ordinary_recovery_cases(cases):
    """Do not infer the ordinary adapter's result contract from native recovery."""
    observed = [entry.rsplit(".", 1)[-1] for entry in cases]
    for required in (
        "test_mongodb_service_atomic_fifo_recovery_attachments_routing_cleanup",
        "test_mongodb_ordinary_recovery_reports_only_own_transitions",
        "test_mongodb_ordinary_recovery_enforces_topology_boundary",
    ):
        if observed.count(required) != 1:
            raise RuntimeError(f"expected one ordinary MongoDB service case: {required}")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--evidence-dir", type=Path, required=True)
    parser.add_argument("--wheel", type=Path, help="candidate actions-work-items wheel")
    parser.add_argument("--redis-image", default=IMAGE_DEFAULTS["redis"])
    parser.add_argument("--mongo-image", default=IMAGE_DEFAULTS["mongodb"])
    parser.add_argument("--postgres-image", default=IMAGE_DEFAULTS["postgresql"])
    parser.add_argument(
        "--pull-images", action="store_true", help="pull the three pinned upstream fixture images"
    )
    args = parser.parse_args()
    if not args.evidence_dir.is_absolute():
        parser.error("absolute evidence directory required")
    args.evidence_dir.mkdir(parents=True, exist_ok=True)
    if any(args.evidence_dir.iterdir()):
        parser.error("evidence directory must be empty")
    attempt = uuid.uuid4().hex
    label_key = "actions.recovery.attempt"
    containers = []
    created_volumes = []
    volumes = {name: f"actions-recovery-{name}-{attempt}" for name in IMAGE_DEFAULTS}
    receipt = {
        "attempt": attempt,
        "head": output("git", "-C", str(ROOT), "rev-parse", "HEAD"),
        "status": "FAIL",
        "cleanup": "NOT_RUN",
        "services": {},
    }
    try:
        images = {
            "redis": args.redis_image,
            "mongodb": args.mongo_image,
            "postgresql": args.postgres_image,
        }
        for name, image in images.items():
            if args.pull_images:
                if image != IMAGE_DEFAULTS[name]:
                    raise ValueError("automatic pull requires the pinned fixture digest")
                run("docker", "pull", image, timeout=240)
            receipt["services"][name] = {
                "image": image,
                "image_id": output("docker", "image", "inspect", image, "--format", "{{.Id}}"),
                "persistent_volume": volumes[name],
            }
        receipt["services"]["redis"]["persistence"] = "AOF appendfsync always on owned named volume"
        receipt["services"]["mongodb"]["topology"] = "single-node rs0 replica set"

        for volume in volumes.values():
            output("docker", "volume", "create", "--label", f"{label_key}={attempt}", volume)
            created_volumes.append(volume)
        redis = output(
            "docker",
            "run",
            "--detach",
            "--pull=never",
            "--name",
            f"actions-recovery-redis-{attempt}",
            "--label",
            f"{label_key}={attempt}",
            "--publish",
            "127.0.0.1::6379",
            "--mount",
            f"type=volume,source={volumes['redis']},target=/data",
            args.redis_image,
            "redis-server",
            "--appendonly",
            "yes",
            "--appendfsync",
            "always",
        )
        containers.append(redis)
        mongo = output(
            "docker",
            "run",
            "--detach",
            "--pull=never",
            "--name",
            f"actions-recovery-mongo-{attempt}",
            "--label",
            f"{label_key}={attempt}",
            "--publish",
            "127.0.0.1::27017",
            "--mount",
            f"type=volume,source={volumes['mongodb']},target=/data/db",
            args.mongo_image,
            "mongod",
            "--replSet",
            "rs0",
            "--bind_ip_all",
        )
        containers.append(mongo)
        postgres = output(
            "docker",
            "run",
            "--detach",
            "--pull=never",
            "--name",
            f"actions-recovery-postgres-{attempt}",
            "--label",
            f"{label_key}={attempt}",
            "--memory=256m",
            "--cpus=1",
            "--publish",
            "127.0.0.1::5432",
            "--env",
            "POSTGRES_PASSWORD=synthetic-recovery-only",
            "--mount",
            f"type=volume,source={volumes['postgresql']},target=/var/lib/postgresql/data",
            args.postgres_image,
        )
        containers.append(postgres)

        redis_port = free_port(redis, 6379)
        mongo_port = free_port(mongo, 27017)
        postgres_port = free_port(postgres, 5432)
        receipt["services"]["redis"]["port"] = redis_port
        receipt["services"]["mongodb"]["port"] = mongo_port
        receipt["services"]["postgresql"]["port"] = postgres_port

        wait_for(
            lambda: output(
                "docker",
                "exec",
                mongo,
                "mongosh",
                "--quiet",
                "--eval",
                'db.adminCommand("ping").ok',
                check=False,
            )
            == "1",
            "MongoDB process readiness",
        )
        wait_for(
            lambda: run(
                "docker",
                "exec",
                postgres,
                "pg_isready",
                "-h",
                "127.0.0.1",
                "-U",
                "postgres",
                check=False,
            ).returncode
            == 0,
            "PostgreSQL TCP readiness",
        )
        output(
            "docker",
            "exec",
            mongo,
            "mongosh",
            "--quiet",
            "--eval",
            'rs.initiate({_id:"rs0",members:[{_id:0,host:"localhost:27017"}]})',
        )
        wait_for(
            lambda: output(
                "docker",
                "exec",
                mongo,
                "mongosh",
                "--quiet",
                "--eval",
                "db.hello().isWritablePrimary",
                check=False,
            )
            == "true",
            "MongoDB replica-set primary readiness",
        )
        mongo_uri = f"mongodb://127.0.0.1:{mongo_port}/?replicaSet=rs0&directConnection=true"
        with tempfile.TemporaryDirectory(prefix="wheel-", dir=args.evidence_dir) as scratch:
            scratch_path = Path(scratch)
            wheel = args.wheel.resolve() if args.wheel else None
            if wheel is None:
                wheel_dir = args.evidence_dir / "wheel"
                wheel_dir.mkdir()
                run(
                    "poetry",
                    "build",
                    "--format",
                    "wheel",
                    "--output",
                    str(wheel_dir),
                    timeout=180,
                    capture=False,
                    cwd=ROOT / "work-items",
                )
                wheels = list(wheel_dir.glob("actions_work_items-*.whl"))
                if len(wheels) != 1:
                    raise RuntimeError("Poetry did not produce exactly one candidate wheel")
                wheel = wheels[0]
            if not wheel.is_file() or wheel.suffix != ".whl":
                raise ValueError("candidate wheel file required")
            source = ROOT / "work-items/src"
            source_members = {p.relative_to(source).as_posix() for p in source.rglob("*.py")}
            with zipfile.ZipFile(wheel) as archive:
                members = {name for name in archive.namelist() if name.endswith(".py")}
                if members != source_members or any(
                    archive.read(name) != (source / name).read_bytes() for name in members
                ):
                    raise ValueError("candidate wheel modules differ from the selected checkout")
            receipt["wheel"] = {
                "path": str(wheel),
                "sha256": sha256(wheel),
                "modules": len(members),
            }

            venv = scratch_path / "venv"
            run(sys.executable, "-m", "venv", str(venv))
            python = str(venv / "bin/python")
            if os.name == "nt":
                python = str(venv / "Scripts/python.exe")
            run(
                python,
                "-m",
                "pip",
                "--disable-pip-version-check",
                "install",
                f"{wheel}[postgres,redis,docdb]",
                "pytest",
                timeout=240,
                capture=False,
            )
            probe = run(
                python,
                "-I",
                "-c",
                "import importlib.metadata as m, json, actions.work_items as w; "
                "import actions.workitems as alias, actions_work_items as legacy; "
                "assert alias.inputs is w.inputs and legacy.workitems is alias; "
                "d=m.distribution('actions-work-items'); "
                "p=d.locate_file('actions/work_items/__init__.py').resolve(); "
                "assert p==__import__('pathlib').Path(w.__file__).resolve(); "
                "print(json.dumps({'version':d.version,'module_origin':str(p)}))",
            )
            receipt["wheel"].update(json.loads(probe.stdout.strip()))

            run(
                python,
                "-I",
                str(ROOT / "work-items/examples/recover_operation.py"),
                cwd=scratch_path,
            )
            receipt["wheel"]["offline_example"] = "PASS"
            cancelled = run(
                python,
                "-I",
                str(ROOT / "work-items/scripts/verify_ordinary_cancel.py"),
                "--wheel",
                str(wheel),
                "--sha256",
                receipt["wheel"]["sha256"],
                cwd=scratch_path,
            )
            receipt["wheel"]["sqlite_cancellation"] = json.loads(cancelled.stdout)

            test_env = os.environ.copy()
            test_env.update(
                {
                    "ACTIONS_RECOVERY_SERVICES": "owned",
                    "ACTIONS_RECOVERY_ATTEMPT": attempt,
                    "ACTIONS_RECOVERY_REDIS_CONTAINER": f"actions-recovery-redis-{attempt}",
                    "ACTIONS_RECOVERY_REDIS_VOLUME": volumes["redis"],
                    "TEST_REDIS_URL": f"redis://127.0.0.1:{redis_port}/15",
                    "TEST_MONGODB_URI": mongo_uri,
                    "TEST_POSTGRES_DSN": (
                        "postgresql://postgres:synthetic-recovery-only@"
                        f"127.0.0.1:{postgres_port}/postgres"
                    ),
                }
            )
            suites = {
                "recovery_conformance": (TEST, "recovery-conformance"),
                "mongo_recovery": (MONGO_TEST, "mongo-recovery"),
                "postgres_recovery": (POSTGRES_TEST, "postgres-recovery"),
                "ordinary_mongo": (ORDINARY_TEST, "ordinary-mongo-recovery"),
            }
            receipt["tests"] = {}
            failed_suites = []
            for suite_name, (test_file, artifact_name) in suites.items():
                junit = args.evidence_dir / f"{artifact_name}.xml"
                log = args.evidence_dir / f"{artifact_name}.log"
                suite_env = test_env.copy()
                if suite_name == "postgres_recovery":
                    suite_env["ACTIONS_FENCED_TEST_POSTGRES"] = test_env["TEST_POSTGRES_DSN"]
                    suite_env["ACTIONS_REQUIRE_FENCED_POSTGRES"] = "1"
                selection = ["-k", "test_mongodb_"] if suite_name == "ordinary_mongo" else []
                with log.open("w") as output_file:
                    result = subprocess.run(
                        [
                            python,
                            "-I",
                            "-m",
                            "pytest",
                            str(test_file),
                            *selection,
                            "-q",
                            "--junitxml",
                            str(junit),
                        ],
                        cwd=scratch_path,
                        env=suite_env,
                        stdout=output_file,
                        stderr=subprocess.STDOUT,
                        timeout=300,
                        check=False,
                    )
                cases = ET.parse(junit).findall(".//testcase") if junit.exists() else []
                summary = {
                    "exit_code": result.returncode,
                    "count": len(cases),
                    "skipped": sum(case.find("skipped") is not None for case in cases),
                    "failures": sum(case.find("failure") is not None for case in cases),
                    "errors": sum(case.find("error") is not None for case in cases),
                    "cases": sorted(
                        f"{case.get('classname')}.{case.get('name')}" for case in cases
                    ),
                }
                receipt["tests"][suite_name] = summary
                if result.returncode or not cases or summary["skipped"]:
                    failed_suites.append(suite_name)
                    continue
                if suite_name == "ordinary_mongo":
                    require_ordinary_recovery_cases(summary["cases"])
                if suite_name == "recovery_conformance":
                    expected = sorted(
                        f"{name}[{backend}]"
                        for name in (
                            "test_crash_replay_fencing_probe_publication_delivery_and_accounting",
                            "test_competing_clients_and_large_manifest",
                            "test_cancellation_competes_with_claim",
                            "test_old_outbox_and_ambiguous_effect_remain_fenced",
                        )
                        for backend in ("sqlite", "redis", "mongodb", "postgresql")
                    ) + ["test_redis_aof_retains_record_across_service_restart"]
                    actual = sorted(case.rsplit(".", 1)[-1] for case in summary["cases"])
                    if actual != sorted(expected):
                        raise RuntimeError(
                            "recovery conformance matrix did not match its exact expected cells"
                        )
            if failed_suites:
                raise RuntimeError(
                    f"failed or skipped required recovery suites: {', '.join(failed_suites)}"
                )
        receipt["status"] = "PASS"
    except Exception as error:
        receipt["failure"] = f"{type(error).__name__}: {error}"
        raise
    finally:
        cleanup_errors = []
        for container in reversed(containers):
            try:
                owner = output(
                    "docker",
                    "inspect",
                    container,
                    "--format",
                    f'{{{{index .Config.Labels "{label_key}"}}}}',
                )
                if owner != attempt:
                    raise RuntimeError("container ownership label changed; refusing removal")
                (args.evidence_dir / f"{container[:12]}.log").write_text(
                    output("docker", "logs", container, check=False)
                )
                output("docker", "rm", "--force", "--volumes", container)
            except Exception as error:
                cleanup_errors.append(f"container cleanup: {type(error).__name__}")
        for volume in created_volumes:
            try:
                owner = output(
                    "docker",
                    "volume",
                    "inspect",
                    volume,
                    "--format",
                    f'{{{{index .Labels "{label_key}"}}}}',
                )
                if owner != attempt:
                    raise RuntimeError("volume ownership label changed; refusing removal")
                output("docker", "volume", "rm", volume)
            except Exception as error:
                cleanup_errors.append(f"volume cleanup: {type(error).__name__}")
        receipt["cleanup"] = "FAIL" if cleanup_errors else "PASS"
        if cleanup_errors:
            receipt["cleanup_errors"] = cleanup_errors
            receipt["status"] = "FAIL"
        receipt["artifacts"] = {
            path.name: sha256(path)
            for path in sorted(args.evidence_dir.iterdir())
            if path.is_file() and path.name != "receipt.json"
        }
        (args.evidence_dir / "receipt.json").write_text(json.dumps(receipt, indent=2) + "\n")
    print(json.dumps({"status": receipt["status"], "evidence": str(args.evidence_dir)}))
    return 0 if receipt["status"] == "PASS" else 1


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception as error:
        print(
            f"recovery service verification failed: {type(error).__name__}: {error}",
            file=sys.stderr,
        )
        raise SystemExit(1) from error
