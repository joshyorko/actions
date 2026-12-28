"""The same sync and recovery scenarios at each provider's wire boundary."""

import base64
import imaplib
import json
import sqlite3
from datetime import datetime, timezone

import pytest

from actions.inbound_email import Gmail, Graph, Imap, MailError, connect


def mail(number, day):
    return (
        f"From: Test <sender@example.test>\r\nTo: Test <owner@example.test>\r\n"
        f"Message-Id: <{number}@example.test>\r\nDate: {day} Dec 2026 15:00:00 +0000\r\n"
        f"Subject: synthetic {number}\r\n\r\nSENSITIVE-CONTENT-429103\r\n"
    ).encode()


class Inbox:
    def __init__(self, name):
        self.name = name
        self.items = {2: mail(2, 12), 1: mail(1, 10)}
        self.validity = 7
        self.failure = None
        self.reset = False
        self.calls = 0
        self.seen = []

    def adapter(self):
        if self.name == "imap":
            return Imap(
                "imap.example.test",
                username="test",
                password=lambda: "SENSITIVE-TOKEN",
                session_factory=lambda *args, **kw: self,
            )
        return Gmail(self.http) if self.name == "gmail" else Graph(self.http)

    def login(self, *_):
        if self.failure == "unauthorized":
            raise imaplib.IMAP4.error("SENSITIVE-TOKEN")
        return "OK", []

    def logout(self):
        pass

    def select(self, folder, readonly):
        assert readonly
        self.calls += 1
        self.seen.append(folder)
        if self.failure == "disconnected":
            raise imaplib.IMAP4.abort("SENSITIVE-TOKEN")
        if self.reset:
            self.validity += 1
            self.reset = False
        return "OK", [str(len(self.items)).encode()]

    def response(self, name):
        value = self.validity if name == "UIDVALIDITY" else max(self.items) + 1
        return name, [str(value).encode()]

    def uid(self, command, *args):
        if command == "SEARCH":
            assert args[1] == "UID"
            ids = [*self.items, *self.items]
            return "OK", [" ".join(map(str, ids)).encode()]
        assert command == "FETCH" and "BODY.PEEK[]" in args[1]
        return "OK", [(f"1 (UID {args[0]} BODY[]".encode(), self.items[int(args[0])])]

    def http(self, method, url, *, params=None, headers=None, **_):
        self.calls += 1
        assert method == "GET"
        if self.failure:
            raise MailError(self.failure)
        if url.endswith("/profile"):
            return b'{"historyId":"100"}'
        if url.endswith("/$value"):
            return self.items[int(url.split("/")[-2])]
        if "/messages/" in url and "/delta" not in url:
            uid = url.split("/")[-1]
            return json.dumps(
                {"id": uid, "raw": base64.urlsafe_b64encode(self.items[int(uid)]).decode()}
            ).encode()
        if self.reset:
            self.reset = False
            raise MailError("not_found" if self.name == "gmail" else "gone")
        entries = [{"id": str(i)} for i in self.items]
        if url.endswith("/messages"):
            self.seen.append(params["labelIds"])
            return json.dumps({"messages": entries}).encode()
        if url.endswith("/history"):
            self.seen.append(params["labelId"])
            return json.dumps(
                {
                    "historyId": "101",
                    "history": [{"messagesAdded": [{"message": e} for e in entries + entries]}],
                }
            ).encode()
        assert "ImmutableId" in headers["Prefer"]
        self.seen.append(url.split("/mailFolders/")[1].split("/")[0])
        return json.dumps(
            {
                "value": entries + entries,
                "@odata.deltaLink": url.split("?")[0] + "?$deltatoken=synthetic",
            }
        ).encode()


@pytest.fixture(params=["gmail", "imap", "graph"])
def inbox(request):
    return Inbox(request.param)


def test_duplicate_out_of_order_delayed_and_malformed(inbox, tmp_path, caplog):
    box = connect("alias", inbox.adapter(), directory=tmp_path)
    assert box.sync().enqueued == 2
    effects = {}

    def accept(event, resolve):
        assert set(event) == {"kind", "delivery_id"}
        assert event["kind"] == "inbound_email.v1"
        key = event["delivery_id"]
        item = resolve(key)
        assert item.account == "alias"
        assert key not in effects
        effects[key] = item.received_at

    assert box.deliver(accept) == 2
    inbox.items.update({4: mail(4, 1), 3: b"not valid MIME"})
    reopened = connect("alias", inbox.adapter(), directory=tmp_path)
    result = reopened.sync()
    assert result.enqueued == 1 and result.quarantined == 1
    assert reopened.deliver(accept) == 1
    assert sorted(effects.values())[0] == datetime(2026, 12, 1, 15, tzinfo=timezone.utc)
    assert reopened.sync().enqueued == 0
    assert len(effects) == 3 and len(reopened.quarantined()) == 1
    with sqlite3.connect(reopened.queue_path) as db:
        assert db.execute("SELECT count(*) FROM work_items").fetchone() == (3,)
    assert "SENSITIVE" not in caplog.text
    assert b"SENSITIVE" not in reopened.queue_path.read_bytes()


@pytest.mark.parametrize("failure", ["unauthorized", "disconnected"])
def test_reconnect_and_resume_same_progress(inbox, tmp_path, failure, monkeypatch):
    now = 1_000_000
    monkeypatch.setattr("actions.inbound_email._mailbox.time", lambda: now)
    box = connect("account", inbox.adapter(), directory=tmp_path)
    inbox.failure = failure
    with pytest.raises(MailError, match=failure):
        box.sync()
    assert box.status().last_success is None and box.status().retries == 1
    assert "SENSITIVE" not in repr(box.status())
    inbox.failure = None
    with pytest.raises(MailError, match=failure):
        box.sync()
    now += 2
    assert box.sync().enqueued == 2
    assert box.status().last_error is None


def test_provider_reset_starts_a_bounded_snapshot(inbox, tmp_path):
    box = connect("account", inbox.adapter(), directory=tmp_path)
    box.sync()
    before = set(box.pending())
    inbox.reset = True
    result = box.sync(limit=2)
    assert result.reset and result.enqueued <= 2
    # IMAP must not conflate a reused UID in a new UIDVALIDITY epoch.
    assert result.enqueued == (2 if inbox.name == "imap" else 0)
    assert before.issubset(box.pending())


def test_account_and_folder_isolation(inbox, tmp_path):
    keys = set()
    for account, folder in [("a", "INBOX"), ("b", "INBOX"), ("a", "other")]:
        box = connect(account, inbox.adapter(), directory=tmp_path, folder=folder)
        box.sync()
        for key in keys:
            with pytest.raises(KeyError):
                box.resolve(key)
            with pytest.raises(KeyError):
                box.ack(key)
        keys.update(box.pending())
    assert len(keys) == 6
    assert set(inbox.seen) == {"INBOX", "other"}
