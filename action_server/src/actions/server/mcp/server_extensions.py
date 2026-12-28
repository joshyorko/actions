"""Resolve package-owned handlers before filtering and publish only admitted names."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import TYPE_CHECKING, Any

import yaml

from .catalog import BUILTIN_TOOL_NAMES, _schema_is_bounded

if TYPE_CHECKING:
    from actions.server._models import Action

    from .setup_mcp_server_v2 import ActionInfo

MANIFEST = "mcp-extensions.yaml"
MAX_MANIFEST_BYTES = 4096
HANDLER_OPTION = "_mcp_extension_handler"
MENTIONS = "openai/mentions"
SETTINGS = "openai/settings"
_ROLES = {MENTIONS: ("searchTool",), SETTINGS: ("readTool", "updateTool")}


def _mapping(node: yaml.Node | None) -> dict[str, yaml.Node]:
    """Only two levels of plain mappings are needed. Never construct YAML objects."""
    if not isinstance(node, yaml.MappingNode) or node.tag != "tag:yaml.org,2002:map":
        raise ValueError("expected a mapping")
    result = {}
    for key, value in node.value:
        if not isinstance(key, yaml.ScalarNode) or key.tag != "tag:yaml.org,2002:str":
            raise ValueError("expected string keys")
        if key.value in result:
            raise ValueError(f"duplicate key {key.value!r}")
        result[key.value] = value
    return result


def _string(node: yaml.Node | None, field: str) -> str:
    if isinstance(node, yaml.ScalarNode) and node.tag == "tag:yaml.org,2002:str":
        value = node.value
        if (
            value
            and value == value.strip()
            and value.isprintable()
            and len(value) <= 128
        ):
            return value
    raise ValueError(
        f"{field} must be a nonblank printable string of at most 128 characters"
    )


def _declarations(path: Path) -> dict[str, dict[str, str]]:
    from actions.server.package.private_paths import read_member

    if path.is_symlink() or path.stat().st_size > MAX_MANIFEST_BYTES:
        raise ValueError(
            f"expected a regular file of at most {MAX_MANIFEST_BYTES} bytes"
        )
    raw, _ = read_member(path.parent, path, set())
    if len(raw) > MAX_MANIFEST_BYTES:
        raise ValueError(f"manifest exceeds {MAX_MANIFEST_BYTES} bytes")
    try:
        entries = _mapping(yaml.compose(raw.decode("utf-8"), Loader=yaml.SafeLoader))
    except (UnicodeError, yaml.YAMLError, RecursionError) as exc:
        raise ValueError("invalid UTF-8 YAML") from exc
    bindings: dict[str, dict[str, str]] = {}
    for extension, node in entries.items():
        if extension not in _ROLES:
            raise ValueError(f"unknown or reserved server extension {extension!r}")
        fields = _mapping(node)
        hint = {}
        if extension == MENTIONS and "searchHint" in fields:
            hint["searchHint"] = _string(fields.pop("searchHint"), "searchHint")
        if set(fields) != set(_ROLES[extension]):
            raise ValueError(
                f"{extension} requires exactly {', '.join(_ROLES[extension])}"
            )
        for role, value in fields.items():
            name = _string(value, role)
            if (
                not re.fullmatch(r"[A-Za-z0-9_.-]{1,64}", name)
                or name in BUILTIN_TOOL_NAMES
            ):
                raise ValueError(f"invalid or reserved {role} name {name!r}")
            if name in bindings:
                raise ValueError(
                    f"tool {name!r} cannot have more than one handler role"
                )
            bindings[name] = {"role": role, **hint}
    return bindings


def _required(schema: dict[str, Any], key: str, kind: str) -> dict[str, Any]:
    prop = schema.get("properties", {}).get(key)
    if (
        key not in schema.get("required", [])
        or not isinstance(prop, dict)
        or prop.get("type") != kind
    ):
        raise ValueError(f"expected required {kind} property {key!r}")
    return prop


def _contains_reference(value: Any) -> bool:
    if isinstance(value, dict):
        return any(
            key in {"$ref", "$dynamicRef", "$recursiveRef"} or _contains_reference(item)
            for key, item in value.items()
        )
    return isinstance(value, list) and any(_contains_reference(item) for item in value)


def _validate_update(inputs: dict[str, Any]) -> None:
    patch = _required(inputs, "set", "object")
    properties = patch.get("properties", {})
    required = patch.get("required", [])
    additional = patch.get("additionalProperties")
    if (
        inputs["required"] != ["set"]
        or inputs.get("maxProperties", 1) < 1
        or inputs.get("minProperties", 0) > 1
        or patch.get("minProperties", 0) > 1
        or patch.get("maxProperties", 1) < 1
        or (required and (len(properties) != 1 or required != list(properties)))
        or (not properties and additional is False)
    ):
        raise ValueError("settings updates must accept a partial 'set' object")
    fields = list(properties.values())
    if isinstance(additional, dict):
        fields.append(additional)
    for field in fields:
        if not isinstance(field, dict) or field.get("type") not in (
            "string",
            "integer",
            "number",
            "boolean",
        ):
            raise ValueError("settings changes must be primitive values")


def _validate_handler(role: str, action: Action, options: dict[str, Any]) -> None:
    from jsonschema import SchemaError, ValidationError

    from actions.server._actions_run import _get_json_validator

    if options.get("kind") != "tool":
        raise ValueError("expected an @mcp.tool in this package")
    if role == "updateTool":
        if options.get("read_only_hint") is not False:
            raise ValueError("settings update requires read_only_hint=False")
    elif (
        options.get("read_only_hint") is not True
        or options.get("destructive_hint") is not False
    ):
        raise ValueError("requires read_only_hint=True and destructive_hint=False")

    inputs = json.loads(action.input_schema)
    output = json.loads(action.output_schema)
    for schema in (inputs, output):
        if (
            not isinstance(schema, dict)
            or schema.get("type") != "object"
            or not _schema_is_bounded(schema)
        ):
            raise ValueError("expected bounded object input and output schemas")
        # Core inlines references. Never resolve an external reference at import.
        if _contains_reference(schema):
            raise ValueError("expected an inline schema")
    try:
        validate = _get_json_validator(inputs)
        _get_json_validator(output)
    except SchemaError as exc:
        raise ValueError("invalid handler JSON schema") from exc
    if role == "updateTool":
        _validate_update(inputs)
        _required(output, "values", "object")
        return
    try:
        validate({"query": ""} if role == "searchTool" else {})
    except ValidationError as exc:
        raise ValueError(
            "must accept an empty query or empty settings read arguments"
        ) from exc
    if role == "readTool":
        _required(output, "schema", "object")
        _required(output, "values", "object")
    else:
        _required(inputs, "query", "string")
        items = _required(output, "items", "array").get("items")
        if not isinstance(items, dict) or items.get("type") != "object":
            raise ValueError("expected an array of resource links")
        _required(items, "name", "string")
        _required(items, "uri", "string")
        if _required(items, "type", "string").get("const") != "resource_link":
            raise ValueError("expected resource_link items")


def bind_package_extensions(directory: Path, actions: list[Action]) -> None:
    """Bind against the complete source snapshot, before CLI selection or aliasing."""
    path = directory.resolve() / MANIFEST
    if not path.exists() and not path.is_symlink():
        return
    by_name = {action.name: action for action in actions}
    pending = []
    try:
        for name, binding in _declarations(path).items():
            action = by_name.get(name)
            if action is None:
                raise ValueError(
                    f"{binding['role']} must name a local tool, unknown {name!r}"
                )
            options = json.loads(action.options)
            try:
                _validate_handler(binding["role"], action, options)
            except ValueError as exc:
                raise ValueError(f"{binding['role']} {name!r} {exc}") from exc
            pending.append((action, json.dumps({**options, HANDLER_OPTION: binding})))
    except ValueError as exc:
        raise ValueError(f"{MANIFEST}: {exc}") from exc
    for action, serialized in pending:
        action.options = serialized


def admitted_extensions(tools: dict[str, ActionInfo]) -> dict[str, dict[str, str]]:
    """Reassemble package declarations using this view's final, authorized names."""
    providers: dict[str, str] = {}
    extensions: dict[str, dict[str, str]] = {}
    for name, info in tools.items():
        handler = info.extension_handler
        if handler is None:
            continue
        role = handler["role"]
        extension = MENTIONS if role == "searchTool" else SETTINGS
        if info.identity is None or role not in _ROLES[extension]:
            raise ValueError(f"invalid extension handler {name!r}")
        package = info.identity[0]
        owner = providers.setdefault(extension, package)
        fields = extensions.setdefault(extension, {})
        if owner != package or role in fields:
            raise ValueError(
                f"conflicting {extension} providers in {owner!r} and {package!r}"
            )
        fields[role] = name
        if role == "searchTool" and "searchHint" in handler:
            fields["searchHint"] = handler["searchHint"]
    if SETTINGS in extensions and len(extensions[SETTINGS]) != 2:
        del extensions[SETTINGS]
    return extensions


def handler_names(extensions: dict[str, dict[str, str]]) -> set[str]:
    """Handlers advertised by the server must stay directly discoverable."""
    return {fields[role] for key, fields in extensions.items() for role in _ROLES[key]}
