"""Local library fixture. Supply a different synthetic library_key for each reader."""

import hmac
import os
import sqlite3
from contextlib import closing
from pathlib import Path
from typing import Any, Literal, TypedDict

from pydantic import BaseModel, ConfigDict, Field

from actions import Secret, mcp

BOOKS = {
    "ada": ("Brass Birds", "Glass Gardens"),
    "lin": ("Tin Tides", "Paper Paths"),
}
APP = {"ui": {"visibility": ["app"]}}


def _reader(key: Secret) -> str:
    readers = [
        reader
        for reader in BOOKS
        if (expected := os.environ.get(f"LIBRARY_{reader.upper()}_KEY"))
        and hmac.compare_digest(expected.encode(), key.value.encode())
    ]
    if len(readers) != 1:
        raise PermissionError("Library access denied")
    return readers[0]


class Book(TypedDict):
    type: Literal["resource_link"]
    uri: str
    name: str


class Results(TypedDict):
    items: list[Book]


@mcp.tool(read_only_hint=True, destructive_hint=False, open_world_hint=False, meta=APP)
def find_books(query: str, library_key: Secret) -> Results:
    """Find the reader's books by title. An empty query lists all of them."""
    reader = _reader(library_key)
    return {
        "items": [
            {
                "type": "resource_link",
                "name": name,
                "uri": f"book://library/{reader}/{index}",
            }
            for index, name in enumerate(BOOKS[reader])
            if query.casefold() in name.casefold()
        ]
    }


class Values(TypedDict):
    favorite: str
    compact: bool


class Preferences(TypedDict):
    values: Values


class SettingsSchema(TypedDict):
    type: Literal["object"]
    properties: dict[str, dict[str, Any]]


class Settings(Preferences):
    schema: SettingsSchema


def _database() -> Path:
    return Path(os.environ["ACTIONS_RUNTIME_DATADIR"]) / "library.sqlite3"


def _values(reader: str) -> Values:
    if _database().exists():
        with closing(
            sqlite3.connect(_database().as_uri() + "?mode=ro", uri=True)
        ) as db:
            row = db.execute(
                "SELECT favorite, compact FROM preferences WHERE reader = ?", (reader,)
            ).fetchone()
        if row:
            return {"favorite": row[0], "compact": bool(row[1])}
    return {"favorite": BOOKS[reader][0], "compact": False}


@mcp.tool(read_only_hint=True, destructive_hint=False, open_world_hint=False, meta=APP)
def library_settings(library_key: Secret) -> Settings:
    """Read the authenticated reader's preferences."""
    reader = _reader(library_key)
    return {
        "schema": {
            "type": "object",
            "properties": {
                "favorite": {
                    "type": "string",
                    "title": "Favorite book",
                    "enum": list(BOOKS[reader]),
                },
                "compact": {"type": "boolean", "title": "Compact list"},
            },
        },
        "values": _values(reader),
    }


class Changes(BaseModel):
    model_config = ConfigDict(
        strict=True, extra="forbid", json_schema_extra={"minProperties": 1}
    )
    favorite: str = Field(default="", max_length=40)
    compact: bool = False


@mcp.tool(
    read_only_hint=False,
    destructive_hint=True,
    idempotent_hint=True,
    open_world_hint=False,
    meta=APP,
)
def save_settings(set: Changes, library_key: Secret) -> Preferences:
    """Update only supplied fields on the reader's own preferences."""
    reader = _reader(library_key)
    changes = set.model_dump(exclude_unset=True)
    if not changes or (
        "favorite" in changes and changes["favorite"] not in BOOKS[reader]
    ):
        raise ValueError("Select an available preference for this library")
    with closing(sqlite3.connect(_database())) as db, db:
        db.execute(
            "CREATE TABLE IF NOT EXISTS preferences "
            "(reader TEXT PRIMARY KEY, favorite TEXT NOT NULL, compact INTEGER NOT NULL)"
        )
        db.execute(
            "INSERT OR IGNORE INTO preferences VALUES (?, ?, 0)",
            (reader, BOOKS[reader][0]),
        )
        db.execute(
            "UPDATE preferences SET favorite = COALESCE(?, favorite), "
            "compact = COALESCE(?, compact) WHERE reader = ?",
            (changes.get("favorite"), changes.get("compact"), reader),
        )
    return {"values": _values(reader)}
