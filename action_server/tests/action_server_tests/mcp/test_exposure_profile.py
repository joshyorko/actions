"""Real stateless Runtime MCP dispatch with an isolated, synthetic listener."""

import asyncio
from types import SimpleNamespace

import pytest
from action_server_tests.mcp.test_alias_history import _action
from starlette.testclient import TestClient

from actions.server.mcp.setup_mcp_server_v2 import McpServerSetupHelper


def catalog(calls):
    helper = McpServerSetupHelper()

    def register(package, name, options=None, description=None):
        async def invoke(**kwargs):
            calls.append((package, name, kwargs["headers"], kwargs["cookies"]))
            return f"result-{name}"

        helper.register_action(
            invoke,
            SimpleNamespace(name=package),
            _action(package, name, options=options),
            name,
            description or name,
        )

    register("one", "hello")
    register("one", "excluded")
    register("two", "hidden")
    register("one", "read", {"kind": "resource", "uri": "example://public/data"})
    register("one", "template", {"kind": "resource", "uri": "example://public/{item}"})
    register("two", "secret", {"kind": "resource", "uri": "example://public/reserved"})
    register("one", "welcome", {"kind": "prompt"})
    register("two", "forbidden", {"kind": "prompt"})
    return helper, register


def profile(helper, **kwargs):
    from actions.server.mcp._exposure import ExposureView, StaticBearer

    return ExposureView(
        helper,
        source_id="one",
        profile="receipts",
        hostname="receipts.example.test",
        names=frozenset({"hello", "read", "template", "welcome"}),
        auth=kwargs.pop("auth", StaticBearer("test-Bearer-token-isolated-412346782")),
        **kwargs,
    )


def rpc(
    client,
    method,
    *,
    token="test-Bearer-token-isolated-412346782",
    headers=None,
    **params,
):
    return client.post(
        "/mcp",
        headers={
            "Accept": "application/json, text/event-stream",
            "Mcp-Protocol-Version": "2026-07-28",
            "Mcp-Method": method,
            "Authorization": f"Bearer {token}",
            **({"Mcp-Name": params["name"]} if "name" in params else {}),
            **({"Mcp-Name": params["uri"]} if "uri" in params else {}),
            **(headers or {}),
        },
        json={
            "jsonrpc": "2.0",
            "id": 4,
            "method": method,
            "params": {
                **params,
                "_meta": {
                    "io.modelcontextprotocol/protocolVersion": "2026-07-28",
                    "io.modelcontextprotocol/clientCapabilities": {},
                },
            },
        },
    )


def client_for(view):
    return TestClient(
        view, base_url="https://receipts.example.test", follow_redirects=False
    )


def test_public_projection_guessed_ids_and_credentials():
    calls = []
    helper, _ = catalog(calls)
    view = profile(helper)
    with client_for(view) as client:
        assert rpc(client, "tools/list", token="owner-key").status_code == 401
        result = rpc(client, "tools/list").json()["result"]
        names = {t["name"] for t in result["tools"]}
        assert names == {"hello", "catalog_call", "catalog_search", "catalog_describe"}
        for method, key, allowed in (
            ("resources/list", "resources", "read"),
            ("resources/templates/list", "resourceTemplates", "template"),
            ("prompts/list", "prompts", "welcome"),
        ):
            assert [v["name"] for v in rpc(client, method).json()["result"][key]] == [
                allowed
            ]
        for name in ("hidden", "excluded", "capability_invoke", "work_items_claim"):
            reply = rpc(client, "tools/call", name=name, arguments={}).json()
            assert "error" in reply or reply["result"]["isError"]
        assert (
            "error"
            in rpc(client, "resources/read", uri="example://public/reserved").json()
        )
        assert "error" in rpc(client, "prompts/get", name="forbidden").json()
        assert "error" in rpc(client, "tasks/list").json()
        assert not calls
        h = {
            "Cookie": "auth=synthetic",
            "X-Action-Context": "synthetic",
            "X-Action-Invocation-Context": "synthetic",
            "Cf-Access-Client-Secret": "synthetic",
            "X-Actions-Async-Callback": "https://private.test",
        }
        assert (
            "result-hello"
            in rpc(client, "tools/call", name="hello", arguments={}, headers=h).text
        )
        assert (
            "result-read"
            in rpc(client, "resources/read", uri="example://public/data").text
        )
        assert (
            "result-template"
            in rpc(client, "resources/read", uri="example://public/another").text
        )
        assert "result-welcome" in rpc(client, "prompts/get", name="welcome").text
        assert calls == [
            ("one", name, {}, {}) for name in ("hello", "read", "template", "welcome")
        ]


def test_public_exact_surface_auth_before_body():
    helper, _ = catalog([])
    view = profile(helper)

    async def run():
        for path, raw, host, method, status in [
            ("/api/runs", b"/api/runs", b"receipts.example.test", "GET", 404),
            ("/mcp", b"/m%63p", b"receipts.example.test", "POST", 404),
            ("/mcp", b"/mcp", b"spoof.test", "POST", 404),
            ("/mcp/", b"/mcp/", b"receipts.example.test", "POST", 404),
            ("/mcp", b"/mcp", b"receipts.example.test", "OPTIONS", 405),
            ("/mcp", b"/mcp", b"receipts.example.test", "POST", 401),
        ]:
            sent = []

            async def send(msg):
                sent.append(msg)

            async def receive():
                pytest.fail("denied request body was read")

            await view(
                {
                    "type": "http",
                    "method": method,
                    "headers": [
                        (b"host", host),
                        (b"x-forwarded-host", b"receipts.example.test"),
                    ],
                    "path": path,
                    "raw_path": raw,
                },
                receive,
                send,
            )
            assert sent[0]["status"] == status

    asyncio.run(run())


def test_policy_withholds_new_or_changed_contract_and_revoked_lease():
    calls = []
    helper, register = catalog(calls)
    now = [500.0]
    view = profile(helper, ttl=10, clock=lambda: now[0], monotonic=lambda: now[0])
    with client_for(view) as client:
        first = rpc(client, "tools/list").json()["result"]
        register("one", "future")
        assert "future" not in rpc(client, "tools/list").text
        next(
            t for t in helper._catalog.tools if t.name == "hello"
        ).description = "different"
        second = rpc(client, "tools/list").json()["result"]
        assert not any(tool["name"] == "hello" for tool in second["tools"])
        assert first["_meta"] != second["_meta"]
        rpc(client, "tools/call", name="hello", arguments={})
        assert not calls
        now[0] = 510.0
        assert rpc(client, "tools/list").status_code == 403
        now[0] = 500.0
        assert rpc(client, "tools/list").status_code == 403
