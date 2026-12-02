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
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
TEST = ROOT / "work-items/tests/work_items_tests/test_recovery_conformance.py"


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


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--evidence-dir", type=Path, required=True)
    parser.add_argument("--wheel", type=Path, help="candidate actions-work-items wheel")
    parser.add_argument("--redis-image", default="redis:7-alpine")
    parser.add_argument("--mongo-image", default="mongo:7")
    parser.add_argument("--postgres-image", default="postgres:17-alpine")
    args = parser.parse_args()
    if not args.evidence_dir.is_absolute():
        parser.error("absolute evidence directory required")
    args.evidence_dir.mkdir(parents=True, exist_ok=True)
    if any(args.evidence_dir.iterdir()):
        parser.error("evidence directory must be empty")

    attempt = uuid.uuid4().hex
    label_key = "actions.recovery.attempt"
    containers = []
    volume = f"actions-recovery-{attempt}"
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
            receipt["services"][name] = {
                "image": image,
                "image_id": output("docker", "image", "inspect", image, "--format", "{{.Id}}"),
            }
        receipt["services"]["redis"]["persistence"] = "AOF appendfsync always on owned named volume"
        receipt["services"]["mongodb"]["topology"] = "single-node rs0 replica set"

        output("docker", "volume", "create", "--label", f"{label_key}={attempt}", volume)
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
            f"type=volume,source={volume},target=/data",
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
        with tempfile.TemporaryDirectory(prefix="codex-recovery-conformance-") as scratch:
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
            receipt["wheel"] = {"path": str(wheel), "sha256": sha256(wheel)}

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
                "import importlib.metadata as m, actions.work_items as w; "
                "d=m.distribution('actions-work-items'); "
                "assert d.locate_file('actions/work_items/__init__.py').resolve()==__import__('pathlib').Path(w.__file__).resolve(); "
                "print(d.version)",
            )
            receipt["wheel"]["installed_version"] = probe.stdout.strip()

            test_env = os.environ.copy()
            test_env.update(
                {
                    "ACTIONS_RECOVERY_SERVICES": "owned",
                    "TEST_REDIS_URL": f"redis://127.0.0.1:{redis_port}/15",
                    "TEST_MONGODB_URI": mongo_uri,
                    "TEST_POSTGRES_DSN": f"postgresql://postgres:synthetic-recovery-only@127.0.0.1:{postgres_port}/postgres",
                }
            )
            junit = args.evidence_dir / "recovery-conformance.xml"
            log = args.evidence_dir / "recovery-conformance.log"
            with log.open("w") as output_file:
                result = subprocess.run(
                    [python, "-I", "-m", "pytest", str(TEST), "-q", "--junitxml", str(junit)],
                    cwd=scratch_path,
                    env=test_env,
                    stdout=output_file,
                    stderr=subprocess.STDOUT,
                    timeout=300,
                    check=False,
                )
            receipt["tests"] = {"exit_code": result.returncode}
            if junit.exists():
                cases = ET.parse(junit).findall(".//testcase")
                receipt["tests"].update(
                    {
                        "count": len(cases),
                        "skipped": sum(case.find("skipped") is not None for case in cases),
                        "failures": sum(case.find("failure") is not None for case in cases),
                        "errors": sum(case.find("error") is not None for case in cases),
                    }
                )
            if result.returncode or not junit.exists() or not cases or receipt["tests"]["skipped"]:
                raise RuntimeError(
                    "recovery service conformance failed or skipped required backend cells"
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
