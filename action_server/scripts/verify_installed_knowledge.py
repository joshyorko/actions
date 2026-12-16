"""Verify mapped Knowledge with a measured local Linux Runtime and synthetic data.

A local build manifest binds the selected payload to the declared source. It
does not attest a hosted release or an external client. The probe uses only
the private operator CLI, authenticated loopback MCP and Run output routes.
"""
from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import os
import platform
import re
import secrets
import sys
import tempfile
from pathlib import Path
from uuid import uuid4

import httpx
from dakota_workitems_native_acceptance import validate_build_manifest
from qualify_lane_b_installed_knowledge import validate_restart
from verify_installed_decisions import (
    DECISIONS,
    DecisionsRuntime,
    identity,
    prepare_rcc,
    write_json,
)
from verify_native_acceptance import AcceptanceFailure, digest, require, run_output
from write_native_artifact_manifest import packaged_tree_sha256

from actions.server._local_provider_setup import LocalProviderRequest, SourceImport
from actions.server._rcc_platform import rcc_asset_name, verify_rcc
from actions.server._rcc_runtime_adapter import RCC_VERSION
from actions.server.data_queries.knowledge_values import (
    KnowledgeCollectionRef,
    KnowledgeRevisionSpec,
)
from actions.server.deployments.logical_bindings import (
    BindingField,
    BindingOperation,
    LogicalBindingRequirement,
    LogicalInputMapping,
    LogicalInvocation,
)
from actions.server.deployments.package_revision_compiler import (
    load_prepared_rcc_environment,
)
from actions.server.deployments.provider_registry import (
    ProviderDescriptor,
    SourceManifest,
    SourceObject,
)
from actions.server.foundry.provider_config import (
    KnowledgeDuckDBHost,
    ProviderHostConfig,
)

PACKAGE = Path(__file__).resolve().parents[1]
PLAN = PACKAGE / "scripts" / "knowledge_fixture"
DOCS = {
    "azure": "First synthetic orchid document.",
    "cedar": "Second synthetic ORCHID document.",
    "pine": "Unrelated synthetic entry.",
}


def hits():
    return [
        {
            "id": identity([name, 0]),
            "source": name,
            "ordinal": 0,
            "text": value,
            "values": {},
        }
        for name, value in DOCS.items()
        if "orchid" in value.casefold()
    ]


def configure(server, prepared):
    with server.running():
        workspace = server.call(
            DECISIONS + "/status", "workspace", status=503, error="unconfigured"
        )["error"]["workspace_id"]

    def ref(name, id_key):
        return {
            "workspace_id": workspace,
            id_key: str(uuid4()),
            "revision_id": identity({"fixture": name}),
        }

    profile = write_json(
        server.project / "profile.json",
        {
            "schema_version": "actions.runtime-rcc-profile/v1",
            "admission": "trusted-developer-execution",
            "prepared_receipt": str(prepared),
            "worker_id": str(uuid4()),
            "worker": ref("worker", "worker_profile_id"),
            "policy": ref("policy", "policy_id"),
            "output_provider": ref("outputs", "provider_profile_id"),
        },
    )
    task = write_json(
        server.project / "task.json",
        {
            "schema_version": "actions.runtime-task-policy/v1",
            "policy_id": "knowledge-local/v1",
            "ttl_ms": 300000,
            "poll_interval_ms": 250,
        },
    )
    server.env["ACTIONS_FOUNDRY_EXECUTION_PROFILE"] = str(profile)
    server.env["ACTIONS_FOUNDRY_TASK_POLICY"] = str(task)
    scope = {
        "schema_version": "actions.local-authorization/v1",
        "runtime_profile": str(profile),
        "workspace_id": workspace,
    }
    server.grant(
        dict(
            scope,
            operation="authorize-generated-source",
            target="generated-source",
            request_id="knowledge-source",
        )
    )
    return scope


def provider_request(server, workspace, operation, **values):
    request = LocalProviderRequest(
        operation=operation, request_id=str(uuid4()), workspace_id=workspace, **values
    )
    path = server.project / "provider.json"
    cmd = [
        str(server.binary),
        "providers-local",
        "--datadir",
        str(server.data),
        "--request",
        str(path),
    ]

    def invoke(dry):
        path.write_text(request.model_dump_json())
        code, raw = run_output(
            cmd + (["--dry-run"] if dry else []),
            cwd=server.project,
            env=server.env,
            timeout=45,
        )
        require(code == 0, operation + ("_preview" if dry else "_apply"))
        return json.loads(raw)

    if operation in ("grant-owner", "revoke-owner"):
        preview = invoke(True)
        request = request.model_copy(
            update={"expected_grants_digest": preview["expected_grants_digest"]}
        )
    if operation == "provision-knowledge-host":
        require(invoke(True)["readiness"] == "not-probed", "provision_preview")
    return invoke(False)


def setup(server, workspace):
    def send(operation, **args):
        return provider_request(server, workspace, operation, **args)

    files = []
    objects = []
    for name, text in DOCS.items():
        path = server.project / (name + ".txt")
        path.write_bytes(text.encode())
        objects.append(
            SourceObject(
                name=name, digest="sha256:" + digest(path), size=path.stat().st_size
            )
        )
        files.append(SourceImport(name=name, path=str(path)))
    source = SourceManifest(kind="knowledge", objects=tuple(objects))
    shape = dict(
        result=(BindingField(name="result_json", kind="string"),),
        max_rows=100,
        max_bytes=65536,
        timeout_ms=5000,
    )
    ingest = BindingOperation(
        name="documents.ingest/v1", effect="write", parameters=(), **shape
    )
    search = BindingOperation(
        name="documents.search/v1",
        effect="read",
        parameters=tuple(
            BindingField(name=n, kind=k)
            for n, k in [
                ("ingestion_handle", "string"),
                ("limit", "integer"),
                ("offset", "integer"),
                ("query", "string"),
            ]
        ),
        **shape,
    )
    descriptor = ProviderDescriptor(
        workspace_id=workspace,
        provider_profile_id=str(uuid4()),
        source_revision=source.revision_id,
        kind="knowledge",
        operations=(ingest, search),
    )
    send("grant-owner", permissions=("provider.register",))
    send("import-source", source=source, files=tuple(files))
    send("register-revision", descriptor=descriptor)
    send(
        "grant-owner",
        provider=descriptor.reference,
        permissions=(
            "provider.manage",
            "provider.inspect",
            "knowledge.read",
            "knowledge.manage",
            "execute",
            "deploy",
        ),
    )
    collection = KnowledgeCollectionRef(
        workspace_id=workspace, collection_id=str(uuid4())
    )
    send(
        "grant-owner",
        knowledge_collection=collection,
        permissions=("knowledge.read", "knowledge.manage"),
    )
    definition = KnowledgeRevisionSpec(
        workspace_id=workspace,
        collection_id=collection.collection_id,
        source_revision=source.revision_id,
    )
    send(
        "register-knowledge-definition",
        provider=descriptor.reference,
        knowledge_definition=definition,
    )
    config = ProviderHostConfig(
        schema_version="actions.local-provider-config/v2",
        provider=descriptor.reference,
        source_revision=source.revision_id,
        host=KnowledgeDuckDBHost(revision=definition.reference),
    )
    require(
        send("configure-host", config=config)["readiness"] == "configured-not-probed",
        "host_config",
    )
    require(
        send("provision-knowledge-host", config=config)["readiness"]
        == "provisioned-not-ingested",
        "host_provision",
    )
    requirements = {}
    for kind, operation in [("ingest", ingest), ("search", search)]:
        mappings = tuple(
            LogicalInputMapping(parameter=p.name, input=p.name)
            for p in operation.parameters
        )
        requirements[kind] = LogicalBindingRequirement(
            id="documents",
            kind="knowledge",
            operations=(operation,),
            invocations=(LogicalInvocation(operation=operation.name, inputs=mappings),),
        ).model_dump(mode="json", by_alias=True)
    return (
        descriptor.reference.model_dump(mode="json"),
        requirements,
        definition.reference.model_dump(mode="json"),
    )


async def call(session, name, arguments):
    reply = await session.call_tool(name, arguments, read_timeout_seconds=180)
    require(not reply.is_error, name + "_refused")
    return reply


async def create(session, prefix):
    reply = await call(session, "canvas_create", {"idempotencyKey": prefix + "-create"})
    app = reply.structured_content["applicationId"]
    first = reply.structured_content["revisionId"]
    await call(
        session,
        "canvas_release",
        {
            "appId": app,
            "candidateRevision": first,
            "expectedActive": None,
            "idempotencyKey": prefix + "-activate",
        },
    )
    return app, first


async def author(session, kind, provider, requirement):
    app, first = await create(session, "knowledge-" + kind)
    code = (PLAN / (kind + ".py")).read_text()
    test = "import unittest\nclass Knowledge(unittest.TestCase):\n    def test_import(self):\n        import generated_actions\n        self.assertTrue(callable(generated_actions.report))\n"
    files = [
        {"path": "package.yaml", "content": (PLAN / "package.yaml").read_text()},
        {"path": "generated_actions.py", "content": code},
        {"path": "tests/test_generated.py", "content": test},
    ]
    spec = {
        "schemaVersion": "actions.canvas-spec/v2",
        "title": "Knowledge " + kind,
        "visibility": ["app"],
        "bindingIds": ["report"],
        "root": {
            "type": "card",
            "id": "root",
            "title": "Knowledge",
            "children": [{"type": "status", "id": "status", "bindingId": "report"}],
        },
    }
    response = await call(
        session,
        "canvas_apply",
        {
            "appId": app,
            "expectedBase": first,
            "spec": spec,
            "bindings": [{"bindingId": "report", "capabilityId": "action.report"}],
            "dataBindings": [
                {
                    "bindingId": "report",
                    "requirementId": "documents",
                    "provider": provider,
                }
            ],
            "backend": {
                "logicalName": "Installed Knowledge " + kind,
                "files": files,
                "logicalRequirements": [requirement],
            },
            "idempotencyKey": "apply-" + kind,
        },
    )
    for phase in ("buildStatus", "importStatus", "testStatus"):
        require(response.structured_content.get(phase) == "passed", kind + "_" + phase)
    revision = response.structured_content["revisionId"]
    await call(
        session,
        "canvas_release",
        {
            "appId": app,
            "candidateRevision": revision,
            "expectedActive": first,
            "idempotencyKey": "release-" + kind,
        },
    )
    return app, revision


async def run(session, app, inputs, key, expected, *, replay=None):
    opened = await call(session, "canvas_get", {"appId": app})
    ctx = {
        "mode": "generic",
        "bindingId": "report",
        "appSession": opened.meta["actions.appSession"]["token"],
    }
    if replay:
        run_id = replay
        reply = await call(session, "canvas_execution_status", dict(ctx, runId=run_id))
    else:
        submitted = await call(
            session,
            "canvas_dispatch",
            dict(ctx, action="submit", inputs=inputs, idempotencyKey=key),
        )
        run_id = submitted.meta["actions.execution"]["runId"]
        reply = await call(
            session, "canvas_dispatch", dict(ctx, action="execute", runId=run_id)
        )
    state = reply.meta["actions.execution"]
    require(state["state"] == expected, key + "_terminal")
    files = {}
    for item in state["outputs"]:
        handle = item["handle"]
        require(handle not in files, "duplicate_output")
        response = await call(
            session, "canvas_artifact", dict(ctx, runId=run_id, handle=handle)
        )
        files[handle] = response.meta["actions.artifact"]["text"].encode()
    require(bool(files), "empty_outputs")
    return run_id, files


def results(outputs, digest, expected):
    values = []
    proofs = 0
    for data in outputs.values():
        if data.startswith(b"{"):
            value = json.loads(data)
            if set(value) == {"result_json"}:
                values.append(value["result_json"].encode())
            elif "exitCode" in value:
                proofs += 1
                require(
                    isinstance(value["exitCode"], int)
                    and not isinstance(value["exitCode"], bool)
                    and value["exitCode"] == (0 if expected == "completed" else 1),
                    "rcc_exit",
                )
                require(value["artifactDigest"] == digest, "rcc_artifact")
    require(proofs == 1, "rcc_receipt")
    require(len(values) == (1 if expected == "completed" else 0), "payload_count")
    return values[0] if values else None


def download(server, workspace, handle):
    path = "/api/workspaces/" + workspace + "/outputs/" + handle
    with httpx.Client(trust_env=False, timeout=15, base_url=server.origin) as client:
        auth = {"Authorization": "Bearer " + server.key}
        require(client.get(path).status_code == 403, "anonymous_output")
        require(
            client.get(
                path, headers={"Authorization": "Bearer wrong-synthetic-key"}
            ).status_code
            == 403,
            "wrong_key_output",
        )
        require(
            client.get(path.replace(workspace, str(uuid4())), headers=auth).status_code
            == 404,
            "foreign_output",
        )
        with client.stream("GET", path, headers=auth) as response:
            require(
                response.status_code == 200, "get_output_" + str(response.status_code)
            )
            require(
                response.headers.get("cache-control") == "no-store", "cache_control"
            )
            require(
                response.headers.get("x-content-type-options") == "nosniff", "sniffing"
            )
            size = int(response.headers["content-length"])
            require(0 <= size <= 65536, "bounded_download")
            data = bytearray()
            for chunk in response.iter_bytes(chunk_size=8192):
                require(len(data) + len(chunk) <= size, "excess_output")
                data.extend(chunk)
            require(len(data) == size, "short_output")
            return bytes(data)


def exercise(server, scope, provider, requirements, revision, rcc_digest, out):
    workspace = scope["workspace_id"]

    async def operate(fn, *args, **kwargs):
        async with server.mcp() as session:
            return await fn(session, *args, **kwargs)

    apps = {}
    with server.running():
        for kind in ("ingest", "search"):
            out["phase"] = "author_" + kind
            apps[kind] = asyncio.run(
                operate(author, kind, provider, requirements[kind])
            )
    for kind, (app, rev) in apps.items():
        out["phase"] = "grant_" + kind
        server.grant(
            dict(
                scope,
                operation="authorize-exact-deployment",
                target="deployment",
                request_id="knowledge-" + kind,
                deployment={
                    "workspace_id": workspace,
                    "deployment_id": app,
                    "revision_id": rev,
                },
                run_permissions=["execute", "read", "cancel"],
                queue_permissions=["work_items.read", "work_items.artifact.read"],
            )
        )
    snapshots = {}

    def invoke(kind, inputs, key, expected="completed", restart=False):
        out["phase"] = ("restart_" if restart else "") + key
        run_id, files = asyncio.run(
            operate(
                run,
                apps[kind][0],
                inputs,
                key,
                expected,
                replay=snapshots[key][0] if restart else None,
            )
        )
        for handle, data in files.items():
            require(download(server, workspace, handle) == data, "http_mcp_bytes")
        if restart:
            require(snapshots[key] == (run_id, files), "retained_bytes")
        else:
            snapshots[key] = (run_id, files)
        return results(files, rcc_digest, expected)

    def read(restart):
        source = json.loads(
            invoke("ingest", {"fail": False}, "ingest", restart=restart)
        )
        handle = source["corpusHandle"]
        corpus = download(server, workspace, handle)
        pages = []
        for offset in (0, 1):
            inputs = dict(
                ingestion_handle=handle,
                query="orchid",
                offset=offset,
                limit=1,
                fail=False,
            )
            page = invoke("search", inputs, "page" + str(offset), restart=restart)
            parsed = json.loads(page)
            require(
                parsed["ingestionHandle"] == handle
                and parsed["corpusDigest"]
                == "sha256:" + hashlib.sha256(corpus).hexdigest()
                and parsed["revision"] == revision,
                "lineage",
            )
            pages.append(page)
        invoke("search", dict(inputs, fail=True), "failed", "failed", restart=restart)
        return pages, handle

    with server.running():
        before, handle = read(False)
    # A correct API key is insufficient after the saved owner's exact
    # deployment read grant is revoked. Keep the other deployment readable.
    out["phase"] = "revoke_read"
    app, revision_id = apps["search"]
    target = dict(
        scope,
        target="deployment",
        deployment={
            "workspace_id": workspace,
            "deployment_id": app,
            "revision_id": revision_id,
        },
        run_permissions=["read"],
    )
    server.grant(dict(target, operation="revoke", request_id="remove-search-read"))
    protected = next(iter(snapshots["page0"][1]))
    with server.running():
        with httpx.Client(
            trust_env=False, timeout=15, base_url=server.origin
        ) as client:
            denied = client.get(
                f"/api/workspaces/{workspace}/outputs/{protected}",
                headers={"Authorization": "Bearer " + server.key},
            )
            require(
                denied.status_code == 404, "revoked_read_" + str(denied.status_code)
            )
        download(server, workspace, handle)
    out["phase"] = "restore_read"
    server.grant(
        dict(
            target,
            operation="authorize-exact-deployment",
            request_id="restore-search-read",
        )
    )
    with server.running():
        after, retained = read(True)
        require(retained == handle, "ingestion_handle_changed")
        fresh = invoke(
            "search",
            dict(
                ingestion_handle=handle, query="orchid", offset=0, limit=1, fail=False
            ),
            "fresh-after-restart",
        )
        require(fresh == before[0], "fresh_search_changed")
    require(len({entry[0] for entry in snapshots.values()}) == 5, "distinct_runs")
    out["inventory"] = validate_restart(before, after, hits(), max_bytes=65536)
    out["runs"] = [
        {"case": k, "run": v[0], "outputs": len(v[1])} for k, v in snapshots.items()
    ]
    out["phase"] = "retained"
    out["authorization"] = {
        "anonymous": 403,
        "wrong_key": 403,
        "foreign_workspace": 404,
        "revoked_same_identity": 404,
        "restored_same_identity": 200,
        "owner": 200,
    }
    out["fresh_search_matches"] = True


def check_tree(binary: Path, expected: str) -> None:
    require(packaged_tree_sha256(binary.parent) == expected, "bundle_tree_mismatch")


def bind_build(args, result):
    require(sys.platform == "linux", "requires_linux")
    require(re.fullmatch(r"[0-9a-f]{40}", args.source_sha) is not None, "source_sha")
    paths = {
        "frozen": PACKAGE / "dist/action-server/action-server",
        "go-wrapper": PACKAGE / "dist/final/action-server",
    }
    hashes = {key: digest(path) for key, path in paths.items()}
    binding = validate_build_manifest(
        args.build_manifest, PACKAGE, args.source_sha, paths, hashes
    )
    raw = args.build_manifest.read_bytes()
    require(
        hashlib.sha256(raw).hexdigest() == binding["manifest_sha256"],
        "manifest_changed",
    )
    tree = json.loads(raw)["artifacts"]["frozen"]["frozen_package_tree_sha256"]
    binary = paths["frozen"]
    check_tree(binary, tree)
    result.update(build=binding, binary_sha256=hashes["frozen"], tree_sha256=tree)
    return binary, tree


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source-sha", required=True)
    parser.add_argument("--build-manifest", type=Path, required=True)
    parser.add_argument("--receipt", type=Path, required=True)
    prep = parser.add_mutually_exclusive_group(required=True)
    prep.add_argument(
        "--rcc",
        type=Path,
        help="Prepare a new private local RCC environment with the pinned binary.",
    )
    prep.add_argument(
        "--prepared-rcc",
        type=Path,
        help="Reuse a trusted local preparation for the exact fixture package.",
    )
    args = parser.parse_args(argv)
    if args.receipt.exists() or args.receipt.is_symlink():
        parser.error("select a new receipt path")
    result = {"status": "FAIL", "phase": "bind", "machine": platform.machine()}
    previous = os.umask(0o077)
    try:
        binary, tree = bind_build(args, result)
        result["phase"] = "prepare"
        with tempfile.TemporaryDirectory(prefix="knowledge-local-") as directory:
            root = Path(directory).resolve()
            data = root / "runtime"
            data.mkdir()
            package = (PLAN / "package.yaml").read_bytes()
            if args.prepared_rcc:
                prepared = args.prepared_rcc.resolve(strict=True)
            else:
                rcc = args.rcc.resolve(strict=True)
                verify_rcc(
                    rcc,
                    RCC_VERSION.removeprefix("v"),
                    rcc_asset_name(sys.platform, platform.machine()),
                )
                prepared = prepare_rcc(root, rcc, package_bytes=package)
            env = load_prepared_rcc_environment(prepared)
            require(env.rcc_version == RCC_VERSION, "rcc_version")
            require(
                env.package_yaml_digest
                == "sha256:" + hashlib.sha256(package).hexdigest(),
                "rcc_manifest",
            )
            result.update(
                prepared_sha256=digest(prepared),
                package_digest=env.package_yaml_digest,
                rcc_version=env.rcc_version,
                rcc_artifact=env.build_identity.artifact_digest,
            )
            child_env = {
                key: os.environ[key]
                for key in ("PATH", "LANG", "LC_ALL")
                if key in os.environ
            }
            child_env.update(
                HOME=str(root),
                ACTIONS_HOME=str(root / "actions"),
                ROBOTS_HOME=str(root / "robots"),
                TMPDIR=str(root),
                ACTIONS_SKIP_UPDATE_CHECK="1",
                DO_NOT_TRACK="1",
                OMP_NUM_THREADS="1",
            )
            server = DecisionsRuntime(
                binary,
                root,
                data,
                child_env,
                secrets.token_urlsafe(32),
                60,
                db_filename="server.db",
            )
            result["phase"] = "configure"
            scope = configure(server, prepared)
            result["phase"] = "provision"
            provider, requirements, revision = setup(server, scope["workspace_id"])
            exercise(
                server,
                scope,
                provider,
                requirements,
                revision,
                env.build_identity.artifact_digest,
                result,
            )
            require(
                digest(prepared) == result["prepared_sha256"],
                "prepared_receipt_changed",
            )
        result["phase"] = "recheck_bundle"
        check_tree(binary, tree)
        result.update(status="PASS", phase="retained")
    except Exception as exc:
        # Never print an HTTP response, operator request, temporary key or log.
        result["failure"] = (
            str(exc) if isinstance(exc, AcceptanceFailure) else type(exc).__name__
        )
    finally:
        os.umask(previous)
        args.receipt.parent.mkdir(parents=True, exist_ok=True)
        with args.receipt.open("x", encoding="utf-8") as receipt:
            json.dump(result, receipt, indent=2)
            receipt.write("\n")
    return 0 if result["status"] == "PASS" else 1


if __name__ == "__main__":
    raise SystemExit(main())
