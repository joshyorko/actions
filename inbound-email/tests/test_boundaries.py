"""Mail is untrusted, including sender headers, filenames and HTTP error bodies."""

import imaplib
import sqlite3
import threading
import traceback
from email.message import EmailMessage
from http.client import IncompleteRead
from io import BytesIO
from urllib.error import HTTPError

import pytest
from test_imap import SyntheticImap
from test_mailbox import Fixture, message

from actions.inbound_email import Gmail, Imap, MailError, OAuth, RawMessage, connect
from actions.inbound_email._types import MAX_MESSAGE_BYTES


@pytest.mark.parametrize("name", ["../../evil.bin", r"C:\dir\file.txt", "..", "CON.txt", "a" * 200])
def test_attachment_parts_are_safe_and_explicit(name, tmp_path):
    raw = EmailMessage()
    raw["From"] = "Sender <x@y.test>"
    raw.set_content("plain text")
    raw.add_alternative("<script>untrusted</script>", subtype="html")
    raw.add_attachment(b"blob", maintype="application", subtype="octet-stream", filename=name)
    mailbox = connect("alias", Fixture(RawMessage("id", raw.as_bytes())), directory=tmp_path)
    mailbox.sync()
    (key,) = mailbox.pending()
    resolved = mailbox.resolve(key)
    assert resolved.text.strip() == "plain text"
    (info,) = resolved.attachments
    assert 0 < len(info.filename) <= 120
    assert "/" not in info.filename and "\\" not in info.filename
    assert info.filename not in {".", "..", "CON.txt"}
    assert mailbox.attachment(key, info.part, max_bytes=4) == b"blob"
    with pytest.raises(KeyError):
        mailbox.attachment(key, -1, max_bytes=4)
    with pytest.raises(ValueError):
        mailbox.attachment(key, info.part, max_bytes=True)


def test_malformed_mime_and_duplicate_identity_headers_are_not_trusted(tmp_path):
    invalid = [
        b"From: first@x.test\nFrom: other@x.test\n\npretend",
        b"From: first@x.test\nSubject: A\nSubject: B\n\npretend",
        b"From: x@y.test\nContent-Type: multipart/mixed; boundary=missing\n\nprivate",
        b"From: x@y.test\nContent-Transfer-Encoding: base64\n\n%%%",
        b"From: x@y.test\n\n" + b"x" * MAX_MESSAGE_BYTES,
    ]
    calls = []
    box = connect(
        "a",
        Fixture(*(RawMessage(str(i), data) for i, data in enumerate(invalid)), message()),
        directory=tmp_path,
        authenticate=lambda x: calls.append(x.uid),
    )
    assert box.sync().quarantined == len(invalid)
    assert calls == ["abc"]
    assert len(box.pending()) == 1


def test_alias_path_and_symlink_rejection(tmp_path):
    for alias in ["../a", "private@example.test", "", "a" * 65]:
        with pytest.raises(ValueError):
            connect(alias, Fixture(), directory=tmp_path)
    box = connect("a", Fixture(), directory=tmp_path)
    other = tmp_path / "other"
    other.mkdir()
    (other / box.queue_path.parent.name).symlink_to(box.queue_path.parent, target_is_directory=True)
    with pytest.raises(ValueError):
        connect("a", Fixture(), directory=other)


def test_fetch_budget_and_retry_suppression(tmp_path):
    provider = Fixture(message())
    box = connect("a", provider, directory=tmp_path)
    for value in (0, True, 51):
        with pytest.raises(ValueError):
            box.sync(limit=value)
    assert not provider.calls


def test_gmail_expired_snapshot_page_cannot_strand_a_stream(tmp_path):
    from test_gmail import FakeTransport, _json

    transport = FakeTransport(
        [
            _json({"historyId": "1"}),
            _json({"nextPageToken": "stale"}),
            MailError("invalid_request"),
            _json({"historyId": "5"}),
            _json({}),
        ]
    )
    box = connect("a", Gmail(transport), directory=tmp_path)
    assert box.sync().more
    assert box.sync().reset


def test_http_disconnect_does_not_become_a_terminal_message(monkeypatch, tmp_path):
    def interrupted(self, request, timeout):
        raise IncompleteRead(b"untrusted-content")

    monkeypatch.setattr("urllib.request.OpenerDirector.open", interrupted)
    box = connect("a", Gmail(OAuth("gmail", lambda: "fixture")), directory=tmp_path)
    with pytest.raises(MailError, match="disconnected"):
        box.sync()
    assert box.status().last_success is None
    with sqlite3.connect(box.queue_path) as db:
        assert not db.execute("SELECT 1 FROM work_items").fetchone()


def test_opaque_provider_errors_cannot_echo_credentials():
    def provider(*args, **kwargs):
        return b'{"historyId":"100","expiration":"private-value"}'

    with pytest.raises(MailError) as error:
        Gmail(provider).renew_watch("INBOX", "projects/test/topics/mail")
    assert "private-value" not in "".join(traceback.format_exception(error.value))


def test_server_rate_limit_hints_are_bounded(monkeypatch):
    def rate(self, request, timeout):
        raise HTTPError(
            request.full_url,
            403,
            "private",
            {"Retry-After": "999999999999999"},
            BytesIO(b'{"reason":"userRateLimitExceeded"}'),
        )

    monkeypatch.setattr("urllib.request.OpenerDirector.open", rate)
    with pytest.raises(MailError, match="rate_limited") as error:
        OAuth("gmail", lambda: "token")(
            "GET", "https://gmail.googleapis.com/gmail/v1/users/me/profile"
        )
    assert 0 < error.value.retry_after <= 86400


def test_imap_idle_fallback_and_no_cursor_loss_after_abort():
    class Session(SyntheticImap):
        def idle(self, duration):
            raise imaplib.IMAP4.abort("private")

    with pytest.raises(MailError, match="disconnected"):
        Imap(session=Session()).wait("INBOX", 1, threading.Event())


def test_imap_sparse_uid_windows_and_credential_refresh():
    class Session(SyntheticImap):
        def authenticate(self, scheme, response):
            assert scheme == "XOAUTH2" and b"Bearer fixture" in response(b"")
            return "OK", []

    session = Session(messages={5000: b"late arrival"})
    provider = Imap(
        "imap.example.test",
        username="synthetic",
        access_token=lambda: "fixture",
        session_factory=lambda *args, **kw: session,
    )
    first = provider.fetch("INBOX", None, 1)
    assert not first.messages and first.more
    second = provider.fetch("INBOX", first.cursor, 1)
    assert second.messages[0].uid == "77:5000" and not second.more
