"""Prepare immutable Runtime bundles and reconcile owner-requested publication.

No write to GitHub or PyPI occurs without the explicit ``publish`` subcommand.
The producer run SHA and checkout SHA remain distinct from the release SHA;
complete Git tree equality binds a normal merge to its reviewed PR artifacts.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from pathlib import Path

from publish_verified_runtime import verify_artifacts, write_manifest

REPOSITORY = "joshyorko/actions"
MANIFEST = "release-bundle.json"
PREPARE_WORKFLOW = ".github/workflows/runtime-release-prepare.yml"
BACKUP_WORKFLOW = ".github/workflows/runtime-release-backup.yml"
BACKUP_BRANCH = "backup/runtime-release-bundles"
RECOVERY_REGISTRY = "action_server/release-bundle-backups.json"
REQUIRED = {
    "actions_runtime_tests.yml": 3,
    "actions_runtime_pypi_release.yml": 6,
    "frontend-build-unauthenticated.yml": 4,
    "developer_toolkit.yml": 10,
    "actions_core_tests.yml": 4,
    "http_helper_tests.yml": 3,
    "coverage-gate.yml": 1,
    "ai-audit.yml": 1,
}
# Exact job counts after macOS scheduling is paused on the qualification tree.
MACOS_PAUSED_COUNTS = {
    "actions_runtime_tests.yml": 2,
    "actions_runtime_pypi_release.yml": 5,
    "frontend-build-unauthenticated.yml": 3,
    "developer_toolkit.yml": 8,
    "actions_core_tests.yml": 3,
    "http_helper_tests.yml": 2,
}
PLATFORMS = {
    "ubuntu-22.04": ("Linux", "linux64", "action-server"),
    "ubuntu-24.04-arm": ("Linux", "linuxarm64", "action-server"),
    "macos-26": ("Darwin", "macos-arm64", "action-server"),
    "windows-2022": ("Windows", "windows64.exe", "action-server.exe"),
}


class ReleaseError(ValueError):
    """A release invariant failed; retain existing state for a reviewed retry."""


class BackupUnavailable(ReleaseError):
    """A reviewed copy is absent or expired; another copy may reseed it."""


def require(condition, message):
    if not condition:
        raise ReleaseError(message)


def validate_version(version):
    require(
        re.fullmatch(
            r"(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)", version
        ),
        "expected stable X.Y.Z version",
    )


def sha256(path):
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def save(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2, sort_keys=True) + "\n", encoding="utf-8")


def git(root, *args):
    return subprocess.run(
        ["git", "-C", str(root), *args], check=True, capture_output=True, text=True
    ).stdout.strip()


def api(endpoint, *, method="GET", data=None, missing=False):
    command = ["gh", "api", "--method", method, endpoint]
    if data is not None:
        command += ["--input", "-"]
    result = subprocess.run(
        command,
        input=json.dumps(data) if data is not None else None,
        capture_output=True,
        text=True,
    )
    if missing and result.returncode and "HTTP 404" in result.stderr:
        return None
    require(result.returncode == 0, f"GitHub API {method} failed: {endpoint}")
    return json.loads(result.stdout)


def pages(endpoint, key):
    result = []
    for page in range(1, 101):
        separator = "&" if "?" in endpoint else "?"
        payload = api(f"{endpoint}{separator}per_page=100&page={page}")
        items = payload[key] if key else payload
        result.extend(items)
        if len(items) < 100:
            return result
    raise ReleaseError("GitHub pagination exceeded bound")


def release_platforms(platform_profile="all", version="1.1.2"):
    require(
        platform_profile in {"all", "linux-windows"}, "unknown Runtime platform profile"
    )
    return {
        runner: value
        for runner, value in PLATFORMS.items()
        if (platform_profile == "all" or value[0] != "Darwin")
        and (
            tuple(map(int, version.split("."))) >= (1, 1, 2)
            or runner != "ubuntu-24.04-arm"
        )
    }


def require_profile_owner(platform_profile):
    release_platforms(platform_profile)
    if platform_profile == "linux-windows":
        require(
            os.environ.get("GITHUB_ACTOR") == "joshyorko"
            and os.environ.get("GITHUB_TRIGGERING_ACTOR") == "joshyorko",
            "Only joshyorko may select the Linux/Windows release scope",
        )


def excluded_allocation_job(path, job):
    """Admit only a known Mac job that never acquired a runner or ran a step."""
    patterns = {
        "actions_runtime_tests.yml": r"build \(macos-py3\.12-devmode\)",
        "actions_runtime_pypi_release.yml": r"build-wheels \(macos-26\)",
        "frontend-build-unauthenticated.yml": r"Build Action Server binary without credentials \(macos-26\)",
        "developer_toolkit.yml": r"toolkit \((?:primary, 18\.19\.8|legacy, 18\.19\.3), macos-26, rcc-macosarm64, [0-9a-f]+\.\.\.",
    }
    pattern = patterns.get(path.rsplit("/", 1)[-1])
    return bool(
        pattern
        and re.fullmatch(pattern, job.get("name", ""))
        and job.get("labels") == ["macos-26"]
        and job.get("status") == "completed"
        and job.get("conclusion") == "cancelled"
        and isinstance(job.get("runner_id"), int)
        and not isinstance(job["runner_id"], bool)
        and job["runner_id"] == 0
        and job.get("steps") == []
    )


def validate_run(run, jobs, *, sha, path, count, platform_profile="all"):
    release_platforms(platform_profile)
    require(run.get("head_sha") == sha, "qualification source SHA mismatch")
    require(run.get("path") == path, "qualification workflow path mismatch")
    require(
        run.get("repository", {}).get("full_name") == REPOSITORY,
        "qualification repository mismatch",
    )
    require(
        run.get("head_repository", {}).get("full_name") == REPOSITORY,
        "fork qualification is not admitted",
    )
    require(
        run.get("event") in {"pull_request", "push"}, "unexpected qualification event"
    )
    if platform_profile == "all":
        require(
            run.get("status") == "completed" and run.get("conclusion") == "success",
            "latest exact-head qualification is not successful",
        )
        require(
            len(jobs) == count
            and all(job.get("conclusion") == "success" for job in jobs),
            "required qualification jobs missing, skipped, or failed",
        )
        return
    filename = path.rsplit("/", 1)[-1]
    if MACOS_PAUSED_COUNTS.get(filename) == len(jobs) and len(jobs) < count:
        require(run.get("status") == "completed" and run.get("conclusion") == "success",
                "macOS-paused qualification must succeed")
        require(len({job["name"] for job in jobs}) == len(jobs),
                "duplicate qualification job")
        for job in jobs:
            require(
                "macos" not in job["name"].lower()
                and not any("macos" in label.lower() for label in job.get("labels", [])),
                "macOS job unexpectedly scheduled during pause",
            )
            if filename == "actions_runtime_pypi_release.yml" and job["name"] == "publish":
                require(job.get("status") == "completed"
                        and job.get("conclusion") == "skipped"
                        and "runner_id" in job and job["runner_id"] is None
                        and job.get("steps") == [],
                        "legacy all-platform publisher must remain disabled")
                continue
            require(job.get("status") == "completed" and job.get("conclusion") == "success",
                    "required Linux/Windows qualification did not pass")
        return
    require(len(jobs) == count, "required qualification jobs missing or unexpected")
    require(len({job["name"] for job in jobs}) == count, "duplicate qualification job")
    exceptions = []
    for job in jobs:
        if job.get("conclusion") == "success":
            continue
        if excluded_allocation_job(path, job):
            exceptions.append(job)
            continue
        # This aggregate validates all nine distributions, so cannot execute
        # without the omitted Mac producer. Preparation verifies the seven exact
        # included distributions independently from their original producer ZIPs.
        if (
            path.endswith("/actions_runtime_pypi_release.yml")
            and job.get("name") == "publish"
            and job.get("status") == "completed"
            and job.get("conclusion") == "skipped"
            and "runner_id" in job
            and job["runner_id"] is None
            and job.get("steps") == []
            and any(excluded_allocation_job(path, item) for item in jobs)
        ):
            exceptions.append(job)
            continue
        raise ReleaseError(
            "required qualification job failed, ran then cancelled, or is not an approved allocation exclusion"
        )
    require(
        run.get("status") == "completed"
        and (
            run.get("conclusion") == "success"
            or (bool(exceptions) and run.get("conclusion") in {"failure", "cancelled"})
        ),
        "latest exact-head qualification has unexplained state",
    )


def check_source(root, source, qualification, version):
    import tomllib

    validate_version(version)
    for value in (source, qualification):
        require(
            re.fullmatch(r"[0-9a-f]{40}", value), "source must be a full lowercase SHA"
        )
        git(root, "fetch", "--no-tags", "origin", value)
        git(root, "merge-base", "--is-ancestor", value, "origin/community")
    tree = git(root, "rev-parse", f"{source}^{{tree}}")
    require(
        tree == git(root, "rev-parse", f"{qualification}^{{tree}}"),
        "release and qualification complete trees differ",
    )
    require(
        git(root, "rev-parse", f"{source}:.github/workflows")
        == git(root, "rev-parse", "origin/community:.github/workflows"),
        "release workflow files differ from current community; GITHUB_TOKEN cannot create this source's release/tag without workflow-write authority",
    )
    project = tomllib.loads(git(root, "show", f"{source}:action_server/pyproject.toml"))
    require(
        project["tool"]["poetry"]["name"] == "actions-runtime",
        "wrong distribution identity",
    )
    require(project["tool"]["poetry"]["version"] == version, "package version mismatch")
    init = git(root, "show", f"{source}:action_server/src/actions/server/__init__.py")
    require(
        re.search(rf'^__version__ = "{re.escape(version)}"$', init, re.M),
        "Runtime version mismatch",
    )
    floor = git(
        root,
        "show",
        f"{source}:action_server/scripts/verify_published_runtime_floor.py",
    )
    require(
        re.search(rf'^RELEASE_RUNTIME = "{re.escape(version)}"$', floor, re.M),
        "prepared Runtime verifier version mismatch",
    )
    changelog = git(
        root, "show", f"{source}:action_server/docs/ACTIONS_RUNTIME_CHANGELOG.md"
    )
    require(
        f"## actions-runtime-{version}" in changelog.splitlines(),
        "exact Runtime changelog heading missing",
    )
    return tree


def controller(root, workflow):
    require(
        os.environ.get("GITHUB_REPOSITORY") == REPOSITORY, "wrong controller repository"
    )
    require(
        os.environ.get("GITHUB_REF") == "refs/heads/community",
        "dispatch the controller from community",
    )
    require(
        os.environ.get("GITHUB_WORKFLOW_REF")
        == f"{REPOSITORY}/{workflow}@refs/heads/community",
        "unexpected controller workflow",
    )
    git(
        root,
        "fetch",
        "--no-tags",
        "origin",
        "refs/heads/community:refs/remotes/origin/community",
    )
    head = git(root, "rev-parse", "HEAD")
    require(
        head
        == os.environ.get("GITHUB_WORKFLOW_SHA")
        == git(root, "rev-parse", "origin/community"),
        "controller is not current merged community",
    )
    return head


def safe_name(name):
    require(
        isinstance(name, str) and name and "\\" not in name and ":" not in name,
        "unsafe bundle path",
    )
    require(
        not name.startswith("/")
        and all(part not in {"", ".", ".."} for part in name.split("/")),
        "unsafe bundle path",
    )
    require(
        len(name) <= 240 and len(name.split("/")) <= 8, "bundle path bound exceeded"
    )


def extract_zip(archive, destination):
    with zipfile.ZipFile(archive) as source:
        entries = source.infolist()
        require(
            len(entries) <= 2000
            and sum(item.file_size for item in entries) <= 2 * 1024**3,
            "artifact archive bounds exceeded",
        )
        seen = set()
        for item in entries:
            name = item.filename.rstrip("/")
            safe_name(name)
            require(name not in seen, "duplicate archive path")
            seen.add(name)
            mode = item.external_attr >> 16
            require(
                not stat.S_ISLNK(mode)
                and (stat.S_IFMT(mode) in {0, stat.S_IFREG, stat.S_IFDIR}),
                "nonregular archive member",
            )
        require(not destination.exists(), "artifact destination already exists")
        destination.mkdir(parents=True)
        source.extractall(destination)


def download(run, artifact_name, destination, *, retain_archive=False):
    artifacts = pages(
        f"repos/{REPOSITORY}/actions/runs/{run['id']}/artifacts", "artifacts"
    )
    matches = [item for item in artifacts if item["name"] == artifact_name]
    require(
        len(matches) == 1 and not matches[0]["expired"],
        f"missing, duplicated, or expired artifact: {artifact_name}",
    )
    artifact = matches[0]
    require(
        0 < artifact["size_in_bytes"] <= 2 * 1024**3, "artifact size bound exceeded"
    )
    archive = destination.with_suffix(".zip")
    with archive.open("wb") as stream:
        result = subprocess.run(
            ["gh", "api", f"repos/{REPOSITORY}/actions/artifacts/{artifact['id']}/zip"],
            stdout=stream,
            stderr=subprocess.PIPE,
        )
    require(result.returncode == 0, "artifact download failed")
    require(
        archive.stat().st_size == artifact["size_in_bytes"],
        "GitHub artifact archive size mismatch",
    )
    require(
        artifact.get("digest") == "sha256:" + sha256(archive),
        "GitHub artifact archive digest mismatch",
    )
    extract_zip(archive, destination)
    if not retain_archive:
        archive.unlink()
    return {
        key: artifact[key]
        for key in ("id", "name", "digest", "size_in_bytes", "created_at", "expires_at")
    }


def verify_files(directory, manifest):
    actual = set()
    for path in directory.rglob("*"):
        require(not path.is_symlink(), "symlink in bundle")
        if path.is_dir():
            continue
        require(
            path.is_file() and path.stat().st_nlink == 1,
            "nonregular or hardlinked bundle member",
        )
        name = path.relative_to(directory).as_posix()
        if name == MANIFEST:
            continue
        safe_name(name)
        actual.add(name)
    require(actual == set(manifest["files"]), "bundle inventory differs from manifest")
    for name, entry in manifest["files"].items():
        safe_name(name)
        path = directory / name
        require(
            path.stat().st_size == entry["size"] and sha256(path) == entry["sha256"],
            f"bundle digest mismatch: {name}",
        )


def release_body(manifest, digest):
    profile = manifest.get("platform_profile", "all")
    release_platforms(profile)
    architecture_scope = (
        "Linux x86-64/ARM64; Windows x86-64"
        if tuple(map(int, manifest["version"].split("."))) >= (1, 1, 2)
        else "x86-64"
    )
    scope = (
        f"Platform scope: Linux/Windows only ({architecture_scope}). macOS artifacts are absent "
        "until a later release. Unallocated macOS jobs are UNVERIFIED, NOT PASSED; "
        "their original statuses are retained in the preparation evidence.\n\n"
        if profile == "linux-windows"
        else ""
    )
    return (
        f"Actions Runtime {manifest['version']}\n\n"
        f"{scope}"
        f"{manifest.get('release_notes', '')}\n\n"
        f"Immutable source: {manifest['source_sha']}\n"
        f"Preparation run: {manifest['preparation_run_id']}\n"
        f"Reviewed release-bundle.json SHA-256: {digest}\n\n"
        "This release publishes the reviewed preparation bundle directly. "
        "Reruns may add only missing assets with the same manifest; existing bytes are never replaced."
    )


def reconcile_pypi(manifest, existing, *, owned):
    expected = {
        Path(name).name: entry
        for name, entry in manifest["files"].items()
        if name.startswith("pypi/") and not name.endswith(".sha256")
    }
    seen = set()
    require(
        not existing or owned,
        "PyPI version already exists without this preparation's owned release",
    )
    for item in existing:
        name = item["filename"]
        require(
            name in expected and name not in seen,
            "unexpected or duplicate PyPI distribution",
        )
        seen.add(name)
        require(
            item.get("digests", {}).get("sha256") == expected[name]["sha256"]
            and item.get("size") == expected[name]["size"],
            "existing PyPI bytes differ; never replace or skip blindly",
        )
    return sorted(set(expected) - seen)


def reconcile_release(manifest, digest, release, tag_sha):
    expected = {
        Path(name).name: entry
        for name, entry in manifest["files"].items()
        if name.startswith("native/")
    }
    require(
        tag_sha is None or tag_sha == manifest["source_sha"],
        "existing tag targets another source",
    )
    if release is None:
        require(tag_sha is None, "tag exists without an owned resumable release")
        return sorted(expected)
    require(
        release.get("tag_name") == f"actions-runtime-{manifest['version']}"
        and release.get("target_commitish") == manifest["source_sha"],
        "release identity mismatch",
    )
    require(
        release.get("body") == release_body(manifest, digest)
        and release.get("prerelease") is False,
        "release is not owned by this preparation",
    )
    seen = set()
    for asset in release.get("assets", []):
        name = asset["name"]
        require(
            name in expected and name not in seen,
            "unexpected or duplicate native asset",
        )
        seen.add(name)
        require(
            asset.get("state") == "uploaded"
            and asset.get("digest") == "sha256:" + expected[name]["sha256"]
            and asset.get("size") == expected[name]["size"],
            "existing native asset differs; never overwrite",
        )
    missing = sorted(set(expected) - seen)
    require(
        release.get("draft") is True
        or (not missing and tag_sha == manifest["source_sha"]),
        "published release is incomplete or lacks its immutable tag",
    )
    return missing


def pypi_files(version):
    try:
        with urllib.request.urlopen(
            f"https://pypi.org/pypi/actions-runtime/{version}/json", timeout=30
        ) as response:
            return json.load(response)["urls"]
    except urllib.error.HTTPError as error:
        if error.code == 404:
            return []
        raise


def release_state(version):
    tag = f"actions-runtime-{version}"
    releases = pages(f"repos/{REPOSITORY}/releases", None)
    matches = [item for item in releases if item["tag_name"] == tag]
    require(len(matches) <= 1, "duplicate release tag records")
    ref = api(f"repos/{REPOSITORY}/git/ref/tags/{tag}", missing=True)
    target = ref["object"] if ref else None
    for _ in range(5):
        if target is None or target["type"] == "commit":
            return matches[0] if matches else None, target["sha"] if target else None
        require(target["type"] == "tag", "tag does not resolve to commit")
        target = api(f"repos/{REPOSITORY}/git/tags/{target['sha']}")["object"]
    raise ReleaseError("tag nesting exceeded bound")


def prepare(args):
    root = args.root.resolve()
    profile = getattr(args, "platform_profile", "all")
    require_profile_owner(profile)
    control = controller(root, PREPARE_WORKFLOW)
    require(
        os.environ.get("GITHUB_RUN_ATTEMPT") == "1",
        "never rerun preparation; start a new preparation or resume publication from its original bundle",
    )
    tree = check_source(root, args.source_sha, args.qualification_sha, args.version)
    require(not args.output.exists(), "preparation output already exists")
    release, tag = release_state(args.version)
    require(
        release is None and tag is None and not pypi_files(args.version),
        "version already has publication state; reuse its original preparation",
    )
    runs = {}
    for filename, count in REQUIRED.items():
        candidates = pages(
            f"repos/{REPOSITORY}/actions/workflows/{filename}/runs?head_sha={args.qualification_sha}",
            "workflow_runs",
        )
        require(candidates, f"no exact-head run: {filename}")
        run = max(candidates, key=lambda item: (item["id"], item["run_attempt"]))
        jobs = pages(
            f"repos/{REPOSITORY}/actions/runs/{run['id']}/attempts/{run['run_attempt']}/jobs",
            "jobs",
        )
        validate_run(
            run,
            jobs,
            sha=args.qualification_sha,
            path=f".github/workflows/{filename}",
            count=count,
            platform_profile=profile,
        )
        run["qualified_jobs"] = [
            {
                key: job[key]
                for key in (
                    "id",
                    "name",
                    "conclusion",
                    "html_url",
                    "status",
                    "labels",
                    "runner_id",
                    "steps",
                )
            }
            for job in jobs
        ]
        runs[filename] = run
    args.output.mkdir(parents=True)
    evidence = args.output / "evidence"
    evidence.mkdir()
    for filename, run in runs.items():
        save(
            evidence / (filename + ".json"),
            {
                key: run[key]
                for key in (
                    "id",
                    "run_attempt",
                    "head_sha",
                    "head_branch",
                    "event",
                    "path",
                    "workflow_id",
                    "conclusion",
                    "html_url",
                    "created_at",
                    "updated_at",
                    "qualified_jobs",
                )
            },
        )
    downloads = args.output.parent / (args.output.name + "-downloads")
    require(not downloads.exists(), "download directory already exists")
    downloads.mkdir()
    pypi_run = runs["actions_runtime_pypi_release.yml"]
    dist = args.output / "pypi"
    artifacts = []
    lanes = (
        ("sdist", "Linux", "Linux-ARM64", "macOS", "Windows")
        if profile == "all"
        else ("sdist", "Linux", "Linux-ARM64", "Windows")
    )
    if profile == "all":
        artifacts.append(download(pypi_run, "actions-runtime-dist", dist))
    else:
        dist.mkdir()
        for lane in lanes:
            target = downloads / f"dist-{lane}"
            name = "action-server-dist" if lane == "sdist" else f"{lane}-wheels"
            artifacts.append(download(pypi_run, name, target))
            for source in target.iterdir():
                require(
                    source.is_file() and not (dist / source.name).exists(),
                    "duplicate or nonregular distribution",
                )
                shutil.copy2(source, dist / source.name)
        write_manifest(dist, platform_profile=profile)
    names = verify_artifacts(dist, platform_profile=profile)
    require(
        all(
            name.startswith(f"actions_runtime-{args.version}-")
            or name == f"actions_runtime-{args.version}.tar.gz"
            for name in names
        ),
        "distribution version mismatch",
    )
    measured = {}
    for lane in lanes:
        target = downloads / lane
        artifacts.append(download(pypi_run, f"runtime-build-source-{lane}", target))
        proof = json.loads((target / "runtime-build-source.json").read_text())
        require(
            proof["run_id"] == str(pypi_run["id"])
            and proof["run_attempt"] == str(pypi_run["run_attempt"]),
            "package receipt producer mismatch",
        )
        require(
            proof["qualification_sha"] == args.qualification_sha
            and proof["tree"] == tree
            and proof["version"] == args.version,
            "package receipt source mismatch",
        )
        require(
            re.fullmatch(r"[0-9a-f]{40}", proof["source_sha"]),
            "package checkout SHA must be full hex",
        )
        git(root, "fetch", "--no-tags", "origin", proof["source_sha"])
        require(
            git(root, "rev-parse", proof["source_sha"] + "^{tree}") == tree,
            "package producer checkout tree mismatch",
        )
        for name, digest in proof["files"].items():
            require(
                name not in measured
                and name in names
                and sha256(dist / name) == digest,
                "package producer digest mismatch",
            )
            measured[name] = digest
        shutil.copy2(
            target / "runtime-build-source.json", evidence / f"package-{lane}.json"
        )
        if lane == "Linux-ARM64":
            from verify_linux_arm64_wheel import verify_evidence

            consumer = downloads / "arm64-wheel-consumer"
            artifacts.append(
                download(pypi_run, "runtime-arm64-wheel-acceptance", consumer)
            )
            selected = downloads / "arm64-selected-wheels"
            selected.mkdir()
            for name in proof["files"]:
                shutil.copy2(dist / name, selected / name)
            # Source is the producer's actual PR merge checkout, not PR head.
            verified = verify_evidence(
                selected,
                consumer,
                "18.20.0",
                "e76be5c1aeb6b060da698c08ac4dad1e42abec5eb5593eba6b535c7fabbd8406",
                proof["source_sha"],
            )
            require(
                verified == proof["files"],
                "ARM64 installed consumer bytes differ from producer",
            )
            shutil.copytree(consumer, evidence / "arm64-wheel-consumer")
    require(
        set(measured) == set(names),
        "producer receipts do not cover the exact profile distributions",
    )
    native = args.output / "native"
    native.mkdir()
    native_run = runs["frontend-build-unauthenticated.yml"]
    for runner, (platform, suffix, binary) in release_platforms(profile).items():
        acceptance = downloads / f"acceptance-{runner}"
        # Native manifests retain the actual PR merge checkout identity.
        listing = pages(
            f"repos/{REPOSITORY}/actions/runs/{native_run['id']}/artifacts", "artifacts"
        )
        candidates = [
            item["name"]
            for item in listing
            if item["name"].startswith(f"native-acceptance-{runner}-")
        ]
        require(len(candidates) == 1, "native acceptance receipt is ambiguous")
        artifacts.append(download(native_run, candidates[0], acceptance))
        manifest = json.loads(
            (acceptance / "native-artifact-manifest.json").read_text()
        )
        require(
            manifest["workflow_run_id"] == str(native_run["id"])
            and manifest["workflow_run_attempt"] == str(native_run["run_attempt"]),
            "native producer mismatch",
        )
        require(
            re.fullmatch(r"[0-9a-f]{40}", manifest["source_sha"]),
            "native checkout SHA must be full hex",
        )
        git(root, "fetch", "--no-tags", "origin", manifest["source_sha"])
        require(
            git(root, "rev-parse", manifest["source_sha"] + "^{tree}") == tree
            and manifest["platform"] == platform
            and manifest["architecture"].lower()
            in (
                {"arm64", "aarch64"}
                if runner in {"macos-26", "ubuntu-24.04-arm"}
                else {"amd64", "x86_64"}
            ),
            "native checkout tree/platform/architecture mismatch",
        )
        for receipt_name in ("native-acceptance.json", "native-history.json"):
            receipt = json.loads((acceptance / receipt_name).read_text())
            require(
                receipt["source_sha"] == manifest["source_sha"]
                and receipt["status"] == "PASS",
                "native acceptance/history failed",
            )
            require(
                len(receipt["cases"]) == 2
                and {case["kind"] for case in receipt["cases"]}
                == {"frozen", "go-wrapper"}
                and all(
                    case["status"] == "PASS"
                    and case["sha256"] == manifest["artifacts"][case["kind"]]["sha256"]
                    for case in receipt["cases"]
                ),
                "both frozen and Go-wrapper acceptance cases must match measured binaries",
            )
            if receipt_name == "native-acceptance.json":
                require(
                    receipt["expected_version"] == args.version,
                    "native version mismatch",
                )
            shutil.copy2(
                acceptance / receipt_name, evidence / f"{runner}-{receipt_name}"
            )
        shutil.copy2(
            acceptance / "native-artifact-manifest.json",
            evidence / f"{runner}-manifest.json",
        )
        executable = downloads / f"binary-{runner}"
        artifacts.append(
            download(native_run, f"action-server-unauthenticated-{runner}", executable)
        )
        require(
            [path.name for path in executable.iterdir()] == [binary],
            "native download inventory mismatch",
        )
        require(
            sha256(executable / binary)
            == manifest["artifacts"]["go-wrapper"]["sha256"],
            "native executable digest mismatch",
        )
        shutil.copy2(
            executable / binary, native / f"actions-runtime-{args.version}-{suffix}"
        )
    checksum = native / f"actions-runtime-{args.version}-sha256.txt"
    checksum.write_text(
        "".join(f"{sha256(path)}  {path.name}\n" for path in sorted(native.iterdir())),
        encoding="utf-8",
    )
    save(evidence / "github-artifacts.json", artifacts)
    result = {
        "schema_version": 1,
        "platform_profile": profile,
        "repository": REPOSITORY,
        "version": args.version,
        "source_sha": args.source_sha,
        "qualification_sha": args.qualification_sha,
        "tree": tree,
        "controller_sha": control,
        "preparation_run_id": int(os.environ["GITHUB_RUN_ID"]),
        "preparation_run_attempt": int(os.environ["GITHUB_RUN_ATTEMPT"]),
        "release_notes": git(
            root,
            "show",
            f"{args.source_sha}:action_server/docs/ACTIONS_RUNTIME_CHANGELOG.md",
        )
        .split(f"## actions-runtime-{args.version}\n", 1)[1]
        .split("\n## ", 1)[0]
        .strip(),
        "native_signing": "unsigned; all signing credentials required absent by preparation workflow",
        "files": {
            path.relative_to(args.output).as_posix(): {
                "sha256": sha256(path),
                "size": path.stat().st_size,
            }
            for path in sorted(args.output.rglob("*"))
            if path.is_file()
        },
    }
    save(args.output / MANIFEST, result)
    verify_files(args.output, result)
    print(
        f"Prepared {args.version} from {args.source_sha}; {MANIFEST} SHA-256: {sha256(args.output / MANIFEST)}"
    )


def recovery_record(root, digest, manifest, *, required=True):
    path = root / RECOVERY_REGISTRY
    if not path.exists() and not required:
        return None
    require(
        path.is_file()
        and not path.is_symlink()
        and path.stat().st_nlink == 1
        and path.stat().st_size <= 1024**2,
        "reviewed recovery registry missing or unsafe",
    )
    registry = json.loads(path.read_text(encoding="utf-8"))
    require(
        registry.get("schema_version") == 1
        and registry.get("repository") == REPOSITORY
        and isinstance(registry.get("bundles"), list)
        and len(registry["bundles"]) <= 100,
        "invalid recovery registry schema/repository",
    )
    matches = [
        entry for entry in registry["bundles"] if entry.get("manifest_sha256") == digest
    ]
    require(len(matches) <= 1, "ambiguous recovery registry manifest")
    if not matches and not required:
        return None
    require(len(matches) == 1, "reviewed recovery registry has no exact manifest")
    record = matches[0]
    require(
        record.get("source_sha") == manifest["source_sha"]
        and record.get("version") == manifest["version"]
        and record.get("preparation_run_id") == manifest["preparation_run_id"]
        and re.fullmatch(r"[0-9a-f]{64}", record.get("original_archive_sha256", "")),
        "recovery registry release identity mismatch",
    )
    backups = record.get("backups")
    require(
        isinstance(backups, list) and 1 <= len(backups) <= 6,
        "recovery registry backup bound",
    )
    seen = set()
    artifact_ids = set()
    for backup in backups:
        run_id = backup.get("run_id")
        require(
            isinstance(run_id, int)
            and not isinstance(run_id, bool)
            and run_id > 0
            and run_id not in seen
            and run_id != manifest["preparation_run_id"],
            "recovery registry requires distinct backup runs",
        )
        seen.add(run_id)
        require(
            re.fullmatch(r"[0-9a-f]{40}", backup.get("head_sha", "")),
            "recovery registry backup SHA",
        )
        for role in ("bundle", "archive"):
            item = backup.get(role, {})
            require(
                isinstance(item.get("id"), int)
                and not isinstance(item.get("id"), bool)
                and item["id"] > 0
                and item["id"] not in artifact_ids
                and re.fullmatch(r"sha256:[0-9a-f]{64}", item.get("digest", ""))
                and isinstance(item.get("size_in_bytes"), int)
                and not isinstance(item.get("size_in_bytes"), bool)
                and 0 < item["size_in_bytes"] <= 2 * 1024**3,
                "recovery registry artifact identity/bound mismatch",
            )
            artifact_ids.add(item["id"])
    return record


def verify_backup(record, backup, *, archive_only=False):
    run_id = backup["run_id"]
    run = api(f"repos/{REPOSITORY}/actions/runs/{run_id}/attempts/1", missing=True)
    if run is None:
        raise BackupUnavailable(f"backup run{run_id} absent")
    require(
        run.get("id") == run_id
        and run.get("run_attempt") == 1
        and run.get("head_sha") == backup["head_sha"]
        and run.get("path") == BACKUP_WORKFLOW
        and run.get("head_branch") == BACKUP_BRANCH
        and run.get("event") in {"push", "workflow_dispatch"}
        and run.get("status") == "completed"
        and run.get("conclusion") == "success"
        and run.get("repository", {}).get("full_name") == REPOSITORY
        and run.get("head_repository", {}).get("full_name") == REPOSITORY,
        "backup run identity/state mismatch",
    )
    artifacts = pages(
        f"repos/{REPOSITORY}/actions/runs/{run_id}/artifacts", "artifacts"
    )
    result = {}
    for role in ("archive",) if archive_only else ("bundle", "archive"):
        name = f"runtime-release-{role}-{run_id}-1"
        matches = [item for item in artifacts if item["name"] == name]
        require(len(matches) <= 1, "duplicate backup artifact")
        if not matches or matches[0]["expired"]:
            raise BackupUnavailable(f"backup artifact absent or expired: {name}")
        item = matches[0]
        require(
            all(
                item.get(key) == backup[role][key]
                for key in ("id", "digest", "size_in_bytes")
            )
            and item.get("workflow_run", {}).get("id") == run_id,
            "backup artifact metadata differs from recovery registry",
        )
        result[role] = item
    if not archive_only:
        verify_backup_bytes(record, backup, result["archive"])
    return result


def verify_backup_bytes(record, backup, artifact):
    """An API row is insufficient: prove the retained original bytes are readable."""
    with tempfile.TemporaryDirectory(prefix="runtime-release-recovery-") as temporary:
        root = Path(temporary)
        retained = root / "archive"
        downloaded = download({"id": backup["run_id"]}, artifact["name"], retained)
        require(
            all(
                downloaded[key] == artifact[key]
                for key in ("id", "digest", "size_in_bytes")
            ),
            "backup archive changed during verification",
        )
        require(
            {path.name for path in retained.iterdir()}
            == {"original-bundle.zip", "backup-receipt.json"}
            and all(
                path.is_file() and not path.is_symlink() and path.stat().st_nlink == 1
                for path in retained.iterdir()
            ),
            "backup raw archive inventory mismatch",
        )
        receipt_path = retained / "backup-receipt.json"
        require(receipt_path.stat().st_size <= 1024**2, "backup receipt bound exceeded")
        receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
        require(
            isinstance(receipt, dict)
            and receipt.get("schema_version") == 1
            and receipt.get("repository") == REPOSITORY
            and receipt.get("controller_sha") == backup["head_sha"]
            and all(
                receipt.get(key) == record[key]
                for key in (
                    "preparation_run_id",
                    "source_sha",
                    "version",
                    "manifest_sha256",
                    "original_archive_sha256",
                )
            ),
            "backup raw receipt differs from reviewed release identity",
        )
        original = retained / "original-bundle.zip"
        require(
            sha256(original) == record["original_archive_sha256"],
            "backup original ZIP digest mismatch",
        )
        bundle = root / "bundle"
        extract_zip(original, bundle)
        require(
            sha256(bundle / MANIFEST) == record["manifest_sha256"],
            "backup original manifest digest mismatch",
        )
        manifest = json.loads((bundle / MANIFEST).read_text(encoding="utf-8"))
        verify_files(bundle, manifest)


def verify_recovery(root, digest, manifest, transport_id):
    record = recovery_record(root, digest, manifest)
    require(
        transport_id == manifest["preparation_run_id"]
        or any(item["run_id"] == transport_id for item in record["backups"]),
        "bundle transport is not in the reviewed recovery registry",
    )
    healthy = []
    for backup in record["backups"]:
        try:
            verify_backup(record, backup)
        except BackupUnavailable:
            continue
        healthy.append(backup["run_id"])
    require(
        len(healthy) >= 2,
        "two independent healthy backups are required before validation/publication",
    )
    require(
        transport_id == manifest["preparation_run_id"] or transport_id in healthy,
        "selected registered backup is unavailable",
    )
    return record


def verify(args):
    root = args.root.resolve()
    controller(root, ".github/workflows/runtime-release-publish.yml")
    return verify_bundle(args)


def verify_bundle(args, *, require_backups=True):
    """Verify content/original identity; only the nonpublishing archiver may bootstrap copies."""
    root = args.root.resolve()
    require(
        re.fullmatch(r"[0-9a-f]{64}", args.manifest_sha256),
        "reviewed manifest SHA-256 required",
    )
    require(
        sha256(args.bundle / MANIFEST) == args.manifest_sha256,
        "reviewed manifest digest mismatch",
    )
    manifest = json.loads((args.bundle / MANIFEST).read_text())
    require(
        manifest["schema_version"] == 1 and manifest["repository"] == REPOSITORY,
        "bundle schema/repository mismatch",
    )
    require(
        isinstance(manifest["preparation_run_id"], int)
        and not isinstance(manifest["preparation_run_id"], bool)
        and manifest["preparation_run_id"] > 0
        and isinstance(args.preparation_run_id, int)
        and not isinstance(args.preparation_run_id, bool)
        and args.preparation_run_id > 0
        and manifest["source_sha"] == args.source_sha
        and manifest["version"] == args.version,
        "reviewed preparation inputs mismatch",
    )
    require(
        check_source(
            root,
            manifest["source_sha"],
            manifest["qualification_sha"],
            manifest["version"],
        )
        == manifest["tree"],
        "bundle tree mismatch",
    )
    # An accidental preparation rerun is refused before rebuilding, but it changes
    # the run's latest status. Bind to the original successful attempt so it
    # cannot invalidate recovery of an already partially published bundle.
    run = api(
        f"repos/{REPOSITORY}/actions/runs/{manifest['preparation_run_id']}/attempts/"
        f"{manifest['preparation_run_attempt']}"
    )
    require(
        run["path"] == PREPARE_WORKFLOW
        and run["event"] == "workflow_dispatch"
        and run["head_branch"] == "community"
        and run["head_sha"] == manifest["controller_sha"]
        and run["run_attempt"] == manifest["preparation_run_attempt"]
        and run["conclusion"] == "success",
        "preparation run identity/state mismatch; never rerun an original preparation",
    )
    verify_files(args.bundle, manifest)
    profile = manifest.get("platform_profile", "all")
    if profile == "all":
        verify_artifacts(args.bundle / "pypi")
    else:
        verify_artifacts(args.bundle / "pypi", platform_profile=profile)
    native_names = {
        f"actions-runtime-{args.version}-{suffix}"
        for _, suffix, _ in release_platforms(profile, args.version).values()
    } | {f"actions-runtime-{args.version}-sha256.txt"}
    require(
        {p.name for p in (args.bundle / "native").iterdir()} == native_names,
        "native release inventory mismatch",
    )
    subprocess.run(
        [
            sys.executable,
            "-m",
            "twine",
            "check",
            "--strict",
            *[
                str(path)
                for path in sorted((args.bundle / "pypi").iterdir())
                if path.suffix in {".whl", ".gz"}
            ],
        ],
        check=True,
    )
    if require_backups:
        verify_recovery(root, args.manifest_sha256, manifest, args.preparation_run_id)
    elif args.preparation_run_id != manifest["preparation_run_id"]:
        record = recovery_record(root, args.manifest_sha256, manifest)
        matches = [
            item
            for item in record["backups"]
            if item["run_id"] == args.preparation_run_id
        ]
        require(
            len(matches) == 1, "archive source is not in the reviewed recovery registry"
        )
        verify_backup(record, matches[0], archive_only=True)
    return manifest


def publish(args):
    if args.command == "publish":
        require(
            os.environ.get("GITHUB_ACTOR") == "joshyorko"
            and os.environ.get("GITHUB_TRIGGERING_ACTOR") == "joshyorko",
            "Only joshyorko may authorize publication or rerun its writer",
        )
    manifest = verify(args)
    release, tag = release_state(args.version)
    # Read-only tokens may not see private drafts (GitHub lists those only
    # with push access). Validation checks visible bytes and tag identity;
    # the writer must independently establish draft ownership before any write.
    if args.command == "validate" and release is None:
        require(
            tag is None or tag == args.source_sha, "existing tag targets another source"
        )
        native_missing = None
    else:
        native_missing = reconcile_release(manifest, args.manifest_sha256, release, tag)
    package_missing = reconcile_pypi(
        manifest,
        pypi_files(args.version),
        owned=release is not None or args.command == "validate",
    )
    print(
        json.dumps(
            {
                "mode": args.command,
                "source_sha": args.source_sha,
                "missing_native": native_missing,
                "missing_pypi": package_missing,
                "ownership": "writer must verify private draft ownership before any write"
                if args.command == "validate"
                else "verified",
            },
            sort_keys=True,
        )
    )
    if args.command == "validate":
        return
    require(
        os.environ.get("RUNTIME_TOKEN"),
        "PYPI_TOKEN_ACTIONS_RUNTIME is required before any publication write",
    )
    # Reserve a private, source/manifest-bound draft before the first PyPI write.
    # An uncertain write is never retried here: a rerun first reconciles actual state.
    if release is None:
        release = api(
            f"repos/{REPOSITORY}/releases",
            method="POST",
            data={
                "tag_name": f"actions-runtime-{args.version}",
                "target_commitish": args.source_sha,
                "name": f"Actions Runtime {args.version}",
                "body": release_body(manifest, args.manifest_sha256),
                "draft": True,
                "prerelease": False,
            },
        )
        reconcile_release(manifest, args.manifest_sha256, release, None)
    for name in native_missing:
        endpoint = f"https://uploads.github.com/repos/{REPOSITORY}/releases/{release['id']}/assets?name={urllib.parse.quote(name)}"
        subprocess.run(
            [
                "gh",
                "api",
                "--method",
                "POST",
                endpoint,
                "-H",
                "Content-Type: application/octet-stream",
                "--input",
                str(args.bundle / "native" / name),
            ],
            check=True,
            stdout=subprocess.DEVNULL,
        )
    release = api(f"repos/{REPOSITORY}/releases/{release['id']}")
    require(
        not reconcile_release(manifest, args.manifest_sha256, release, tag),
        "native draft assets are incomplete",
    )
    env = {
        key: value
        for key, value in os.environ.items()
        if not key.startswith("TWINE_")
        and key not in {"RUNTIME_TOKEN", "PYPI", "GH_TOKEN", "GITHUB_TOKEN"}
    }
    env.update(
        TWINE_USERNAME="__token__",
        TWINE_PASSWORD=os.environ["RUNTIME_TOKEN"],
        TWINE_NON_INTERACTIVE="1",
    )
    for name in package_missing:
        subprocess.run(
            [
                sys.executable,
                "-m",
                "twine",
                "upload",
                "--repository-url",
                "https://upload.pypi.org/legacy/",
                str(args.bundle / "pypi" / name),
            ],
            check=True,
            env=env,
        )
    require(
        not reconcile_pypi(manifest, pypi_files(args.version), owned=True),
        "PyPI inventory is not complete; retain the draft and rerun this publication",
    )
    release, tag = release_state(args.version)
    require(
        release is not None
        and not reconcile_release(manifest, args.manifest_sha256, release, tag),
        "release changed during publication",
    )
    if tag is None:
        api(
            f"repos/{REPOSITORY}/git/refs",
            method="POST",
            data={
                "ref": f"refs/tags/actions-runtime-{args.version}",
                "sha": args.source_sha,
            },
        )
    if release["draft"]:
        api(
            f"repos/{REPOSITORY}/releases/{release['id']}",
            method="PATCH",
            data={"draft": False, "make_latest": "true"},
        )
    release, tag = release_state(args.version)
    require(
        release is not None
        and release["draft"] is False
        and not reconcile_release(manifest, args.manifest_sha256, release, tag),
        "publication final verification failed",
    )
    print(
        f"Published immutable actions-runtime-{args.version} from {args.source_sha}; exact bundle {args.manifest_sha256}"
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("prepare", "validate", "publish"))
    parser.add_argument("--root", type=Path, default=Path.cwd())
    parser.add_argument("--source-sha", required=True)
    parser.add_argument("--version", required=True)
    parser.add_argument("--qualification-sha")
    parser.add_argument("--output", type=Path)
    parser.add_argument(
        "--platform-profile", choices=("all", "linux-windows"), default="all"
    )
    parser.add_argument("--bundle", type=Path)
    parser.add_argument("--manifest-sha256")
    parser.add_argument("--preparation-run-id", type=int)
    args = parser.parse_args()
    if args.command == "prepare":
        require(
            args.qualification_sha and args.output,
            "prepare requires qualification SHA and output",
        )
        prepare(args)
    else:
        require(
            args.bundle and args.preparation_run_id and args.manifest_sha256,
            "validation/publication requires the reviewed preparation bundle inputs",
        )
        publish(args)


if __name__ == "__main__":
    main()
