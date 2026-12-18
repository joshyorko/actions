#!/usr/bin/env python3
"""Metadata-derived Runtime release planning, assembly, verification, publication.

This is the post-1.3.0 controller interface. It never accepts source SHAs,
runtime versions, companion versions, run IDs, or checksums as operator inputs.
The legacy runtime-release-prepare and runtime-release-publish workflows remain
unchanged.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import stat
import subprocess
import sys
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Iterable, Mapping

try:
    import tomllib
except ImportError:  # pragma: no cover - Python 3.11+ is the supported lane
    tomllib = None  # type: ignore[assignment]

try:
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from publish_verified_runtime import (
        parse_sdist_filename,
        parse_wheel_filename,
    )
except (
    ImportError,
    ModuleNotFoundError,
):  # pragma: no cover - fallback for isolated use
    parse_sdist_filename = None
    parse_wheel_filename = None


REPOSITORY = "joshyorko/actions"
PLAN_SCHEMA = "runtime-release-plan/v1"
BUNDLE_SCHEMA = "runtime-release-bundle/v1"
PLAN_NAME = "release-plan.json"
BUNDLE_NAME = "release-bundle.json"
MAX_JSON_BYTES = 2 * 1024 * 1024
MAX_ARTIFACT_BYTES = 2 * 1024 * 1024 * 1024

PLATFORM_ROWS = (
    "linux-x64",
    "linux-arm64",
    "windows-x64",
)


class ReleaseError(ValueError):
    """A release invariant failed; retain existing state for a reviewed retry."""


def require(condition: bool, message: str) -> None:
    if not condition:
        raise ReleaseError(message)


def sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def safe_name(name: str) -> None:
    require(
        isinstance(name, str)
        and name
        and "\\" not in name
        and ":" not in name
        and "/" not in name
        and not name.startswith("."),
        f"unsafe artifact basename: {name!r}",
    )
    require(name not in {".", ".."} and len(name) <= 240, "unsafe artifact basename")


def read_json(path: Path, label: str) -> dict[str, Any]:
    require(
        path.is_file() and not path.is_symlink(), f"{label} is missing or is a symlink"
    )
    require(
        path.stat().st_size <= MAX_JSON_BYTES, f"{label} exceeds the JSON size bound"
    )
    require(path.stat().st_nlink == 1, f"{label} is hardlinked")
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, UnicodeDecodeError) as error:
        raise ReleaseError(f"{label} is not valid UTF-8 JSON") from error
    require(isinstance(payload, dict), f"{label} must contain a JSON object")
    return payload


def write_json(path: Path, payload: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(payload, indent=2, sort_keys=True, ensure_ascii=True) + "\n",
        encoding="utf-8",
    )


def git(root: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", "-C", str(root), *args],
        check=True,
        capture_output=True,
        text=True,
    )
    return result.stdout.strip()


def read_toml(path: Path) -> dict[str, Any]:
    require(
        path.is_file() and not path.is_symlink(), f"missing package metadata: {path}"
    )
    require(tomllib is not None, "Python tomllib is unavailable")
    try:
        return tomllib.loads(path.read_text(encoding="utf-8"))
    except Exception as error:
        raise ReleaseError(f"invalid package metadata: {path}") from error


def poetry_identity(root: Path, relative: str) -> tuple[str, str]:
    metadata = read_toml(root / relative)
    try:
        identity = metadata.get("project") or metadata["tool"]["poetry"]
        name = identity["name"]
        version = identity["version"]
    except (KeyError, TypeError) as error:
        raise ReleaseError(f"missing Poetry name/version in {relative}") from error
    require(
        isinstance(name, str) and isinstance(version, str),
        f"invalid Poetry identity: {relative}",
    )
    return name, version


def stable_version(version: str) -> None:
    require(
        isinstance(version, str)
        and re.fullmatch(
            r"(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)", version
        )
        is not None,
        f"expected stable X.Y.Z runtime version, got {version!r}",
    )


def publication_mode(version: str) -> dict[str, Any]:
    stable_version(version)
    components = tuple(map(int, version.split(".")))
    require(components >= (1, 3, 0), "unsupported historical Runtime release")
    enabled = components > (1, 3, 0)
    return {"enabled": enabled, "reason": "post-1.3.0" if enabled else "legacy-1.3.0"}


def first_regex(root: Path, relative: str, pattern: str, fallback: str) -> str:
    path = root / relative
    if not path.is_file():
        return fallback
    match = re.search(pattern, path.read_text(encoding="utf-8"))
    return match.group(1) if match else fallback


def env_producer_identity() -> dict[str, Any]:
    run_id = os.environ.get("GITHUB_RUN_ID")
    attempt = os.environ.get("GITHUB_RUN_ATTEMPT")
    return {
        "run_id": int(run_id) if run_id and run_id.isdigit() else None,
        "run_attempt": int(attempt) if attempt and attempt.isdigit() else None,
        "repository": REPOSITORY,
        "workflow": os.environ.get("GITHUB_WORKFLOW", ""),
    }


def resolve_plan(root: Path, output: Path | None = None) -> Path:
    """Resolve and pin all release identities from checkout metadata."""
    root = root.resolve()
    require(
        (root / ".git").exists() or (root / ".git").is_file(),
        "root is not a Git checkout",
    )
    sha = git(root, "rev-parse", "HEAD")
    require(
        re.fullmatch(r"[0-9a-f]{40}", sha) is not None,
        "checkout SHA is not a full lowercase SHA",
    )
    require(
        git(root, "status", "--porcelain") == "",
        "release resolution requires a clean checkout",
    )

    runtime_name, runtime_version = poetry_identity(
        root, "action_server/pyproject.toml"
    )
    require(runtime_name == "actions-runtime", "wrong Runtime distribution identity")
    publication = publication_mode(runtime_version)

    init = root / "action_server/src/actions/server/__init__.py"
    require(init.is_file(), "missing Runtime version module")
    init_text = init.read_text(encoding="utf-8")
    require(
        re.search(rf'^__version__ = "{re.escape(runtime_version)}"$', init_text, re.M)
        is not None,
        "Runtime __version__ does not match package metadata",
    )
    changelog = root / "action_server/docs/ACTIONS_RUNTIME_CHANGELOG.md"
    require(changelog.is_file(), "missing Actions Runtime changelog")
    require(
        f"## actions-runtime-{runtime_version}"
        in changelog.read_text(encoding="utf-8").splitlines(),
        "Runtime changelog heading does not match package metadata",
    )

    companion_specs = (
        ("actions-core", "actions/pyproject.toml"),
        ("actions-http-helper", "actions-http-helper/pyproject.toml"),
        ("actions-work-items", "work-items/pyproject.toml"),
    )
    companion_versions: dict[str, str] = {}
    for expected_name, relative in companion_specs:
        name, version = poetry_identity(root, relative)
        require(
            name == expected_name, f"wrong companion distribution identity: {relative}"
        )
        stable_version(version)
        companion_versions[expected_name] = version

    toolchain = {
        "python_versions": ["3.12", "3.13"],
        "poetry": first_regex(
            root,
            ".github/workflows/actions_runtime_pypi_release.yml",
            r"poetry==([0-9]+\.[0-9]+\.[0-9]+)",
            "2.1.1",
        ),
        "cibuildwheel": first_regex(
            root,
            ".github/workflows/actions_runtime_pypi_release.yml",
            r"cibuildwheel==([0-9]+\.[0-9]+\.[0-9]+)",
            "2.23.4",
        ),
        "twine": first_regex(
            root,
            ".github/workflows/actions_runtime_pypi_release.yml",
            r"twine==([0-9]+\.[0-9]+\.[0-9]+)",
            "6.2.0",
        ),
        "rcc": first_regex(
            root,
            "action_server/src/actions/server/_download_rcc.py",
            r'RCC_VERSION = "([^"]+)"',
            "18.20.0",
        ),
    }

    platforms = [
        {"id": "linux-x64", "os": "Linux", "arch": "x64"},
        {"id": "linux-arm64", "os": "Linux", "arch": "arm64"},
        {"id": "windows-x64", "os": "Windows", "arch": "x64"},
    ]
    wheel_rows: list[dict[str, Any]] = []
    wheel_tags = {
        "linux-x64": (
            "manylinux_2_17_x86_64",
            "manylinux_2_5_x86_64",
            "manylinux1_x86_64",
            "manylinux2014_x86_64",
        ),
        "linux-arm64": ("manylinux_2_17_aarch64", "manylinux2014_aarch64"),
        "windows-x64": ("win_amd64",),
    }
    for platform in platforms:
        platform_id = platform["id"]
        for python_tag in ("312", "313"):
            tag = ".".join(wheel_tags[platform_id])
            basename = f"actions_runtime-{runtime_version}-cp{python_tag}-cp{python_tag}-{tag}.whl"
            slot = f"wheel-cp{python_tag}-{platform_id}"
            wheel_rows.append(
                {
                    "slot": slot,
                    "basename": basename,
                    "kind": "wheel",
                    "destination": "pypi",
                    "platform": platform_id,
                    "python": f"3.{int(python_tag[1:])}",
                }
            )

    artifacts: list[dict[str, Any]] = [
        {
            "slot": "sdist",
            "basename": f"actions_runtime-{runtime_version}.tar.gz",
            "kind": "sdist",
            "destination": "pypi",
            "platform": "sdist",
            "python": "source",
        }
    ]
    artifacts.extend(wheel_rows)
    native_names = {
        "linux-x64": "linux64",
        "linux-arm64": "linuxarm64",
        "windows-x64": "windows64.exe",
    }
    for platform in platforms:
        platform_id = platform["id"]
        suffix = native_names[platform_id]
        artifacts.append(
            {
                "slot": f"native-{platform_id}",
                "basename": f"actions-runtime-{runtime_version}-{suffix}",
                "kind": "native",
                "destination": "github",
                "platform": platform_id,
            }
        )
    artifacts.append(
        {
            "slot": "native-checksum",
            "basename": f"actions-runtime-{runtime_version}-sha256.txt",
            "kind": "checksum",
            "destination": "github",
            "platform": "all",
        }
    )

    tag = f"actions-runtime-{runtime_version}"
    plan: dict[str, Any] = {
        "schema": PLAN_SCHEMA,
        "repository": REPOSITORY,
        "source_sha": sha,
        "source": {
            "sha": sha,
            "ref": "refs/heads/community",
            "tree": git(root, "rev-parse", "HEAD^{tree}"),
        },
        "runtime": {"distribution": "actions-runtime", "version": runtime_version},
        "runtime_version": runtime_version,
        "publication": publication,
        "companion_versions": companion_versions,
        "companions": {
            name: {"distribution": name, "version": version}
            for name, version in companion_versions.items()
        },
        "toolchain": toolchain,
        "producer": env_producer_identity(),
        "platforms": platforms,
        "destinations": {
            "pypi": {
                "distribution": "actions-runtime",
                "project_url": f"https://pypi.org/project/actions-runtime/{runtime_version}/",
            },
            "github": {"repository": REPOSITORY, "tag": tag, "native_release": True},
        },
        "tag": tag,
        "artifacts": artifacts,
        "evidence": {
            "producer": "evidence/producer.json",
            "platform_results": "evidence/platform-results.json",
            "smoke": "evidence/smoke.json",
            "signing": "evidence/signing.json",
        },
    }
    validate_plan(plan)
    output = (output or root / PLAN_NAME).resolve()
    require(not output.exists(), f"release plan already exists: {output}")
    write_json(output, plan)
    return output


def validate_plan(plan: Mapping[str, Any]) -> None:
    require(plan.get("schema") == PLAN_SCHEMA, "unsupported release plan schema")
    require(plan.get("repository") == REPOSITORY, "wrong release repository")
    source_sha = plan.get("source_sha")
    require(
        isinstance(source_sha, str) and re.fullmatch(r"[0-9a-f]{40}", source_sha),
        "invalid source SHA",
    )
    runtime_version = plan.get("runtime_version")
    stable_version(runtime_version)
    runtime = plan.get("runtime")
    require(isinstance(runtime, dict), "missing runtime identity")
    require(
        runtime.get("distribution") == "actions-runtime", "wrong Runtime distribution"
    )
    require(runtime.get("version") == runtime_version, "Runtime version mismatch")
    companions = plan.get("companion_versions")
    require(
        isinstance(companions, dict)
        and set(companions)
        == {"actions-core", "actions-http-helper", "actions-work-items"},
        "missing or unexpected companion versions",
    )
    for version in companions.values():
        stable_version(version)
    toolchain = plan.get("toolchain")
    require(isinstance(toolchain, dict), "missing toolchain evidence")
    require(
        toolchain.get("python_versions") == ["3.12", "3.13"],
        "unsupported CPython matrix",
    )

    platforms = plan.get("platforms")
    require(isinstance(platforms, list), "missing platform rows")
    platform_ids = [row.get("id") for row in platforms if isinstance(row, dict)]
    require(
        set(platform_ids) == set(PLATFORM_ROWS)
        and len(platforms) == len(PLATFORM_ROWS),
        "platform matrix is incomplete",
    )

    artifacts = plan.get("artifacts")
    require(isinstance(artifacts, list), "missing artifact inventory")
    require(len(artifacts) <= 64, "artifact inventory exceeds bound")
    slots: set[str] = set()
    basenames: set[str] = set()
    for artifact in artifacts:
        require(isinstance(artifact, dict), "invalid artifact row")
        slot = artifact.get("slot")
        basename = artifact.get("basename")
        require(
            isinstance(slot, str) and slot not in slots,
            "duplicate or invalid artifact slot",
        )
        safe_name(basename)
        require(basename not in basenames, "duplicate artifact basename")
        slots.add(slot)
        basenames.add(basename)
        require(
            artifact.get("destination") in {"pypi", "github"},
            "invalid artifact destination",
        )
        require(
            artifact.get("kind") in {"sdist", "wheel", "native", "checksum"},
            "invalid artifact kind",
        )

    expected_slots = {"sdist"}
    for platform_id in PLATFORM_ROWS:
        for python_tag in ("312", "313"):
            expected_slots.add(f"wheel-cp{python_tag}-{platform_id}")
        expected_slots.add(f"native-{platform_id}")
    expected_slots.add("native-checksum")
    require(
        slots == expected_slots,
        "artifact slots do not match the supported release matrix",
    )

    tag = plan.get("tag")
    require(tag == f"actions-runtime-{runtime_version}", "release tag mismatch")
    destinations = plan.get("destinations")
    require(isinstance(destinations, dict), "missing destinations")
    require(
        destinations.get("github", {}).get("repository") == REPOSITORY,
        "wrong GitHub destination",
    )
    require(destinations.get("github", {}).get("tag") == tag, "GitHub tag mismatch")

    source = plan.get("source")
    require(
        isinstance(source, dict) and source.get("sha") == source_sha,
        "source identity mismatch",
    )
    require(
        source.get("ref") == "refs/heads/community",
        "normal release source must be community",
    )
    require(
        plan.get("publication") == publication_mode(runtime_version),
        "invalid release publication mode",
    )


def load_plan(path: Path) -> dict[str, Any]:
    require(
        path.is_file() and not path.is_symlink(),
        "release plan is missing or is a symlink",
    )
    plan = read_json(path, "release plan")
    validate_plan(plan)
    return plan


def validate_regular_tree(directory: Path, label: str) -> list[Path]:
    require(
        directory.is_dir() and not directory.is_symlink(),
        f"{label} is missing or is a symlink",
    )
    members: list[Path] = []
    for path in sorted(directory.rglob("*"), key=lambda item: item.as_posix()):
        relative = path.relative_to(directory).as_posix()
        require(
            not relative.startswith("../") and ".." not in Path(relative).parts,
            "path traversal in retained tree",
        )
        require(not path.is_symlink(), f"symlink in {label}: {relative}")
        if path.is_dir():
            continue
        require(path.is_file(), f"nonregular member in {label}: {relative}")
        require(
            stat.S_ISREG(path.stat().st_mode),
            f"nonregular member in {label}: {relative}",
        )
        require(path.stat().st_nlink == 1, f"hardlinked member in {label}: {relative}")
        require(
            path.stat().st_size <= MAX_ARTIFACT_BYTES,
            f"artifact exceeds size bound: {relative}",
        )
        members.append(path)
    return members


def evidence_payloads(directory: Path) -> dict[str, dict[str, Any]]:
    payloads: dict[str, dict[str, Any]] = {}
    for path in directory.rglob("*.json"):
        if path.is_symlink():
            raise ReleaseError(
                f"symlink in evidence: {path.relative_to(directory).as_posix()}"
            )
        payload = read_json(path, f"evidence {path.relative_to(directory).as_posix()}")
        payloads[path.relative_to(directory).as_posix()] = payload
    return payloads


def find_payload(
    payloads: Mapping[str, Mapping[str, Any]],
    names: Iterable[str],
    nested_keys: Iterable[str],
) -> dict[str, Any] | None:
    for name in names:
        if name in payloads:
            return dict(payloads[name])
    for payload in payloads.values():
        for key in nested_keys:
            nested = payload.get(key)
            if isinstance(nested, dict):
                return dict(nested)
    return None


def nested_source_sha(payload: Mapping[str, Any]) -> str | None:
    value = payload.get("source_sha")
    if isinstance(value, str):
        return value
    source = payload.get("source")
    if isinstance(source, dict):
        sha = source.get("sha") or source.get("source_sha")
        if isinstance(sha, str):
            return sha
    return None


def validate_native_signing(
    platform_id: str, status: Any, publication_enabled: bool
) -> None:
    if platform_id.startswith("linux-"):
        require(status == "unsigned", f"Linux native must be unsigned: {platform_id}")
        return
    if (
        platform_id == "windows-x64"
        and not publication_enabled
        and status == "unsigned"
    ):
        return
    require(status == "signed", f"native signing missing: {platform_id}")


def validate_evidence(plan: Mapping[str, Any], evidence_root: Path) -> dict[str, Any]:
    payloads = evidence_payloads(evidence_root)
    require(payloads, "missing release evidence")

    producer = find_payload(
        payloads,
        ("producer.json", "evidence/producer.json", "provenance.json"),
        ("producer", "provenance"),
    )
    platforms_payload = find_payload(
        payloads,
        (
            "platform-results.json",
            "evidence/platform-results.json",
            "platform_results.json",
        ),
        ("platform_results", "platformResults", "platforms"),
    )
    smoke_payload = find_payload(
        payloads,
        (
            "smoke.json",
            "evidence/smoke.json",
            "smoke-receipts.json",
            "smoke_receipts.json",
        ),
        ("smoke", "smoke_receipts", "smokeReceipts"),
    )
    signing_payload = find_payload(
        payloads,
        ("signing.json", "evidence/signing.json", "signing-status.json"),
        ("signing", "signing_status"),
    )
    require(producer is not None, "missing producer/source/run evidence")
    require(platforms_payload is not None, "missing platform result evidence")
    require(smoke_payload is not None, "missing smoke receipts")
    require(signing_payload is not None, "missing signing evidence")

    source_sha = nested_source_sha(producer)
    require(source_sha == plan["source_sha"], "producer source SHA mismatch")
    plan_producer = plan.get("producer")
    require(isinstance(plan_producer, dict), "missing plan producer identity")
    require(
        "run_id" in producer and "run_attempt" in producer,
        "missing producer run/attempt evidence",
    )
    for field in ("run_id", "run_attempt"):
        evidence_value = producer.get(field)
        plan_value = plan_producer.get(field)
        if plan_value is not None:
            require(
                str(evidence_value) == str(plan_value), f"producer {field} mismatch"
            )
        if evidence_value is not None:
            require(
                isinstance(evidence_value, (int, str))
                and not isinstance(evidence_value, bool),
                f"producer {field} is invalid",
            )
    evidence_toolchain = producer.get("toolchain")
    require(isinstance(evidence_toolchain, dict), "missing producer toolchain evidence")
    for key in ("poetry", "rcc"):
        require(
            evidence_toolchain.get(key) == plan["toolchain"][key],
            f"producer toolchain mismatch: {key}",
        )
    if evidence_toolchain.get("cibuildwheel") is not None:
        require(
            evidence_toolchain["cibuildwheel"] == plan["toolchain"]["cibuildwheel"],
            "producer toolchain mismatch: cibuildwheel",
        )
    measured_receipts = producer.get("receipts")
    require(
        isinstance(measured_receipts, dict) and measured_receipts,
        "producer receipt toolchains are missing",
    )
    for label, receipt in measured_receipts.items():
        toolchain = receipt.get("toolchain") if isinstance(receipt, dict) else None
        require(
            isinstance(toolchain, dict),
            f"measured producer toolchain missing: {label}",
        )

    evidence_source = nested_source_sha(platforms_payload)
    require(
        evidence_source in {None, plan["source_sha"]},
        "platform evidence source SHA mismatch",
    )
    platform_receipts = platforms_payload.get("platforms")
    if not isinstance(platform_receipts, dict):
        platform_receipts = {
            key: value
            for key, value in platforms_payload.items()
            if key in PLATFORM_ROWS and isinstance(value, dict)
        }
    require(isinstance(platform_receipts, dict), "platform result inventory is invalid")
    for platform in plan["platforms"]:
        platform_id = platform["id"]
        receipt = platform_receipts.get(platform_id)
        require(isinstance(receipt, dict), f"missing platform result: {platform_id}")
        require(
            nested_source_sha(receipt) in {None, plan["source_sha"]},
            f"platform source mismatch: {platform_id}",
        )
        status = str(receipt.get("status") or receipt.get("conclusion") or "").lower()
        require(
            status in {"success", "passed", "complete"},
            f"platform result failed or missing: {platform_id}",
        )
        for field in ("run_id", "run_attempt"):
            plan_value = plan_producer.get(field)
            receipt_value = receipt.get(field)
            if plan_value is not None:
                require(
                    str(receipt_value) == str(plan_value),
                    f"platform producer {field} mismatch: {platform_id}",
                )

    smoke_receipts: list[dict[str, Any]] = []
    if isinstance(smoke_payload.get("artifacts"), list):
        smoke_receipts.extend(
            receipt
            for receipt in smoke_payload["artifacts"]
            if isinstance(receipt, dict)
        )
    for key, value in smoke_payload.items():
        if isinstance(value, dict) and key not in {"source_sha", "source"}:
            smoke_receipts.append(value)
    if isinstance(
        smoke_payload, list
    ):  # pragma: no cover - supported compatibility shape
        smoke_receipts.extend(smoke_payload)

    signing_native = signing_payload.get("native")
    if not isinstance(signing_native, dict):
        signing_native = {
            key: value for key, value in signing_payload.items() if key in PLATFORM_ROWS
        }
    require(isinstance(signing_native, dict), "signing inventory is invalid")
    for platform in plan["platforms"]:
        platform_id = platform["id"]
        validate_native_signing(
            platform_id, signing_native.get(platform_id), plan["publication"]["enabled"]
        )

    return {
        "producer": producer,
        "platforms": platforms_payload,
        "smoke": smoke_payload,
        "signing": signing_payload,
    }


def smoke_receipt(
    smoke_payload: Mapping[str, Any],
    artifact: Mapping[str, Any],
) -> dict[str, Any] | None:
    receipts: list[dict[str, Any]] = []
    raw = smoke_payload.get("artifacts")
    if isinstance(raw, list):
        receipts.extend(receipt for receipt in raw if isinstance(receipt, dict))
    elif isinstance(raw, dict):
        for key, value in raw.items():
            if isinstance(value, dict):
                if "slot" not in value:
                    value = dict(value, slot=key)
                receipts.append(value)
    if isinstance(smoke_payload, list):  # pragma: no cover
        receipts.extend(item for item in smoke_payload if isinstance(item, dict))
    for key, value in smoke_payload.items():
        if isinstance(value, dict) and key not in {"source_sha", "source"}:
            receipts.append(value)

    matches = [
        receipt
        for receipt in receipts
        if receipt.get("slot") == artifact["slot"]
        or receipt.get("basename") == artifact["basename"]
        or receipt.get("name") == artifact["basename"]
    ]
    require(len(matches) <= 1, f"duplicate smoke receipt: {artifact['slot']}")
    return matches[0] if matches else None


def _one_file(directory: Path, label: str) -> Path:
    files = list(directory.iterdir())
    require(
        len(files) == 1 and files[0].is_file() and not files[0].is_symlink(),
        f"{label} must contain one regular file",
    )
    return files[0]


def _receipt_identity(receipt: Mapping[str, Any]) -> tuple[Any, Any]:
    for field, alternate in (
        ("run_id", "producer_run_id"),
        ("run_attempt", "producer_run_attempt"),
    ):
        if field in receipt and alternate in receipt:
            require(
                str(receipt[field]) == str(receipt[alternate]),
                f"conflicting {field} evidence",
            )
    return (
        receipt.get("run_id", receipt.get("producer_run_id")),
        receipt.get("run_attempt", receipt.get("producer_run_attempt")),
    )


def _validate_producer_receipt(
    plan: Mapping[str, Any], receipt: Mapping[str, Any], label: str
) -> None:
    require(
        nested_source_sha(receipt) == plan["source_sha"], f"{label} source SHA mismatch"
    )
    require(receipt.get("tree") == plan["source"]["tree"], f"{label} tree mismatch")
    require(
        receipt.get("version") == plan["runtime_version"], f"{label} version mismatch"
    )
    qualification_sha = receipt.get("qualification_sha")
    require(
        qualification_sha in {None, plan["source_sha"]},
        f"{label} qualification source mismatch",
    )
    run_id, run_attempt = _receipt_identity(receipt)
    plan_producer = plan["producer"]
    require(
        run_id is not None and run_attempt is not None, f"{label} run identity missing"
    )
    require(str(run_id) == str(plan_producer["run_id"]), f"{label} run_id mismatch")
    first_attempt = plan_producer["run_attempt"]
    last_attempt = (
        os.environ.get("GITHUB_RUN_ATTEMPT", first_attempt)
        if os.environ.get("GITHUB_RUN_ID") == str(run_id)
        else first_attempt
    )
    require(
        all(
            re.fullmatch(r"[1-9][0-9]*", str(value))
            for value in (first_attempt, run_attempt, last_attempt)
        )
        and int(first_attempt) <= int(run_attempt) <= int(last_attempt),
        f"{label} run_attempt mismatch",
    )
    toolchain = receipt.get("toolchain")
    require(isinstance(toolchain, dict), f"{label} measured toolchain evidence missing")
    for key in ("poetry", "rcc", "node", "cibuildwheel"):
        actual = toolchain.get(key)
        expected = plan["toolchain"].get(key)
        if actual is not None and expected is not None:
            require(actual == expected, f"{label} toolchain mismatch: {key}")
    require(
        str(toolchain.get("python", "")).startswith("3.12."),
        f"{label} wrong Python toolchain",
    )
    require(
        str(toolchain.get("node", "")).startswith("20."),
        f"{label} wrong Node.js toolchain",
    )
    require(
        toolchain.get("poetry") == plan["toolchain"]["poetry"],
        f"{label} Poetry identity missing",
    )
    if "wheels-" in label:
        require(
            toolchain.get("cibuildwheel") == plan["toolchain"]["cibuildwheel"],
            f"{label} cibuildwheel identity missing",
        )
    if label.startswith("native"):
        require(
            toolchain.get("rcc") == plan["toolchain"]["rcc"],
            f"{label} native RCC identity missing",
        )
        require(
            str(toolchain.get("go", "")).startswith("1.23"),
            f"{label} wrong Go toolchain",
        )


def _receipt_files(directory: Path, label: str) -> dict[str, Any]:
    return read_json(_one_file(directory, label), label)


def wheel_identity(filename: str) -> tuple[str, str, frozenset[tuple[str, str, str]]]:
    require(parse_wheel_filename is not None, "wheel parser is unavailable")
    distribution, version, build, tags = parse_wheel_filename(filename)
    require(not build, "built wheel tag is not admitted")
    return (
        str(distribution),
        str(version),
        frozenset(
            (str(tag.interpreter), str(tag.abi), str(tag.platform)) for tag in tags
        ),
    )


def collect_namespaced_workflow_inputs(
    plan: Mapping[str, Any],
    artifacts: Path,
    *,
    require_attempt_names: bool = False,
    retained_attempts: dict[str, int] | None = None,
) -> tuple[
    dict[str, Path],
    dict[str, dict[str, Any]],
    dict[str, bytes],
    dict[str, dict[str, Any]],
]:
    """Admit the exact artifact layout downloaded from this workflow run."""
    platform_ids = list(PLATFORM_ROWS)
    expected_directories = {
        "runtime-release-plan",
        "runtime-sdist",
        "runtime-build-source-sdist",
        "runtime-sdist-smoke",
    }
    for platform_id in platform_ids:
        expected_directories.update(
            {
                f"runtime-wheels-{platform_id}",
                f"runtime-build-source-{platform_id}",
                f"runtime-wheel-smoke-{platform_id}",
                f"runtime-native-{platform_id}",
                f"runtime-native-source-{platform_id}",
                f"runtime-native-smoke-{platform_id}",
            }
        )
    expected_directories.update(
        {
            "runtime-native-decisions-linux-x64",
            "runtime-native-decisions-linux-arm64",
        }
    )
    paths = list(artifacts.iterdir())
    for path in paths:
        require(
            path.is_dir() and not path.is_symlink(),
            f"invalid artifact directory: {path.name}",
        )
    roots = {path.name for path in paths}
    selected_attempt: dict[str, int] = {}
    if roots == expected_directories:
        require(
            not require_attempt_names, "attempt-qualified producer artifacts required"
        )
        # Retain the original flat namespace for older, already assembled inputs.
        directories = {name: artifacts / name for name in expected_directories}
    else:
        producer_names = expected_directories - {"runtime-release-plan"}
        require("runtime-release-plan" in roots, "missing release plan artifact")
        versions: dict[str, dict[int, Path]] = {name: {} for name in producer_names}
        first = plan["producer"]["run_attempt"]
        run_id = str(plan["producer"]["run_id"])
        last = (
            os.environ.get("GITHUB_RUN_ATTEMPT", str(first))
            if os.environ.get("GITHUB_RUN_ID") == run_id
            else str(first)
        )
        require(
            re.fullmatch(r"[1-9][0-9]*", str(first)) is not None
            and re.fullmatch(r"[1-9][0-9]*", str(last)) is not None,
            "invalid producer attempt range",
        )
        for path in paths:
            if path.name == "runtime-release-plan":
                continue
            name, marker, attempt = path.name.rpartition("-attempt-")
            require(
                marker
                and name in producer_names
                and re.fullmatch(r"[1-9][0-9]*", attempt) is not None,
                "unexpected or unqualified producer artifact",
            )
            number = int(attempt)
            require(int(first) <= number <= int(last), "artifact attempt out of range")
            require(number not in versions[name], "duplicate producer artifact attempt")
            versions[name][number] = path
        groups = [
            ["runtime-sdist", "runtime-build-source-sdist", "runtime-sdist-smoke"]
        ]
        for platform_id in platform_ids:
            groups.append(
                [
                    f"runtime-wheels-{platform_id}",
                    f"runtime-build-source-{platform_id}",
                    f"runtime-wheel-smoke-{platform_id}",
                ]
            )
            native = [
                f"runtime-native-{platform_id}",
                f"runtime-native-source-{platform_id}",
                f"runtime-native-smoke-{platform_id}",
            ]
            if platform_id in ("linux-x64", "linux-arm64"):
                native.append(f"runtime-native-decisions-{platform_id}")
            groups.append(native)
        directories = {"runtime-release-plan": artifacts / "runtime-release-plan"}
        for group in groups:
            attempts = set().union(*(set(versions[name]) for name in group))
            require(bool(attempts), "producer artifact group is missing")
            latest = max(attempts)
            if retained_attempts is not None:
                label = group[0].removeprefix("runtime-")
                require(label in retained_attempts, "retained producer group missing")
                latest = retained_attempts[label]
            require(
                all(latest in versions[name] for name in group),
                "latest producer attempt is incomplete",
            )
            for name in group:
                directories[name] = versions[name][latest]
                selected_attempt[name] = latest

    downloaded_plan = _receipt_files(
        directories["runtime-release-plan"], "downloaded release plan"
    )
    require(
        downloaded_plan == plan, "downloaded release plan differs from selected plan"
    )

    by_slot = {artifact["slot"]: artifact for artifact in plan["artifacts"]}
    actual: dict[str, Path] = {}
    smoke_receipts: list[dict[str, Any]] = []
    source_records: dict[str, dict[str, Any]] = {}
    platforms: dict[str, dict[str, Any]] = {}
    signing: dict[str, str] = {}
    admitted_rows: dict[str, dict[str, Any]] = {}

    def admit_distribution(
        artifact_dir: Path,
        source_dir: Path,
        smoke_dir: Path,
        slots: list[str],
        label: str,
    ) -> None:
        source = _receipt_files(source_dir, f"{label} producer receipt")
        _validate_producer_receipt(plan, source, f"{label} producer receipt")
        if selected_attempt:
            require(
                str(_receipt_identity(source)[1])
                == str(selected_attempt[source_dir.name.rpartition("-attempt-")[0]]),
                f"{label} artifact attempt mismatch",
            )
        source_files = source.get("files")
        require(
            isinstance(source_files, dict), f"{label} producer file inventory missing"
        )
        artifact_files = list(artifact_dir.iterdir())
        require(
            set(source_files) == {path.name for path in artifact_files}
            and all(path.is_file() and not path.is_symlink() for path in artifact_files)
            and len(artifact_files) == len(slots),
            f"{label} artifact inventory differs",
        )
        matched_slots: set[str] = set()
        for path in artifact_files:
            require(
                source_files[path.name] == sha256(path),
                f"{label} producer digest mismatch: {path.name}",
            )
            matches = []
            for slot in slots:
                planned = by_slot[slot]
                if planned["kind"] == "wheel":
                    try:
                        equivalent = wheel_identity(path.name) == wheel_identity(
                            planned["basename"]
                        )
                    except ValueError as error:
                        raise ReleaseError(
                            f"{label} invalid wheel filename: {path.name}"
                        ) from error
                else:
                    equivalent = path.name == planned["basename"]
                if equivalent:
                    matches.append(planned)
            require(
                len(matches) == 1, f"{label} artifact slot is ambiguous: {path.name}"
            )
            row = matches[0]
            require(row["slot"] not in matched_slots, f"{label} duplicate slot")
            matched_slots.add(row["slot"])
            actual[path.name] = path
            admitted_rows[path.name] = dict(row, basename=path.name)
        require(matched_slots == set(slots), f"{label} artifact slots differ")
        smoke = _receipt_files(smoke_dir, f"{label} smoke receipt")
        receipts = smoke.get("artifacts")
        require(isinstance(receipts, list), f"{label} smoke inventory missing")
        require(
            {receipt.get("slot") for receipt in receipts if isinstance(receipt, dict)}
            == set(slots),
            f"{label} smoke slots differ",
        )
        smoke_receipts.extend(
            receipt for receipt in receipts if isinstance(receipt, dict)
        )
        source_records[label] = {
            "source_sha": source["source_sha"],
            "tree": source["tree"],
            "run_id": _receipt_identity(source)[0],
            "run_attempt": _receipt_identity(source)[1],
            "files": source_files,
            "toolchain": source.get("toolchain"),
        }

    admit_distribution(
        directories["runtime-sdist"],
        directories["runtime-build-source-sdist"],
        directories["runtime-sdist-smoke"],
        ["sdist"],
        "sdist",
    )
    for platform_id in platform_ids:
        wheel_slots = [
            f"wheel-cp312-{platform_id}",
            f"wheel-cp313-{platform_id}",
        ]
        admit_distribution(
            directories[f"runtime-wheels-{platform_id}"],
            directories[f"runtime-build-source-{platform_id}"],
            directories[f"runtime-wheel-smoke-{platform_id}"],
            wheel_slots,
            f"wheels-{platform_id}",
        )

        native_slot = f"native-{platform_id}"
        planned_native = by_slot[native_slot]["basename"]
        native_dir = directories[f"runtime-native-{platform_id}"]
        binary = _one_file(native_dir, f"native artifact {platform_id}")
        native_source_dir = directories[f"runtime-native-source-{platform_id}"]
        native_source = _receipt_files(
            native_source_dir, f"native producer receipt {platform_id}"
        )
        _validate_producer_receipt(
            plan, native_source, f"native producer receipt {platform_id}"
        )
        if selected_attempt:
            require(
                str(_receipt_identity(native_source)[1])
                == str(selected_attempt[f"runtime-native-source-{platform_id}"]),
                f"native artifact attempt mismatch: {platform_id}",
            )
        require(
            native_source.get("platform") == platform_id,
            f"native producer platform mismatch: {platform_id}",
        )
        source_files = native_source.get("files")
        require(
            isinstance(source_files, dict)
            and set(source_files) == {binary.name}
            and source_files[binary.name] == sha256(binary),
            f"native producer inventory mismatch: {platform_id}",
        )
        signature = native_source.get("signing")
        validate_native_signing(platform_id, signature, plan["publication"]["enabled"])
        actual[planned_native] = binary
        native_smoke = _receipt_files(
            directories[f"runtime-native-smoke-{platform_id}"],
            f"native smoke receipt {platform_id}",
        )
        native_smoke = (
            dict(native_smoke.get("artifacts", [])[0])
            if isinstance(native_smoke.get("artifacts"), list)
            and len(native_smoke["artifacts"]) == 1
            and isinstance(native_smoke["artifacts"][0], dict)
            else dict(native_smoke)
        )
        require(
            native_smoke.get("slot") == native_slot,
            f"native smoke slot mismatch: {platform_id}",
        )
        smoke_receipts.append(native_smoke)
        source_records[f"native-{platform_id}"] = {
            "source_sha": native_source["source_sha"],
            "tree": native_source["tree"],
            "run_id": _receipt_identity(native_source)[0],
            "run_attempt": _receipt_identity(native_source)[1],
            "files": source_files,
            "signing": signature,
            "toolchain": native_source["toolchain"],
        }
        run_id, run_attempt = _receipt_identity(native_source)
        platforms[platform_id] = {
            "status": "success",
            "source_sha": plan["source_sha"],
            "run_id": run_id,
            "run_attempt": run_attempt,
        }
        signing[platform_id] = signature

    decisions_receipts: list[dict[str, Any]] = []
    for platform_id in ("linux-x64", "linux-arm64"):
        receipt = _receipt_files(
            directories[f"runtime-native-decisions-{platform_id}"],
            f"installed Decisions receipt {platform_id}",
        )
        decisions_receipts.append(dict(receipt, platform=platform_id))

    measured_toolchains = [
        receipt["toolchain"]
        for receipt in source_records.values()
        if isinstance(receipt.get("toolchain"), dict)
    ]
    require(
        len(measured_toolchains) == len(source_records),
        "producer receipt toolchains are incomplete",
    )

    def unique_measured(key):
        values = {
            receipt.get(key)
            for receipt in measured_toolchains
            if receipt.get(key) is not None
        }
        require(
            len(values) <= 1,
            f"producer toolchain disagreement: {key}",
        )
        return next(iter(values)) if values else None

    producer_toolchain = {
        "python_versions": sorted(
            {
                ".".join(receipt["python"].split(".")[:2])
                for receipt in measured_toolchains
                if isinstance(receipt.get("python"), str)
            }
        ),
        "poetry": unique_measured("poetry"),
        "cibuildwheel": unique_measured("cibuildwheel"),
        "node_versions": sorted(
            {receipt["node"] for receipt in measured_toolchains if receipt.get("node")}
        ),
        "rcc": unique_measured("rcc"),
    }
    require(
        producer_toolchain["poetry"] == plan["toolchain"]["poetry"]
        and producer_toolchain["rcc"] == plan["toolchain"]["rcc"],
        "measured producer toolchain differs from release plan",
    )
    require(
        producer_toolchain["cibuildwheel"]
        in {
            None,
            plan["toolchain"]["cibuildwheel"],
        },
        "measured cibuildwheel differs from release plan",
    )
    producer = {
        "source_sha": plan["source_sha"],
        "run_id": plan["producer"]["run_id"],
        "run_attempt": plan["producer"]["run_attempt"],
        "toolchain": producer_toolchain,
        "receipts": source_records,
    }
    smoke = {
        "source_sha": plan["source_sha"],
        "artifacts": smoke_receipts,
        "decisions": decisions_receipts,
    }
    evidence = {
        "producer.json": producer,
        "platform-results.json": {
            "source_sha": plan["source_sha"],
            "platforms": platforms,
        },
        "smoke.json": smoke,
        "signing.json": {"native": signing},
    }

    native_names = [
        by_slot[f"native-{platform_id}"]["basename"] for platform_id in platform_ids
    ]
    checksum = "".join(
        f"{sha256(actual[name])}  {name}\n" for name in sorted(native_names)
    ).encode()
    generated = {by_slot["native-checksum"]["basename"]: checksum}
    return actual, evidence, generated, admitted_rows


def expected_artifact_rows(plan: Mapping[str, Any]) -> dict[str, dict[str, Any]]:
    runtime_version = plan["runtime_version"]
    expected: dict[str, dict[str, Any]] = {}
    by_slot = {artifact["slot"]: artifact for artifact in plan["artifacts"]}
    for platform in plan["platforms"]:
        platform_id = platform["id"]
        for python_tag in ("312", "313"):
            artifact = by_slot[f"wheel-cp{python_tag}-{platform_id}"]
            tag_suffix = {
                "linux-x64": (
                    "manylinux_2_17_x86_64.manylinux_2_5_x86_64."
                    "manylinux1_x86_64.manylinux2014_x86_64"
                ),
                "linux-arm64": ("manylinux_2_17_aarch64.manylinux2014_aarch64"),
                "windows-x64": "win_amd64",
            }[platform_id]
            basename = f"actions_runtime-{runtime_version}-cp{python_tag}-cp{python_tag}-{tag_suffix}.whl"
            require(
                artifact["basename"] == basename,
                f"wrong wheel basename: {artifact['slot']}",
            )
            if parse_wheel_filename is not None:
                distribution, wheel_version, build, tags = parse_wheel_filename(
                    basename
                )
                require(
                    str(distribution) == "actions-runtime"
                    and str(wheel_version) == runtime_version
                    and not build,
                    f"wrong wheel version or distribution: {artifact['slot']}",
                )
                require(
                    {str(tag.platform) for tag in tags} == set(tag_suffix.split("."))
                    and all(
                        str(tag.interpreter) == f"cp{python_tag}"
                        and str(tag.abi) == f"cp{python_tag}"
                        for tag in tags
                    ),
                    f"wrong wheel tags: {artifact['slot']}",
                )
            expected[basename] = artifact
    sdist = by_slot["sdist"]
    basename = f"actions_runtime-{runtime_version}.tar.gz"
    require(sdist["basename"] == basename, "wrong sdist basename")
    if parse_sdist_filename is not None:
        distribution, sdist_version = parse_sdist_filename(basename)
        require(
            str(distribution) == "actions-runtime"
            and str(sdist_version) == runtime_version,
            "wrong sdist version or distribution",
        )
    expected[basename] = sdist
    native_suffixes = {
        "linux-x64": "linux64",
        "linux-arm64": "linuxarm64",
        "windows-x64": "windows64.exe",
    }
    for platform_id in PLATFORM_ROWS:
        artifact = by_slot[f"native-{platform_id}"]
        basename = f"actions-runtime-{runtime_version}-{native_suffixes[platform_id]}"
        require(
            artifact["basename"] == basename, f"wrong native basename: {platform_id}"
        )
        expected[basename] = artifact
    checksum = by_slot["native-checksum"]
    basename = f"actions-runtime-{runtime_version}-sha256.txt"
    require(checksum["basename"] == basename, "wrong native checksum basename")
    expected[basename] = checksum
    return expected


def assemble_bundle(
    plan_path: Path,
    artifacts: Path,
    output: Path,
    *,
    require_attempt_names: bool = False,
    retained_bundle: Path | None = None,
) -> Path:
    plan = load_plan(plan_path.resolve())
    retained_attempts = None
    if retained_bundle is not None:
        require(require_attempt_names, "retained evidence requires qualified attempts")
        original = load_bundle(retained_bundle)
        require(
            original["source_sha"] == plan["source_sha"]
            and original["producer"] == plan["producer"],
            "retained producer identity mismatch",
        )
        evidence_path = retained_bundle / "evidence/producer.json"
        records = read_json(evidence_path, "retained producer").get("receipts")
        require(isinstance(records, dict) and records, "missing retained receipts")
        retained_attempts = {}
        for label, record in records.items():
            require(isinstance(record, dict), "invalid retained producer receipt")
            attempt = str(record.get("run_attempt", ""))
            require(
                str(record.get("run_id")) == str(plan["producer"]["run_id"])
                and re.fullmatch(r"[1-9][0-9]{0,8}", attempt) is not None,
                "invalid retained producer attempt",
            )
            retained_attempts[label] = int(attempt)
    artifacts = artifacts.resolve()
    members = validate_regular_tree(artifacts, "artifact directory")
    evidence_root = artifacts / "evidence"
    by_name = expected_artifact_rows(plan)
    generated: dict[str, bytes] = {}
    generated_evidence: dict[str, dict[str, Any]] | None = None
    evidence_members: list[Path] = []
    if evidence_root.exists():
        require(
            not require_attempt_names, "attempt-qualified producer artifacts required"
        )
        require(
            evidence_root.is_dir() and not evidence_root.is_symlink(),
            "invalid evidence directory",
        )
        evidence_members = validate_regular_tree(evidence_root, "evidence directory")
        evidence_payloads(evidence_root)
        evidence = validate_evidence(plan, evidence_root)
        actual: dict[str, Path] = {}
        for path in members:
            relative = path.relative_to(artifacts).as_posix()
            if relative.startswith("evidence/") or relative.startswith("smoke/"):
                continue
            safe_name(path.name)
            require(
                path.name not in actual, f"duplicate artifact basename: {path.name}"
            )
            require(path.name in by_name, f"extra or unexpected artifact: {path.name}")
            require(relative not in {"../", ".."}, "unsafe artifact path")
            actual[path.name] = path
        require(set(actual) == set(by_name), "missing or extra release artifacts")
    else:
        (
            actual,
            generated_evidence,
            generated,
            admitted_rows,
        ) = collect_namespaced_workflow_inputs(
            plan,
            artifacts,
            require_attempt_names=require_attempt_names,
            retained_attempts=retained_attempts,
        )
        by_name.update(admitted_rows)
        evidence = {
            "producer": generated_evidence["producer.json"],
            "platforms": generated_evidence["platform-results.json"],
            "smoke": generated_evidence["smoke.json"],
            "signing": generated_evidence["signing.json"],
        }

    smoke_payload = evidence["smoke"]

    decisions = smoke_payload.get("decisions")
    machines = {"linux-x64": "x86_64", "linux-arm64": "aarch64"}
    require(
        isinstance(decisions, list)
        and len(decisions) == len(machines)
        and all(isinstance(row, dict) for row in decisions),
        "invalid installed Decisions receipt inventory",
    )

    for basename, path in actual.items() | generated.items():
        artifact = by_name[basename]
        if artifact["kind"] == "checksum":
            continue
        receipt = smoke_receipt(smoke_payload, artifact)
        require(receipt is not None, f"missing smoke receipt: {artifact['slot']}")
        status = str(receipt.get("status") or receipt.get("conclusion") or "").lower()
        require(
            status in {"success", "passed", "complete"},
            f"smoke failed: {artifact['slot']}",
        )
        source_sha = nested_source_sha(receipt)
        require(
            source_sha == plan["source_sha"],
            f"smoke source mismatch: {artifact['slot']}",
        )
        owner = plan["producer"]
        if generated_evidence is not None:
            label = (
                f"wheels-{artifact['platform']}"
                if artifact["kind"] == "wheel"
                else artifact["slot"]
            )
            owner = evidence["producer"]["receipts"][label]
        require(
            tuple(map(str, _receipt_identity(receipt)))
            == tuple(map(str, _receipt_identity(owner))),
            f"smoke producer run mismatch: {artifact['slot']}",
        )
        digest = receipt.get("sha256") or receipt.get("digest")
        if isinstance(digest, str) and digest.startswith("sha256:"):
            digest = digest.removeprefix("sha256:")
        actual_digest = (
            hashlib.sha256(path).hexdigest()
            if isinstance(path, bytes)
            else sha256(path)
        )
        require(digest == actual_digest, f"smoke digest mismatch: {artifact['slot']}")

        if artifact["kind"] == "native" and artifact["platform"] in machines:
            platform_id = artifact["platform"]
            rows = [row for row in decisions if row.get("platform") == platform_id]
            require(
                len(rows) == 1,
                f"missing or duplicate installed Decisions receipt: {platform_id}",
            )
            row = rows[0]
            require(
                row.get("machine") == machines[platform_id]
                and row.get("source_sha") == source_sha
                and row.get("binary_sha256") == actual_digest
                and tuple(map(str, _receipt_identity(row)))
                == tuple(map(str, _receipt_identity(owner))),
                f"installed Decisions identity mismatch: {platform_id}",
            )
            for phase in (
                "status",
                "default_off",
                "canvas_authoring",
                "generic_managed_queue",
                "typed_review_only_receipt",
                "restart_replay",
                "malformed_foreign_stale_revoked",
            ):
                require(
                    row.get(phase) == "PASS",
                    f"installed Decisions failed: {platform_id} {phase}",
                )

    output = output.resolve()
    require(not output.exists(), f"release bundle already exists: {output}")
    output.mkdir(parents=True)

    files: dict[str, dict[str, Any]] = {}
    artifact_manifest: list[dict[str, Any]] = []
    for basename in sorted(set(actual) | set(generated)):
        source = actual.get(basename)
        artifact = by_name[basename]
        destination = "pypi" if artifact["destination"] == "pypi" else "native"
        target = output / destination / basename
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(
            generated[basename] if source is None else source.read_bytes()
        )
        digest = sha256(target)
        key = f"{destination}/{basename}"
        entry = {"size": target.stat().st_size, "sha256": digest}
        entry["slot"] = artifact["slot"]
        entry["destination"] = artifact["destination"]
        files[key] = entry
        artifact_manifest.append(
            {
                "slot": artifact["slot"],
                "basename": basename,
                "destination": artifact["destination"],
                "size": entry["size"],
                "sha256": digest,
            }
        )

    if generated_evidence is None:
        for path in evidence_members:
            relative = path.relative_to(evidence_root).as_posix()
            target = output / "evidence" / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(path.read_bytes())
            digest = sha256(target)
            files[f"evidence/{relative}"] = {
                "size": target.stat().st_size,
                "sha256": digest,
            }
    else:
        for relative, payload in sorted(generated_evidence.items()):
            target = output / "evidence" / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(
                json.dumps(payload, indent=2, sort_keys=True) + "\n",
                encoding="utf-8",
            )
            files[f"evidence/{relative}"] = {
                "size": target.stat().st_size,
                "sha256": sha256(target),
            }

    platform_ids = [platform["id"] for platform in plan["platforms"]]
    inventory_digest = hashlib.sha256(
        json.dumps(files, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()
    approval_summary = {
        "runtime": plan["runtime_version"],
        "source_sha": plan["source_sha"],
        "repository": plan["repository"],
        "tag": plan["tag"],
        "platforms": platform_ids,
        "destinations": [
            "PyPI: actions-runtime",
            "GitHub: joshyorko/actions native assets",
        ],
        "companions": plan["companion_versions"],
        "body": (
            f"Actions Runtime {plan['runtime_version']}\n\n"
            f"Immutable source: {plan['source_sha']}\n"
            f"Artifact and evidence inventory SHA-256: {inventory_digest}\n"
            f"Repository: {plan['repository']}\n"
            f"Platforms: {', '.join(platform_ids)}\n"
            f"Package destination: PyPI actions-runtime {plan['runtime_version']}\n"
            "Native destination: joshyorko/actions GitHub release assets\n"
        ),
    }
    manifest = {
        "schema": BUNDLE_SCHEMA,
        "plan_schema": PLAN_SCHEMA,
        "source_sha": plan["source_sha"],
        "runtime_version": plan["runtime_version"],
        "publication": plan["publication"],
        "companions": plan["companion_versions"],
        "tag": plan["tag"],
        "repository": plan["repository"],
        "producer": plan["producer"],
        "toolchain": plan["toolchain"],
        "platforms": plan["platforms"],
        "artifacts": artifact_manifest,
        "approval_summary": approval_summary,
        "files": files,
    }
    write_json(output / BUNDLE_NAME, manifest)
    if retained_bundle is not None:
        require(
            sha256(output / BUNDLE_NAME) == sha256(retained_bundle / BUNDLE_NAME),
            "reassembly changed the immutable bundle",
        )
    return output


def load_bundle(bundle: Path) -> dict[str, Any]:
    bundle = bundle.resolve()
    require(
        bundle.is_dir() and not bundle.is_symlink(),
        "release bundle is missing or is a symlink",
    )
    manifest_path = bundle / BUNDLE_NAME
    require(
        manifest_path.is_file() and not manifest_path.is_symlink(),
        "release bundle manifest is missing",
    )
    manifest = read_json(manifest_path, "release bundle manifest")
    require(
        manifest.get("schema") == BUNDLE_SCHEMA, "unsupported release bundle schema"
    )
    require(
        re.fullmatch(r"[0-9a-f]{40}", str(manifest.get("source_sha", ""))),
        "invalid bundle source SHA",
    )
    require(
        manifest.get("publication")
        == publication_mode(manifest.get("runtime_version")),
        "invalid release bundle publication mode",
    )
    require(
        isinstance(manifest.get("files"), dict),
        "release bundle file inventory is missing",
    )

    members = validate_regular_tree(bundle, "release bundle")
    actual = {
        path.relative_to(bundle).as_posix()
        for path in members
        if path.name != BUNDLE_NAME
    }
    require(actual == set(manifest["files"]), "bundle inventory differs from manifest")
    for name, entry in manifest["files"].items():
        require(
            isinstance(name, str) and isinstance(entry, dict),
            "invalid bundle file entry",
        )
        require(
            not name.startswith("/")
            and ".." not in Path(name).parts
            and "\\" not in name,
            "unsafe bundle file path",
        )
        path = bundle / name
        require(path.is_file(), f"missing bundle member: {name}")
        require(path.stat().st_size == entry["size"], f"bundle size mismatch: {name}")
        require(
            re.fullmatch(r"[0-9a-f]{64}", str(entry.get("sha256", ""))),
            f"invalid digest: {name}",
        )
        require(sha256(path) == entry["sha256"], f"bundle digest mismatch: {name}")
    return manifest


class PyPIClient:
    def list_files(self, version: str) -> list[dict[str, Any]]:
        return pypi_files(version)

    def list_project_files(
        self, distribution: str, version: str
    ) -> list[dict[str, Any]]:
        return pypi_project_files(distribution, version)

    def upload(self, version: str, paths: Iterable[Path]) -> None:
        upload_pypi(version, list(paths))


class GitHubClient:
    def state(self, version: str) -> dict[str, Any]:
        return github_state(version)

    def ensure_release(
        self, version: str, source_sha: str, body: str
    ) -> dict[str, Any]:
        return create_github_release(version, source_sha, body)

    def upload_asset(
        self, release_id: int, name: str, path: Path, digest: str, size: int
    ) -> None:
        upload_github_asset(release_id, name, path)

    def ensure_tag(self, version: str, source_sha: str) -> str:
        return create_github_tag(version, source_sha)

    def publish_release(self, release_id: int) -> dict[str, Any]:
        return publish_github_release(release_id)


def pypi_files(version: str) -> list[dict[str, Any]]:
    return pypi_project_files("actions-runtime", version)


def pypi_project_files(distribution: str, version: str) -> list[dict[str, Any]]:
    url = f"https://pypi.org/pypi/{distribution}/{version}/json"
    try:
        with urllib.request.urlopen(url, timeout=30) as response:
            payload = json.load(response)
    except urllib.error.HTTPError as error:
        if error.code == 404:
            return []
        raise ReleaseError(f"PyPI lookup failed: HTTP {error.code}") from error
    except Exception as error:
        raise ReleaseError("PyPI lookup failed") from error
    urls = payload.get("urls")
    require(isinstance(urls, list), "PyPI file inventory is malformed")
    return urls


def verify_companion_versions(
    manifest: Mapping[str, Any],
    *,
    pypi_client: PyPIClient | None = None,
) -> None:
    fetch = (
        getattr(pypi_client, "list_project_files", None)
        if pypi_client is not None
        else pypi_project_files
    )
    if fetch is None:
        return
    for distribution, version in sorted(manifest["companions"].items()):
        files = fetch(distribution, version)
        has_wheel = any(
            isinstance(item, Mapping)
            and isinstance(item.get("filename"), str)
            and item["filename"].endswith(".whl")
            and not item.get("yanked", False)
            and item.get("packagetype", "bdist_wheel") == "bdist_wheel"
            for item in files
        )
        require(
            has_wheel,
            f"required companion is unavailable from PyPI: {distribution}=={version}",
        )


def preflight(plan: Mapping[str, Any]) -> None:
    if not plan["publication"]["enabled"]:
        return
    environment = github_api(f"repos/{REPOSITORY}/environments/pypi")
    require(
        any(
            reviewer["type"] == "User" and reviewer["reviewer"]["login"] == "joshyorko"
            for rule in environment["protection_rules"]
            if rule["type"] == "required_reviewers"
            for reviewer in rule["reviewers"]
        ),
        "configure joshyorko as a required reviewer on the pypi environment before dispatch",
    )
    verify_companion_versions({"companions": plan["companion_versions"]})
    version = plan["runtime_version"]
    state = github_state(version)
    require(
        state["release"] is None
        and state["tag_ref"] is None
        and not pypi_files(version),
        "version already has publication state; resume its original release run",
    )


def require_owner_approval() -> None:
    run_id = os.environ.get("GITHUB_RUN_ID", "")
    require(run_id.isdecimal(), "missing GitHub run for publication approval")
    reviews = github_api(f"repos/{REPOSITORY}/actions/runs/{run_id}/approvals")
    require(
        isinstance(reviews, list)
        and any(
            review["state"] == "approved"
            and review["user"]["login"] == "joshyorko"
            and any(env["name"] == "pypi" for env in review["environments"])
            for review in reviews
        ),
        "missing owner approval for this run's pypi deployment",
    )


def github_api(
    endpoint: str,
    *,
    method: str = "GET",
    data: dict[str, Any] | None = None,
    missing: bool = False,
) -> Any:
    command = ["gh", "api", "--method", method, endpoint]
    if data is not None:
        command.extend(["--input", "-"])
    result = subprocess.run(
        command,
        input=json.dumps(data).encode("utf-8") if data is not None else None,
        capture_output=True,
    )
    if missing and result.returncode != 0:
        if b"HTTP 404" in result.stderr:
            return None
        raise ReleaseError(f"GitHub API GET failed: {endpoint}")
    require(result.returncode == 0, f"GitHub API {method} failed: {endpoint}")
    return json.loads(result.stdout.decode("utf-8")) if result.stdout else {}


def github_state(version: str) -> dict[str, Any]:
    tag = f"actions-runtime-{version}"
    matches = []
    page = 1
    while True:
        releases = github_api(f"repos/{REPOSITORY}/releases?per_page=100&page={page}")
        require(isinstance(releases, list), "GitHub release inventory is malformed")
        matches.extend(
            release for release in releases if release.get("tag_name") == tag
        )
        if len(releases) < 100:
            break
        page += 1
    require(len(matches) <= 1, "duplicate GitHub release records")
    release = matches[0] if matches else None
    ref = github_api(f"repos/{REPOSITORY}/git/ref/tags/{tag}", missing=True)
    tag_sha = None
    if ref:
        target = ref.get("object")
        for _ in range(5):
            if not isinstance(target, dict):
                break
            if target.get("type") == "commit":
                tag_sha = target.get("sha")
                break
            require(target.get("type") == "tag", "tag does not resolve to a commit")
            tag_object = github_api(f"repos/{REPOSITORY}/git/tags/{target['sha']}")
            target = tag_object.get("object") if isinstance(tag_object, dict) else None
            require(isinstance(target, dict), "tag object is malformed")
        require(tag_sha is not None, "tag does not resolve to a commit")
    return {"release": release, "tag_sha": tag_sha, "tag_ref": ref}


def create_github_release(version: str, source_sha: str, body: str) -> dict[str, Any]:
    tag = f"actions-runtime-{version}"
    return github_api(
        f"repos/{REPOSITORY}/releases",
        method="POST",
        data={
            "tag_name": tag,
            "target_commitish": source_sha,
            "name": f"Actions Runtime {version}",
            "body": body,
            "draft": True,
            "prerelease": False,
        },
    )


def upload_github_asset(release_id: int, name: str, path: Path) -> None:
    from urllib.parse import quote

    endpoint = f"https://uploads.github.com/repos/{REPOSITORY}/releases/{release_id}/assets?name={quote(name)}"
    token = os.environ.get("GITHUB_TOKEN")
    require(bool(token), "GITHUB_TOKEN is required for native publication")
    request = urllib.request.Request(
        endpoint,
        data=path.read_bytes(),
        method="POST",
        headers={
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github+json",
            "Content-Type": "application/octet-stream",
            "X-GitHub-Api-Version": "2022-11-28",
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=120):
            return
    except Exception as error:
        raise ReleaseError(f"GitHub native asset upload failed: {name}") from error


def create_github_tag(version: str, source_sha: str) -> str:
    tag = f"actions-runtime-{version}"
    state = github_state(version)
    if state["tag_sha"] == source_sha:
        return source_sha
    require(state["tag_sha"] is None, "existing tag targets another source")
    github_api(
        f"repos/{REPOSITORY}/git/refs",
        method="POST",
        data={"ref": f"refs/tags/{tag}", "sha": source_sha},
        missing=False,
    )
    state = github_state(version)
    require(state["tag_sha"] == source_sha, "created tag targets the wrong source")
    return source_sha


def publish_github_release(release_id: int) -> dict[str, Any]:
    return github_api(
        f"repos/{REPOSITORY}/releases/{release_id}",
        method="PATCH",
        data={"draft": False, "make_latest": "true"},
    )


def upload_pypi(version: str, paths: list[Path]) -> None:
    token = os.environ.get("PYPI_TOKEN_ACTIONS_RUNTIME") or os.environ.get("PYPI")
    require(
        bool(token), "PYPI_TOKEN_ACTIONS_RUNTIME is required before PyPI publication"
    )
    env = os.environ.copy()
    env.update(
        {
            "TWINE_USERNAME": "__token__",
            "TWINE_PASSWORD": token,
        }
    )
    command = ["twine", "upload", "--non-interactive"] + [
        str(path) for path in sorted(paths)
    ]
    result = subprocess.run(command, env=env, capture_output=True)
    require(result.returncode == 0, "PyPI upload failed")


def client_list_files(client: PyPIClient | None, version: str) -> list[dict[str, Any]]:
    if client is not None:
        if hasattr(client, "list_files"):
            return client.list_files(version)
        if hasattr(client, "files"):
            value = client.files
            if callable(value):
                result = value(version)
                return result
            if isinstance(value, list):
                return value
    return pypi_files(version)


def client_github_state(client: GitHubClient | None, version: str) -> dict[str, Any]:
    if client is not None:
        if hasattr(client, "state"):
            return client.state(version)
        if hasattr(client, "get_state"):
            return client.get_state(version)
    return github_state(version)


def reconcile_pypi(
    manifest: Mapping[str, Any], existing: Iterable[Mapping[str, Any]]
) -> list[tuple[str, Path]]:
    expected: dict[str, dict[str, Any]] = {}
    for name, entry in manifest["files"].items():
        if name.startswith("pypi/"):
            expected[Path(name).name] = entry
    seen: set[str] = set()
    for item in existing:
        name = item.get("filename")
        require(isinstance(name, str), "PyPI inventory contains an invalid filename")
        require(
            name in expected and name not in seen,
            f"unexpected or duplicate PyPI distribution: {name}",
        )
        seen.add(name)
        digests = item.get("digests")
        digest = (
            digests.get("sha256") if isinstance(digests, dict) else item.get("sha256")
        )
        require(
            digest == expected[name]["sha256"]
            and item.get("size") == expected[name]["size"],
            f"existing PyPI bytes differ: {name}",
        )
    missing = sorted(set(expected) - seen)
    bundle = manifest["_bundle_path"]
    return [(name, bundle / "pypi" / name) for name in missing]


def reconcile_github(
    manifest: Mapping[str, Any],
    state: Mapping[str, Any],
) -> tuple[dict[str, Any] | None, list[tuple[str, Path]], str | None]:
    source_sha = manifest["source_sha"]
    tag = manifest["tag"]
    expected: dict[str, dict[str, Any]] = {}
    for name, entry in manifest["files"].items():
        if name.startswith("native/"):
            expected[Path(name).name] = entry

    release = state.get("release")
    tag_sha = state.get("tag_sha")
    if tag_sha is not None:
        require(tag_sha == source_sha, "existing tag targets another source")

    if release is None:
        require(tag_sha is None, "tag exists without an owned release")
        return (
            None,
            [
                (name, manifest["_bundle_path"] / "native" / name)
                for name in sorted(expected)
            ],
            tag_sha,
        )
    require(
        release.get("tag_name") == tag
        and release.get("target_commitish") == source_sha,
        "release identity mismatch",
    )
    require(
        release.get("body") == manifest["approval_summary"]["body"],
        "release is not owned by this bundle",
    )
    seen: set[str] = set()
    for asset in release.get("assets", []):
        name = asset.get("name")
        require(
            isinstance(name, str) and name in expected and name not in seen,
            f"unexpected or duplicate GitHub asset: {name}",
        )
        seen.add(name)
        require(
            asset.get("state") == "uploaded"
            and asset.get("digest") == "sha256:" + expected[name]["sha256"]
            and asset.get("size") == expected[name]["size"],
            f"existing GitHub asset differs: {name}",
        )
    missing = sorted(set(expected) - seen)
    if release.get("draft") is False:
        require(not missing, "published GitHub release is partial")
        require(
            tag_sha == source_sha, "published GitHub release lacks its immutable tag"
        )
    return (
        release,
        [(name, manifest["_bundle_path"] / "native" / name) for name in missing],
        tag_sha,
    )


def verify_bundle(
    bundle: Path,
    *,
    pypi_client: PyPIClient | None = None,
    github_client: GitHubClient | None = None,
    expect_unpublished: bool = False,
    qualification_only: bool = False,
) -> dict[str, Any]:
    bundle = bundle.resolve()
    manifest = load_bundle(bundle)
    manifest = dict(manifest)
    manifest["_bundle_path"] = bundle
    publication = manifest["publication"]
    if qualification_only:
        require(
            publication["enabled"] is False,
            "qualification-only mode is reserved for the legacy release line",
        )
        return manifest
    require(
        publication["enabled"] is True,
        "legacy release line is qualification-only and cannot publish",
    )
    verify_companion_versions(manifest, pypi_client=pypi_client)
    existing_pypi = client_list_files(pypi_client, manifest["runtime_version"])
    require(isinstance(existing_pypi, list), "PyPI inventory is malformed")

    state = client_github_state(github_client, manifest["runtime_version"])
    require(isinstance(state, dict), "GitHub publication state is malformed")
    release = state.get("release")
    tag_sha = state.get("tag_sha")

    expected_pypi = {
        Path(name).name: entry
        for name, entry in manifest["files"].items()
        if name.startswith("pypi/")
    }
    seen_pypi: set[str] = set()
    for item in existing_pypi:
        name = item.get("filename")
        require(isinstance(name, str), "PyPI inventory contains an invalid filename")
        require(
            name in expected_pypi and name not in seen_pypi,
            f"unexpected or duplicate PyPI distribution: {name}",
        )
        seen_pypi.add(name)
        digests = item.get("digests")
        digest = (
            digests.get("sha256") if isinstance(digests, dict) else item.get("sha256")
        )
        require(
            digest == expected_pypi[name]["sha256"]
            and item.get("size") == expected_pypi[name]["size"],
            f"existing PyPI bytes differ: {name}",
        )
    if expect_unpublished:
        require(not existing_pypi, "PyPI version is already published")
        require(
            release is None and tag_sha is None,
            "GitHub version already has publication state",
        )

    reconcile_github(manifest, state)
    if release is not None:
        require(
            release.get("draft") is True or set(seen_pypi) == set(expected_pypi),
            "published release is incomplete or PyPI is incomplete",
        )
    return manifest


def publish_bundle(
    bundle: Path,
    *,
    pypi_client: PyPIClient | None = None,
    github_client: GitHubClient | None = None,
) -> dict[str, Any]:
    bundle = bundle.resolve()
    manifest = verify_bundle(
        bundle,
        pypi_client=pypi_client,
        github_client=github_client,
        expect_unpublished=False,
    )
    require(
        manifest["publication"]["enabled"] is True,
        "legacy release line is qualification-only and cannot publish",
    )
    existing_pypi = client_list_files(pypi_client, manifest["runtime_version"])
    state = client_github_state(github_client, manifest["runtime_version"])
    pypi_missing = reconcile_pypi(manifest, existing_pypi)
    release, native_missing, tag_sha = reconcile_github(manifest, state)
    if release is not None and release.get("draft") is False:
        require(not pypi_missing, "published PyPI inventory is incomplete")
        return manifest

    if state.get("release") is None and state.get("tag_sha") is None:
        require(
            not existing_pypi,
            "partial publication rejected: PyPI exists before release state",
        )
    if tag_sha is not None and release is not None:
        require(tag_sha == manifest["source_sha"], "existing tag/source mismatch")

    github = github_client or GitHubClient()
    if release is None:
        ensure_release = getattr(github, "ensure_release", None)
        if ensure_release is None:
            ensure_release = getattr(github, "create_release")
        release = ensure_release(
            manifest["runtime_version"],
            manifest["source_sha"],
            manifest["approval_summary"]["body"],
        )
        release, native_missing, tag_sha = reconcile_github(
            manifest, {"release": release, "tag_sha": tag_sha}
        )

    pypi = pypi_client or PyPIClient()
    if pypi_missing:
        upload = getattr(pypi, "upload", None)
        if upload is None:
            upload = getattr(pypi, "upload_missing")
        upload(manifest["runtime_version"], [path for _, path in pypi_missing])

    for name, path in native_missing:
        upload_asset = getattr(github, "upload_asset", None)
        if upload_asset is None:
            upload_asset = getattr(github, "upload_release_asset")
        entry = next(
            entry
            for key, entry in manifest["files"].items()
            if key.startswith("native/") and Path(key).name == name
        )
        upload_asset(
            release["id"], name, path, "sha256:" + entry["sha256"], entry["size"]
        )

    version = manifest["runtime_version"]
    require(
        not reconcile_pypi(manifest, client_list_files(pypi_client, version)),
        "PyPI inventory is incomplete after upload",
    )
    draft, missing, tag_sha = reconcile_github(
        manifest, client_github_state(github_client, version)
    )
    require(
        draft and draft["id"] == release["id"] and not missing,
        "native draft inventory is incomplete after upload",
    )
    if tag_sha is None:
        github.ensure_tag(version, manifest["source_sha"])
    publish_release = getattr(github, "publish_release", None)
    if publish_release is None:
        publish_release = getattr(github, "publish")
    publish_release(release["id"])

    final_state = client_github_state(github_client, manifest["runtime_version"])
    final_pypi = client_list_files(pypi_client, manifest["runtime_version"])
    require(
        not reconcile_pypi(manifest, final_pypi), "final PyPI inventory is incomplete"
    )
    reconcile_github(manifest, final_state)
    require(
        final_state.get("tag_sha") == manifest["source_sha"],
        "publication final tag verification failed",
    )
    require(
        final_state.get("release", {}).get("draft") is False,
        "publication final release verification failed",
    )
    return manifest


def confirm_bundle(
    bundle: Path,
    *,
    pypi_client: PyPIClient | None = None,
    github_client: GitHubClient | None = None,
) -> dict[str, Any]:
    bundle = bundle.resolve()
    manifest = verify_bundle(
        bundle,
        pypi_client=pypi_client,
        github_client=github_client,
        expect_unpublished=False,
    )
    require(
        manifest["publication"]["enabled"] is True,
        "legacy release line is qualification-only and cannot publish",
    )
    existing_pypi = client_list_files(pypi_client, manifest["runtime_version"])
    require(
        not reconcile_pypi(manifest, existing_pypi),
        "confirmed PyPI inventory is incomplete",
    )
    state = client_github_state(github_client, manifest["runtime_version"])
    release, missing, tag_sha = reconcile_github(manifest, state)
    require(
        release is not None and release.get("draft") is False,
        "GitHub release is not published",
    )
    require(not missing, "GitHub release assets are incomplete")
    require(
        tag_sha == manifest["source_sha"], "confirmed tag/source provenance mismatch"
    )
    return manifest


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    subcommands = parser.add_subparsers(dest="command", required=True)

    resolve = subcommands.add_parser("resolve")
    resolve.add_argument("--root", type=Path, default=Path.cwd())
    resolve.add_argument("--output", type=Path, required=True)
    resolve.add_argument("--preflight", action="store_true")

    assemble = subcommands.add_parser("assemble")
    assemble.add_argument("--plan", type=Path, required=True)
    assemble.add_argument("--artifacts", type=Path, required=True)
    assemble.add_argument("--output", type=Path, required=True)
    assemble.add_argument("--require-attempt-names", action="store_true")
    assemble.add_argument("--retained-bundle", type=Path)

    verify = subcommands.add_parser("verify")
    verify.add_argument("--bundle", type=Path, required=True)
    verify.add_argument("--expect-unpublished", action="store_true")
    verify.add_argument("--qualification-only", action="store_true")

    subcommands.add_parser("publish").add_argument("--bundle", type=Path, required=True)
    subcommands.add_parser("confirm").add_argument("--bundle", type=Path, required=True)

    args = parser.parse_args()
    if args.command == "resolve":
        path = resolve_plan(args.root, args.output)
        if args.preflight:
            preflight(load_plan(path))
        print(path)
    elif args.command == "assemble":
        path = assemble_bundle(
            args.plan,
            args.artifacts,
            args.output,
            require_attempt_names=args.require_attempt_names,
            retained_bundle=args.retained_bundle,
        )
        print(path)
    elif args.command == "verify":
        manifest = verify_bundle(
            args.bundle,
            expect_unpublished=args.expect_unpublished,
            qualification_only=args.qualification_only,
        )
        print(
            json.dumps(
                {
                    "verified": True,
                    "source_sha": manifest["source_sha"],
                    "runtime_version": manifest["runtime_version"],
                    "expect_unpublished": args.expect_unpublished,
                },
                sort_keys=True,
            )
        )
    elif args.command == "publish":
        require_owner_approval()
        manifest = publish_bundle(args.bundle)
        print(
            json.dumps(
                {
                    "published": True,
                    "source_sha": manifest["source_sha"],
                    "runtime_version": manifest["runtime_version"],
                },
                sort_keys=True,
            )
        )
    elif args.command == "confirm":
        manifest = confirm_bundle(args.bundle)
        print(
            json.dumps(
                {
                    "confirmed": True,
                    "source_sha": manifest["source_sha"],
                    "runtime_version": manifest["runtime_version"],
                    "tag": manifest["tag"],
                },
                sort_keys=True,
            )
        )
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except ReleaseError as error:
        print(f"runtime-release: {error}", file=sys.stderr)
        raise SystemExit(2)
