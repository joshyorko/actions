#!/usr/bin/env python3
"""Fail-closed recovery of immutable artifacts within a single release run."""

from __future__ import annotations

import argparse
import copy
import json
import os
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import runtime_release as release  # noqa: E402


def find_artifact(name: str) -> int | None:
    release.require(
        name in {"runtime-release-plan", "runtime-release-bundle"},
        "invalid retained artifact name",
    )
    repository = os.environ.get("GITHUB_REPOSITORY", "")
    run_id = os.environ.get("GITHUB_RUN_ID", "")
    release.require(
        repository == release.REPOSITORY and run_id.isdecimal(),
        "invalid workflow run identity",
    )
    response = subprocess.run(
        [
            "gh",
            "api",
            "--paginate",
            "--slurp",
            f"repos/{repository}/actions/runs/{run_id}/artifacts?per_page=100",
        ],
        capture_output=True,
        text=True,
        timeout=60,
    )
    release.require(response.returncode == 0, "unable to list retained run artifacts")
    try:
        pages = json.loads(response.stdout)
        release.require(isinstance(pages, list) and pages, "malformed artifact listing")
        records = []
        for page in pages:
            release.require(
                isinstance(page, dict) and isinstance(page.get("artifacts"), list),
                "malformed artifact listing",
            )
            for item in page["artifacts"]:
                release.require(
                    isinstance(item, dict) and isinstance(item.get("name"), str),
                    "malformed artifact listing",
                )
                if item["name"] == name:
                    records.append(item)
    except (TypeError, ValueError) as error:
        raise release.ReleaseError("malformed artifact listing") from error
    release.require(len(records) <= 1, "duplicate retained artifact name")
    if not records:
        require_prior_upload_skipped(repository, run_id, name)
        return None
    record = records[0]
    release.require(record.get("expired") is False, "retained artifact has expired")
    artifact_id = record.get("id")
    release.require(
        isinstance(artifact_id, int)
        and not isinstance(artifact_id, bool)
        and artifact_id > 0,
        "invalid retained artifact ID",
    )
    return artifact_id


def require_prior_upload_skipped(repository: str, run_id: str, name: str) -> None:
    attempt = os.environ.get("GITHUB_RUN_ATTEMPT", "")
    release.require(
        attempt.isdecimal() and 1 <= int(attempt) <= 100, "invalid workflow attempt"
    )
    job_name, step_name = (
        ("resolve", "Upload artifact: release-plan.json")
        if name == "runtime-release-plan"
        else ("assemble", "Upload artifact: release-bundle/")
    )
    label = name.removeprefix("runtime-release-")
    for previous in range(1, int(attempt)):
        endpoint = f"repos/{repository}/actions/runs/{run_id}/attempts/{previous}/jobs?per_page=100"
        response = subprocess.run(
            ["gh", "api", "--paginate", "--slurp", endpoint],
            capture_output=True,
            text=True,
            timeout=60,
        )
        release.require(
            response.returncode == 0, "unable to inspect earlier job attempts"
        )
        try:
            pages = json.loads(response.stdout)
            release.require(isinstance(pages, list) and pages, "malformed job listing")
            jobs = []
            for page in pages:
                release.require(
                    isinstance(page, dict) and isinstance(page.get("jobs"), list),
                    "malformed job listing",
                )
                jobs.extend(page["jobs"])
            release.require(
                all(isinstance(job, dict) for job in jobs), "malformed job listing"
            )
            matches = [job for job in jobs if job.get("name") == job_name]
            release.require(len(matches) <= 1, "duplicate earlier job identity")
            if previous == 1:
                release.require(matches, "first producer attempt missing")
            for job in matches:
                release.require(
                    job.get("status") == "completed", "earlier job is not complete"
                )
                if job.get("conclusion") == "skipped":
                    continue
                steps = job.get("steps")
                release.require(
                    isinstance(steps, list)
                    and all(isinstance(step, dict) for step in steps),
                    "malformed job steps",
                )
                # The upload is also skipped when a retained object was
                # selected. Omitting that evidence must never authorize a rebuild.
                for required, conclusion in (
                    (f"Find retained {label}", "success"),
                    (f"Download retained {label} by ID", "skipped"),
                ):
                    outcomes = [
                        step.get("conclusion")
                        for step in steps
                        if step.get("name") == required
                    ]
                    release.require(
                        outcomes == [conclusion],
                        "prior artifact selection unavailable or ambiguous",
                    )
                uploads = [step for step in steps if step.get("name") == step_name]
                release.require(
                    len(uploads) == 1 and uploads[0].get("conclusion") == "skipped",
                    "previous upload may have started; retain evidence and investigate",
                )
        except (TypeError, ValueError) as error:
            raise release.ReleaseError(
                "unable to validate earlier job attempts"
            ) from error


def reuse_plan(current: Path, retained: Path) -> None:
    fresh = release.load_plan(current)
    original = release.load_plan(retained)
    run_id = os.environ.get("GITHUB_RUN_ID", "")
    attempt = os.environ.get("GITHUB_RUN_ATTEMPT", "")
    release.require(
        run_id.isdecimal() and attempt.isdecimal(), "invalid workflow run identity"
    )
    fresh_owner, old_owner = fresh["producer"], original["producer"]
    release.require(
        str(fresh_owner["run_id"]) == run_id and str(old_owner["run_id"]) == run_id,
        "retained plan run mismatch",
    )
    release.require(
        str(fresh_owner["run_attempt"]) == attempt, "current plan attempt mismatch"
    )
    old_attempt = old_owner["run_attempt"]
    release.require(
        isinstance(old_attempt, int)
        and not isinstance(old_attempt, bool)
        and 1 <= old_attempt < int(attempt),
        "retained plan attempt mismatch",
    )
    comparable = copy.deepcopy(fresh)
    comparable["producer"]["run_attempt"] = old_attempt
    release.require(
        comparable == original, "retained plan differs from resolved source"
    )
    current.write_bytes(retained.read_bytes())


def compare_bundle(current: Path, retained: Path) -> None:
    fresh = release.load_bundle(current)
    original = release.load_bundle(retained)
    release.require(
        fresh == original, "retained bundle differs from assembled evidence"
    )
    release.require(
        release.sha256(current / release.BUNDLE_NAME)
        == release.sha256(retained / release.BUNDLE_NAME),
        "retained manifest bytes differ",
    )


def main() -> None:
    parser = argparse.ArgumentParser()
    commands = parser.add_subparsers(dest="command", required=True)
    lookup = commands.add_parser("lookup")
    lookup.add_argument("name")
    plan = commands.add_parser("reuse-plan")
    plan.add_argument("current", type=Path)
    plan.add_argument("retained", type=Path)
    bundle = commands.add_parser("compare-bundle")
    bundle.add_argument("current", type=Path)
    bundle.add_argument("retained", type=Path)
    args = parser.parse_args()
    if args.command == "lookup":
        artifact_id = find_artifact(args.name)
        with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as output:
            output.write(f"found={'true' if artifact_id is not None else 'false'}\n")
            if artifact_id is not None:
                output.write(f"artifact_id={artifact_id}\n")
    elif args.command == "reuse-plan":
        reuse_plan(args.current, args.retained)
    else:
        compare_bundle(args.current, args.retained)


if __name__ == "__main__":
    try:
        main()
    except (release.ReleaseError, OSError, subprocess.SubprocessError) as error:
        print(f"runtime-release-retry: {error}", file=sys.stderr)
        raise SystemExit(2)
