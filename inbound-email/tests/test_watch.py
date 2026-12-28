from datetime import datetime, timedelta, timezone
from threading import Event

import pytest

from actions.inbound_email import MailError, Page, connect


class Source:
    name = "fixture"

    def __init__(self):
        self.seen = []
        self.renewals = 0
        self.fail = False

    def renew_watch(self, folder, topic):
        self.renewals += 1
        if self.fail:
            raise MailError("forbidden")
        return datetime.fromtimestamp(1000, timezone.utc) + timedelta(days=7)

    def fetch(self, folder, cursor, limit):
        self.seen.append(cursor)
        return Page((), str(len(self.seen)))


def test_push_is_only_a_wakeup_and_renewal_survives_restart(tmp_path, monkeypatch):
    now = 1000
    monkeypatch.setattr("actions.inbound_email._mailbox.time", lambda: now)
    provider = Source()
    cancel = Event()
    wake = Event()
    for cycle in range(3):
        if cycle == 2:
            now += 86401
        box = connect("a", provider, directory=tmp_path)
        watch = box.watch(cancel, interval=30, wake=wake, topic="projects/test/topics/synthetic")
        assert next(watch).watch_expires is not None
        assert provider.renewals == (2 if cycle == 2 else 1)
        wake.set()
        next(watch)
        assert not wake.is_set()
        watch.close()
    assert provider.seen == [None, "1", "2", "3", "4", "5"]
    cancel.set()
    assert list(box.watch(cancel)) == []


def test_failed_renewal_never_blocks_polling(tmp_path):
    provider = Source()
    provider.fail = True
    box = connect("a", provider, directory=tmp_path)
    cancel = Event()
    watcher = box.watch(cancel, topic="projects/test/topics/synthetic")
    status = next(watcher)
    assert status.watch_error == "forbidden"
    assert status.last_success
    cancel.set()
    assert list(watcher) == []


def test_backoff_is_persistent_and_safe(tmp_path, monkeypatch):
    now = 1000
    monkeypatch.setattr("actions.inbound_email._mailbox.time", lambda: now)

    class Limited(Source):
        def fetch(self, *args):
            if not self.seen:
                self.seen.append("rate_limit")
                raise MailError("rate_limited", retry_after=30)
            return super().fetch(*args)

    provider = Limited()
    watcher = connect("a", provider, directory=tmp_path).watch(Event())
    status = next(watcher)
    assert status.retries == 1 and status.last_error == "rate_limited"
    box = connect("a", provider, directory=tmp_path)
    with pytest.raises(MailError, match="rate_limited") as exc:
        box.sync()
    assert exc.value.retry_after == 30 and provider.seen == ["rate_limit"]
    now += 31
    box.sync()
    assert box.status().last_error is None
    assert box.status().retries == 0


def test_watch_drains_backlog_before_waiting_and_cancels_idle(tmp_path):
    cancel = Event()

    class Push(Source):
        def fetch(self, *args):
            page = super().fetch(*args)
            return Page(page.messages, page.cursor, more=len(self.seen) == 1)

        def wait(self, folder, timeout, event):
            assert len(self.seen) == 2
            event.set()

    source = Push()
    assert len(list(connect("a", source, directory=tmp_path).watch(cancel))) == 2
