"""Qualify standalone Linux Decisions through public operator and consumer interfaces."""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import hashlib
import json
import os
import platform
import secrets
import sys
import tempfile
from pathlib import Path
from uuid import uuid4

import httpx
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client
from verify_native_acceptance import (
    AcceptanceFailure,
    NativeServer,
    digest,
    require,
    run_output,
)

from actions.server._rcc_runtime_adapter import (
    RCC_VERSION,
    RccRuntimeError,
    parse_published_artifact_details,
)
from actions.server.decisions.models import DecisionInput
from actions.server.deployments.package_revision_compiler import (
    PreparedRccEnvironment,
    RccBuildIdentity,
    _extract_json_object,
)

MANAGED = "/api/managed-work-items/v1"
DECISIONS = MANAGED + "/decisions"
QUEUE = "synthetic-job-fit"
CANVAS = "ui://action-canvas/v1/canvas.html"
FIELDS = {
    "skill_match": {"kind": "boolean"},
    "fit_band": {"kind": "enum", "values": ["low", "high"]},
    "fit_level": {"kind": "integer", "minimum": 0, "maximum": 2},
}
PREPARED_PACKAGE = b"""spec-version: v2
name: Offline Decisions Acceptance
description: Prepared RCC profile for standalone Decisions acceptance
version: 0.0.1
dependencies: rcc-provider-plan-v1
rcc:
  schema-version: 1
  layers:
    - provider: uv-runtime
      packages: [python=3.12.11]
"""
INPUTS = {"skill_match": True, "fit_band": "high", "fit_level": 2}
QUESTIONS = [
    {"name": "match", "kind": "check", "instructions": "Check synthetic skill match."},
    {
        "name": "band",
        "kind": "choice",
        "instructions": "Choose a synthetic fit band.",
        "options": [{"value": "low"}, {"value": "high"}],
    },
    {
        "name": "level",
        "kind": "score",
        "instructions": "Score a synthetic fit rubric.",
        "options": [{"value": "minimal"}, {"value": "partial"}, {"value": "strong"}],
    },
]


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":")).encode()


def identity(value):
    return "sha256:" + hashlib.sha256(canonical(value)).hexdigest()


def write_json(path, value):
    path.write_bytes(canonical(value))
    return path


def write_bytes(path, value):
    path.write_bytes(value)
    return path


def prepare_rcc(
    root: Path, rcc: Path, *, package_bytes: bytes = PREPARED_PACKAGE
) -> Path:
    home = root / "prepared-rcc-home"
    home.mkdir(mode=0o700)
    package = write_bytes(root / "package.yaml", package_bytes)
    env = {
        key: os.environ[key] for key in ("PATH", "LANG", "LC_ALL") if key in os.environ
    }
    env.update(
        HOME=str(root),
        ROBOCORP_HOME=str(home),
        ACTIONS_HOME=str(root / "actions"),
        ROBOTS_HOME=str(root / "robots"),
        DO_NOT_TRACK="1",
    )
    code, raw = run_output(
        [
            str(rcc),
            "env",
            "publish",
            "--environment",
            str(package),
            "--json",
            "--provider",
            "local",
        ],
        cwd=root,
        env=env,
        timeout=900,
    )
    require(code == 0, "prepared_rcc_publish")
    try:
        payload = _extract_json_object(
            raw.encode(), required_keys=("specificationDigest", "artifactDigest")
        )
        details = parse_published_artifact_details(payload)
        receipt = PreparedRccEnvironment(
            robocorp_home=home,
            package_yaml_digest="sha256:" + hashlib.sha256(package_bytes).hexdigest(),
            build_identity=RccBuildIdentity(
                specification_digest=details.specification_digest,
                artifact_digest=details.artifact_digest,
            ),
            rcc_version=RCC_VERSION,
        ).to_receipt_bytes()
    except (RccRuntimeError, ValueError):
        raise AcceptanceFailure("prepared_rcc_identity") from None
    return write_bytes(root / "prepared-rcc.json", receipt)


class DecisionsRuntime(NativeServer):
    def call(self, path, phase, *, body=None, status=200, error=None, authorized=True):
        with httpx.Client(trust_env=False, timeout=10) as client:
            response = client.request(
                "GET" if body is None else "POST",
                self.origin + path,
                json=body,
                headers={"Authorization": "Bearer " + self.key} if authorized else {},
            )
        require(response.status_code == status, f"{phase}_http_{response.status_code}")
        if status == 401 and error is None:
            return {}
        value = response.json()
        if error:
            require(value.get("error", {}).get("code") == error, phase + "_error_code")
        return value

    def operation(self, operation, **arguments):
        return self.call(
            MANAGED + "/operations",
            operation,
            body={
                "operation": operation,
                "schema_version": "actions.managed-work-items/v1",
                **arguments,
            },
        )["result"]

    @contextlib.asynccontextmanager
    async def mcp(self):
        async with (
            httpx.AsyncClient(
                trust_env=False,
                timeout=45,
                headers={"Authorization": "Bearer " + self.key},
            ) as http,
            streamable_http_client(self.origin + "/mcp", http_client=http) as streams,
        ):
            async with ClientSession(streams[0], streams[1]) as session:
                await session.discover()
                yield session

    def grant(self, request):
        path = write_json(self.project / "authorization.json", request)
        command = [
            str(self.binary),
            "authorize-local",
            "--datadir",
            str(self.data),
            "--request",
            str(path),
        ]
        code, raw = run_output(
            command + ["--dry-run"], cwd=self.project, env=self.env, timeout=30
        )
        require(code == 0, "authorization_dry_run_" + request["operation"])
        scope = json.loads(raw)
        require(scope["workspace"] == request["workspace_id"], "authorization_scope")
        write_json(
            path, dict(request, expected_grants_digest=scope["expected_grants_digest"])
        )
        code, _ = run_output(command, cwd=self.project, env=self.env, timeout=30)
        require(code == 0, "authorization_commit_" + request["operation"])


async def tool(session, name, arguments):
    reply = await session.call_tool(name, arguments)
    require(not reply.is_error and isinstance(reply.structured_content, dict), name)
    return reply.structured_content


async def author_queue(server, workspace):
    async with server.mcp() as session:
        listing = await session.list_tools()
        require("canvas_create" in {t.name for t in listing.tools}, "canvas_discovery")
        resource = (await session.read_resource(CANVAS)).contents[0]
        require(
            resource.mime_type == "text/html;profile=mcp-app", "packaged_canvas_html"
        )
        draft = await tool(
            session, "canvas_create", {"idempotencyKey": "job-fit-create"}
        )
        application = draft["applicationId"]
        candidate = await tool(
            session,
            "canvas_apply",
            {
                "appId": application,
                "expectedBase": draft["revisionId"],
                "spec": {
                    "schemaVersion": "actions.canvas-spec/v1",
                    "title": "Synthetic job-fit advisory",
                    "visibility": ["model", "app"],
                    "bindingIds": ["fit"],
                    "root": {"type": "status", "id": "fit-status", "bindingId": "fit"},
                },
                "bindings": [{"bindingId": "fit", "capabilityId": "robot.task"}],
                "backend": {
                    "kind": "robot",
                    "logicalName": "Synthetic job-fit worker",
                    "suitePath": "task.robot",
                    "suiteName": "Task",
                    "taskName": "Owned",
                    "runtimeKind": "direct",
                    "workItems": {"mode": "consumer"},
                    "inputSchema": {
                        "type": "object",
                        "additionalProperties": False,
                        "required": list(INPUTS),
                        "properties": {
                            "skill_match": {"type": "boolean"},
                            "fit_band": {"type": "string"},
                            "fit_level": {"type": "integer"},
                            "private_note": {"type": "string"},
                        },
                    },
                    "files": [
                        {
                            "path": "task.robot",
                            "content": "*** Tasks ***\nOwned\n    Log    Synthetic job-fit inputs\n",
                        }
                    ],
                },
                "queuePolicies": [
                    {"bindingId": "fit", "input_mode": "claim", "input_queue": QUEUE}
                ],
                "idempotencyKey": "job-fit-apply",
            },
        )
        release = await tool(
            session,
            "canvas_release",
            {
                "appId": application,
                "candidateRevision": candidate["revisionId"],
                "expectedActive": None,
                "idempotencyKey": "job-fit-release",
            },
        )
        require(release["active"] is True, "canvas_activation")
        return {
            "workspace_id": workspace,
            "deployment_id": application,
            "revision_id": release["revisionId"],
        }


async def discover_snapshot(server, deployment, queue):
    async with server.mcp() as session:
        result = await tool(
            session, "canvas_get", {"appId": deployment["deployment_id"]}
        )
        descriptors = result["invocationDescriptors"]
        require(
            len(descriptors) == 1 and descriptors[0]["inputQueue"] == queue,
            "active_claim_descriptor",
        )
        return descriptors[0]["snapshot"]


def provision(server, prepared, workspace):
    def ref(name, id_key):
        return {
            "workspace_id": workspace,
            id_key: str(uuid4()),
            "revision_id": identity({"synthetic_profile": name}),
        }

    profile = write_json(
        server.project / "execution.json",
        {
            "schema_version": "actions.runtime-rcc-profile/v1",
            "admission": "trusted-developer-execution",
            "prepared_receipt": str(prepared),
            "worker_id": str(uuid4()),
            "worker": ref("worker", "worker_profile_id"),
            "policy": ref("policy", "policy_id"),
            "output_provider": ref("output_provider", "provider_profile_id"),
        },
    )
    server.env["ACTIONS_FOUNDRY_EXECUTION_PROFILE"] = str(profile)
    server.env["ACTIONS_FOUNDRY_ROBOT_PROFILE"] = str(
        write_json(
            server.project / "robot.json",
            {
                "schema_version": "actions.runtime-robot-profile/v1",
                "admission": "trusted-developer-execution",
                "direct_python": sys.executable,
            },
        )
    )
    request = {
        "schema_version": "actions.local-authorization/v1",
        "workspace_id": workspace,
        "runtime_profile": str(profile),
    }
    server.grant(
        dict(
            request,
            operation="authorize-generated-source",
            target="generated-source",
            request_id="job-fit-source",
        )
    )
    with server.running():
        deployment = asyncio.run(author_queue(server, workspace))
    deployment_request = dict(request, target="deployment", deployment=deployment)
    server.grant(
        dict(
            deployment_request,
            operation="authorize-exact-deployment",
            request_id="job-fit-deployment",
            run_permissions=["read", "execute"],
            queue_permissions=[
                "work_items.read",
                "work_items.enqueue",
                "work_items.claim",
                "work_items.review",
            ],
        )
    )
    return deployment_request


def verify(server, prepared, result):
    evaluate = DECISIONS + "/evaluate"
    status_path = DECISIONS + "/status"
    with server.running():
        server.call(evaluate, "anonymous", body={}, status=401, authorized=False)
        server.call(evaluate, "default_off", body={}, status=503, error="unconfigured")
        disabled = server.call(
            status_path, "disabled_status", status=503, error="unconfigured"
        )
        require(disabled["error"]["reason"] == "disabled", "disabled_reason")
        workspace = disabled["error"]["workspace_id"]
    result["default_off"] = "PASS"

    deployment_request = provision(server, prepared, workspace)
    deployment = deployment_request["deployment"]
    result["canvas_authoring"] = "PASS"
    queue = {"workspace_id": workspace, "deployment": deployment, "queue_id": QUEUE}
    policy = identity(QUESTIONS)
    server.env["ACTIONS_DECISIONS_CONFIG"] = str(
        write_json(
            server.project / "decisions.json",
            {
                "schema_version": "actions.claimed-decisions-config/v1",
                "queue": queue,
                "policy_revision": policy,
                "questions": QUESTIONS,
                "projection": {"revision": identity(FIELDS), "fields": FIELDS},
                "provider": {"kind": "fixture"},
            },
        )
    )
    with server.running():
        ready = server.call(status_path, "configured_status")
        require(ready["status"] == "ready" and ready["queue"] == queue, "ready_binding")
        snapshot = asyncio.run(discover_snapshot(server, deployment, queue))
        entry = server.operation(
            "items.enqueue",
            queue=queue,
            snapshot=snapshot,
            payload={
                **INPUTS,
                "private_note": "SYNTHETIC-EXCLUDED-FIELD",
            },
            idempotency_key="job-fit-item",
        )["item"]
        claim = server.operation(
            "items.claim",
            queue=queue,
            idempotency_key="job-fit-claim",
            lease_seconds=600,
        )["claim"]
        require(claim["item_id"] == entry["id"], "authentic_queue_claim")
        result["generic_managed_queue"] = "PASS"
        command = {
            "claim": claim,
            "questions": QUESTIONS,
            "policy_revision": policy,
            "delivery_key": "job-fit",
        }
        server.call(
            evaluate,
            "reject_raw_evidence",
            body=dict(command, evidence="unapproved"),
            status=422,
            error="invalid_request",
        )
        server.call(
            evaluate,
            "reject_foreign_worker",
            body=dict(command, claim=dict(claim, owner_id=str(uuid4()))),
            status=403,
            error="forbidden",
        )
        server.call(
            evaluate,
            "reject_stale_epoch",
            body=dict(command, claim=dict(claim, epoch=claim["epoch"] + 1)),
            status=409,
            error="stale_claim",
        )
        receipt = server.call(evaluate, "evaluate", body=command)
        require(
            receipt["source"]["kind"] == "managed_input"
            and receipt["recommendation"] == "NEEDS_REVIEW",
            "advisory_managed_source",
        )
        require(
            receipt["provider_revision"] == "synthetic-claimed/v1"
            and receipt["result"]["model"] == "synthetic-claimed/v1",
            "fixture_identity",
        )
        require(
            "SYNTHETIC-EXCLUDED-FIELD" not in json.dumps(receipt),
            "no_unapproved_evidence_in_receipt",
        )
        answers = receipt["result"]["answers"]
        require(
            [(a["name"], a["kind"]) for a in answers]
            == [(q["name"], q["kind"]) for q in QUESTIONS],
            "typed_answers",
        )
        require(
            answers[0]["probability"] == 1
            and answers[1]["choice"] == "low"
            and answers[2]["score"] == 0,
            "typed_answer_values",
        )
        require(
            receipt["result"]["request_id"]
            and receipt["result"]["usage"]["input_tokens"] == 0,
            "offline_fixture_receipt",
        )
        evidence = canonical(
            {
                "source_kind": "managed_input",
                "fields": {name: INPUTS[name] for name in FIELDS},
            }
        )
        expected_input = DecisionInput.model_validate_json(
            json.dumps(
                {
                    "evidence": evidence.decode(),
                    "questions": QUESTIONS,
                    "policy_revision": policy,
                }
            )
        )
        require(
            receipt["source"]["evidence_digest"]
            == "sha256:" + hashlib.sha256(evidence).hexdigest()
            and receipt["result"]["response_digest"]
            == "sha256:"
            + hashlib.sha256(expected_input.model_dump_json().encode()).hexdigest(),
            "bounded_provider_evidence",
        )
        require(
            server.call(evaluate, "same_process_replay", body=command) == receipt,
            "same_process_receipt",
        )
        result["typed_review_only_receipt"] = "PASS"
    with server.running():
        status = server.call(DECISIONS + "/" + receipt["receipt_id"], "stored_receipt")
        require(
            status["receipt"] == receipt and status["claim_current"] is True,
            "durable_receipt",
        )
        require(
            server.call(evaluate, "restart_replay", body=command) == receipt,
            "restart_receipt",
        )
        result["restart_replay"] = "PASS"
    server.grant(
        dict(
            deployment_request,
            operation="revoke",
            request_id="job-fit-revoke-claim",
            queue_permissions=["work_items.claim"],
        )
    )
    with server.running():
        server.call(
            evaluate, "revoked_claim", body=command, status=403, error="forbidden"
        )
    result["malformed_foreign_stale_revoked"] = "PASS"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--binary", type=Path, required=True)
    parser.add_argument("--prepared-rcc", type=Path)
    parser.add_argument(
        "--rcc",
        type=Path,
        default=Path(__file__).resolve().parents[1]
        / "src"
        / "actions"
        / "server"
        / "bin"
        / f"rcc-{RCC_VERSION.removeprefix('v')}",
    )
    parser.add_argument("--source-sha", required=True)
    parser.add_argument("--receipt", type=Path, required=True)
    args = parser.parse_args()
    if sys.platform != "linux":
        parser.error("the installed acceptance requires Linux")
    os.umask(0o077)
    binary = args.binary.resolve(strict=True)
    result = {
        "status": "FAIL",
        "source_sha": args.source_sha,
        "binary_sha256": digest(binary),
        "machine": platform.machine(),
        "run_id": os.environ.get("GITHUB_RUN_ID"),
        "run_attempt": os.environ.get("GITHUB_RUN_ATTEMPT"),
    }
    try:
        with tempfile.TemporaryDirectory(
            prefix="codex-actions-decisions-"
        ) as temporary:
            root = Path(temporary).resolve()
            data = root / "runtime"
            data.mkdir(mode=0o700)
            prepared = (
                args.prepared_rcc.resolve(strict=True)
                if args.prepared_rcc is not None
                else prepare_rcc(root, args.rcc.resolve(strict=True))
            )
            env = {
                key: os.environ[key]
                for key in ("PATH", "LANG", "LC_ALL")
                if key in os.environ
            }
            env.update(
                HOME=str(root),
                ACTIONS_HOME=str(root / "actions"),
                ROBOTS_HOME=str(root / "robots"),
                DO_NOT_TRACK="1",
                TMPDIR=str(root),
            )
            verify(
                DecisionsRuntime(
                    binary,
                    root,
                    data,
                    env,
                    secrets.token_urlsafe(32),
                    60,
                    db_filename="server.db",
                ),
                prepared,
                result,
            )
        result["status"] = "PASS"
    except AcceptanceFailure as exc:
        result.update(failure=str(exc), diagnostics=exc.diagnostics)
    finally:
        args.receipt.parent.mkdir(parents=True, exist_ok=True)
        args.receipt.write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")
    return 0 if result["status"] == "PASS" else 1


if __name__ == "__main__":
    raise SystemExit(main())
