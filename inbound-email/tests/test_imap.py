"""Offline contract tests for the IMAP adapter."""

from __future__ import annotations

import threading

import pytest

from actions.inbound_email._types import MailError
from actions.inbound_email.imap import Imap


class SyntheticImap:
    def __init__(
        self, validity: int = 77, messages: dict[int, bytes | Exception] | None = None
    ) -> None:
        self.validity = validity
        self.messages = messages or {}
        self.selected: list[tuple[str, bool]] = []
        self.commands: list[tuple[str, tuple[object, ...]]] = []
        self.idle_calls: list[float] = []

    def select(self, folder: str, readonly: bool = False):
        self.selected.append((folder, readonly))
        return "OK", [b"0"]

    def response(self, name: str):
        if name == "UIDNEXT":
            return name, [str(max(self.messages, default=0) + 1).encode()]
        assert name == "UIDVALIDITY"
        return name, [str(self.validity).encode()]

    def uid(self, command: str, *args):
        self.commands.append((command, args))
        if command == "SEARCH":
            return "OK", [b" ".join(str(uid).encode() for uid in sorted(self.messages))]
        if command == "FETCH":
            uid = int(args[0])
            message = self.messages[uid]
            if isinstance(message, Exception):
                raise message
            return "OK", [(f"{uid} (UID {uid} RFC822 {{{len(message)}}}".encode(), message)]
        raise AssertionError(command)

    def idle(self, duration: float) -> None:
        self.idle_calls.append(duration)

    capabilities = (b"IMAP4rev1", b"IDLE")


def test_fetch_uses_readonly_select_uidvalidity_and_bounded_uid_page() -> None:
    session = SyntheticImap(messages={2: b"one", 3: b"two", 9: b"three"})
    page = Imap(session=session).fetch("INBOX", None, 2)
    assert session.selected == [("INBOX", True)]
    assert [message.uid for message in page.messages] == ["77:2", "77:3"]
    assert [message.raw for message in page.messages] == [b"one", b"two"]
    assert page.cursor == "v1:77:3"
    assert page.more is True
    assert session.commands[0] == ("SEARCH", (None, "UID", "1:9"))
    assert "BODY.PEEK[]" in session.commands[1][1][1]


def test_uid_validity_change_expires_cursor_without_fetching_messages() -> None:
    session = SyntheticImap(validity=88, messages={5: b"hello"})
    with pytest.raises(MailError) as error:
        Imap(session=session).fetch("INBOX", "v1:77:4", 10)
    assert error.value.code == "invalid_cursor"
    assert [command for command, _ in session.commands] == []


def test_bad_cursor_and_bad_arguments_are_rejected() -> None:
    adapter = Imap(session=SyntheticImap())
    for cursor in ("bad", "v1:0:4", "v1:77:nope"):
        with pytest.raises(MailError) as error:
            adapter.fetch("INBOX", cursor, 1)
        assert error.value.code == "invalid_cursor"
    with pytest.raises(MailError) as error:
        adapter.fetch("", None, 1)
    assert error.value.code == "invalid_request"


def test_transient_fetch_failure_keeps_cursor_for_reconnect() -> None:
    session = SyntheticImap(messages={1: ConnectionError("synthetic failure"), 2: b"valid"})
    with pytest.raises(MailError, match="disconnected"):
        Imap(session=session).fetch("INBOX", None, 2)


def test_wait_uses_idling_and_honors_pre_cancelled_event() -> None:
    session = SyntheticImap()
    adapter = Imap(session=session)
    adapter.wait("INBOX", 2, threading.Event())
    assert session.selected == [("INBOX", True)]
    assert session.idle_calls and session.idle_calls[0] <= 1.0

    cancelled = threading.Event()
    cancelled.set()
    adapter.wait("INBOX", 2, cancelled)
    assert len(session.selected) == 1


def test_wait_polling_fallback_uses_cancellable_sleep() -> None:
    class PollingSession(SyntheticImap):
        idle = None

    session = PollingSession(messages={2: b"existing"})
    Imap(session=session).wait("INBOX", 0.01, threading.Event())
    assert not session.commands


def test_tls_login_and_reconnect_use_fresh_credentials():
    import ssl

    calls = []

    class Authenticated(SyntheticImap):
        def login(self, user, password):
            assert user == "synthetic" and password == "fixture"
            calls.append("login")
            return "OK", []

    sessions = [Authenticated(messages={1: ConnectionError()}), Authenticated(messages={1: b"ok"})]

    def open_session(host, port, *, ssl_context, timeout):
        assert host == "imap.example.test" and port == 993 and timeout > 0
        assert ssl_context.check_hostname and ssl_context.verify_mode == ssl.CERT_REQUIRED
        return sessions.pop(0)

    adapter = Imap(
        "imap.example.test",
        username="synthetic",
        password=lambda: "fixture",
        session_factory=open_session,
    )
    with pytest.raises(MailError, match="disconnected"):
        adapter.fetch("INBOX", None, 1)
    assert adapter.fetch("INBOX", None, 1).messages[0].raw == b"ok"
    assert calls == ["login", "login"]
