"""Generate private synthetic UI contract cases through the real managed HTTP router."""
import json
from pathlib import Path
from uuid import uuid4

from action_server_tests import test_invoice_review as fixtures
from fastapi import FastAPI
from fastapi.testclient import TestClient

from actions.server.foundry.models import FoundryAccessGrant
from actions.server.foundry.sql_authorization import reference_grant_subject
from actions.server.managed_work_items.api import create_router
from actions.server.managed_work_items.authorization import (
    SqlQueueAuthorization,
    bearer_authenticator,
)
from actions.server.managed_work_items.contracts import (
    API_PREFIX,
    ManagedCaller,
    Permission,
)
from actions.server.managed_work_items.sql_service import SQLManagedWorkItemsService

pytest_plugins = ["action_server_tests.foundry_fixtures"]
provider = fixtures.provider
postgresql_database = fixtures.postgresql_database
reviewed = fixtures.reviewed


def _ui_contract(workspace, capabilities, queues, items, item):
    queue_rows = queues["result"]["queues"]
    item_rows = items["result"]["items"]
    queue_refs = [row["queue"] for row in queue_rows]
    return {
        "capabilities": {
            key: capabilities[key]
            for key in (
                "schema_version",
                "runtime_version",
                "sdk_version",
                "backend",
                "modes",
                "operations",
                "permissions",
                "time_authority",
            )
        },
        "workspace_matches": capabilities["workspace_id"] == workspace,
        "queues": [
            {
                "label": row["label"],
                "mode": row["mode"],
                "counts": row["counts"],
                "permissions": row["permissions"],
                "workspace_bound": (
                    row["queue"]["workspace_id"] == workspace
                    and row["queue"]["deployment"]["workspace_id"] == workspace
                ),
            }
            for row in queue_rows
        ],
        "items": [
            {
                "business_state": row["business_state"],
                "queue_state": row["queue_state"],
                "visible_queue_matches": row["queue"] in queue_refs,
                "parent_present": row["parent_id"] is not None,
                "run_count": len(row["run_ids"]),
                "child_count": len(row["child_ids"]),
                "review_present": row["review_id"] is not None,
            }
            for row in item_rows
        ],
        "inspected_item": {
            "business_state": item["business_state"],
            "queue_state": item["queue_state"],
            "same_list_item": item["id"]
            == next((row["id"] for row in item_rows), None),
            "visible_queue_matches": item["queue"] in queue_refs,
            "parent_present": item["parent_id"] is not None,
            "run_count": len(item["run_ids"]),
            "child_count": len(item["child_ids"]),
            "review_present": item["review_id"] is not None,
        },
    }


def test_frontend_fixture_matches_real_granted_and_revoked_handler_contract(reviewed):
    fixture_path = (
        Path(__file__).resolve().parents[2]
        / "frontend/__tests__/fixtures/managed-ui.json"
    )
    fixture = json.loads(fixture_path.read_text())
    db, _, _, reviews, actor, scope, handle, _ = reviewed
    proposal = reviews.offer(actor, scope, handle)
    reviews.decide(actor, scope, proposal, "approve")
    service = SQLManagedWorkItemsService(reviews, SqlQueueAuthorization(db))
    app = FastAPI()
    app.include_router(
        create_router(
            service,
            bearer_authenticator("synthetic-reader", ManagedCaller(actor=actor)),
        )
    )
    client = TestClient(app, headers={"Authorization": "Bearer synthetic-reader"})
    workspace = str(scope.application.workspace_id)

    denied = client.get(
        API_PREFIX + "/capabilities", params={"workspace_id": workspace}
    )
    assert denied.status_code == 403
    assert denied.json() == fixture["denied"]

    with db.transaction():
        for kind, subject in (
            ("workspace", workspace),
            ("reference", reference_grant_subject(scope.deployment)),
        ):
            db.insert(
                FoundryAccessGrant(
                    str(uuid4()),
                    workspace,
                    actor.principal_id,
                    kind,
                    subject,
                    json.dumps([Permission.READ.value]),
                )
            )

    capabilities_response = client.get(
        API_PREFIX + "/capabilities", params={"workspace_id": workspace}
    )
    queues_response = client.post(
        API_PREFIX + "/operations",
        json={"operation": "queues.list", "workspace_id": workspace, "limit": 50},
    )
    assert capabilities_response.status_code == queues_response.status_code == 200
    capabilities = capabilities_response.json()
    queues = queues_response.json()
    assert queues["operation"] == fixture["queues"]["operation"]
    assert queues["schema_version"] == fixture["queues"]["schema_version"]
    queue_ref = queues["result"]["queues"][0]["queue"]
    items_response = client.post(
        API_PREFIX + "/operations",
        json={"operation": "items.list", "queue": queue_ref, "limit": 50},
    )
    assert items_response.status_code == 200
    items = items_response.json()
    item_id = items["result"]["items"][0]["id"]
    item_response = client.post(
        API_PREFIX + "/operations",
        json={"operation": "items.get", "queue": queue_ref, "item_id": item_id},
    )
    assert item_response.status_code == 200
    item = item_response.json()["result"]["item"]

    assert workspace == capabilities["workspace_id"]
    assert fixture["capabilities"]["backend"] == "sqlite"
    assert capabilities["backend"] == db.backend_name
    fixture["capabilities"]["backend"] = db.backend_name
    assert fixture["workspace"] == fixture["capabilities"]["workspace_id"]
    assert _ui_contract(workspace, capabilities, queues, items, item) == _ui_contract(
        fixture["workspace"],
        fixture["capabilities"],
        fixture["queues"],
        fixture["items"],
        fixture["item"]["result"]["item"],
    )

    # A separate worker owns the claim. The browser reader has no worker ID
    # or claim authority and only reads the same item again.
    worker = str(uuid4())
    claim = reviews.queue(scope).reserve_item_fenced(item_id, worker, lease_seconds=60)
    observed = client.post(
        API_PREFIX + "/operations",
        json={"operation": "items.get", "queue": queue_ref, "item_id": item_id},
    )
    assert observed.status_code == 200
    current = observed.json()["result"]["item"]
    assert current["queue_state"] == "IN_PROGRESS"
    assert current["claim"] == {
        "queue": queue_ref,
        "item_id": item_id,
        "owner_id": worker,
        "epoch": claim.epoch,
    }
    assert current["delivery_count"] == claim.epoch
    assert int(current["lease_deadline_ms"]) > 0
    assert current["review_id"] == item["review_id"]
    assert "items.claim" not in capabilities["operations"]

    with db.transaction():
        db.delete_where(FoundryAccessGrant, "principal_id = ?", [actor.principal_id])
    revoked = client.post(
        API_PREFIX + "/operations",
        json={"operation": "items.get", "queue": queue_ref, "item_id": item_id},
    )
    assert revoked.status_code == 403
    assert revoked.json()["error"]["code"] == "forbidden"
