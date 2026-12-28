"""One synthetic Gmail delivery, an interrupted acknowledgment, and a restart."""

import base64
import json
import sqlite3
from pathlib import Path
from tempfile import TemporaryDirectory

from actions.inbound_email import Gmail, connect


def fixture(method, url, **_):
    assert method == "GET"
    if url.endswith("/profile"):
        return b'{"historyId":"10"}'
    if url.endswith("/messages"):
        return b'{"messages":[{"id":"example"}]}'
    if url.endswith("/messages/example"):
        raw = b"From: fixture@example.test\r\nSubject: Synthetic\r\n\r\nOffline only."
        return json.dumps({"id": "example", "raw": base64.urlsafe_b64encode(raw).decode()}).encode()
    assert url.endswith("/history")
    return b'{"historyId":"11","history":[{"messagesAdded":[{"message":{"id":"example"}}]}]}'


def main():
    with TemporaryDirectory() as directory:

        def consume(event, resolve):
            key = event["delivery_id"]
            assert resolve(key).subject == "Synthetic"
            with sqlite3.connect(Path(directory) / "destination.db") as db:
                db.execute("CREATE TABLE IF NOT EXISTS received (id TEXT PRIMARY KEY)")
                db.execute("INSERT OR IGNORE INTO received VALUES (?)", (key,))
                assert db.execute("SELECT count(*) FROM received").fetchone() == (1,)

        box = connect("example", Gmail(fixture), directory=directory)
        box.sync(limit=1)
        (key,) = box.pending()
        # Simulate a destination commit followed by exit before ack.
        consume({"delivery_id": key}, box.resolve)
        reopened = connect("example", Gmail(fixture), directory=directory)
        assert reopened.sync().duplicates == 1
        assert reopened.deliver(consume) == 1
        assert reopened.status().pending == 0
        print("1 Work Item, 1 durable result, 0 pending")


if __name__ == "__main__":
    main()
