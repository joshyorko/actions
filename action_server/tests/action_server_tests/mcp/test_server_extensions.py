"""Package ownership, schema admission and projection of MCP server capabilities."""

import json
import shutil
from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace

import pytest
from action_server_tests.mcp import test_alias_history
from action_server_tests.mcp.test_exposure_profile import client_for, rpc

from actions.server.mcp._exposure import ExposureView, StaticBearer
from actions.server.mcp.server_extensions import MANIFEST, bind_package_extensions
from actions.server.mcp.setup_mcp_server_v2 import McpServerSetupHelper

catalog = test_alias_history.catalog
EXAMPLE = Path(__file__).resolve().parents[3] / "examples" / "mcp_extensions"
SEARCH = {"searchTool": "find_books", "searchHint": "library books"}
SETTINGS = {"readTool": "library_settings", "updateTool": "save_settings"}


@pytest.fixture(scope="module")
def collected(tmp_path_factory):
    """Use unmodified Core discovery schemas, including nested Pydantic objects."""
    from actions.server._actions_import import import_action_package
    from actions.server._models import create_db

    root = tmp_path_factory.mktemp("collect")
    package = root / "library"
    package.mkdir()
    shutil.copyfile(EXAMPLE / "library_actions.py", package / "library_actions.py")
    prepared = []
    with create_db(":memory:"):
        import_action_package(
            datadir=root / "runtime",
            action_package_dir=str(package),
            disable_not_imported=True,
            skip_lint=False,
            whitelist="",
            _prepared=prepared,
        )
    return {action.name: action for action in prepared[0][1]}


@pytest.mark.parametrize(
    "manifest,diagnostic",
    [
        ("openai/mentions: {searchTool: elsewhere}", "local tool"),
        ("openai/mentions: {searchTool: other__find_books}", "local tool"),
        ("openai/mentions: {searchTool: '  '}", "searchTool"),
        ("openai/mentions: {searchTool: find_books, searchHint: 123}", "searchHint"),
        (
            "openai/mentions: {searchTool: find_books, searchHint: " + "x" * 129 + "}",
            "searchHint",
        ),
        ("openai/mentions: {searchTool: find_books, extra: x}", "exactly"),
        ("openai/mentions: {searchTool: catalog_search}", "reserved"),
        ("openai/settings: {readTool: library_settings}", "updateTool"),
        (
            "openai/settings: {readTool: save_settings, updateTool: save_settings}",
            "one handler role",
        ),
        ("io.modelcontextprotocol/tasks: {}", "reserved"),
        ("openai/ui: {}", "reserved"),
        ("openai/settings: {}\nopenai/settings: {}", "duplicate"),
        ("openai/mentions: {searchTool: a, searchTool: b}", "duplicate"),
        ("openai/mentions: &a {searchTool: *a}", "searchTool"),
        ("openai/mentions: []", "mapping"),
        ("!!python/object:example {}", "mapping"),
        ("not: [", "YAML"),
        pytest.param("#" + "x" * 4096, "4096", id="oversize"),
    ],
)
def test_bad_manifest_rejected_before_binding(
    tmp_path, collected, manifest, diagnostic
):
    actions = deepcopy(list(collected.values()))
    (tmp_path / MANIFEST).write_text(manifest, encoding="utf-8")
    with pytest.raises(ValueError, match=diagnostic):
        bind_package_extensions(tmp_path, actions)
    assert actions == list(collected.values())


@pytest.mark.parametrize(
    "name,field,change,diagnostic",
    [
        ("find_books", "options", {"kind": "resource"}, "tool"),
        ("find_books", "options", {"kind": "prompt"}, "tool"),
        ("find_books", "options", {"read_only_hint": False}, "read_only_hint"),
        ("library_settings", "options", {"destructive_hint": True}, "destructive_hint"),
        ("save_settings", "options", {"read_only_hint": True}, "read_only_hint"),
        ("find_books", "input_schema", {"required": ["query", "other"]}, "empty query"),
        (
            "find_books",
            "input_schema",
            {"properties": {"query": {"type": "integer"}}},
            "empty query",
        ),
        (
            "find_books",
            "input_schema",
            {"properties": {"query": {"type": "string", "minLength": 1}}},
            "empty query",
        ),
        (
            "find_books",
            "output_schema",
            {"properties": {"items": {"type": "array", "items": {"type": "string"}}}},
            "resource links",
        ),
        ("library_settings", "input_schema", {"minProperties": 1}, "empty settings"),
        ("library_settings", "output_schema", {"required": ["values"]}, "schema"),
        ("library_settings", "output_schema", {"type": "string"}, "object"),
        (
            "save_settings",
            "input_schema",
            {"properties": {"set": {"type": "string"}}},
            "set",
        ),
        ("save_settings", "input_schema", {"required": ["set", "owner"]}, "partial"),
        (
            "save_settings",
            "input_schema",
            {
                "properties": {
                    "set": {
                        "type": "object",
                        "properties": {"book": {"type": "string"}},
                        "required": ["other"],
                    }
                }
            },
            "partial",
        ),
        (
            "save_settings",
            "input_schema",
            {
                "properties": {
                    "set": {
                        "type": "object",
                        "additionalProperties": {"type": "array"},
                    }
                }
            },
            "primitive",
        ),
        (
            "save_settings",
            "input_schema",
            {"properties": {"set": {"type": "object", "maxProperties": 0}}},
            "partial",
        ),
        (
            "save_settings",
            "input_schema",
            {
                "properties": {
                    "set": {
                        "type": "object",
                        "properties": {"nested": {"type": "array"}},
                    }
                }
            },
            "primitive",
        ),
        (
            "library_settings",
            "input_schema",
            {"$ref": "https://unused.example.test"},
            "inline",
        ),
        ("save_settings", "output_schema", {"properties": {}}, "values"),
    ],
)
def test_invalid_contract_is_atomic(
    tmp_path, collected, name, field, change, diagnostic
):
    shutil.copyfile(EXAMPLE / MANIFEST, tmp_path / MANIFEST)
    actions = deepcopy(collected)
    target = actions[name]
    setattr(target, field, json.dumps({**json.loads(getattr(target, field)), **change}))
    before = deepcopy(actions)
    with pytest.raises(ValueError, match=diagnostic):
        bind_package_extensions(tmp_path, list(actions.values()))
    assert actions == before


def _candidate(collected, *, owners=("library",), manifest=EXAMPLE, change=None):
    candidate = McpServerSetupHelper()
    entries = []
    for owner in owners:
        actions = deepcopy(collected)
        package = SimpleNamespace(name=owner)
        for name, action in actions.items():
            action.action_package_id = owner
            action.id = f"{owner}/{name}"
            if name == change:
                action.options = json.dumps(
                    {**json.loads(action.options), "title": "Changed contract"}
                )
        if manifest:
            bind_package_extensions(manifest, list(actions.values()))
        entries.extend((package, action) for action in actions.values())
    aliases = candidate.resolve_tool_names(entries)
    for package, action in entries:
        candidate.register_action(
            _unexpected_call,
            package,
            action,
            action.name,
            action.docs,
            tool_name=aliases[action.id],
        )
    return candidate


async def _unexpected_call(**kwargs):
    raise AssertionError("attempt to invoke an ungranted tool")


def _profile(source, profile, *names):
    return ExposureView(
        source,
        package_name="library",
        profile=profile,
        hostname="receipts.example.test",
        names=frozenset(names),
        auth=StaticBearer("test-Bearer-token-isolated-412346782"),
    )


def _discover(client):
    response = rpc(client, "server/discover")
    assert response.status_code == 200, response.text
    return response.json()["result"]["capabilities"].get("extensions", {})


@pytest.mark.parametrize("compact", [False, True])
def test_profile_pins_reconnect_and_removal(tmp_path, collected, compact):
    from concurrent.futures import ThreadPoolExecutor
    from unittest.mock import Mock

    from actions.server.mcp.task_wire import TASK_EXTENSION
    from actions.server.run_outputs.task_service import TaskService

    source = McpServerSetupHelper(
        compact_discovery=compact,
        canvas_foundry=SimpleNamespace(
            uri="ui://fixture/test", catalog_identity="books"
        ),
        task_service=Mock(spec=TaskService),
    )
    source.server.extensions["example.org/log"] = {"enabled": True}
    source.replace_catalog(_candidate(collected))
    original_revision = source.catalog_revision
    assert source.server.extensions[TASK_EXTENSION] == {}
    assert source.server.get_request_handler("tasks/get") is not None
    assert source.server.get_capabilities().extensions == {
        **source.server.extensions,
        "openai/mentions": SEARCH,
        "openai/settings": SETTINGS,
    }
    search = _profile(source, "search", "find_books")
    preferences = _profile(source, "prefs", "library_settings", "save_settings")
    write = _profile(source, "write", "save_settings")
    with client_for(search) as first, client_for(preferences) as second, client_for(
        write
    ) as third:
        with ThreadPoolExecutor(max_workers=2) as pool:
            assert (
                list(pool.map(_discover, [first, second] * 2))
                == [{"openai/mentions": SEARCH}, {"openai/settings": SETTINGS}] * 2
            )
        assert _discover(third) == {}
        listing = rpc(first, "tools/list").json()["result"]
        revision = listing["_meta"]["actions.catalogRevision"]
        attempt = rpc(
            first,
            "tools/call",
            name="catalog_call",
            arguments={
                "name": "save_settings",
                "revision": revision,
                "arguments": {"set": {"compact": True}},
            },
        )
        assert attempt.json()["result"]["isError"]
        assert "save_settings" not in attempt.text
        for method, params in (
            ("tools/list", {}),
            ("tools/call", {"name": "catalog_search", "arguments": {"query": ""}}),
            (
                "tools/call",
                {"name": "save_settings", "arguments": {"set": {"compact": True}}},
            ),
        ):
            response = rpc(first, method, **params)
            assert (
                "save_settings" not in response.text
                and "library_settings" not in response.text
            )
            if params.get("name") == "save_settings":
                assert response.json()["result"]["isError"]
        with pytest.raises(ValueError, match="conflicting"):
            source.replace_catalog(_candidate(collected, owners=("library", "other")))
        assert source.catalog_revision == original_revision
        assert _discover(second) == {"openai/settings": SETTINGS}
        source.replace_catalog(_candidate(collected, change="save_settings"))
        assert _discover(second) == {}
        assert "save_settings" not in rpc(second, "tools/list").text
        assert _discover(first) == {"openai/mentions": SEARCH}
        source.replace_catalog(_candidate(collected, change="find_books"))
        assert _discover(first) == {}
        assert _discover(second) == {"openai/settings": SETTINGS}
        source.replace_catalog(_candidate(collected, manifest=None))
        assert source.catalog_revision != original_revision
        assert _discover(first) == _discover(second) == {}
        assert source.server.get_capabilities().extensions == source.server.extensions

    (tmp_path / MANIFEST).write_text(
        "openai/mentions: {searchTool: find_books}", encoding="utf-8"
    )
    source.replace_catalog(_candidate(collected, manifest=tmp_path))
    with client_for(_profile(source, "search", "find_books")) as reconnected:
        assert _discover(reconnected) == {
            "openai/mentions": {"searchTool": "find_books"}
        }

        source.unregister_actions()
        assert _discover(reconnected) == {}
        assert source.server.get_capabilities().extensions == source.server.extensions


def test_real_import_aliases_rollback_restart_and_whitelist(tmp_path, catalog):
    from actions.server._actions_import import import_action_packages
    from actions.server._api_action_routes import _ActionRoutes
    from actions.server._errors_action_server import ActionServerValidationError
    from actions.server._models import Action, ActionPackage, McpCatalogName

    db, routes, request, _, _ = catalog
    library = shutil.copytree(EXAMPLE, tmp_path / "library")
    other = shutil.copytree(EXAMPLE, tmp_path / "other")
    (other / MANIFEST).unlink()

    def synchronize():
        import_action_packages(
            datadir=tmp_path / "runtime",
            action_package_dirs=[str(other), str(library)],
            disable_not_imported=True,
            skip_lint=False,
            whitelist="",
        )
        routes.register_actions()

    def rows():
        return [db.all(model) for model in (ActionPackage, Action, McpCatalogName)]

    synchronize()
    expected = {
        "openai/mentions": {**SEARCH, "searchTool": "library__find_books"},
        "openai/settings": {
            "readTool": "library__library_settings",
            "updateTool": "library__save_settings",
        },
    }
    assert request("server/discover")["capabilities"]["extensions"] == expected
    before = rows()
    for declaration, error, diagnostic in (
        (
            "openai/mentions: {searchTool: library__find_books}",
            ActionServerValidationError,
            "local tool",
        ),
        ("openai/mentions: {searchTool: find_books}", ValueError, "conflicting"),
    ):
        (other / MANIFEST).write_text(declaration, encoding="utf-8")
        with pytest.raises(error, match=diagnostic):
            synchronize()
        assert rows() == before
        assert request("server/discover")["capabilities"]["extensions"] == expected

    # Restoring from the database must not re-read the edited source.
    restarted = _ActionRoutes(None, [])
    restarted.register_actions()
    assert (
        restarted.mcp_server_setup_helper.server.get_capabilities().extensions
        == expected
    )
    (other / MANIFEST).unlink()
    routes.whitelist = "library/library_settings,library/find_books,other/*"
    routes.register_actions()
    assert request("server/discover")["capabilities"]["extensions"] == {
        "openai/mentions": expected["openai/mentions"]
    }
    (library / MANIFEST).unlink()
    routes.whitelist = None
    synchronize()
    assert "extensions" not in request("server/discover")["capabilities"]


def test_compact_keeps_named_tools_without_app_metadata(collected):
    from starlette.testclient import TestClient

    actions = deepcopy(collected)
    for action in actions.values():
        options = json.loads(action.options)
        del options["_meta"]
        action.options = json.dumps(options)
    helper = McpServerSetupHelper(compact_discovery=True)
    helper.replace_catalog(_candidate(actions))
    app = helper.server.streamable_http_app(
        streamable_http_path="/mcp",
        stateless_http=True,
        json_response=True,
        transport_security=helper.transport_security,
    )
    with TestClient(app, base_url="http://localhost:8000") as client:
        assert _discover(client) == {
            "openai/mentions": SEARCH,
            "openai/settings": SETTINGS,
        }
        assert set(actions) <= {
            tool["name"] for tool in rpc(client, "tools/list").json()["result"]["tools"]
        }
        revision = helper.catalog_revision
        helper.replace_catalog(_candidate(actions, manifest=None))
        assert _discover(client) == {}
        assert helper.catalog_revision != revision
        assert "find_books" not in rpc(client, "tools/list").text
        assert (
            "find_books"
            in rpc(
                client,
                "tools/call",
                name="catalog_search",
                arguments={"query": "books"},
            ).text
        )


def test_sdk_extension_collision_preserves_existing_catalog(collected):
    helper = McpServerSetupHelper()
    helper.server.extensions["openai/settings"] = {"reserved": True}
    with pytest.raises(ValueError, match="already registered"):
        helper.replace_catalog(_candidate(collected))
    assert helper.server.get_capabilities().extensions == {
        "openai/settings": {"reserved": True}
    }
    assert not helper._catalog.tools


def test_duplicate_tool_identity_rejected(collected):
    with pytest.raises(ValueError, match="duplicate tool identity"):
        _candidate(collected, owners=("library", "library"))


def test_separate_providers_and_detached_wire_snapshots(collected, tmp_path):
    (tmp_path / MANIFEST).write_text(
        "openai/mentions: {searchTool: find_books}", encoding="utf-8"
    )
    candidate = _candidate(collected, manifest=tmp_path)
    (tmp_path / MANIFEST).write_text(
        "openai/settings: {readTool: library_settings, updateTool: save_settings}",
        encoding="utf-8",
    )
    settings = _candidate(collected, owners=("other",), manifest=tmp_path)
    for name in SETTINGS.values():
        info = settings._catalog.tool_name_to_action_info[name]
        candidate.register_action(
            info.func,
            SimpleNamespace(name="other"),
            info.action,
            name,
            name,
            tool_name=f"other__{name}",
        )
    source = McpServerSetupHelper()
    source.replace_catalog(candidate)
    snapshot = source.server.get_capabilities().extensions
    expected = {
        "openai/mentions": {"searchTool": "find_books"},
        "openai/settings": {role: f"other__{name}" for role, name in SETTINGS.items()},
    }
    assert snapshot == expected
    snapshot["openai/mentions"]["searchTool"] = "mutated"
    assert source.server.get_capabilities().extensions == expected


def test_mixed_handlers_never_pair_across_packages(collected):
    search = _candidate(collected)
    for name, info in search._catalog.tool_name_to_action_info.items():
        if name == "save_settings":
            info.identity = ("other", name)
    with pytest.raises(ValueError, match="conflicting openai/settings"):
        McpServerSetupHelper().replace_catalog(search)
