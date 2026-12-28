"""Read-only Microsoft Graph mail delta adapter."""

from __future__ import annotations

import json
import re
from datetime import datetime
from urllib.parse import quote, urlsplit

from ._types import MAX_MESSAGE_BYTES, MAX_PAGE, MailError, Page, RawMessage, Transport

_ORIGIN = "https://graph.microsoft.com"
_API_ROOT = "/v1.0/"


class Graph:
    """Fetch bounded RFC822 messages from one Graph mail folder."""

    name = "graph"

    def __init__(self, transport: Transport) -> None:
        self._transport = transport

    @staticmethod
    def _checked_link(link: str) -> str:
        """Reject links outside Graph before a transport can attach a token."""
        try:
            parts = urlsplit(link)
            port = parts.port
        except ValueError:
            raise MailError("invalid_cursor") from None
        if (
            parts.scheme != "https"
            or parts.hostname != "graph.microsoft.com"
            or parts.username is not None
            or parts.password is not None
            or port not in (None, 443)
            or not re.fullmatch(
                r"/v1\.0/me/mailfolders(?:/[\w%=-]+|\('[\w%=-]+'\))/messages/delta",
                parts.path,
                re.IGNORECASE,
            )
            or parts.fragment
            or any(ord(ch) < 33 for ch in link)
        ):
            raise MailError("invalid_cursor")
        return link

    @staticmethod
    def _timestamp(value: object) -> datetime | None:
        if not isinstance(value, str):
            return None
        try:
            return datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return None

    def fetch(self, folder: str, cursor: str | None, limit: int) -> Page:
        if not folder or type(limit) is not int or not 1 <= limit <= MAX_PAGE:
            raise MailError("invalid_request")
        headers = {"Prefer": f'IdType="ImmutableId", odata.maxpagesize={limit}'}
        if cursor and cursor.startswith("["):
            # The provider may ignore a smaller preference on an existing delta round.
            # Keep just the unconsumed identities, never the returned body or preview.
            try:
                link, more, entries = json.loads(cursor)
                if (
                    not isinstance(link, str)
                    or type(more) is not bool
                    or not isinstance(entries, list)
                ):
                    raise ValueError
            except (ValueError, TypeError, RecursionError):
                raise MailError("invalid_cursor") from None
        else:
            url = (
                self._checked_link(cursor)
                if cursor is not None
                else f"{_ORIGIN}{_API_ROOT}me/mailFolders/{quote(folder, safe='')}/messages/delta"
            )
            params = (
                None
                if cursor
                else {"$top": str(limit), "$select": "id,conversationId,receivedDateTime"}
            )
            try:
                payload = self._transport("GET", url, params=params, headers=headers)
            except MailError as exc:
                if cursor and exc.code in {"gone", "not_found", "invalid_request"}:
                    raise MailError("invalid_cursor") from None
                raise
            try:
                document = json.loads(payload)
                entries = document["value"]
                more = "@odata.nextLink" in document
                link = document["@odata.nextLink" if more else "@odata.deltaLink"]
                if not isinstance(link, str) or not isinstance(entries, list):
                    raise ValueError
            except (KeyError, TypeError, ValueError, RecursionError):
                raise MailError("invalid_response") from None
        link = self._checked_link(link)
        entries = [
            {k: entry.get(k) for k in ("id", "conversationId", "receivedDateTime")}
            if isinstance(entry, dict)
            else {}
            for entry in entries
            if not isinstance(entry, dict) or "@removed" not in entry
        ]
        messages = []
        for item in entries[:limit]:
            uid = item.get("id")
            if not isinstance(uid, str) or not uid or uid in {".", ".."}:
                messages.append(RawMessage("", b"", error="invalid_message"))
                continue
            try:
                raw = self._transport(
                    "GET",
                    f"{_ORIGIN}{_API_ROOT}me/messages/{quote(uid, safe='')}/$value",
                    headers={"Prefer": 'IdType="ImmutableId"'},
                )
                if len(raw) > MAX_MESSAGE_BYTES:
                    raise MailError("too_large")
                thread = item.get("conversationId")
                messages.append(
                    RawMessage(
                        uid,
                        raw,
                        thread if isinstance(thread, str) else None,
                        self._timestamp(item.get("receivedDateTime")),
                    )
                )
            except MailError as exc:
                if exc.code not in {"not_found", "too_large", "invalid_message"}:
                    raise
                messages.append(RawMessage(uid, b"", error=exc.code))
        rest = entries[limit:]
        return Page(
            tuple(messages), json.dumps([link, more, rest]) if rest else link, more or bool(rest)
        )
