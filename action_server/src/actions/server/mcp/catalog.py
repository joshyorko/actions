"""Bounded search and exact descriptions for the admitted ordinary MCP catalog."""

from __future__ import annotations

import base64
import copy
import json
import re
import unicodedata
from collections import Counter
from collections.abc import Iterable
from dataclasses import dataclass
from hashlib import sha256
from itertools import islice
from typing import Any

MAX_QUERY_LENGTH = 256
MAX_QUERY_TOKENS = 12
MAX_PAGE_SIZE = 50
MAX_PAGE_TOKEN_LENGTH = 1024
MAX_DESCRIBE_NAMES = 16
MAX_METADATA_ITEMS = 16
MAX_METADATA_ITEM_LENGTH = 64
MAX_SUMMARY_LENGTH = 512
MAX_CANDIDATES = 10_000
MAX_SCHEMA_BYTES = 32_768
MAX_INPUT_FIELDS = 128
MAX_CATEGORY_INVENTORY = 100
MAX_SCHEMA_NODES = 4_096
MAX_SCHEMA_DEPTH = 32
MAX_ENTRY_TEXT = 256
MAX_EXACT_NAME = 256
BUILTIN_TOOL_NAMES = frozenset({"catalog_search", "catalog_describe", "catalog_call"})


def _filter_key(value: str | None) -> str | None:
    if value is None:
        return None
    return unicodedata.normalize("NFKC", value).strip().casefold()


@dataclass(frozen=True)
class _Entry:
    name: str
    package: str
    action: str
    title: str
    summary: str
    categories: tuple[str, ...]
    tags: tuple[str, ...]
    annotations: dict[str, Any]
    input_schema: dict[str, Any]
    output_schema: dict[str, Any] | None
    searchable_tokens: frozenset[str]
    name_tokens: frozenset[str]
    instructions: str
    input_schema_available: bool
    output_schema_available: bool
    schema_truncated: bool

    def supports_catalog_call(self) -> bool:
        return (
            self.input_schema_available
            and self.annotations.get("readOnlyHint") is True
            and self.annotations.get("destructiveHint") is False
        )

    def summary_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "package": self.package,
            "action": self.action,
            "title": self.title,
            "summary": self.summary,
            "categories": list(self.categories),
            "annotations": dict(self.annotations),
            "catalog_callable": self.supports_catalog_call(),
            "input_schema_available": self.input_schema_available,
            "output_schema_available": self.output_schema_available,
        }


def _clean_text(value: Any, limit: int) -> str:
    if not isinstance(value, str):
        return ""
    safe_value = value[:limit].encode("utf-8", "replace").decode("utf-8")
    return " ".join(safe_value.split())


def _clean_values(value: Any) -> tuple[str, ...]:
    if not isinstance(value, list):
        return ()
    result: list[str] = []
    seen: set[str] = set()
    for item in value[:MAX_METADATA_ITEMS]:
        cleaned = _clean_text(item, MAX_METADATA_ITEM_LENGTH)
        key = cleaned.casefold()
        if cleaned and key not in seen:
            seen.add(key)
            result.append(cleaned)
    return tuple(result)


def _normalise(value: str) -> str:
    value = unicodedata.normalize("NFKC", value)
    value = re.sub(r"([a-z0-9])([A-Z])", r"\1 \2", value)
    return " ".join(re.findall(r"[^\W_]+", value.casefold(), flags=re.UNICODE))


def _tokens(value: str) -> tuple[str, ...]:
    return tuple(dict.fromkeys(_normalise(value).split()))


def _within_one_edit(left: str, right: str) -> bool:
    """Return whether same-length-or-near strings differ by at most one edit."""
    if abs(len(left) - len(right)) > 1:
        return False
    if left == right:
        return True
    if len(left) == len(right):
        mismatches = [index for index, (a, b) in enumerate(zip(left, right)) if a != b]
        if (
            len(mismatches) == 2
            and mismatches[1] == mismatches[0] + 1
            and left[mismatches[0]] == right[mismatches[1]]
            and left[mismatches[1]] == right[mismatches[0]]
        ):
            return True
    if len(left) > len(right):
        left, right = right, left
    i = j = edits = 0
    while i < len(left) and j < len(right):
        if left[i] == right[j]:
            i += 1
            j += 1
            continue
        edits += 1
        if edits > 1:
            return False
        if len(left) == len(right):
            i += 1
        j += 1
    return edits + (j < len(right)) <= 1


def _schema_field_names(schema: dict[str, Any]) -> str:
    names: list[str] = []
    properties = schema.get("properties")
    if isinstance(properties, dict):
        names.extend(
            key[:96]
            for key in islice(properties, MAX_INPUT_FIELDS)
            if isinstance(key, str)
        )
    return " ".join(names)


def _schema_is_bounded(schema: dict[str, Any] | None) -> bool:
    if schema is None:
        return False
    stack: list[tuple[Any, int]] = [(schema, 0)]
    size = nodes = 0
    while stack:
        value, depth = stack.pop()
        nodes += 1
        if nodes > MAX_SCHEMA_NODES or depth > MAX_SCHEMA_DEPTH:
            return False
        if isinstance(value, dict):
            size += 2
            if len(value) > MAX_SCHEMA_NODES:
                return False
            for key, item in value.items():
                if not isinstance(key, str) or re.search(r"[\ud800-\udfff]", key):
                    return False
                size += len(key.encode("utf-8")) * 6 + 6
                stack.append((item, depth + 1))
        elif isinstance(value, list):
            size += 2
            if len(value) > MAX_SCHEMA_NODES:
                return False
            stack.extend((item, depth + 1) for item in value)
        elif isinstance(value, str):
            if re.search(r"[\ud800-\udfff]", value):
                return False
            size += len(value.encode("utf-8")) * 6 + 2
        elif isinstance(value, (bool, int, float)):
            size += len(str(value)) + 1
        elif value is None:
            size += 16
        else:
            return False
        if size > MAX_SCHEMA_BYTES:
            return False
    return True


class McpCatalogProjection:
    """Immutable view of the active ordinary MCP tools from one catalog generation."""

    def __init__(
        self, entries: tuple[_Entry, ...], revision: str, *, truncated: bool = False
    ) -> None:
        self._entries = entries
        self._by_name = {entry.name: entry for entry in entries}
        self.revision = revision
        self.truncated = truncated
        counts = Counter(category for entry in entries for category in entry.categories)
        self._categories = tuple(
            {"name": name, "count": counts[name]}
            for name in sorted(counts, key=lambda value: (value.casefold(), value))
        )

    @classmethod
    def from_admitted_tools(
        cls, tools_and_info: Iterable[tuple[Any, Any]], *, revision: str
    ) -> "McpCatalogProjection":
        entries: list[_Entry] = []
        truncated = False
        for tool, info in tools_and_info:
            metadata = info.mcp_meta if isinstance(info.mcp_meta, dict) else {}
            if isinstance(metadata.get("ui"), dict):
                continue
            if len(entries) >= MAX_CANDIDATES:
                truncated = True
                break
            identity = info.identity or ("", info.action.name)
            package, action = identity
            if len(tool.name) > MAX_EXACT_NAME:
                truncated = True
                continue
            try:
                tool.name.encode("utf-8")
            except UnicodeEncodeError:
                truncated = True
                continue
            catalog_meta = metadata.get("actions.catalog")
            if not isinstance(catalog_meta, dict):
                catalog_meta = {}
            categories = _clean_values(catalog_meta.get("categories"))
            tags = _clean_values(catalog_meta.get("tags"))
            input_schema = (
                tool.input_schema if isinstance(tool.input_schema, dict) else {}
            )
            output_schema = (
                tool.output_schema if isinstance(tool.output_schema, dict) else None
            )
            input_schema_available = _schema_is_bounded(input_schema)
            output_schema_available = _schema_is_bounded(output_schema)
            title = _clean_text(
                (tool.annotations.title if tool.annotations else None) or tool.name,
                MAX_METADATA_ITEM_LENGTH,
            )
            summary = _clean_text(
                catalog_meta.get("summary") or tool.description or "",
                MAX_SUMMARY_LENGTH,
            )
            annotations: dict[str, Any] = {}
            if tool.annotations is not None:
                raw_annotations = tool.annotations.model_dump(
                    by_alias=True, mode="json", exclude_none=True
                )
                annotations = {
                    key: _clean_text(value, MAX_METADATA_ITEM_LENGTH)
                    if isinstance(value, str)
                    else value
                    for key, value in raw_annotations.items()
                    if isinstance(value, (str, bool, int, float))
                }
            searchable = " ".join(
                (
                    tool.name[:MAX_ENTRY_TEXT],
                    package[:MAX_ENTRY_TEXT],
                    action[:MAX_ENTRY_TEXT],
                    title,
                    summary,
                    " ".join(categories),
                    " ".join(tags),
                    _schema_field_names(input_schema),
                )
            )
            entries.append(
                _Entry(
                    name=tool.name,
                    package=package[:MAX_ENTRY_TEXT],
                    action=action[:MAX_ENTRY_TEXT],
                    title=title,
                    summary=summary,
                    categories=categories,
                    tags=tags,
                    annotations=annotations,
                    input_schema=input_schema,
                    output_schema=output_schema,
                    searchable_tokens=frozenset(_normalise(searchable).split()),
                    name_tokens=frozenset(_normalise(tool.name).split()),
                    instructions=_clean_text(tool.description or "", 4096),
                    input_schema_available=input_schema_available,
                    output_schema_available=output_schema_available,
                    schema_truncated=not input_schema_available
                    or (output_schema is not None and not output_schema_available),
                )
            )
        entries.sort(key=lambda item: item.name)
        return cls(
            tuple(entries),
            revision,
            truncated=truncated,
        )

    def categories(self) -> list[dict[str, Any]]:
        return [dict(item) for item in self._categories[:MAX_CATEGORY_INVENTORY]]

    def categories_truncated(self) -> bool:
        return len(self._categories) > MAX_CATEGORY_INVENTORY

    def contains(self, name: str) -> bool:
        return name in self._by_name

    def can_call(self, name: str) -> bool:
        entry = self._by_name.get(name)
        return entry is not None and entry.supports_catalog_call()

    def search(
        self,
        query: str = "",
        *,
        package: str | None = None,
        category: str | None = None,
        limit: int = 20,
        page_token: str | None = None,
    ) -> dict[str, Any]:
        if not isinstance(query, str) or len(query) > MAX_QUERY_LENGTH:
            raise ValueError("query must be a string of at most 256 characters")
        if any(
            value is not None and (not isinstance(value, str) or len(value) > 128)
            for value in (package, category)
        ):
            raise ValueError(
                "package and category filters must be at most 128 characters"
            )
        literal_name = query.strip()
        query_tokens = _tokens(query)
        if len(query_tokens) > MAX_QUERY_TOKENS:
            raise ValueError("query must contain at most 12 distinct tokens")
        if (
            isinstance(limit, bool)
            or not isinstance(limit, int)
            or not 1 <= limit <= MAX_PAGE_SIZE
        ):
            raise ValueError("limit must be between 1 and 50")
        package_filter = _filter_key(package)
        category_filter = _filter_key(category)
        filter_digest = sha256(
            json.dumps(
                [literal_name, list(query_tokens), package_filter, category_filter],
                ensure_ascii=True,
            ).encode()
        ).hexdigest()
        offset = 0
        if page_token:
            cursor = self._decode_cursor(page_token)
            if cursor.get("revision") != self.revision:
                return {"revision": self.revision, "stale": True, "results": []}
            if cursor.get("filters") != filter_digest:
                raise ValueError("page token does not match this search")
            offset = cursor.get("offset", 0)
            if isinstance(offset, bool) or not isinstance(offset, int) or offset < 0:
                raise ValueError("invalid page token")

        ranked: list[tuple[int, str, _Entry]] = []
        for entry in self._entries:
            if (
                package_filter is not None
                and _filter_key(entry.package) != package_filter
            ):
                continue
            if category_filter is not None and category_filter not in {
                _filter_key(value) for value in entry.categories
            }:
                continue
            score = (
                100_000
                if entry.name == literal_name
                else self._score(entry, query_tokens)
            )
            if score > 0 or not literal_name:
                ranked.append((score, entry.name, entry))
        ranked.sort(key=lambda item: (-item[0], item[1]))
        page = ranked[offset : offset + limit]
        next_offset = offset + len(page)
        next_page_token = (
            self._encode_cursor(
                {
                    "revision": self.revision,
                    "filters": filter_digest,
                    "offset": next_offset,
                }
            )
            if next_offset < len(ranked)
            else None
        )
        return {
            "revision": self.revision,
            "catalog_truncated": self.truncated,
            "stale": False,
            "results": [entry.summary_dict() for _, _, entry in page],
            "next_page_token": next_page_token,
            "categories": (
                self.categories()
                if not literal_name and not package_filter and not category_filter
                else []
            ),
            "categories_truncated": (
                self.categories_truncated()
                if not literal_name and not package_filter and not category_filter
                else False
            ),
        }

    @staticmethod
    def _score(entry: _Entry, query_tokens: tuple[str, ...]) -> int:
        if not query_tokens:
            return 0
        name = _normalise(entry.name)
        searchable_tokens = entry.searchable_tokens
        matched = 0
        score = 0
        index = 0
        while index < len(query_tokens):
            token = query_tokens[index]
            if token in searchable_tokens:
                matched += 1
                score += 50
                if token in entry.name_tokens:
                    score += 80
                elif name.startswith(token):
                    score += 60
                index += 1
            elif (
                index + 1 < len(query_tokens)
                and token + query_tokens[index + 1] in searchable_tokens
            ):
                matched += 2
                score += 80
                index += 2
            elif len(token) >= 3 and any(
                candidate.startswith(token) for candidate in entry.name_tokens
            ):
                matched += 1
                score += 25
                index += 1
            elif len(token) >= 5 and any(
                _within_one_edit(token, candidate)
                for candidate in searchable_tokens
                if len(candidate) >= 5
            ):
                matched += 1
                score += 10
                index += 1
            else:
                index += 1
        if matched != len(query_tokens):
            return 0
        phrase = " ".join(query_tokens)
        if phrase == name:
            score += 10000
        elif phrase in name:
            score += 100
        return score

    def describe(self, names: object, *, revision: str) -> dict[str, Any]:
        if not isinstance(names, list) or not 1 <= len(names) <= MAX_DESCRIBE_NAMES:
            raise ValueError("names must contain between 1 and 16 exact tool names")
        if any(
            not isinstance(name, str) or len(name) > MAX_EXACT_NAME for name in names
        ):
            raise ValueError(
                f"each exact tool name must be at most {MAX_EXACT_NAME} characters"
            )
        if not isinstance(revision, str) or len(revision) > 128:
            raise ValueError("revision must be at most 128 characters")
        exact_names = tuple(dict.fromkeys(names))
        if revision != self.revision:
            return {
                "revision": self.revision,
                "stale": True,
                "results": [],
                "missing": list(exact_names),
                "suggestions": self._suggestions(exact_names),
            }
        results: list[dict[str, Any]] = []
        missing: list[str] = []
        for name in exact_names:
            entry = self._by_name.get(name) if isinstance(name, str) else None
            if entry is None:
                missing.append(name)
                continue
            results.append(
                {
                    **entry.summary_dict(),
                    "description": entry.instructions,
                    "input_schema": (
                        copy.deepcopy(entry.input_schema)
                        if entry.input_schema_available
                        else None
                    ),
                    "output_schema": (
                        copy.deepcopy(entry.output_schema)
                        if entry.output_schema_available
                        else None
                    ),
                    "schema_truncated": entry.schema_truncated,
                }
            )
        return {
            "revision": self.revision,
            "stale": False,
            "results": results,
            "missing": missing,
            "suggestions": self._suggestions(tuple(missing)),
        }

    def _suggestions(self, names: tuple[str, ...]) -> dict[str, list[dict[str, Any]]]:
        suggestions = {}
        for name in names:
            query = " ".join(_tokens(name)[:MAX_QUERY_TOKENS])[:MAX_QUERY_LENGTH]
            suggestions[name] = self.search(query, limit=5)["results"] if query else []
        return suggestions

    @staticmethod
    def _encode_cursor(cursor: dict[str, Any]) -> str:
        data = json.dumps(cursor, separators=(",", ":"), ensure_ascii=False).encode()
        return base64.urlsafe_b64encode(data).decode().rstrip("=")

    @staticmethod
    def _decode_cursor(token: str) -> dict[str, Any]:
        if not isinstance(token, str) or len(token) > MAX_PAGE_TOKEN_LENGTH:
            raise ValueError("invalid page token")
        try:
            data = base64.urlsafe_b64decode(token + "=" * (-len(token) % 4))
            cursor = json.loads(data)
        except Exception as exc:
            raise ValueError("invalid page token") from exc
        if not isinstance(cursor, dict):
            raise ValueError("invalid page token")
        return cursor
