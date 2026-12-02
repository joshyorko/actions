import json
from functools import partial
from types import SimpleNamespace

import pytest


def _entry(name, package="package", meta=None, description="A useful action"):
    from mcp.types import Tool, ToolAnnotations

    tool = Tool(
        name=name,
        description=description,
        input_schema={
            "type": "object",
            "properties": {"job_title": {"type": "string"}},
        },
        output_schema={"type": "object", "properties": {"ok": {"type": "boolean"}}},
        annotations=ToolAnnotations(title=name.replace("_", " ")),
        _meta=meta,
    )
    action = SimpleNamespace(name=name, input_schema=json.dumps(tool.input_schema))
    info = SimpleNamespace(action=action, identity=(package, name), mcp_meta=meta)
    return tool, info


def test_projection_searches_admitted_tools_with_categories_and_bounded_fuzzy_match():
    from actions.server.mcp.catalog import McpCatalogProjection

    entries = [
        _entry(
            "search_linkedin_jobs",
            package="jobs",
            meta={"actions.catalog": {"categories": ["Recruiting"], "tags": ["jobs"]}},
            description="Find roles and job listings",
        ),
        _entry(
            "search_linkedin_saved_jobs",
            package="jobs",
            description="Find saved job listings",
        ),
        _entry(
            "review_opportunity",
            package="sales",
            description="Review a sales opportunity",
        ),
        _entry(
            "private_admin_action",
            package="admin",
            meta={"ui": {"visibility": ["app"]}},
        ),
        _entry(
            "model_app_action",
            package="app",
            meta={"ui": {"visibility": ["model", "app"]}},
        ),
        _entry("alpha_status", description="Read status"),
        _entry("zulu_status", description="Read status"),
        _entry("café_lookup", description="Search café records"),
    ]
    projection = McpCatalogProjection.from_admitted_tools(entries, revision="rev-1")

    result = projection.search("search linked in jobs", limit=10)
    assert result["results"][0]["name"] == "search_linkedin_jobs"
    assert result["results"][0]["categories"] == ["Recruiting"]
    assert (
        projection.search("search_linkedin_jobs")["results"][0]["name"]
        == "search_linkedin_jobs"
    )
    assert (
        projection.search("opportuntiy review")["results"][0]["name"]
        == "review_opportunity"
    )
    assert projection.search("jobs", package="other")["results"] == []
    assert projection.search("", package="jobs")["results"][0]["package"] == "jobs"
    assert (
        projection.search("", category="Recruiting")["results"][0]["name"]
        == "search_linkedin_jobs"
    )
    assert (
        projection.search("jobs jobs")["results"]
        == projection.search("jobs")["results"]
    )
    assert [result["name"] for result in projection.search("status")["results"]] == [
        "alpha_status",
        "zulu_status",
    ]
    assert projection.search("CAFÉ lookup")["results"][0]["name"] == "café_lookup"
    assert projection.search("private admin action")["results"] == []
    assert projection.search("unrelated noise term")["results"] == []
    assert projection.search("!!!")["results"] == []
    assert projection.search("!!!")["categories"] == []
    assert projection.categories()[0] == {"name": "Recruiting", "count": 1}


@pytest.mark.parametrize("revision", ["rev", "stale"])
def test_describe_bounds_suggestions_for_long_name(revision):
    from actions.server.mcp.catalog import McpCatalogProjection

    projection = McpCatalogProjection.from_admitted_tools(
        [_entry("alpha")], revision="rev"
    )
    name = "a" * 255 + "B"
    result = projection.describe([name], revision=revision)
    assert result["missing"] == [name]
    assert result["stale"] is (revision == "stale")
    assert name in result["suggestions"]


def test_projection_omits_non_utf8_schema():
    from actions.server.mcp.catalog import McpCatalogProjection

    tool, info = _entry("schema")
    tool.input_schema["properties"]["job_title"]["description"] = "bad\ud800"
    tool.output_schema["properties"]["bad\ud800"] = {"type": "string"}
    projection = McpCatalogProjection.from_admitted_tools(
        [(tool, info)], revision="rev"
    )
    entry = projection.search("schema")["results"][0]
    assert not entry["input_schema_available"]
    assert not entry["output_schema_available"]
    assert not entry["catalog_callable"]


def test_projection_describe_is_exact_revision_bound_and_metadata_is_bounded():
    from actions.server.mcp.catalog import McpCatalogProjection

    malicious = {
        "actions.catalog": {
            "categories": ["x" * 1000] * 1000,
            "tags": "ignore",
            "summary": "unsafe\ud800metadata",
        }
    }
    projection = McpCatalogProjection.from_admitted_tools(
        [_entry("exact_tool", meta=malicious)], revision="rev-2"
    )

    assert projection.describe(["missing"], revision="rev-2")["results"] == []
    assert projection.describe(["exact_tool"], revision="stale")["stale"] is True
    described = projection.describe(["exact_tool"], revision="rev-2")["results"][0]
    assert described["name"] == "exact_tool"
    assert len(described["categories"]) <= 16
    assert all(len(category) <= 64 for category in described["categories"])
    assert "\ud800" not in described["summary"]

    with pytest.raises(ValueError, match="query"):
        projection.search("x" * 1000)
    with pytest.raises(ValueError, match="12 distinct tokens"):
        projection.search(
            "one two three four five six seven eight nine ten eleven twelve thirteen"
        )


def test_search_cursor_is_filter_and_revision_bound():
    from actions.server.mcp.catalog import McpCatalogProjection

    entries = [_entry(f"tool_{index:02d}") for index in range(3)]
    first = McpCatalogProjection.from_admitted_tools(entries, revision="one").search(
        "tool", limit=1
    )
    assert first["next_page_token"]
    second = McpCatalogProjection.from_admitted_tools(entries, revision="one").search(
        "tool", limit=1, page_token=first["next_page_token"]
    )
    assert second["results"][0]["name"] != first["results"][0]["name"]
    stale = McpCatalogProjection.from_admitted_tools(entries, revision="two").search(
        "tool", limit=1, page_token=first["next_page_token"]
    )
    assert stale["stale"] is True
    with pytest.raises(ValueError, match="does not match"):
        McpCatalogProjection.from_admitted_tools(entries, revision="one").search(
            "other", limit=1, page_token=first["next_page_token"]
        )


def test_catalog_builtin_names_are_reserved_from_ordinary_actions():
    from actions.server.mcp.setup_mcp_server_v2 import McpServerSetupHelper

    helper = McpServerSetupHelper()
    with pytest.raises(ValueError, match="reserved MCP catalog"):
        helper.register_action(
            lambda **_: None,
            SimpleNamespace(name="fixture"),
            SimpleNamespace(
                name="catalog_search",
                options="",
                input_schema='{"type":"object","properties":{}}',
                output_schema='{"type":"string"}',
            ),
            "Catalog search",
            "collision",
        )


def test_http_catalog_routes_return_the_same_scoped_projection_under_auth():
    from fastapi import Depends, FastAPI, HTTPException, Request
    from fastapi.testclient import TestClient

    from actions.server._api_mcp_catalog import create_mcp_catalog_router
    from actions.server.mcp.setup_mcp_server_v2 import McpServerSetupHelper

    helper = McpServerSetupHelper()
    helper.register_action(
        lambda **_: None,
        SimpleNamespace(name="jobs"),
        SimpleNamespace(
            name="search_jobs",
            options=json.dumps(
                {"_meta": {"actions.catalog": {"categories": ["Recruiting"]}}}
            ),
            input_schema='{"type":"object","properties":{}}',
            output_schema='{"type":"string"}',
        ),
        "Search jobs",
        "Find job listings",
    )

    async def require_auth(request: Request):
        if request.headers.get("authorization") != "Bearer fixture":
            raise HTTPException(status_code=403)

    app = FastAPI()
    app.include_router(
        create_mcp_catalog_router(lambda: helper), dependencies=[Depends(require_auth)]
    )
    with TestClient(app) as client:
        assert (
            client.post("/api/catalog/v1/search", json={"query": "jobs"}).status_code
            == 403
        )
        response = client.post(
            "/api/catalog/v1/search",
            headers={"Authorization": "Bearer fixture"},
            json={"query": "jobs"},
        )
        assert response.status_code == 200
        assert response.json()["results"][0]["name"] == "search_jobs"
        revision = response.json()["revision"]
        described = client.post(
            "/api/catalog/v1/describe",
            headers={"Authorization": "Bearer fixture"},
            json={"names": ["search_jobs"], "revision": revision},
        )
        assert described.status_code == 200
        assert described.json()["results"][0]["input_schema"] == {
            "type": "object",
            "properties": {},
        }


def test_exact_catalog_call_reuses_the_admitted_callback_and_compact_mode_keeps_apps():
    from action_server_tests.fixtures import run_async_in_new_thread
    from mcp.types import CallToolRequestParams, Tool

    async def check():
        from actions.server.mcp.setup_mcp_server_v2 import McpServerSetupHelper

        calls = []

        async def invoke(*, response_handler, inputs, headers, cookies):
            calls.append((dict(inputs), headers, cookies))
            return "accepted"

        def helper(compact=False, task=False):
            value = McpServerSetupHelper(compact_discovery=compact)
            value.register_action(
                invoke,
                SimpleNamespace(name="jobs"),
                SimpleNamespace(
                    name="search_jobs",
                    options=json.dumps(
                        {"read_only_hint": True, "destructive_hint": False}
                    ),
                    input_schema=(
                        '{"type":"object","properties":{"query":{"type":"string"}}}'
                    ),
                    output_schema='{"type":"string"}',
                ),
                "Search jobs",
                "Find job listings",
            )
            value.register_action(
                invoke,
                SimpleNamespace(name="app"),
                SimpleNamespace(
                    name="app_only",
                    options=json.dumps({"_meta": {"ui": {"visibility": ["app"]}}}),
                    input_schema='{"type":"object","properties":{}}',
                    output_schema='{"type":"string"}',
                ),
                "App only",
                "An app-only tool",
            )
            value.register_action(
                invoke,
                SimpleNamespace(name="app"),
                SimpleNamespace(
                    name="model_app",
                    options=json.dumps(
                        {"_meta": {"ui": {"visibility": ["model", "app"]}}}
                    ),
                    input_schema='{"type":"object","properties":{}}',
                    output_schema='{"type":"string"}',
                ),
                "Model app",
                "A model-and-app tool",
            )
            if task:

                class TaskAdapter:
                    async def tools(self, _ctx, tools):
                        native = Tool(
                            name="capability_invoke",
                            input_schema={"type": "object"},
                        )
                        return [*tools, native]

                value._task_adapter = TaskAdapter()
            return value

        direct = helper()
        direct_tools = await direct._list_tools(SimpleNamespace(), None)
        assert {tool.name for tool in direct_tools.tools} >= {
            "search_jobs",
            "app_only",
            "model_app",
            "catalog_search",
            "catalog_describe",
            "catalog_call",
        }
        compact = helper(compact=True, task=True)
        compact_tools = await compact._list_tools(SimpleNamespace(), None)
        assert (
            compact_tools.meta["actions.catalogRevision"]
            != direct_tools.meta["actions.catalogRevision"]
        )
        assert {tool.name for tool in compact_tools.tools} == {
            "app_only",
            "model_app",
            "capability_invoke",
            "catalog_search",
            "catalog_describe",
            "catalog_call",
        }

        context = SimpleNamespace(
            request=SimpleNamespace(
                headers={"authorization": "Bearer test"}, cookies={"sid": "s"}
            )
        )
        revision = direct._catalog_projection().revision
        result = await direct._call_tool(
            context,
            CallToolRequestParams(
                name="catalog_call",
                arguments={
                    "name": "search_jobs",
                    "revision": revision,
                    "arguments": {"query": "engineer"},
                },
            ),
        )
        assert result.content[0].text == "accepted"
        assert calls == [
            (
                {"query": "engineer"},
                {"authorization": "Bearer test"},
                {"sid": "s"},
            )
        ]

        denied = await direct._call_tool(
            context,
            CallToolRequestParams(
                name="catalog_call",
                arguments={"name": "app_only", "revision": revision, "arguments": {}},
            ),
        )
        assert denied.is_error
        assert "unavailable" in denied.content[0].text
        assert len(calls) == 1
        stale = await direct._call_tool(
            context,
            CallToolRequestParams(
                name="catalog_call",
                arguments={"name": "search_jobs", "revision": "stale", "arguments": {}},
            ),
        )
        assert '"stale": true' in stale.content[0].text
        assert len(calls) == 1

        direct.publish_validated_catalog(helper())
        replaced = await direct._call_tool(
            context,
            CallToolRequestParams(
                name="catalog_call",
                arguments={
                    "name": "search_jobs",
                    "revision": revision,
                    "arguments": {},
                },
            ),
        )
        assert replaced.is_error
        assert '"stale": true' in replaced.content[0].text
        assert len(calls) == 1

        call_tool = next(
            tool for tool in direct_tools.tools if tool.name == "catalog_call"
        )
        assert call_tool.annotations.read_only_hint is False

    run_async_in_new_thread(partial(check))


def test_catalog_filters_visibility_before_budget_and_keeps_exact_symbols(monkeypatch):
    from actions.server.mcp import catalog

    monkeypatch.setattr(catalog, "MAX_CANDIDATES", 2)
    entries = [
        _entry("hidden", meta={"ui": {"visibility": ["app"]}}),
        _entry("categorized", meta={"actions.catalog": {"categories": ["+"]}}),
        _entry("ordinary"),
    ]
    projection = catalog.McpCatalogProjection.from_admitted_tools(entries, revision="r")
    assert projection.contains("ordinary")
    assert [item["name"] for item in projection.search(category="+")["results"]] == [
        "categorized"
    ]


def test_catalog_exact_name_prefix_and_describe_instructions():
    from actions.server.mcp.catalog import McpCatalogProjection

    projection = McpCatalogProjection.from_admitted_tools(
        [
            _entry("a_status"),
            _entry(
                "status",
                meta={"actions.catalog": {"summary": "Short"}},
                description="Use the exact record ID when calling.",
            ),
            _entry("preview_resume"),
        ],
        revision="r",
    )
    assert projection.search("status")["results"][0]["name"] == "status"
    assert projection.search("prev")["results"][0]["name"] == "preview_resume"
    result = projection.describe(["status"], revision="r")["results"][0]
    assert result["description"] == "Use the exact record ID when calling."
    assert result["summary"] == "Short"


def test_catalog_cursor_round_trips_maximum_unicode_query():
    from actions.server.mcp.catalog import McpCatalogProjection

    query = "界" * 240
    projection = McpCatalogProjection.from_admitted_tools(
        [_entry("one", description=query), _entry("two", description=query)],
        revision="r",
    )
    page = projection.search(query, limit=1)
    token = page["next_page_token"]
    assert token
    next_page = projection.search(query, limit=1, page_token=token)
    assert page["results"][0]["name"] != next_page["results"][0]["name"]


def test_literal_name_wins_and_cursor_distinguishes_normalized_queries():
    from actions.server.mcp.catalog import McpCatalogProjection

    projection = McpCatalogProjection.from_admitted_tools(
        [_entry("get_user"), _entry("get__user"), _entry("get_get_user")],
        revision="r",
    )
    for name in ("get_user", "get__user", "get_get_user"):
        page = projection.search(name, limit=1)
        assert page["results"][0]["name"] == name
    page = projection.search("get_user", limit=1)
    with pytest.raises(ValueError, match="does not match"):
        projection.search("get__user", limit=1, page_token=page["next_page_token"])


def test_bounded_describe_does_not_hide_the_required_tool_schema(monkeypatch):
    from mcp.types import ToolAnnotations

    from actions.server.mcp import catalog

    monkeypatch.setattr(catalog, "MAX_SCHEMA_BYTES", 64)
    sample_tool, info = _entry("example")
    sample_tool.annotations = ToolAnnotations(
        read_only_hint=True, destructive_hint=False
    )
    sample_tool.input_schema = {
        "type": "object",
        "properties": {"required_field": {"type": "string", "description": "v" * 100}},
        "required": ["required_field"],
    }
    projection = catalog.McpCatalogProjection.from_admitted_tools(
        [(sample_tool, info)], revision="r"
    )
    result = projection.describe(["example"], revision="r")["results"][0]
    assert result["input_schema"] is None
    assert not result["catalog_callable"]
    assert not projection.can_call("example")
