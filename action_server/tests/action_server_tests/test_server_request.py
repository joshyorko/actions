import json

import pytest

from actions.server._selftest import ActionServerClient, ActionServerProcess


@pytest.mark.integration_test
def test_issue_167_access_headers(
    action_server_process: ActionServerProcess,
    client: ActionServerClient,
):
    from action_server_tests.fixtures import get_in_resources

    pack = get_in_resources("no_conda", "check_headers")
    action_server_process.start(
        cwd=pack,
        actions_sync=True,
        db_file="server.db",
        lint=True,
    )

    found = client.post_get_str(
        "api/actions/check-headers/check-headers/run",
        {"name": "Foo"},
        headers={"header1": "value-header1"},
        cookies=dict(cookie1="foo", cookie2="bar"),
    )
    found = json.loads(json.loads(found))
    assert "cookies" in found
    assert "headers" in found

    headers = found["headers"]
    assert headers["HEADER1"] == "value-header1"

    cookies = found["cookies"]
    assert cookies == dict(COOKIE1="foo", COOKIE2="bar")


@pytest.mark.integration_test
def test_invocation_envelope_cannot_replace_action_request_id(
    action_server_process: ActionServerProcess, client: ActionServerClient
):
    import actions_http
    from action_server_tests.fixtures import get_in_resources

    from actions.server._settings import (
        HEADER_ACTION_INVOCATION_CONTEXT,
        HEADER_ACTIONS_REQUEST_ID,
    )

    action_server_process.start(
        cwd=get_in_resources("no_conda", "check_headers"),
        actions_sync=True,
        db_file="server.db",
        lint=True,
    )
    path = "api/actions/check-headers/check-headers/run"
    headers = {
        HEADER_ACTION_INVOCATION_CONTEXT: "{}",
        HEADER_ACTIONS_REQUEST_ID: "transport-id",
    }
    valid = {"body": {"name": "Fixture"}}
    before = client.get_json("api/runs/summary")
    refused = actions_http.post(
        client.build_full_url(path),
        headers=headers,
        json={**valid, HEADER_ACTIONS_REQUEST_ID: "body-id"},
        **client.requests_kwargs(),
    )
    assert refused.status_code == 422
    assert client.get_json("api/runs/summary") == before

    # The valid envelope must preserve the transport value through worker IPC.
    observed = json.loads(json.loads(client.post_get_str(path, valid, headers=headers)))
    assert observed["headers"][HEADER_ACTIONS_REQUEST_ID.upper()] == "transport-id"
    assert len(client.get_json("api/runs/summary")) == len(before) + 1
