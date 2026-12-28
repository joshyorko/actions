"""Offline contract tests for the Gmail history adapter."""

from __future__ import annotations

import base64
import json
from datetime import datetime, timezone
from typing import Any

import pytest

import actions.inbound_email.gmail as gmail_module
from actions.inbound_email._types import MailError
from actions.inbound_email.gmail import Gmail

_BASE = "https://gmail.googleapis.com/gmail/v1/users/me"


def _json(value: dict[str, Any]) -> bytes:
    return json.dumps(value).encode("utf-8")


def _message(
    uid: str, raw: bytes = b"From: synthetic@example.test\r\n\r\nHello\r\n", **extra: object
) -> dict[str, object]:
    return {"id": uid, "raw": base64.urlsafe_b64encode(raw).decode("ascii").rstrip("="), **extra}


class FakeTransport:
    def __init__(self, responses: list[bytes | MailError]) -> None:
        self.responses = list(responses)
        self.calls: list[tuple[str, str, dict[str, str] | None, dict[str, object] | None]] = []

    def __call__(
        self,
        method: str,
        url: str,
        *,
        params: dict[str, str] | None = None,
        body: dict[str, object] | None = None,
        headers: dict[str, str] | None = None,
    ) -> bytes:
        self.calls.append((method, url, params, body))
        response = self.responses.pop(0)
        if isinstance(response, MailError):
            raise response
        return response


def test_initial_sync_captures_baseline_before_bounded_snapshot() -> None:
    transport = FakeTransport(
        [
            _json({"historyId": "100"}),
            _json(
                {
                    "messages": [{"id": "m1", "threadId": "t1", "internalDate": "1735689600000"}],
                    "nextPageToken": "p2",
                }
            ),
            _json(_message("m1", threadId="t1", internalDate="1735689600000")),
            _json({"messages": [{"id": "m2"}]}),
            _json(_message("m2", threadId="t2", internalDate="1735689600000")),
        ]
    )
    adapter = Gmail(transport)

    first = adapter.fetch("INBOX", None, limit=1)
    second = adapter.fetch("INBOX", first.cursor, limit=1)

    assert first.more is True
    assert first.messages[0].uid == "m1"
    assert first.messages[0].raw.startswith(b"From:")
    assert first.messages[0].thread_id == "t1"
    assert first.messages[0].received_at == datetime(2025, 1, 1, tzinfo=timezone.utc)
    assert second.more is False
    assert second.messages[0].uid == "m2"
    assert transport.calls[0][1] == f"{_BASE}/profile"
    assert transport.calls[1][1] == f"{_BASE}/messages"
    assert transport.calls[1][2] == {"labelIds": "INBOX", "maxResults": "1"}
    assert transport.calls[3][2]["pageToken"] == "p2"


def test_history_pages_keep_unconsumed_ids_and_advance_after_drain() -> None:
    transport = FakeTransport(
        [
            _json(
                {
                    "history": [
                        {
                            "id": "101",
                            "messagesAdded": [{"message": {"id": "m1"}}, {"message": {"id": "m2"}}],
                        }
                    ],
                    "nextPageToken": "p2",
                    "historyId": "105",
                }
            ),
            _json(_message("m1", threadId="t1")),
            _json(_message("m2")),
            _json(
                {
                    "history": [
                        {
                            "id": "102",
                            "messagesAdded": [{"message": {"id": "m3"}}, {"message": {"id": "m4"}}],
                        }
                    ],
                    "historyId": "106",
                }
            ),
            _json(_message("m3")),
            _json(_message("m4")),
            _json({"history": [], "historyId": "110"}),
        ]
    )
    adapter = Gmail(transport)
    cursor = _cursor("100")

    first = adapter.fetch("INBOX", cursor, limit=1)
    second = adapter.fetch("INBOX", first.cursor, limit=1)
    third = adapter.fetch("INBOX", second.cursor, limit=1)
    fourth = adapter.fetch("INBOX", third.cursor, limit=1)
    fifth = adapter.fetch("INBOX", fourth.cursor, limit=1)

    assert [message.uid for message in first.messages] == ["m1"]
    assert first.more is True
    assert [message.uid for message in second.messages] == ["m2"]
    assert second.more is True
    assert [message.uid for message in third.messages] == ["m3"]
    assert third.more is True
    assert [message.uid for message in fourth.messages] == ["m4"]
    assert fourth.more is False
    assert fifth.messages == ()
    assert transport.calls[0][2]["startHistoryId"] == "100"
    assert transport.calls[1][1] == f"{_BASE}/messages/m1"
    assert transport.calls[2][1] == f"{_BASE}/messages/m2"
    assert transport.calls[3][1] == f"{_BASE}/history"
    assert transport.calls[3][2]["startHistoryId"] == "100"
    assert transport.calls[3][2]["pageToken"] == "p2"
    assert transport.calls[6][2]["startHistoryId"] == "106"


def test_expired_history_cursor_is_reported_for_parent_resync() -> None:
    adapter = Gmail(FakeTransport([MailError("gone")]))

    with pytest.raises(MailError, match="invalid_cursor") as caught:
        adapter.fetch("INBOX", _cursor("99"), limit=10)

    assert caught.value.code == "invalid_cursor"


def test_normalized_transport_errors_are_preserved() -> None:
    adapter = Gmail(FakeTransport([MailError("rate_limited", retry_after=3.5)]))

    with pytest.raises(MailError) as caught:
        adapter.fetch("INBOX", None, limit=10)

    assert caught.value.code == "rate_limited"
    assert caught.value.retry_after == 3.5


@pytest.mark.parametrize(
    ("encoded", "expected_error"),
    [
        ("%%%", "malformed_message"),
        (base64.urlsafe_b64encode(b"x" * 128).decode("ascii").rstrip("="), "message_too_large"),
    ],
)
def test_poison_message_returns_empty_raw_with_safe_error(
    encoded: str, expected_error: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(gmail_module, "MAX_MESSAGE_BYTES", 8)
    transport = FakeTransport(
        [
            _json(
                {
                    "history": [{"messagesAdded": [{"message": {"id": "poison"}}]}],
                    "historyId": "100",
                }
            ),
            _json({"id": "poison", "raw": encoded}),
        ]
    )

    page = Gmail(transport).fetch("INBOX", _cursor("99"), limit=10)

    assert len(page.messages) == 1
    assert page.messages[0].uid == "poison"
    assert page.messages[0].raw == b""
    assert page.messages[0].error == expected_error


def test_bad_cursor_is_rejected_without_transport_call() -> None:
    transport = FakeTransport([])

    with pytest.raises(MailError, match="invalid_cursor"):
        Gmail(transport).fetch("INBOX", "broken", limit=2)

    assert transport.calls == []


def test_push_watch_uses_folder_and_returns_utc_expiry() -> None:
    transport = FakeTransport([_json({"historyId": "20", "expiration": "1735689600000"})])

    expiry = Gmail(transport).renew_watch("INBOX", "projects/synthetic/topics/mail")

    assert expiry == datetime(2025, 1, 1, tzinfo=timezone.utc)
    method, url, _, body = transport.calls[0]
    assert method == "POST"
    assert url == f"{_BASE}/watch"
    assert body == {"labelIds": ["INBOX"], "topicName": "projects/synthetic/topics/mail"}


def _cursor(history_id: str) -> str:
    payload = json.dumps(
        {"v": 1, "stage": "history", "history_id": history_id}, separators=(",", ":")
    ).encode()
    return base64.urlsafe_b64encode(payload).decode("ascii").rstrip("=")


def test_limited_history_never_drops_the_high_water_mark():
    changes = [{"message": {"id": f"m{i}"}} for i in range(4)]
    transport = FakeTransport(
        [
            _json({"historyId": "150", "history": [{"messagesAdded": changes}]}),
            *(_json(_message(f"m{i}")) for i in range(4)),
            _json({"historyId": "151"}),
        ]
    )
    cursor = _cursor("100")
    for i in range(4):
        page = Gmail(transport).fetch("INBOX", cursor, 1)
        assert page.messages[0].uid == f"m{i}"
        cursor = page.cursor
    Gmail(transport).fetch("INBOX", cursor, 1)
    assert transport.calls[-1][2]["startHistoryId"] == "150"


def test_label_added_and_oversized_messages_do_not_stall_the_page():
    transport = FakeTransport(
        [
            _json(
                {
                    "historyId": "150",
                    "history": [
                        {
                            "labelsAdded": [
                                {"message": {"id": "m1"}, "labelIds": ["INBOX"]},
                                {"message": {"id": "m2"}, "labelIds": ["INBOX"]},
                            ]
                        }
                    ],
                }
            ),
            MailError("too_large"),
            _json(_message("m2")),
        ]
    )
    page = Gmail(transport).fetch("INBOX", _cursor("100"), 2)
    assert page.messages[0].error == "message_too_large"
    assert page.messages[1].uid == "m2"


def test_gmail_to_work_items_replay_and_catch_up(tmp_path):
    from actions.inbound_email import connect

    transport = FakeTransport(
        [
            _json({"historyId": "10"}),
            _json({"messages": [{"id": "m1"}]}),
            _json(_message("m1")),
            _json(
                {
                    "historyId": "15",
                    "history": [
                        {
                            "messagesAdded": [
                                {"message": {"id": "m2"}},
                                {"message": {"id": "m1"}},
                            ]
                        }
                    ],
                }
            ),
            _json(_message("m2")),
            _json(_message("m1")),
        ]
    )
    got = []
    for _ in range(2):
        box = connect("jobs", Gmail(transport), directory=tmp_path)
        assert box.sync().enqueued == 1
        box.deliver(lambda event, resolve: got.append(resolve(event["delivery_id"]).uid))
    assert got == ["m1", "m2"]
    assert box.status().pending == 0
