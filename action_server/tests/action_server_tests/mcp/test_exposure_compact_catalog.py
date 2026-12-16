"""Synthetic compact/direct projection through the Runtime SDK surface."""
import json
from types import SimpleNamespace

import pytest
from action_server_tests.mcp.test_alias_history import _action
from action_server_tests.mcp.test_exposure_profile import client_for, rpc

from actions.server.mcp._exposure import ExposureView, StaticBearer
from actions.server.mcp.setup_mcp_server_v2 import McpServerSetupHelper


def source(calls, *, compact, swap=False):
    helper = McpServerSetupHelper(compact_discovery=compact)
    for package, alias, description in (
        ("one", "other_lookup" if swap else "safe_lookup", "allowed-description"),
        (
            "two",
            "safe_lookup" if swap else "private_lookup",
            "hidden-package-metadata-canary",
        ),
    ):

        async def invoke(*, inputs, headers, cookies, _package=package, **_kwargs):
            calls.append((_package, inputs, headers, cookies))
            return "result-" + _package

        action = _action(
            package,
            "lookup",
            options={"read_only_hint": True, "destructive_hint": False},
        )
        helper.register_action(
            invoke,
            SimpleNamespace(name=package),
            action,
            alias,
            description,
            tool_name=alias,
        )
    return helper


def projection(client, name, arguments):
    response = rpc(client, "tools/call", name=name, arguments=arguments)
    assert response.status_code == 200
    payload = response.json()["result"]
    return payload, json.loads(payload["content"][0]["text"])


@pytest.mark.parametrize("compact", [False, True])
def test_profile_catalog_only_contains_approved_package_and_rejects_stale_calls(
    compact,
):
    calls = []
    helper = source(calls, compact=compact)
    view = ExposureView(
        helper,
        source_id="one",
        profile="receipts",
        hostname="receipts.example.test",
        names=frozenset({"lookup"}),
        auth=StaticBearer("test-Bearer-token-isolated-412346782"),
    )
    with client_for(view) as client:
        tools = rpc(client, "tools/list").json()["result"]["tools"]
        names = {tool["name"] for tool in tools}
        assert {"catalog_search", "catalog_describe", "catalog_call"} <= names
        assert ("safe_lookup" in names) is (not compact)
        assert "private_lookup" not in names
        assert "hidden-package-metadata-canary" not in json.dumps(tools)
        _, search = projection(client, "catalog_search", {"query": ""})
        assert [entry["name"] for entry in search["results"]] == ["safe_lookup"]
        assert [entry["package"] for entry in search["results"]] == ["one"]
        assert "hidden-package-metadata-canary" not in json.dumps(search)
        _, hidden_search = projection(
            client, "catalog_search", {"query": "hidden-package-metadata-canary"}
        )
        assert hidden_search["results"] == []
        revision = search["revision"]
        _, describe = projection(
            client,
            "catalog_describe",
            {"names": ["safe_lookup", "private_lookup"], "revision": revision},
        )
        assert [entry["name"] for entry in describe["results"]] == ["safe_lookup"]
        assert describe["missing"] == ["private_lookup"]
        assert "hidden-package-metadata-canary" not in json.dumps(describe)
        _, stale_description = projection(
            client,
            "catalog_describe",
            {"names": ["safe_lookup"], "revision": "wrong-revision"},
        )
        assert stale_description["stale"] and not stale_description["results"]
        result, stale = projection(
            client,
            "catalog_call",
            {"name": "safe_lookup", "revision": "wrong-revision", "arguments": {}},
        )
        assert result["isError"] and stale["stale"]
        result, denied = projection(
            client,
            "catalog_call",
            {"name": "private_lookup", "revision": revision, "arguments": {}},
        )
        assert result["isError"] and "unavailable" in denied["error"].lower()
        assert calls == []
        response = rpc(
            client,
            "tools/call",
            name="catalog_call",
            arguments={"name": "safe_lookup", "revision": revision, "arguments": {}},
            headers={"Cookie": "test=synthetic", "X-Action-Context": "synthetic"},
        )
        assert "result-one" in response.text
        direct = rpc(client, "tools/call", name="safe_lookup", arguments={})
        assert "result-one" in direct.text
        assert calls == [("one", {}, {}, {}), ("one", {}, {}, {})]
        assert (
            "result-two"
            not in rpc(client, "tools/call", name="private_lookup", arguments={}).text
        )


@pytest.mark.parametrize("compact", [False, True])
def test_alias_reassignment_cannot_capture_a_previously_approved_name(compact):
    calls = []
    helper = source(calls, compact=compact)
    view = ExposureView(
        helper,
        source_id="one",
        profile="receipts",
        hostname="receipts.example.test",
        names=frozenset({"lookup"}),
        auth=StaticBearer("test-Bearer-token-isolated-412346782"),
    )
    with client_for(view) as client:
        _, initial = projection(client, "catalog_search", {"query": ""})
        old_revision = initial["revision"]
        helper.publish_validated_catalog(source(calls, compact=compact, swap=True))
        _, updated = projection(client, "catalog_search", {"query": ""})
        assert updated["revision"] != old_revision
        assert updated["results"] == []
        _, old = projection(
            client,
            "catalog_call",
            {"name": "safe_lookup", "revision": old_revision, "arguments": {}},
        )
        assert old["stale"]
        response = rpc(client, "tools/call", name="safe_lookup", arguments={})
        assert "result-two" not in response.text
        assert calls == []


def test_profiles_do_not_share_compact_projection():
    calls = []
    helper = source(calls, compact=True)

    def profile(package):
        return ExposureView(
            helper,
            source_id=package,
            profile="receipts",
            hostname="receipts.example.test",
            names=frozenset({"lookup"}),
            auth=StaticBearer("test-Bearer-token-isolated-412346782"),
        )

    with client_for(profile("one")) as first, client_for(profile("two")) as second:
        _, one = projection(first, "catalog_search", {"query": ""})
        _, two = projection(second, "catalog_search", {"query": ""})
        assert [entry["name"] for entry in one["results"]] == ["safe_lookup"]
        assert [entry["name"] for entry in two["results"]] == ["private_lookup"]
        assert "hidden-package-metadata-canary" not in json.dumps(one)
        assert "allowed-description" not in json.dumps(two)
        _, denied = projection(
            first,
            "catalog_call",
            {"name": "private_lookup", "revision": one["revision"], "arguments": {}},
        )
        assert "unavailable" in denied["error"].lower()
        assert not calls
