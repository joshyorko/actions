import json
import threading
import time
from hashlib import sha256
from uuid import uuid4

from action_server_tests import test_generated_knowledge as fixture_source
from action_server_tests.test_generated_knowledge import admit_search, publish_generated
from fastapi import FastAPI
from fastapi.testclient import TestClient

from actions.server._models import Run, RunStatus
from actions.server.foundry.run_output_transport import create_run_output_transport
from actions.server.managed_work_items.authorization import bearer_authenticator
from actions.server.managed_work_items.contracts import ManagedCaller
from actions.server.run_outputs.models import RunAttempt, RunOutput
from actions.server.run_outputs.service import _one
from actions.server.run_outputs.transport import install_run_output_transport
from actions.server.run_outputs.types import output_id_from_handle

pytest_plugins = ["action_server_tests.foundry_fixtures"]
provider = fixture_source.provider
knowledge = fixture_source.knowledge
local = fixture_source.local
generated_knowledge = fixture_source.generated_knowledge

OWNER = {"Authorization": "Bearer u12-synthetic-owner"}


def _publish(g, prepared):
    owner, caller, wrapper, refs, result = publish_generated(g, prepared)
    with wrapper.bind_logical_execution(g.execution, prepared):
        wrapper.publish(g.actor, g.fence, refs, result)
    return owner, caller, _one(g.db, Run, g.fence.run_id)


def test_retained_knowledge_is_inspectable_and_workspace_scoped_through_transport(
    generated_knowledge, monkeypatch
):
    g = generated_knowledge
    ingestion = g.execution.prepare(
        g.actor, g.fence, cancelled=threading.Event(), deadline=time.monotonic() + 20
    )
    ingestion_released = False
    ingestion_evidence = ingestion.knowledge[0].evidence
    corpus_handle = ingestion_evidence.corpus_handle
    try:
        _publish(g, ingestion)
        source_run = _one(g.db, Run, ingestion_evidence.source_fence.run_id)
        source_output = _one(g.db, RunOutput, output_id_from_handle(corpus_handle))
        source_attempt = _one(g.db, RunAttempt, source_output.run_attempt_id)
        assert source_run.status == RunStatus.PASSED
        assert source_attempt.state == "succeeded"
        assert source_attempt.epoch == ingestion_evidence.source_fence.epoch
        assert source_output.state == "final"
        assert source_output.workspace_id == str(g.workspace.root)
        assert source_output.run_id == source_run.id
        assert source_output.digest == ingestion_evidence.corpus_digest

        g.execution.release(ingestion)
        ingestion_released = True
        admit_search(g, corpus_handle)
        search_prepared = g.execution.prepare(
            g.actor,
            g.fence,
            cancelled=threading.Event(),
            deadline=time.monotonic() + 20,
        )
        try:
            context = json.loads(search_prepared.context)
            result_json = context["lookups"][0]["result"]["result_json"]
            assert json.loads(result_json)["hits"][0]["text"] == (
                "Retained synthetic document"
            )
            owner, caller, search_run = _publish(g, search_prepared)
            assert search_run.status == RunStatus.PASSED
            assert owner.ticket(caller, search_run) is not None
            receipt = json.loads(search_run.result)["result"]["logicalReads"]
            knowledge = receipt["operations"][0]["knowledge"]
            assert knowledge["corpusHandle"] == corpus_handle
            assert knowledge["corpusDigest"] == source_output.digest
            assert knowledge["corpusOutput"] == source_output.name
            assert knowledge["sourceFence"]["run_id"] == source_run.id
            assert knowledge["sourceFence"]["attempt_id"] == source_attempt.id

            auth = bearer_authenticator(
                "u12-synthetic-owner", ManagedCaller(actor=g.actor)
            )
            app = FastAPI()
            install_run_output_transport(
                app, create_run_output_transport(g.outputs, auth), []
            )
            opened = []
            original_open = g.blobs.open

            def observe_open(*args, **kwargs):
                opened.append(True)
                return original_open(*args, **kwargs)

            monkeypatch.setattr(g.blobs, "open", observe_open)
            path = f"/api/workspaces/{g.workspace.root}/outputs/{corpus_handle}"
            with TestClient(app) as client:
                retained = client.get(path, headers=OWNER)
                assert retained.status_code == 200
                assert retained.headers["cache-control"] == "no-store"
                assert retained.headers["x-content-type-options"] == "nosniff"
                assert int(retained.headers["content-length"]) == source_output.size
                assert sha256(retained.content).hexdigest() == source_output.digest[7:]
                assert b"Retained synthetic document" in retained.content
                assert opened == [True]

                opened.clear()
                foreign_workspace = str(uuid4())
                assert foreign_workspace != str(g.workspace.root)
                denied = client.get(
                    f"/api/workspaces/{foreign_workspace}/outputs/{corpus_handle}",
                    headers=OWNER,
                )
            assert denied.status_code == 404
            assert denied.text == "Output unavailable or access denied"
            assert opened == []
        finally:
            g.execution.release(search_prepared)
    finally:
        if not ingestion_released:
            g.execution.release(ingestion)
