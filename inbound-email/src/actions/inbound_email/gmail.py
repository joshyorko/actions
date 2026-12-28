"""Read-only Gmail history adapter over the package's normalized transport."""

from __future__ import annotations

import base64
import binascii
import json
from datetime import datetime, timezone
from typing import Any
from urllib.parse import quote

from ._types import MAX_MESSAGE_BYTES, MailError, Page, RawMessage, Transport

_API = "https://gmail.googleapis.com/gmail/v1/users/me"
_CURSOR_VERSION = 1
_MAX_RESULTS = 500


class Gmail:
    """Fetch bounded RFC822 messages using Gmail history IDs and page tokens."""

    name = "gmail"

    def __init__(self, transport: Transport) -> None:
        self._transport = transport

    def fetch(self, folder: str, cursor: str | None, limit: int) -> Page:
        if not folder or not isinstance(folder, str):
            raise MailError("invalid_request")
        if not isinstance(limit, int) or isinstance(limit, bool) or limit < 1:
            raise MailError("invalid_request")

        if cursor is None:
            profile = self._json("GET", f"{_API}/profile")
            history_id = _required_string(profile, "historyId")
            state: dict[str, Any] = {
                "v": _CURSOR_VERSION,
                "stage": "initial",
                "history_id": history_id,
                "initial_page_token": None,
            }
            return self._initial_page(folder, state, limit)

        state = _decode_cursor(cursor)
        stage = state["stage"]
        if stage == "initial":
            return self._initial_page(folder, state, limit)
        if stage != "history":
            raise MailError("invalid_cursor")
        return self._history_page(folder, state, limit)

    def renew_watch(self, folder: str, topic: str) -> datetime:
        if not folder or not topic:
            raise MailError("invalid_request")
        response = self._json(
            "POST",
            f"{_API}/watch",
            body={"labelIds": [folder], "topicName": topic},
        )
        try:
            expiration_ms = int(response["expiration"])
            history_id = response["historyId"]
            if expiration_ms <= 0 or not isinstance(history_id, str) or not history_id:
                raise ValueError
            return datetime.fromtimestamp(expiration_ms / 1000, tz=timezone.utc)
        except (KeyError, TypeError, ValueError, OverflowError) as exc:
            raise MailError("invalid_request") from exc

    def _initial_page(self, folder: str, state: dict[str, Any], limit: int) -> Page:
        params = {"labelIds": folder, "maxResults": str(min(limit, _MAX_RESULTS))}
        token = state.get("initial_page_token")
        if token is not None:
            params["pageToken"] = token
        try:
            data = self._json("GET", f"{_API}/messages", params=params)
        except MailError as exc:
            if token and exc.code in {"invalid_request", "gone", "not_found"}:
                raise MailError("invalid_cursor") from None
            raise
        messages = data.get("messages", [])
        if not isinstance(messages, list) or len(messages) > limit:
            raise MailError("invalid_response")

        output = tuple(self._read_message(item) for item in messages)
        next_token = data.get("nextPageToken")
        if next_token is not None and (not isinstance(next_token, str) or not next_token):
            raise MailError("invalid_request")
        if next_token is None:
            next_state = {
                "v": _CURSOR_VERSION,
                "stage": "history",
                "history_id": state["history_id"],
            }
        else:
            next_state = {
                "v": _CURSOR_VERSION,
                "stage": "initial",
                "history_id": state["history_id"],
                "initial_page_token": next_token,
            }
        return Page(messages=output, cursor=_encode_cursor(next_state), more=next_token is not None)

    def _history_page(self, folder: str, state: dict[str, Any], limit: int) -> Page:
        ids = state.get("pending_ids", [])
        token = state.get("history_page_token")
        high_water = state.get("resume_history_id", state["history_id"])
        if not ids:
            params = {
                "startHistoryId": state["history_id"],
                "maxResults": str(min(limit, _MAX_RESULTS)),
                "labelId": folder,
            }
            if token:
                params["pageToken"] = token
            try:
                data = self._json("GET", f"{_API}/history", params=params)
            except MailError as exc:
                if exc.code in {"gone", "not_found"} or (token and exc.code == "invalid_request"):
                    raise MailError("invalid_cursor") from None
                raise
            token = data.get("nextPageToken")
            if token is not None and not _optional_string(token):
                raise MailError("invalid_response")
            high_water = _required_string(data, "historyId")
            ids = _history_message_ids(data.get("history", []), folder)

        # A history record can add many messages. Drain its remainder before using
        # the next token, and keep the original startHistoryId across API pages.
        output = tuple(self._read_message({"id": uid}) for uid in ids[:limit])
        remaining = ids[limit:]
        next_state = {
            "v": _CURSOR_VERSION,
            "stage": "history",
            "history_id": state["history_id"] if remaining or token else high_water,
            "pending_ids": remaining,
            "history_page_token": token,
            "resume_history_id": high_water,
        }
        return Page(output, _encode_cursor(next_state), more=bool(remaining or token))

    def _read_message(self, item: object) -> RawMessage:
        if not isinstance(item, dict):
            return RawMessage(uid="", raw=b"", error="malformed_message")
        uid = _optional_string(item.get("id"))
        if uid is None:
            return RawMessage(uid="", raw=b"", error="malformed_message")
        try:
            data = self._json(
                "GET", f"{_API}/messages/{quote(uid, safe='')}", params={"format": "raw"}
            )
        except MailError as exc:
            if exc.code == "not_found":
                return RawMessage(uid=uid, raw=b"", error="message_unavailable")
            if exc.code == "too_large":
                return RawMessage(uid=uid, raw=b"", error="message_too_large")
            raise

        encoded = data.get("raw")
        if data.get("id", uid) != uid or not isinstance(encoded, str):
            return RawMessage(uid=uid, raw=b"", error="malformed_message")
        if len(encoded) > ((MAX_MESSAGE_BYTES + 2) // 3) * 4 + 4:
            return RawMessage(uid=uid, raw=b"", error="message_too_large")
        try:
            raw = _decode_base64url(encoded)
        except (ValueError, binascii.Error):
            return RawMessage(uid=uid, raw=b"", error="malformed_message")
        if len(raw) > MAX_MESSAGE_BYTES:
            return RawMessage(uid=uid, raw=b"", error="message_too_large")

        received_at = None
        internal_date = item.get("internalDate", data.get("internalDate"))
        if internal_date is not None:
            try:
                received_at = datetime.fromtimestamp(int(internal_date) / 1000, tz=timezone.utc)
            except (TypeError, ValueError, OverflowError, OSError):
                return RawMessage(uid=uid, raw=b"", error="malformed_message")
        thread_id = _optional_string(item.get("threadId")) or _optional_string(data.get("threadId"))
        return RawMessage(uid=uid, raw=raw, thread_id=thread_id, received_at=received_at)

    def _json(
        self,
        method: str,
        url: str,
        *,
        params: dict[str, str] | None = None,
        body: dict[str, object] | None = None,
    ) -> dict[str, Any]:
        payload = self._transport(method, url, params=params, body=body)
        try:
            decoded = json.loads(payload)
        except (UnicodeDecodeError, json.JSONDecodeError, TypeError) as exc:
            raise MailError("invalid_request") from exc
        if not isinstance(decoded, dict):
            raise MailError("invalid_request")
        return decoded


def _encode_cursor(state: dict[str, Any]) -> str:
    payload = json.dumps(state, separators=(",", ":"), sort_keys=True).encode("utf-8")
    return base64.urlsafe_b64encode(payload).decode("ascii").rstrip("=")


def _decode_cursor(cursor: str) -> dict[str, Any]:
    try:
        if not isinstance(cursor, str) or not cursor or len(cursor) > 1_000_000:
            raise ValueError
        payload = base64.urlsafe_b64decode(cursor + "=" * (-len(cursor) % 4))
        state = json.loads(payload)
        if (
            not isinstance(state, dict)
            or state.get("v") != _CURSOR_VERSION
            or state.get("stage") not in {"initial", "history"}
            or not isinstance(state.get("history_id"), str)
            or not state["history_id"]
        ):
            raise ValueError
        for key in ("initial_page_token", "history_page_token"):
            if key in state and state[key] is not None and not isinstance(state[key], str):
                raise ValueError
        if "resume_history_id" in state and not isinstance(state["resume_history_id"], str):
            raise ValueError
        pending = state.get("pending_ids", [])
        if not isinstance(pending, list) or any(
            not isinstance(uid, str) or not uid for uid in pending
        ):
            raise ValueError
        return state
    except (ValueError, TypeError, UnicodeDecodeError, json.JSONDecodeError, binascii.Error) as exc:
        raise MailError("invalid_cursor") from exc


def _decode_base64url(value: str) -> bytes:
    if not value or any(char.isspace() for char in value):
        raise ValueError("invalid base64url")
    return base64.b64decode(value + "=" * (-len(value) % 4), altchars=b"-_", validate=True)


def _history_message_ids(history: object, folder: str) -> list[str]:
    if not isinstance(history, list):
        raise MailError("invalid_request")
    result: list[str] = []
    seen: set[str] = set()
    for record in history:
        if not isinstance(record, dict):
            raise MailError("invalid_request")
        # Only additions can create an inbound event. Ignore deletions and label
        # removals so a mailbox cleanup does not replay a business action.
        candidates: list[object] = []
        changes = record.get("messagesAdded", [])
        if not isinstance(changes, list):
            raise MailError("invalid_request")
        candidates.extend(change.get("message") for change in changes if isinstance(change, dict))
        changes = record.get("labelsAdded", [])
        if not isinstance(changes, list):
            raise MailError("invalid_request")
        for change in changes:
            if not isinstance(change, dict):
                continue
            message = change.get("message")
            labels = change.get("labelIds", [])
            if isinstance(labels, list) and folder in labels:
                candidates.append(message)
        for candidate in candidates:
            if isinstance(candidate, dict):
                uid = candidate.get("id")
                if isinstance(uid, str) and uid and uid not in seen:
                    seen.add(uid)
                    result.append(uid)
    return result


def _required_string(data: dict[str, Any], key: str) -> str:
    value = _optional_string(data.get(key))
    if value is None:
        raise MailError("invalid_request")
    return value


def _optional_string(value: object) -> str | None:
    return value if isinstance(value, str) and value else None
