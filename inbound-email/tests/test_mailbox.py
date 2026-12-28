import logging
import multiprocessing
import os
import sqlite3
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from email.message import EmailMessage
from pathlib import Path

import pytest

from actions.inbound_email import MailError, Page, RawMessage, connect
from actions.work_items.recovery import RecoveryQueue


def message(uid="abc", *, attachment=True):
    m = EmailMessage()
    m["From"] = "Private Sender <sender@example.test>"
    m["To"] = "me@example.test"
    m["Cc"] = "copy@example.test"
    m["Date"] = "Sun, 03 Nov 2024 01:30:00 -0400"
    m["Subject"] = "Private subject"
    m["Message-ID"] = f"<{uid}@example.test>"
    m["References"] = "<old@example.test> <prev@example.test>"
    m["In-Reply-To"] = "<prev@example.test>"
    m["Authentication-Results"] = "mx.example.test; dmarc=pass"
    m.set_content("Private content 501298")
    if attachment:
        m.add_attachment(
            b"synthetic-file", maintype="text", subtype="plain", filename="../../a.txt"
        )
    return RawMessage(uid, m.as_bytes(), "thread")


class Fixture:
    name = "fixture"

    def __init__(self, *items):
        self.items = items
        self.calls = []

    def fetch(self, folder, cursor, limit):
        self.calls.append((folder, cursor, limit))
        start = int(cursor or 0)
        chunk = self.items[start : start + limit]
        return Page(chunk, str(start + len(chunk)), start + len(chunk) < len(self.items))


def test_private_mail_and_explicit_attachment(tmp_path, caplog):
    caplog.set_level(logging.INFO)
    box = connect("work", Fixture(message()), directory=tmp_path)
    assert box.sync().enqueued == 1
    (key,) = box.pending()
    mail = box.resolve(key)
    assert mail.message_id == "<abc@example.test>"
    assert mail.account == "work" and mail.folder == "INBOX" and mail.uid == "abc"
    assert mail.thread_id == "thread" and mail.in_reply_to == "<prev@example.test>"
    assert mail.references == ("<old@example.test>", "<prev@example.test>")
    assert mail.sender == "sender@example.test"
    assert mail.recipients == ("me@example.test", "copy@example.test")
    assert mail.received_at == datetime(2024, 11, 3, 5, 30, tzinfo=timezone.utc)
    assert mail.text.strip() == "Private content 501298"
    assert mail.authenticated is False
    (info,) = mail.attachments
    assert info.filename == "a.txt" and info.size == 14
    assert box.attachment(key, info.part, max_bytes=14) == b"synthetic-file"
    with pytest.raises(MailError, match="attachment_too_large"):
        box.attachment(key, info.part, max_bytes=13)
    assert not list(tmp_path.rglob("*.txt"))
    with sqlite3.connect(box.queue_path) as db:
        [(payload,)] = db.execute("SELECT payload FROM work_items")
    assert len(key) == 64
    assert payload == '{"kind": "inbound_email.v1", "delivery_id": "' + key + '"}'
    public = caplog.text + repr(mail) + repr(message()) + repr(box.status())
    for private in ("Private", "501298", "example.test", "synthetic-file", "a.txt"):
        assert private not in public
        assert private.encode() not in box.queue_path.read_bytes()
    box.ack(key)
    box.ack(key)
    assert box.status().pending == 0
    with pytest.raises(KeyError):
        box.resolve(key)


def test_bounded_backlog_and_poison(tmp_path):
    provider = Fixture(RawMessage("bad", b"malformed"), message(), message(), message("next"))
    box = connect("a", provider, directory=tmp_path, max_pending=2)
    first = box.sync(limit=9)
    assert (first.enqueued, first.quarantined, first.more) == (1, 1, True)
    assert box.sync().duplicates == 1
    assert box.sync().enqueued == 1
    assert box.status().pending == 2
    assert box.sync().enqueued == 0
    assert provider.calls == [("INBOX", None, 2), ("INBOX", "2", 1), ("INBOX", "3", 1)]
    assert box.status().last_success and box.status().lag_seconds >= 0
    assert box.status().quarantined == 1
    assert box.deliver(lambda payload, resolve: resolve(payload["delivery_id"]), limit=2) == 2
    assert box.pending() == ()


def test_bad_consumer_isolated_and_capped(tmp_path, caplog, monkeypatch):
    monkeypatch.setattr("actions.inbound_email._mailbox.time", lambda: 1000)
    box = connect("a", Fixture(message(), message("b")), directory=tmp_path, max_attempts=2)
    box.sync()
    failed, good = box.pending()
    calls = []

    def consume(payload, resolve):
        key = payload["delivery_id"]
        calls.append(key)
        if key == failed:
            raise ValueError("Private content 501298")
        assert resolve(key).uid == "b"

    assert box.deliver(consume) == 1
    assert box.deliver(consume) == 0
    assert calls == [failed, good]
    assert box.status().retries == 1
    monkeypatch.setattr("actions.inbound_email._mailbox.time", lambda: 1010)
    assert box.deliver(consume) == 0
    assert box.deliver(consume) == 0
    assert calls == [failed, good, failed]
    assert box.status().quarantined == 1
    assert box.status().last_error == "consumer_failed"
    assert "501298" not in caplog.text
    assert b"501298" not in box.queue_path.read_bytes()
    assert box.quarantined() == ((failed, "consumer_failed"),)
    assert box.retry(failed)
    assert not box.retry(failed)
    assert box.deliver(lambda event, resolve: resolve(event["delivery_id"])) == 1
    assert box.status().quarantined == 0


def test_held_consumer_cannot_overflow_private_spool(tmp_path):
    source = Fixture(message(), message("later"))
    box = connect("a", source, directory=tmp_path, max_pending=1, max_attempts=1)
    box.sync()
    box.deliver(lambda *_: 1 / 0)
    assert box.sync().enqueued == 0 and len(source.calls) == 1
    key, _ = box.quarantined()[0]
    box.ack(key)
    assert box.sync().enqueued == 1


def test_refuses_changed_work_item_payload(tmp_path):
    box = connect("a", Fixture(message()), directory=tmp_path)
    box.sync()
    with sqlite3.connect(box.queue_path) as db:
        db.execute("UPDATE work_items SET payload='{}'")
    with pytest.raises(MailError, match="invalid_message"):
        box.deliver(lambda *_: pytest.fail("unverified delivery"))


def test_exit_after_retry_receipt_does_not_reset_the_budget(tmp_path, monkeypatch):
    box = connect("a", Fixture(message()), directory=tmp_path, max_attempts=1)
    box.sync()
    (key,) = box.pending()
    record = RecoveryQueue.delivery_failed

    def stop_after_recording(queue, publication):
        record(queue, publication)
        raise SystemExit(70)

    monkeypatch.setattr(RecoveryQueue, "delivery_failed", stop_after_recording)
    with pytest.raises(SystemExit):
        box.deliver(lambda *_: 1 / 0)
    restarted = connect("a", Fixture(), directory=tmp_path, max_attempts=1)
    assert restarted.quarantined() == ((key, "consumer_failed"),)
    assert not restarted.pending()
    assert restarted.retry(key)
    assert restarted.deliver(lambda *_: None) == 1


def test_concurrent_sync_and_consumers(tmp_path):
    barrier = threading.Barrier(2)

    class Racing(Fixture):
        def fetch(self, *args):
            barrier.wait(timeout=5)
            return super().fetch(*args)

    boxes = [connect("a", Racing(message()), directory=tmp_path) for _ in range(2)]
    effects = []
    with ThreadPoolExecutor(2) as pool:
        results = list(pool.map(lambda b: b.sync(), boxes))
        assert sum(r.enqueued for r in results) == 1
        list(pool.map(lambda b: b.deliver(lambda event, _: effects.append(event)), boxes))
    assert len(effects) == 1
    assert not boxes[0].pending()


def _compete(directory, barrier):
    box = connect("race", Fixture(), directory=directory)
    barrier.wait(timeout=15)

    def accept(event, resolve):
        with sqlite3.connect(directory / "calls.db") as db:
            db.execute("INSERT INTO calls VALUES (?)", (event["delivery_id"],))

    box.deliver(accept)


def test_competing_consumer_processes_call_once_per_ticket(tmp_path):
    box = connect("race", Fixture(*(message(str(i)) for i in range(10))), directory=tmp_path)
    box.sync()
    with sqlite3.connect(tmp_path / "calls.db") as db:
        db.execute("CREATE TABLE calls (id TEXT)")
    context = multiprocessing.get_context("spawn")
    barrier = context.Barrier(2)
    children = [context.Process(target=_compete, args=(tmp_path, barrier)) for _ in range(2)]
    for child in children:
        child.start()
    try:
        for child in children:
            child.join(timeout=30)
            assert child.exitcode == 0
    finally:
        for child in children:
            if child.is_alive():
                child.terminate()
                child.join()
    with sqlite3.connect(tmp_path / "calls.db") as db:
        assert db.execute("SELECT count(*), count(DISTINCT id) FROM calls").fetchone() == (10, 10)
    assert not box.pending()


@pytest.mark.parametrize("cut", ["submit", "claim", "finish", "publish", "effect", "ack"])
def test_process_death_and_restart(tmp_path, cut):
    result = subprocess.run([sys.executable, __file__, str(tmp_path), cut], check=False)
    assert result.returncode == 71
    box = connect("a", Fixture(), directory=tmp_path)
    if cut == "claim":
        with pytest.raises(MailError, match="busy"):
            box.sync()
        time.sleep(2.05)
    if cut == "ack":
        assert not box.pending()
    box.sync()
    box.deliver(lambda event, _: record_effect(tmp_path, event))
    with sqlite3.connect(tmp_path / "destination.db") as db:
        assert db.execute("SELECT count(*) FROM effects").fetchone() == (1,)
    with sqlite3.connect(box.queue_path) as db:
        assert db.execute("SELECT state FROM work_items").fetchall() == [("COMPLETED",)]
        assert db.execute("SELECT count(ack) FROM recovery_outbox_v1").fetchone() == (1,)
    assert not box.pending()


def record_effect(directory, payload):
    with sqlite3.connect(directory / "destination.db") as db:
        db.execute("CREATE TABLE IF NOT EXISTS effects (id TEXT PRIMARY KEY)")
        db.execute("INSERT OR IGNORE INTO effects VALUES (?)", (payload["delivery_id"],))


if __name__ == "__main__":
    root = Path(sys.argv[1])
    cut = sys.argv[2]
    if cut != "effect":
        operation = getattr(RecoveryQueue, cut)

        def interrupt(*args, **kwargs):
            operation(*args, **kwargs)
            os._exit(71)

        setattr(RecoveryQueue, cut, interrupt)
    worker = connect("a", Fixture(message()), directory=root)
    worker.sync()

    def accept(event, resolve):
        record_effect(root, event)
        if cut == "effect":
            os._exit(71)

    worker.deliver(accept)
