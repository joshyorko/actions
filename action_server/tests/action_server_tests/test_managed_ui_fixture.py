"""Generate private synthetic UI contract cases through the real managed HTTP router."""
import json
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


def test_real_managed_read_fixtures(reviewed):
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
    with db.transaction():
        for kind, subject in [
            ("workspace", workspace),
            ("reference", reference_grant_subject(scope.deployment)),
        ]:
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
    capabilities = client.get(
        API_PREFIX + "/capabilities", params={"workspace_id": workspace}
    )
    queues = client.post(
        API_PREFIX + "/operations",
        json={"operation": "queues.list", "workspace_id": workspace, "limit": 50},
    )
    assert capabilities.status_code == 200, capabilities.text
    assert queues.status_code == 200, queues.text
    queue = queues.json()["result"]["queues"][0]["queue"]
    items = client.post(
        API_PREFIX + "/operations",
        json={"operation": "items.list", "queue": queue, "limit": 50},
    )
    assert items.status_code == 200, items.text
    item_id = items.json()["result"]["items"][0]["id"]
    item = client.post(
        API_PREFIX + "/operations",
        json={"operation": "items.get", "queue": queue, "item_id": item_id},
    )
    assert item.status_code == 200, item.text
    assert item.json()["result"]["item"]["id"] == item_id
    assert capabilities.json()["permissions"] == [Permission.READ.value]
    with db.transaction():
        db.delete_where(FoundryAccessGrant, "principal_id = ?", [actor.principal_id])
    revoked = client.post(
        API_PREFIX + "/operations",
        json={"operation": "items.get", "queue": queue, "item_id": item_id},
    )
    assert revoked.status_code == 403
    assert revoked.json()["error"]["code"] == "forbidden"
