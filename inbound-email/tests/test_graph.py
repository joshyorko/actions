"""Offline contract tests for the Microsoft Graph adapter."""

from __future__ import annotations

import json

import pytest

from actions.inbound_email._types import MailError
from actions.inbound_email.graph import Graph


class SyntheticTransport:
    def __init__(self, responses: dict[str, bytes | Exception]) -> None:
        self.responses = responses
        self.calls: list[tuple[str, str, dict[str, str] | None]] = []

    def __call__(self, method: str, url: str, *, params=None, body=None, headers=None) -> bytes:
        self.calls.append((method, url, params))
        response = self.responses[url]
        if isinstance(response, Exception):
            raise response
        return response


def encoded(value: object) -> bytes:
    return json.dumps(value).encode()


def test_delta_page_fetches_rfc822_and_returns_validated_continuation() -> None:
    next_url = (
        "https://graph.microsoft.com/v1.0/me/mailFolders/inbox/messages/delta?$skiptoken=next"
    )
    delta_url = (
        "https://graph.microsoft.com/v1.0/me/mailFolders/inbox/messages/delta?$deltatoken=done"
    )
    raw = b"From: recruiter@example.test\r\nSubject: Synthetic\r\n\r\nhello"
    transport = SyntheticTransport(
        {
            "https://graph.microsoft.com/v1.0/me/mailFolders/inbox/messages/delta": encoded(
                {
                    "value": [
                        {
                            "id": "message/1",
                            "conversationId": "thread-7",
                            "receivedDateTime": "2026-12-28T12:30:00Z",
                        }
                    ],
                    "@odata.nextLink": next_url,
                    "@odata.deltaLink": delta_url,
                }
            ),
            "https://graph.microsoft.com/v1.0/me/messages/message%2F1/$value": raw,
        }
    )

    page = Graph(transport).fetch("inbox", None, 4)

    assert page.cursor == next_url
    assert page.more is True
    assert len(page.messages) == 1
    assert page.messages[0].uid == "message/1"
    assert page.messages[0].raw == raw
    assert page.messages[0].thread_id == "thread-7"
    assert page.messages[0].received_at.isoformat() == "2026-12-28T12:30:00+00:00"
    assert transport.calls[0][2] == {"$top": "4", "$select": "id,conversationId,receivedDateTime"}


@pytest.mark.parametrize(
    "link",
    [
        "https://evil.example/v1.0/me/messages/delta?token=leak",
        "http://graph.microsoft.com/v1.0/me/messages/delta",
        "https://graph.microsoft.com.attacker.example/v1.0/me/messages/delta",
        "https://user@graph.microsoft.com/v1.0/me/messages/delta",
        "https://graph.microsoft.com:444/v1.0/me/messages/delta",
        "https://graph.microsoft.com/v1.0.evil/me/messages/delta",
        "https://graph.microsoft.com/v1.0/me/messages/attacker/$value",
    ],
)
def test_untrusted_delta_cursor_is_rejected_before_transport(link: str) -> None:
    transport = SyntheticTransport({})
    with pytest.raises(MailError) as error:
        Graph(transport).fetch("inbox", link, 5)
    assert error.value.code == "invalid_cursor"
    assert transport.calls == []


def test_untrusted_returned_link_is_rejected_before_it_can_be_reused() -> None:
    transport = SyntheticTransport(
        {
            "https://graph.microsoft.com/v1.0/me/mailFolders/inbox/messages/delta": encoded(
                {"value": [], "@odata.nextLink": "https://evil.example/steal"}
            )
        }
    )
    with pytest.raises(MailError) as error:
        Graph(transport).fetch("inbox", None, 1)
    assert error.value.code == "invalid_cursor"
    assert len(transport.calls) == 1


def test_per_message_missing_raw_isolated_but_authorization_is_account_level() -> None:
    delta = "https://graph.microsoft.com/v1.0/me/mailFolders/inbox/messages/delta"
    message_url = "https://graph.microsoft.com/v1.0/me/messages/gone/$value"
    transport = SyntheticTransport(
        {
            delta: encoded({"value": [{"id": "gone"}], "@odata.deltaLink": delta + "?token=end"}),
            message_url: MailError("not_found"),
        }
    )
    page = Graph(transport).fetch("inbox", None, 1)
    assert page.messages[0].raw == b""
    assert page.messages[0].error == "not_found"

    transport.responses[message_url] = MailError("unauthorized")
    with pytest.raises(MailError) as error:
        Graph(transport).fetch("inbox", None, 1)
    assert error.value.code == "unauthorized"


def test_delta_link_is_retained_and_deleted_items_are_not_fetched() -> None:
    delta = "https://graph.microsoft.com/v1.0/me/mailFolders/inbox/messages/delta"
    transport = SyntheticTransport(
        {
            delta: encoded(
                {
                    "value": [{"id": "old", "@removed": {"reason": "deleted"}}],
                    "@odata.deltaLink": delta + "?token=end",
                }
            )
        }
    )
    page = Graph(transport).fetch("inbox", None, 10)
    assert page.messages == ()
    assert page.cursor == delta + "?token=end"
    assert page.more is False
    assert len(transport.calls) == 1


def test_smaller_backlog_limit_does_not_skip_the_rest_of_a_graph_page():
    base = "https://graph.microsoft.com/v1.0/me"
    folder = base + "/mailFolders/inbox/messages/delta"
    link = base + "/mailfolders('opaque=')/messages/delta?$deltatoken=done"
    transport = SyntheticTransport(
        {
            folder: encoded({"value": [{"id": "one"}, {"id": "two"}], "@odata.deltaLink": link}),
            base + "/messages/one/$value": b"first",
            base + "/messages/two/$value": b"second",
        }
    )
    graph = Graph(transport)
    first = graph.fetch("inbox", None, 1)
    assert first.more and len(transport.calls) == 2
    second = graph.fetch("inbox", first.cursor, 1)
    assert not second.more and second.cursor == link
    assert [p.messages[0].raw for p in (first, second)] == [b"first", b"second"]
    assert len(transport.calls) == 3


def test_delta_reset_restarts_only_on_a_stale_cursor():
    link = "https://graph.microsoft.com/v1.0/me/mailFolders/inbox/messages/delta?$deltatoken=old"
    with pytest.raises(MailError, match="invalid_cursor"):
        Graph(SyntheticTransport({link: MailError("gone")})).fetch("inbox", link, 1)


def test_missing_next_and_delta_link_fails_without_losing_position():
    url = "https://graph.microsoft.com/v1.0/me/mailFolders/inbox/messages/delta"
    with pytest.raises(MailError, match="invalid_response"):
        Graph(SyntheticTransport({url: encoded({"value": []})})).fetch("inbox", None, 1)
