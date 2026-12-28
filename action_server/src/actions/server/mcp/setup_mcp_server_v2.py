import json
import logging
import re
from collections import Counter
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from hashlib import sha256
from typing import TYPE_CHECKING, Any, Literal
from urllib.parse import urlsplit
from uuid import uuid4

from mcp import MCPError
from mcp.server import Server
from mcp.types import (
    INVALID_PARAMS,
    CallToolResult,
    GetPromptResult,
    ListPromptsResult,
    ListResourcesResult,
    ListResourceTemplatesResult,
    ListToolsResult,
    Prompt,
    PromptArgument,
    PromptMessage,
    ReadResourceResult,
    Resource,
    ResourceTemplate,
    ServerCapabilities,
    TextContent,
    TextResourceContents,
    Tool,
    ToolAnnotations,
)

from .catalog import BUILTIN_TOOL_NAMES, McpCatalogProjection
from .resource_routing import ResourceRoutingProjection, resource_template_matches
from .server_extensions import HANDLER_OPTION, admitted_extensions, handler_names

if TYPE_CHECKING:
    from actions.server.data_queries.canvas_mcp import InvoiceCanvasMcp
    from actions.server.foundry.mcp import CanvasMcp
    from actions.server.run_outputs.task_service import TaskService

log = logging.getLogger(__name__)
CATALOG_REVISION_META_KEY = "actions.catalogRevision"
CATALOG_TTL_MS = 0
CATALOG_CACHE_SCOPE = "private"
OutputSchemaKind = Literal["string", "object", "wrap-in-result-object"]
MANAGED_WORK_ITEM_TOOL_NAMES = frozenset(
    {
        "managed_queues_list",
        "managed_items_list",
        "managed_items_get",
        "managed_runs_get",
        "managed_runs_logs",
        "managed_artifacts_read",
        "managed_items_enqueue",
        "managed_items_cancel",
    }
)


@dataclass
class ActionInfo:
    func: Callable
    action: Any
    display_name: str
    doc_desc: str
    output_schema_kind: OutputSchemaKind
    mcp_meta: dict[str, Any] | None
    identity: tuple[str, str] | None
    extension_handler: dict[str, str] | None = None


@dataclass
class _McpCatalog:
    tools: list[Tool]
    tool_name_to_action_info: dict[str, ActionInfo]
    resources: dict[str, Resource]
    resource_to_action_info: dict[str, ActionInfo]
    resource_templates: list[ResourceTemplate]
    resource_template_to_action_info: dict[str, ActionInfo]
    prompts: list[Prompt]
    prompt_name_to_action_info: dict[str, ActionInfo]
    resource_routing_history: tuple[ResourceRoutingProjection, ...] = ()
    discovery_tool_names: frozenset[str] = BUILTIN_TOOL_NAMES
    extensions: dict[str, dict[str, str]] = field(default_factory=dict)
    invocation_generation: str = field(default_factory=lambda: uuid4().hex, init=False)


class McpResponseHandler:
    def set_run_id(self, run_id: str):
        pass

    def set_async_completion(self):
        pass


class _CatalogServer(Server):
    """Both SDK discovery paths read the same catalog pointer as tool dispatch."""

    def __init__(self, owner: "McpServerSetupHelper"):
        self._owner = owner
        super().__init__(
            "Action Server",
            on_list_tools=owner._list_tools,
            on_call_tool=owner._call_tool,
            on_list_resources=owner._list_resources,
            on_list_resource_templates=owner._list_resource_templates,
            on_read_resource=owner._read_resource,
            on_list_prompts=owner._list_prompts,
            on_get_prompt=owner._get_prompt,
        )

    def get_capabilities(
        self, *args: Any, protocol_version: str | None = None, **kwargs: Any
    ) -> ServerCapabilities:
        capabilities = super().get_capabilities(
            *args, protocol_version=protocol_version, **kwargs
        )
        extensions = self._owner._catalog.extensions
        if extensions:
            additions = {key: dict(value) for key, value in extensions.items()}
            capabilities.extensions = {**(capabilities.extensions or {}), **additions}
            # SDK 2.0.0 drops extensions on the handshake-era wire. Its
            # initialize builder supplies no protocol_version, unlike discover.
            if protocol_version is None:
                capabilities.experimental = {
                    **(capabilities.experimental or {}),
                    **additions,
                }
        return capabilities


class McpServerSetupHelper:
    _catalog: _McpCatalog
    _catalog_projection_cache_catalog: _McpCatalog | None
    _catalog_projection_cache: McpCatalogProjection | None

    def __init__(
        self,
        *,
        invoice_canvas: "InvoiceCanvasMcp | None" = None,
        canvas_foundry: "CanvasMcp | None" = None,
        task_service: "TaskService | None" = None,
        compact_discovery: bool = False,
    ) -> None:
        from threading import RLock

        from mcp.server.transport_security import TransportSecuritySettings

        self._admission_lock = RLock()
        self._init_state()
        self._invoice_canvas = invoice_canvas
        self._canvas_foundry = canvas_foundry
        self.compact_discovery = compact_discovery
        managed_work_items = getattr(canvas_foundry, "managed_work_items_mcp", None)
        if managed_work_items is not None and not (
            callable(getattr(managed_work_items, "tools", None))
            and callable(getattr(managed_work_items, "call", None))
        ):
            raise ValueError("invalid native managed Work Items facade")
        self._managed_work_items = managed_work_items
        self.transport_security = TransportSecuritySettings(
            enable_dns_rebinding_protection=True,
            allowed_hosts=["127.0.0.1:*", "localhost:*", "[::1]:*"],
            allowed_origins=[
                "http://127.0.0.1:*",
                "http://localhost:*",
                "http://[::1]:*",
            ],
        )
        self._tunnel_security_refs: dict[tuple[str, str], tuple[int, bool, bool]] = {}
        self.server = _CatalogServer(self)

        self._task_adapter = None
        if task_service is not None:
            from actions.server.mcp.task_adapter import TaskMcpAdapter

            self._task_adapter = TaskMcpAdapter(canvas_foundry, task_service)
            self._task_adapter.install(self.server)

    def allow_tunnel_origin(self, public_url: str) -> Callable[[], None]:
        """Temporarily admit one validated HTTPS tunnel host and origin."""
        from urllib.parse import urlsplit

        parsed = urlsplit(public_url)
        if (
            parsed.scheme != "https"
            or not parsed.hostname
            or parsed.username is not None
            or parsed.password is not None
            or parsed.query
            or parsed.fragment
            or parsed.path not in ("", "/")
        ):
            raise ValueError("Invalid HTTPS tunnel URL")
        try:
            port = parsed.port
        except ValueError as exc:
            raise ValueError("Invalid HTTPS tunnel URL") from exc
        if not parsed.netloc.isascii() or any(char.isspace() for char in parsed.netloc):
            raise ValueError("Invalid HTTPS tunnel URL")
        host = parsed.hostname.lower()
        if port == 0:
            raise ValueError("Invalid HTTPS tunnel URL")
        if ":" in host:
            import ipaddress

            try:
                ipaddress.IPv6Address(host)
            except ValueError as exc:
                raise ValueError("Invalid HTTPS tunnel URL") from exc
        else:
            labels = host.rstrip(".").split(".")
            if any(
                not label
                or len(label) > 63
                or label[0] == "-"
                or label[-1] == "-"
                or not label.replace("-", "").isalnum()
                for label in labels
            ):
                raise ValueError("Invalid HTTPS tunnel URL")
        authority = f"[{host}]" if ":" in host else host
        if port is not None:
            authority = f"{authority}:{port}"
        if parsed.netloc.lower() != authority:
            raise ValueError("Invalid HTTPS tunnel URL")
        host_entry = authority
        origin_entry = f"https://{authority}"
        key = (host_entry, origin_entry)
        settings = self.transport_security
        current = self._tunnel_security_refs.get(key)
        if current is None:
            owns_host = host_entry not in settings.allowed_hosts
            owns_origin = origin_entry not in settings.allowed_origins
            if owns_host:
                settings.allowed_hosts.append(host_entry)
            if owns_origin:
                settings.allowed_origins.append(origin_entry)
            current = (0, owns_host, owns_origin)
        self._tunnel_security_refs[key] = (current[0] + 1, current[1], current[2])
        released = False

        def release() -> None:
            nonlocal released
            if released:
                return
            released = True
            state = self._tunnel_security_refs.get(key)
            if state is None:
                return
            references, owns_host, owns_origin = state
            if references > 1:
                self._tunnel_security_refs[key] = (
                    references - 1,
                    owns_host,
                    owns_origin,
                )
                return
            del self._tunnel_security_refs[key]
            if owns_host and host_entry in settings.allowed_hosts:
                settings.allowed_hosts.remove(host_entry)
            if owns_origin and origin_entry in settings.allowed_origins:
                settings.allowed_origins.remove(origin_entry)

        return release

    @staticmethod
    def _request_values(ctx: Any) -> tuple[dict[str, str], dict[str, str]]:
        request = ctx.request
        if request is None:
            return {}, {}
        return dict(request.headers), dict(request.cookies)

    async def _list_tools(self, _ctx: Any, _params: Any) -> ListToolsResult:
        catalog = self._catalog
        tools = list(catalog.tools)
        if self._canvas_foundry is not None:
            tools.extend(await self._canvas_foundry.tools(_ctx))
        if self._invoice_canvas is not None:
            tools.extend(await self._invoice_canvas.tools(_ctx))
        if self._task_adapter is not None:
            tools = await self._task_adapter.tools(_ctx, tools)
        if self._managed_work_items is not None:
            managed_tools = await self._managed_work_items.tools(_ctx)
            existing_names = {tool.name for tool in tools}
            if any(
                tool.name not in MANAGED_WORK_ITEM_TOOL_NAMES
                or tool.name in existing_names
                for tool in managed_tools
            ):
                raise MCPError(-32603, "Managed Work Items tools unavailable")
            tools.extend(managed_tools)
        if self._uses_compact_discovery(catalog):
            native_names = (
                {"capability_invoke"} if self._task_adapter is not None else set()
            )
            native_names.update(handler_names(catalog.extensions))
            if self._canvas_foundry is not None:
                from actions.server.foundry.mcp import RESERVED_TOOLS

                native_names.update(RESERVED_TOOLS)
            if self._invoice_canvas is not None:
                from actions.server.data_queries.canvas_mcp import TOOL_NAMES

                native_names.update(TOOL_NAMES)
            if self._managed_work_items is not None:
                native_names.update(MANAGED_WORK_ITEM_TOOL_NAMES)
            projection = self._catalog_projection(catalog)
            tools = [
                tool
                for tool in tools
                if tool.name in native_names or not projection.can_call(tool.name)
            ]
        tools.extend(self._catalog_discovery_tools(catalog.discovery_tool_names))
        return ListToolsResult(tools=tools, **self._catalog_result_metadata(catalog))

    async def _call_tool(self, ctx: Any, params: Any):
        catalog = self._catalog
        if params.name in catalog.discovery_tool_names:
            arguments = params.arguments or {}
            if not isinstance(arguments, dict):
                raise MCPError(
                    INVALID_PARAMS, "Catalog tool arguments must be an object"
                )
            projection = self._catalog_projection(catalog)
            try:
                if params.name == "catalog_search":
                    result = projection.search(
                        arguments.get("query", ""),
                        package=arguments.get("package"),
                        category=arguments.get("category"),
                        limit=arguments.get("limit", 20),
                        page_token=arguments.get("page_token"),
                    )
                elif params.name == "catalog_describe":
                    result = projection.describe(
                        arguments.get("names"), revision=arguments.get("revision", "")
                    )
                else:
                    name = arguments.get("name")
                    revision = arguments.get("revision")
                    if revision != projection.revision:
                        result = {
                            "revision": projection.revision,
                            "stale": True,
                            "error": (
                                "Catalog changed; search and describe again "
                                "before calling."
                            ),
                        }
                    elif not isinstance(name, str):
                        raise ValueError("name must be one exact admitted tool name")
                    elif name in catalog.discovery_tool_names:
                        raise ValueError("catalog tools cannot call catalog tools")
                    elif not projection.contains(name):
                        result = {
                            "revision": projection.revision,
                            "stale": False,
                            "error": (
                                "Exact tool name is unavailable; search and "
                                "describe again."
                            ),
                        }
                    elif not projection.can_call(name):
                        result = {
                            "revision": projection.revision,
                            "stale": False,
                            "error": "This action requires its native direct tool.",
                        }
                    else:
                        call_arguments = arguments.get("arguments")
                        if not isinstance(call_arguments, dict):
                            raise ValueError("arguments must be an object")
                        from types import SimpleNamespace

                        direct_params = SimpleNamespace(
                            name=name, arguments=call_arguments
                        )
                        return await self._call_ordinary_tool(
                            ctx, direct_params, catalog=catalog
                        )
            except (TypeError, ValueError) as exc:
                raise MCPError(INVALID_PARAMS, str(exc)) from exc
            return CallToolResult(
                is_error=params.name == "catalog_call" and "error" in result,
                content=[
                    TextContent(
                        type="text", text=json.dumps(result, ensure_ascii=False)
                    )
                ],
            )
        if (
            params.name == "capability_invoke"
            and isinstance(params.arguments, dict)
            and params.arguments.get("mode") in ("detached", "detached-claimed")
        ):
            if self._task_adapter is None:
                raise MCPError(-32603, "Task host unavailable")
            return await self._task_adapter.create(ctx, params)
        if self._canvas_foundry is not None:
            from actions.server.foundry.mcp import RESERVED_TOOLS

            if params.name in RESERVED_TOOLS:
                return await self._canvas_foundry.call(
                    ctx, params.name, params.arguments or {}
                )
        if self._invoice_canvas is not None:
            from actions.server.data_queries.canvas_mcp import TOOL_NAMES

            if params.name in TOOL_NAMES:
                return await self._invoice_canvas.call(
                    ctx, params.name, params.arguments or {}
                )
        if (
            self._managed_work_items is not None
            and params.name in MANAGED_WORK_ITEM_TOOL_NAMES
        ):
            return await self._managed_work_items.call(
                ctx, params.name, params.arguments or {}
            )
        return await self._call_ordinary_tool(ctx, params)

    async def _call_ordinary_tool(
        self, ctx: Any, params: Any, *, catalog: _McpCatalog | None = None
    ):
        catalog = catalog or self._catalog
        try:
            from actions.server._actions_run import IInternalFuncAPI

            headers, cookies = self._request_values(ctx)
            action_info = catalog.tool_name_to_action_info.get(params.name)
            if action_info is None:
                return CallToolResult(
                    content=[
                        TextContent(
                            type="text",
                            text="Tool name is unavailable. Call tools/list to rediscover "
                            "the current catalog before retrying.",
                        )
                    ],
                    is_error=True,
                )
            func: IInternalFuncAPI = action_info.func
            result = await func(
                response_handler=McpResponseHandler(),
                inputs=params.arguments or {},
                headers=headers,
                cookies=cookies,
            )
            if action_info.output_schema_kind == "string":
                return CallToolResult(
                    content=[TextContent(type="text", text=result)],
                    _meta=action_info.mcp_meta,
                )
            if action_info.output_schema_kind == "object":
                return CallToolResult(
                    content=[], structured_content=result, _meta=action_info.mcp_meta
                )
            if action_info.output_schema_kind == "wrap-in-result-object":
                return CallToolResult(
                    content=[],
                    structured_content={"result": result},
                    _meta=action_info.mcp_meta,
                )
            raise ValueError(
                f"Unknown output schema kind: {action_info.output_schema_kind}"
            )
        except Exception:
            log.exception("Error calling tool %s", params.name)
            raise

    def _catalog_projection(
        self, catalog: _McpCatalog | None = None
    ) -> McpCatalogProjection:
        catalog = self._catalog if catalog is None else catalog
        if (
            catalog is self._catalog
            and self._catalog_projection_cache_catalog is catalog
            and self._catalog_projection_cache is not None
        ):
            return self._catalog_projection_cache
        revision = sha256(
            (
                self._catalog_view_revision(catalog)
                + ":"
                + catalog.invocation_generation
            ).encode()
        ).hexdigest()
        projection = McpCatalogProjection.from_admitted_tools(
            (
                (tool, catalog.tool_name_to_action_info[tool.name])
                for tool in catalog.tools
                if not (
                    self._task_adapter is not None and tool.name == "capability_invoke"
                )
            ),
            revision=revision,
        )
        if catalog is self._catalog:
            self._catalog_projection_cache_catalog = catalog
            self._catalog_projection_cache = projection
        return projection

    @staticmethod
    def _catalog_discovery_tools(names: frozenset[str]) -> list[Tool]:
        schemas = {
            "catalog_search": {
                "type": "object",
                "properties": {
                    "query": {"type": "string", "maxLength": 256},
                    "package": {"type": "string"},
                    "category": {"type": "string"},
                    "limit": {"type": "integer", "minimum": 1, "maximum": 50},
                    "page_token": {"type": "string", "maxLength": 1024},
                },
                "additionalProperties": False,
            },
            "catalog_describe": {
                "type": "object",
                "properties": {
                    "names": {
                        "type": "array",
                        "items": {"type": "string"},
                        "minItems": 1,
                        "maxItems": 16,
                    },
                    "revision": {"type": "string"},
                },
                "required": ["names", "revision"],
                "additionalProperties": False,
            },
            "catalog_call": {
                "type": "object",
                "properties": {
                    "name": {"type": "string"},
                    "revision": {"type": "string"},
                    "arguments": {"type": "object"},
                },
                "required": ["name", "revision", "arguments"],
                "additionalProperties": False,
            },
        }
        descriptions = {
            "catalog_search": (
                "Search the admitted ordinary Action catalog. Results are "
                "suggestions, not permission to call."
            ),
            "catalog_describe": (
                "Return exact schemas for up to 16 admitted ordinary Action "
                "tools at the supplied catalog revision."
            ),
            "catalog_call": (
                "Call one explicitly read-only, non-destructive Action at the current catalog "
                "revision. Native Task, Canvas, MCP App and managed tools "
                "remain on their direct paths."
            ),
        }
        return [
            Tool(
                name=name,
                description=descriptions[name],
                input_schema=schemas[name],
                annotations=ToolAnnotations(
                    read_only_hint=name != "catalog_call",
                    destructive_hint=name == "catalog_call",
                    idempotent_hint=name != "catalog_call",
                    open_world_hint=name == "catalog_call",
                ),
            )
            for name in sorted(names)
        ]

    async def _list_resources(self, _ctx: Any, _params: Any) -> ListResourcesResult:
        catalog = self._catalog
        resources = list(catalog.resources.values())
        if (
            self._canvas_foundry is not None
            and await self._canvas_foundry.principal(_ctx) is not None
        ):
            resources.append(self._canvas_foundry.resource)
        if self._invoice_canvas is not None and await self._invoice_canvas.principal(
            _ctx
        ):
            resources.append(self._invoice_canvas.resource)
        return ListResourcesResult(
            resources=sorted(resources, key=lambda item: str(item.uri)),
            **self._catalog_result_metadata(catalog),
        )

    async def _list_resource_templates(
        self, _ctx: Any, _params: Any
    ) -> ListResourceTemplatesResult:
        catalog = self._catalog
        return ListResourceTemplatesResult(
            resource_templates=sorted(
                catalog.resource_templates, key=lambda item: item.uri_template
            ),
            **self._catalog_result_metadata(catalog),
        )

    async def _read_resource(self, ctx: Any, params: Any) -> ReadResourceResult:
        catalog = self._catalog
        uri = str(params.uri)
        if self._canvas_foundry is not None and uri == self._canvas_foundry.uri:
            if await self._canvas_foundry.principal(ctx) is None:
                raise MCPError(
                    INVALID_PARAMS, "Canvas view unavailable or access denied"
                )
            foundry_resource = self._canvas_foundry.resource
            return ReadResourceResult(
                contents=[
                    TextResourceContents(
                        uri=uri,
                        text=self._canvas_foundry.html,
                        mime_type=foundry_resource.mime_type,
                        _meta=foundry_resource.meta,
                    )
                ],
                _meta=foundry_resource.meta,
            )
        if self._invoice_canvas is not None and uri == self._invoice_canvas.uri:
            if await self._invoice_canvas.principal(ctx) is None:
                raise MCPError(
                    INVALID_PARAMS, "Invoice view unavailable or access denied"
                )
            invoice_resource = self._invoice_canvas.resource
            return ReadResourceResult(
                contents=[
                    TextResourceContents(
                        uri=uri,
                        text=self._invoice_canvas.html,
                        mime_type=invoice_resource.mime_type,
                        _meta=invoice_resource.meta,
                    )
                ]
            )
        action_info = catalog.resource_to_action_info.get(uri)
        mime_type = None
        inputs: dict[str, Any] = {}
        if action_info:
            resource = catalog.resources.get(params.uri)
            mime_type = resource.mime_type if resource else None
        else:
            for template in catalog.resource_templates:
                found_params = self._resource_template_matches(
                    template.uri_template, uri
                )
                if found_params:
                    mime_type = template.mime_type
                    inputs = found_params
                    action_info = catalog.resource_template_to_action_info[
                        template.uri_template
                    ]
                    break
        if not action_info:
            raise MCPError(
                INVALID_PARAMS,
                f"No resource found for URI: {uri}. Rediscover with resources/list "
                "and resources/templates/list before retrying.",
            )
        for projection in catalog.resource_routing_history:
            previous = projection.owner(uri)
            if previous is not None and previous != action_info.identity:
                raise MCPError(
                    INVALID_PARAMS,
                    f"Resource URI {uri!r} has a conflicting historical owner. "
                    "Rediscover with resources/list and resources/templates/list. "
                    "Rediscovery does not reauthorize this URI; use a renamed, "
                    "non-conflicting resource route.",
                )
        headers, cookies = self._request_values(ctx)
        result = await action_info.func(
            response_handler=McpResponseHandler(),
            inputs=inputs,
            headers=headers,
            cookies=cookies,
        )
        if isinstance(result, str):
            text = result
            default_mime = "text/plain"
        elif isinstance(result, bytes):
            text = result.decode()
            default_mime = "application/octet-stream"
        else:
            text = json.dumps(result, indent=2)
            default_mime = "application/json"
        return ReadResourceResult(
            _meta=action_info.mcp_meta,
            contents=[
                TextResourceContents(
                    uri=uri,
                    text=text,
                    mime_type=mime_type or default_mime,
                    _meta=action_info.mcp_meta,
                )
            ],
        )

    async def _list_prompts(self, _ctx: Any, _params: Any) -> ListPromptsResult:
        catalog = self._catalog
        return ListPromptsResult(
            prompts=list(catalog.prompts), **self._catalog_result_metadata(catalog)
        )

    @property
    def catalog_revision(self) -> str:
        return self._bound_catalog_revision(self._catalog)

    def _bound_catalog_revision(self, catalog: _McpCatalog) -> str:
        revision = self._catalog_revision(catalog)
        if self._canvas_foundry is not None:
            revision = sha256(
                json.dumps(
                    {
                        "catalog": revision,
                        "canvas": self._canvas_foundry.catalog_identity,
                    },
                    sort_keys=True,
                ).encode()
            ).hexdigest()
        if self._task_adapter is not None:
            revision = sha256(
                (revision + ":actions.current-detached-task-catalog/v1").encode()
            ).hexdigest()
        if self._invoice_canvas is None:
            return revision
        payload = {
            "catalog": revision,
            "invoiceScope": self._invoice_canvas.facade.scope.model_dump(mode="json"),
            "resourceUri": self._invoice_canvas.uri,
        }
        return sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()

    @staticmethod
    def _catalog_revision(catalog: _McpCatalog) -> str:
        catalog_contents: dict[str, Any] = {
            "discoveryTools": sorted(catalog.discovery_tool_names),
            "prompts": [
                item.model_dump(by_alias=True, mode="json", exclude_none=True)
                for item in sorted(catalog.prompts, key=lambda item: item.name)
            ],
            "resources": [
                item.model_dump(by_alias=True, mode="json", exclude_none=True)
                for item in sorted(
                    catalog.resources.values(), key=lambda item: str(item.uri)
                )
            ],
            "resourceTemplates": [
                item.model_dump(by_alias=True, mode="json", exclude_none=True)
                for item in sorted(
                    catalog.resource_templates, key=lambda item: item.uri_template
                )
            ],
            "tools": [
                item.model_dump(by_alias=True, mode="json", exclude_none=True)
                for item in sorted(catalog.tools, key=lambda item: item.name)
            ],
        }
        if catalog.extensions:
            catalog_contents["extensions"] = catalog.extensions
        canonical = json.dumps(catalog_contents, sort_keys=True, separators=(",", ":"))
        return sha256(canonical.encode("utf-8")).hexdigest()

    def _uses_compact_discovery(self, catalog: _McpCatalog) -> bool:
        return (
            self.compact_discovery
            and catalog.discovery_tool_names == BUILTIN_TOOL_NAMES
        )

    def _catalog_view_revision(self, catalog: _McpCatalog) -> str:
        revision = self._bound_catalog_revision(catalog)
        if self._uses_compact_discovery(catalog):
            return sha256(
                (revision + ":actions.compact-catalog/v1").encode()
            ).hexdigest()
        return revision

    def _catalog_result_metadata(
        self, catalog: _McpCatalog | None = None
    ) -> dict[str, Any]:
        if catalog is None:
            catalog = self._catalog
        return {
            "_meta": {CATALOG_REVISION_META_KEY: self._catalog_view_revision(catalog)},
            "ttlMs": CATALOG_TTL_MS,
            "cacheScope": CATALOG_CACHE_SCOPE,
        }

    async def _get_prompt(self, ctx: Any, params: Any) -> GetPromptResult:
        catalog = self._catalog
        action_info = catalog.prompt_name_to_action_info.get(params.name)
        if action_info is None:
            raise MCPError(
                INVALID_PARAMS,
                f"No prompt found for name: {params.name}. "
                "Rediscover with prompts/list before retrying.",
            )
        headers, cookies = self._request_values(ctx)
        result = await action_info.func(
            response_handler=McpResponseHandler(),
            inputs=params.arguments or {},
            headers=headers,
            cookies=cookies,
        )
        return GetPromptResult(
            _meta=action_info.mcp_meta,
            description=action_info.doc_desc,
            messages=[
                PromptMessage(
                    role="user", content=TextContent(type="text", text=result)
                )
            ],
        )

    def _resource_template_matches(
        self, uri_template: str, uri: str
    ) -> dict[str, Any] | None:
        return resource_template_matches(uri_template, uri)

    @staticmethod
    def resolve_tool_names(
        actions: Iterable[tuple[Any, Any]],
        *,
        bare_name_owners: Mapping[str, tuple[str, str]] | None = None,
    ) -> dict[str, str]:
        """Name a complete, filtered tool set independently of database order."""
        return McpServerSetupHelper.resolve_action_names(
            (
                (package, action)
                for package, action in actions
                if (json.loads(action.options) if action.options else {}).get("kind")
                not in ("resource", "prompt")
            ),
            bare_name_owners=bare_name_owners,
        )

    @staticmethod
    def resolve_action_names(
        actions: Iterable[tuple[Any, Any]],
        *,
        bare_name_owners: Mapping[str, tuple[str, str]] | None = None,
    ) -> dict[str, str]:
        """Preserve unambiguous bare names; qualify collisions deterministically."""
        tools = [(package.name, action) for package, action in actions]
        counts = Counter(action.name for _, action in tools)
        bare_name_owners = bare_name_owners or {}
        names: dict[str, str] = {}
        for package_name, action in tools:
            owner = bare_name_owners.get(action.name)
            if owner == (package_name, action.name) or (
                owner is None and counts[action.name] == 1
            ):
                names[action.id] = action.name
        used = set(names.values()) | bare_name_owners.keys()
        identities: set[tuple[str, str]] = set()
        for package_name, action in sorted(
            tools, key=lambda item: (item[0], item[1].name)
        ):
            identity = (package_name, action.name)
            if identity in identities:
                raise ValueError(f"duplicate tool identity: {identity!r}")
            identities.add(identity)
            if action.id in names:
                continue
            stem = re.sub(r"[^A-Za-z0-9_.-]", "_", f"{package_name}__{action.name}")
            name = stem
            if len(name) > 64 or name in used:
                # JSON pair encoding distinguishes embedded qualification separators.
                digest = sha256(json.dumps(identity).encode("utf-8")).hexdigest()[:16]
                suffix = f"_{digest}"
                name = stem[: 64 - len(suffix)] + suffix
                index = 1
                while name in used:
                    suffix = f"_{digest}_{index}"
                    name = stem[: 64 - len(suffix)] + suffix
                    index += 1
            names[action.id] = name
            used.add(name)
        return names

    def register_action(
        self,
        func: Callable,
        action_package: Any,
        action: Any,
        display_name: str,
        doc_desc: str,
        *,
        tool_name: str | None = None,
    ) -> None:
        catalog = self._catalog
        options = json.loads(action.options) if action.options else {}
        # Standalone adapter callers may omit package data and have no durable
        # history. Runtime admission always supplies the original package owner.
        identity = (
            (action_package.name, action.name) if action_package is not None else None
        )
        mcp_meta = options.get("_meta")
        if mcp_meta is not None and not isinstance(mcp_meta, dict):
            raise ValueError(f"MCP _meta for {action.name} must be an object")
        kind = options.get("kind", "action")
        if (
            kind not in ("resource", "prompt")
            and (tool_name or action.name) in catalog.discovery_tool_names
        ):
            raise ValueError("reserved MCP catalog discovery tool name")
        if self._canvas_foundry is not None:
            from actions.server.foundry.mcp import RESERVED_TOOLS

            uri = options.get("uri", "")
            if (
                kind not in ("resource", "prompt")
                and (tool_name or action.name) in RESERVED_TOOLS
            ) or (
                kind == "resource"
                and (
                    uri == self._canvas_foundry.uri
                    or resource_template_matches(uri, self._canvas_foundry.uri)
                    is not None
                )
            ):
                raise ValueError("foundry Canvas catalog identity collision")
        if (
            self._managed_work_items is not None
            and kind not in ("resource", "prompt")
            and (tool_name or action.name) in MANAGED_WORK_ITEM_TOOL_NAMES
        ):
            raise ValueError("managed Work Items catalog identity collision")
        if kind == "resource":
            uri = options.get("uri")
            if not uri:
                raise ValueError(f"Resource {action.name} has no URI")
            if "{" in uri and "}" in uri:
                if uri in catalog.resource_template_to_action_info:
                    raise ValueError(f"duplicate resource template URI: {uri}")
                catalog.resource_templates.append(
                    ResourceTemplate(
                        uri_template=uri,
                        name=action.name,
                        description=doc_desc,
                        mime_type=options.get("mime_type"),
                        _meta=mcp_meta,
                    )
                )
                catalog.resource_template_to_action_info[uri] = ActionInfo(
                    func,
                    action,
                    display_name,
                    doc_desc,
                    "string",
                    mcp_meta,
                    identity,
                )
                catalog.resource_templates.sort(key=lambda item: item.uri_template)
            else:
                resource_uri = uri
                if resource_uri in catalog.resources:
                    raise ValueError(f"duplicate resource URI: {resource_uri}")
                catalog.resources[resource_uri] = Resource(
                    uri=resource_uri,
                    name=action.name,
                    description=doc_desc,
                    mime_type=options.get("mime_type"),
                    size=options.get("size"),
                    _meta=mcp_meta,
                )
                catalog.resource_to_action_info[uri] = ActionInfo(
                    func,
                    action,
                    display_name,
                    doc_desc,
                    "string",
                    mcp_meta,
                    identity,
                )
            return
        if kind == "prompt":
            if action.name in catalog.prompt_name_to_action_info:
                raise ValueError(f"duplicate prompt name: {action.name}")
            schema = json.loads(action.input_schema)
            required = schema.get("required", [])
            catalog.prompts.append(
                Prompt(
                    name=action.name,
                    description=doc_desc,
                    arguments=[
                        PromptArgument(
                            name=name,
                            description=prop.get("description"),
                            required=name in required,
                        )
                        for name, prop in schema.get("properties", {}).items()
                    ],
                    _meta=mcp_meta,
                )
            )
            catalog.prompt_name_to_action_info[action.name] = ActionInfo(
                func,
                action,
                display_name,
                doc_desc,
                "string",
                mcp_meta,
                identity,
            )
            catalog.prompts.sort(key=lambda item: item.name)
            return

        tool_name = action.name if tool_name is None else tool_name
        if tool_name in catalog.tool_name_to_action_info:
            raise ValueError(f"duplicate tool name: {tool_name}")
        output_schema = json.loads(action.output_schema)
        if output_schema.get("type") == "string":
            output_schema_kind: OutputSchemaKind = "string"
            use_output_schema = None
        elif output_schema.get("type") == "object":
            output_schema_kind = "object"
            use_output_schema = output_schema
        else:
            output_schema_kind = "wrap-in-result-object"
            use_output_schema = {
                "type": "object",
                "properties": {"result": output_schema},
                "required": ["result"],
            }
        catalog.tools.append(
            Tool(
                name=tool_name,
                description=doc_desc,
                input_schema=json.loads(action.input_schema),
                output_schema=use_output_schema,
                annotations=ToolAnnotations(
                    title=options.get("title") or display_name,
                    read_only_hint=options.get("read_only_hint", False),
                    destructive_hint=options.get("destructive_hint", True),
                    idempotent_hint=options.get("idempotent_hint", False),
                    open_world_hint=options.get("open_world_hint", True),
                ),
                _meta=mcp_meta,
            )
        )
        catalog.tool_name_to_action_info[tool_name] = ActionInfo(
            func,
            action,
            display_name,
            doc_desc,
            output_schema_kind,
            mcp_meta,
            identity,
            options.get(HANDLER_OPTION),
        )
        catalog.tools.sort(key=lambda item: item.name)

    def replace_catalog(self, replacement: "McpServerSetupHelper") -> None:
        """Atomically publish a fully built catalog for the persistent server."""
        self._validate_ui_resource_references(replacement._catalog)
        self._validate_bound_catalog(replacement._catalog)
        self.publish_validated_catalog(replacement)

    def _validate_bound_catalog(self, catalog: _McpCatalog) -> None:
        catalog.extensions = admitted_extensions(catalog.tool_name_to_action_info)
        conflicts = self.server.extensions.keys() & catalog.extensions.keys()
        if conflicts:
            raise ValueError(
                f"Server extension already registered: {sorted(conflicts)}"
            )
        if (
            self._managed_work_items is not None
            and MANAGED_WORK_ITEM_TOOL_NAMES.intersection(
                catalog.tool_name_to_action_info
            )
        ):
            raise ValueError("managed Work Items catalog identity collision")
        if self._canvas_foundry is not None:
            from actions.server.foundry.mcp import RESERVED_TOOLS

            uri = self._canvas_foundry.uri
            if (
                RESERVED_TOOLS.intersection(catalog.tool_name_to_action_info)
                or uri in catalog.resources
                or any(
                    resource_template_matches(template.uri_template, uri) is not None
                    for template in catalog.resource_templates
                )
            ):
                raise ValueError("foundry Canvas catalog identity collision")
        if self._invoice_canvas is None:
            return
        from actions.server.data_queries.canvas_mcp import TOOL_NAMES

        if (
            TOOL_NAMES.intersection(catalog.tool_name_to_action_info)
            or self._invoice_canvas.uri in catalog.resources
            or any(
                resource_template_matches(
                    template.uri_template, self._invoice_canvas.uri
                )
                is not None
                for template in catalog.resource_templates
            )
        ):
            raise ValueError("invoice Canvas catalog identity collision")

    def publish_validated_catalog(self, replacement: "McpServerSetupHelper") -> None:
        """Publish the private catalog already validated during preparation."""
        catalog = replacement._catalog
        with self._admission_lock:
            self._catalog = catalog
        self._catalog_projection_cache_catalog = None
        self._catalog_projection_cache = None
        self._tools = catalog.tools
        self._tool_name_to_action_info = catalog.tool_name_to_action_info
        self._resources = catalog.resources
        self._resource_to_action_info = catalog.resource_to_action_info
        self._resource_templates = catalog.resource_templates
        self._resource_template_to_action_info = (
            catalog.resource_template_to_action_info
        )
        self._prompts = catalog.prompts
        self._prompt_name_to_action_info = catalog.prompt_name_to_action_info

    @staticmethod
    def _validate_ui_resource_references(catalog: _McpCatalog) -> None:
        """Validate MCP Apps associations before making a catalog visible."""
        expected_mime_type = "text/html;profile=mcp-app"

        def is_ui_uri(value: object) -> bool:
            if not isinstance(value, str) or any(char.isspace() for char in value):
                return False
            try:
                parsed = urlsplit(value)
                _ = parsed.port
            except ValueError:
                return False
            return parsed.scheme == "ui" and parsed.hostname is not None

        def uses_ui_scheme(value: object) -> bool:
            if not isinstance(value, str):
                return False
            try:
                return urlsplit(value).scheme == "ui"
            except ValueError:
                return value[:3].lower() == "ui:"

        for uri, action_info in catalog.resource_to_action_info.items():
            meta = action_info.mcp_meta
            has_ui_meta = isinstance(meta, dict) and "ui" in meta
            if uses_ui_scheme(uri) or has_ui_meta:
                resource = catalog.resources.get(uri)
                if not is_ui_uri(uri) or resource is None:
                    raise ValueError(
                        f"MCP Apps resource {uri!r} has an invalid UI resource URI"
                    )
                if resource.mime_type != expected_mime_type:
                    raise ValueError(
                        f"MCP Apps resource {uri!r} must use MIME type {expected_mime_type!r}"
                    )

        for action_info in catalog.tool_name_to_action_info.values():
            meta = action_info.mcp_meta
            ui = meta.get("ui") if isinstance(meta, dict) else None
            if not isinstance(ui, dict) or "resourceUri" not in ui:
                continue
            resource_uri = ui["resourceUri"]
            if not isinstance(resource_uri, str):
                raise ValueError(
                    f"MCP tool {action_info.action.name} has an invalid UI resource URI"
                )
            if not is_ui_uri(resource_uri):
                raise ValueError(
                    f"MCP tool {action_info.action.name} has an invalid UI resource URI"
                )
            resource = catalog.resources.get(resource_uri)
            if resource is None:
                raise ValueError(
                    f"MCP tool {action_info.action.name} references missing UI resource {resource_uri!r}"
                )
            if resource.mime_type != expected_mime_type:
                raise ValueError(
                    f"MCP UI resource {resource_uri!r} must use MIME type {expected_mime_type!r}"
                )

    def unregister_actions(self) -> None:
        self._init_state()

    def _init_state(self) -> None:
        self._catalog = _McpCatalog([], {}, {}, {}, [], {}, [], {})
        self._catalog_projection_cache_catalog = None
        self._catalog_projection_cache = None
        self._tools = self._catalog.tools
        self._tool_name_to_action_info = self._catalog.tool_name_to_action_info
        self._resources = self._catalog.resources
        self._resource_to_action_info = self._catalog.resource_to_action_info
        self._resource_templates = self._catalog.resource_templates
        self._resource_template_to_action_info = (
            self._catalog.resource_template_to_action_info
        )
        self._prompts = self._catalog.prompts
        self._prompt_name_to_action_info = self._catalog.prompt_name_to_action_info
