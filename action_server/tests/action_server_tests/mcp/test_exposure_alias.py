from types import SimpleNamespace

from action_server_tests.mcp.test_alias_history import _action
from action_server_tests.mcp.test_exposure_profile import client_for, rpc

from actions.server.mcp._exposure import ExposureView, StaticBearer
from actions.server.mcp.catalog import BUILTIN_TOOL_NAMES
from actions.server.mcp.setup_mcp_server_v2 import McpServerSetupHelper


def test_legacy_reserved_alias_remains_callable():
    calls = []

    async def invoke(**kwargs):
        calls.append("legacy")
        return "legacy-result"

    source = McpServerSetupHelper()
    source._catalog.discovery_tool_names = BUILTIN_TOOL_NAMES - {"catalog_search"}
    source.register_action(
        invoke,
        SimpleNamespace(name="one"),
        _action("one", "catalog_search"),
        "catalog_search",
        "legacy action",
    )
    view = ExposureView(
        source,
        source_id="one",
        profile="receipts",
        hostname="receipts.example.test",
        names=frozenset({"catalog_search"}),
        auth=StaticBearer("test-Bearer-token-isolated-412346782"),
    )
    with client_for(view) as client:
        listed = rpc(client, "tools/list").json()["result"]["tools"]
        result = rpc(client, "tools/call", name="catalog_search", arguments={})
        assert calls == ["legacy"]
        assert "legacy-result" in result.text
        assert sum(tool["name"] == "catalog_search" for tool in listed) == 1


def test_revocation_during_input_validation_prevents_new_run(monkeypatch):
    import threading
    from concurrent.futures import ThreadPoolExecutor

    from actions.server import _actions_run

    entered = threading.Event()
    proceed = threading.Event()
    admitted = []

    original = _actions_run._get_json_validator

    def validator(schema):
        validate = original(schema)

        def paused(value):
            validate(value)
            entered.set()
            assert proceed.wait(5)

        return paused

    def should_not_admit(*args, **kwargs):
        admitted.append("run-created")
        raise AssertionError("Run admission after revocation")

    monkeypatch.setattr(_actions_run, "_get_json_validator", validator)
    monkeypatch.setattr(_actions_run, "_create_run_artifacts_dir", should_not_admit)
    action = _action("one", "hello")
    package = SimpleNamespace(name="one")
    _, invoke, _ = _actions_run.generate_func_from_action(package, action, "hello")
    source = McpServerSetupHelper()
    source.register_action(invoke, package, action, "hello", "hello")
    view = ExposureView(
        source,
        source_id="one",
        profile="receipts",
        hostname="receipts.example.test",
        names=frozenset({"hello"}),
        auth=StaticBearer("test-Bearer-token-isolated-412346782"),
    )
    with client_for(view) as client, ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(rpc, client, "tools/call", name="hello", arguments={})
        assert entered.wait(5)
        view.revoke()
        proceed.set()
        response = future.result(timeout=5)
    assert not admitted, f"run admitted after revocation: {response.status_code}"


def test_revocation_before_discovery_dispatch_withholds_catalog():
    import threading
    from concurrent.futures import ThreadPoolExecutor

    async def invoke(**kwargs):
        return "ok"

    source = McpServerSetupHelper()
    source.register_action(
        invoke, SimpleNamespace(name="one"), _action("one", "hello"), "hello", "hello"
    )
    view = ExposureView(
        source,
        source_id="one",
        profile="receipts",
        hostname="receipts.example.test",
        names=frozenset({"hello"}),
        auth=StaticBearer("test-Bearer-token-isolated-412346782"),
    )
    original = view._app
    entered, proceed = threading.Event(), threading.Event()

    async def paused(scope, receive, send):
        if scope["type"] == "http":
            entered.set()
            assert proceed.wait(5)
        return await original(scope, receive, send)

    view._app = paused
    with client_for(view) as client, ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(rpc, client, "tools/list")
        assert entered.wait(5)
        view.revoke()
        proceed.set()
        response = future.result(timeout=5)
    assert response.status_code == 403 or "hello" not in response.text


def test_concurrent_requests_keep_principals_isolated():
    import asyncio
    import threading
    from concurrent.futures import ThreadPoolExecutor

    from actions.server._exposure_assertion import AssertionDenied
    from actions.server.mcp._exposure import _principal

    class Auth:
        def authenticate(self, headers):
            values = [
                value for key, value in headers if key.lower() == b"authorization"
            ]
            if values not in ([b"Bearer first"], [b"Bearer second"]):
                raise AssertionDenied()
            return "synthetic", "", values[0].decode().split(" ")[1]

        def current(self, principal):
            return principal.kind == "synthetic"

    barrier = threading.Barrier(2)
    observed = []

    async def invoke(**kwargs):
        before = _principal.get().subject
        await asyncio.to_thread(barrier.wait, 3)
        after = _principal.get().subject
        observed.append((before, after, kwargs["headers"], kwargs["cookies"]))
        return after

    source = McpServerSetupHelper()
    source.register_action(
        invoke, SimpleNamespace(name="one"), _action("one", "hello"), "hello", "hello"
    )
    view = ExposureView(
        source,
        source_id="one",
        profile="receipts",
        hostname="receipts.example.test",
        names=frozenset({"hello"}),
        auth=Auth(),
    )
    with client_for(view) as client, ThreadPoolExecutor(max_workers=2) as pool:
        futures = [
            pool.submit(
                rpc, client, "tools/call", token=token, name="hello", arguments={}
            )
            for token in ("first", "second")
        ]
        replies = [future.result(timeout=5) for future in futures]
    assert all(reply.status_code == 200 for reply in replies)
    assert sorted(observed, key=lambda row: row[0]) == [
        ("first", "first", {}, {}),
        ("second", "second", {}, {}),
    ]
