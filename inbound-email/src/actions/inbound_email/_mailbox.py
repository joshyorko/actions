"""One account and folder per private spool and enrolled SQLite queue."""

from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from threading import Event
from time import monotonic, time
from uuid import uuid4

from actions.work_items import SQLiteAdapter
from actions.work_items.recovery import Evidence, Outcome, RecoveryQueue

from ._mime import attachment, normalize
from ._types import MAX_PAGE, MailError, Message, Page, Provider, RawMessage, Status, SyncResult

Consumer = Callable[[dict[str, str], Callable[[str], Message]], object]
Authenticator = Callable[[RawMessage], bool]


def _digest(*values: str) -> str:
    return hashlib.sha256(json.dumps(values, separators=(",", ":")).encode()).hexdigest()


def _utc(stamp: float | None) -> datetime | None:
    return None if stamp is None else datetime.fromtimestamp(stamp, timezone.utc)


def _limit(value: int, maximum: int = MAX_PAGE) -> int:
    if type(value) is not int or not 1 <= value <= maximum:
        raise ValueError(f"expected a limit of 1 through {maximum}")
    return value


def _event(key: str) -> dict[str, str]:
    return {"kind": "inbound_email.v1", "delivery_id": key}


def _delay(attempt: int) -> int:
    return min(300, 1 << min(attempt, 9))


class Mailbox:
    """Local consumer of one read-only feed. Use connect() to open or resume."""

    def __init__(
        self,
        account: str,
        provider: Provider,
        *,
        folder: str = "INBOX",
        directory: Path | str | None = None,
        authenticate: Authenticator | None = None,
        max_pending: int = 100,
        max_attempts: int = 3,
    ):
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", account):
            raise ValueError("use a short account alias")
        if not folder or len(folder) > 512 or any(ord(ch) < 32 for ch in folder):
            raise ValueError("invalid folder")
        self.account, self.provider, self.folder = account, provider, folder
        self._authenticate = authenticate
        self._capacity = _limit(max_pending, 10000)
        self._attempts = _limit(max_attempts, 100)
        self._scope = _digest(provider.name, account, folder)
        if directory is None:
            directory = (
                Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local/share")
                / "actions-inbound-email"
            )
        root = Path(directory).absolute() / self._scope
        root.mkdir(parents=True, exist_ok=True, mode=0o700)
        if root.is_symlink() or (
            os.name == "posix"
            and (root.stat().st_uid != os.getuid() or root.stat().st_mode & 0o077)
        ):
            raise ValueError("mail storage must be private and owned by this user")
        self.queue_path = root / "work-items.sqlite"
        self._path = root / "private.sqlite"
        if any(path.is_symlink() for path in (self.queue_path, self._path, root / "files")):
            raise ValueError("unsafe mail storage")
        self._adapter = SQLiteAdapter(
            str(self.queue_path), "inbound", files_dir=str(root / "files")
        )
        self._queue = RecoveryQueue(self._adapter)
        with self._db(write=True) as db:
            db.execute("""CREATE TABLE IF NOT EXISTS progress (
                revision INTEGER DEFAULT 0, cursor TEXT, staged TEXT, more INTEGER,
                success REAL, failures INTEGER DEFAULT 0, error TEXT, retry REAL,
                watch_topic TEXT, expires REAL, watch_error TEXT, renew REAL)""")
            db.execute("INSERT OR IGNORE INTO progress(rowid) VALUES (1)")
            db.execute("""CREATE TABLE IF NOT EXISTS mail (
                id TEXT PRIMARY KEY, uid TEXT, thread TEXT, received REAL, raw BLOB,
                authenticated INTEGER, created REAL, publication TEXT, error TEXT,
                attempts INTEGER DEFAULT 0, retry REAL DEFAULT 0, done INTEGER DEFAULT 0)""")
            db.execute("CREATE INDEX IF NOT EXISTS mail_open ON mail(done, error, retry)")
            # Repair a crash between the Work Items receipt and the private update.
            for key, publication, attempts in db.execute(
                "SELECT id,publication,attempts FROM mail WHERE done=0 AND publication IS NOT NULL"
            ).fetchall():
                delivery = self._queue.delivery(publication)
                if delivery.operation != key or not delivery.current:
                    raise MailError("invalid_message")
                if delivery.acknowledgment:
                    self._ack(db, key, publication)
                elif delivery.failures > attempts:
                    self._record_failure(db, key, delivery.failures)

    @contextmanager
    def _db(self, *, write: bool = False) -> Iterator[sqlite3.Connection]:
        db = sqlite3.connect(self._path, timeout=15)
        db.row_factory = sqlite3.Row
        try:
            with db:
                if write:
                    db.execute("BEGIN IMMEDIATE")
                yield db
        finally:
            db.close()

    def status(self) -> Status:
        """Report counts and timestamps only. Lag measures the oldest local pending item."""
        with self._db() as db:
            progress = db.execute("SELECT * FROM progress").fetchone()
            pending, oldest = db.execute(
                "SELECT count(*), min(created) FROM mail WHERE done=0 AND error IS NULL"
            ).fetchone()
            held, retries, retry = db.execute(
                "SELECT count(error), sum(attempts), min(nullif(retry,0)) FROM mail WHERE done=0"
            ).fetchone()
            error = db.execute(
                "SELECT error FROM mail WHERE error IS NOT NULL ORDER BY rowid DESC LIMIT 1"
            ).fetchone()
        return Status(
            pending,
            held,
            max(0, time() - oldest) if oldest is not None else 0,
            _utc(progress["success"]),
            progress["failures"] + (retries or 0),
            progress["error"] or (error[0] if error else ("consumer_failed" if retries else None)),
            _utc(progress["retry"] or retry),
            _utc(progress["expires"]),
            progress["watch_error"],
        )

    def quarantined(self, *, limit: int = 25) -> tuple[tuple[str, str], ...]:
        """Return only opaque identifiers and safe failure categories."""
        with self._db() as db:
            return tuple(
                (r[0], r[1])
                for r in db.execute(
                    "SELECT id,error FROM mail WHERE error IS NOT NULL ORDER BY rowid DESC LIMIT ?",
                    (_limit(limit),),
                )
            )

    def _stage(self, db: sqlite3.Connection, page: Page) -> tuple[int, int]:
        duplicates = held = 0
        for item in page.messages:
            key = _digest(self._scope, item.uid)
            if db.execute("SELECT 1 FROM mail WHERE id=?", (key,)).fetchone():
                duplicates += 1
                continue
            try:
                if item.error or not item.uid:
                    raise MailError(item.error or "invalid_message")
                mail = normalize(item, self.account, self.folder)
            except MailError as exc:
                db.execute("INSERT INTO mail(id,error) VALUES (?,?)", (key, exc.code))
                held += 1
                continue
            try:
                trusted = self._authenticate is not None and self._authenticate(item) is True
            except Exception:
                raise MailError("authentication_failed") from None
            db.execute(
                """INSERT INTO mail(id,uid,thread,received,raw,authenticated,created)
                   VALUES (?,?,?,?,?,?,?)""",
                (
                    key,
                    item.uid,
                    item.thread_id,
                    mail.received_at.timestamp(),
                    item.raw,
                    trusted,
                    time(),
                ),
            )
        db.execute(
            "UPDATE progress SET staged=?, more=?,revision=revision+1",
            (page.cursor, page.more),
        )
        return duplicates, held

    def _publish(
        self, limit: int, duplicates: int = 0, held: int = 0, reset: bool = False
    ) -> SyncResult:
        # The spool writer lock spans only local work. No business effect can occur in
        # this claim. After a crash the same immutable submission and outbox are reused.
        with self._db(write=True) as db:
            state = db.execute("SELECT staged,more FROM progress").fetchone()
            if state[0] is None:
                return SyncResult(more=bool(state[1]))
            keys = db.execute(
                """SELECT id FROM mail WHERE done=0 AND publication IS NULL AND error IS NULL
                   ORDER BY rowid LIMIT ?""",
                (limit + 1,),
            ).fetchall()
            for (key,) in keys[:limit]:
                self._queue.submit(key, _event(key), schema_id="inbound_email_v1")
                plan = self._queue.plan(key)
                outcome = Outcome("success", "ingest", "not_attempted", plan.input_digest)
                if plan.action == "queued":
                    claim = self._queue.claim(key, str(uuid4()), lease_seconds=2)
                    if self._queue.read_input(claim) != _event(key):
                        raise MailError("invalid_message")
                    self._queue.finish(claim, outcome)
                elif plan.action == "reconcile_effect":
                    # An expired ingest claim cannot run outside this exclusive lock.
                    # Recheck the committed, immutable input before resolving it.
                    if plan.reason != "expired_lease":
                        raise MailError("invalid_message")
                    self._queue.resolve(
                        plan,
                        lambda reviewed: Evidence(
                            True,
                            Outcome("success", "ingest", "not_attempted", reviewed.input_digest),
                        ),
                    )
                elif plan.action == "active":
                    raise MailError("busy", retry_after=2)
                delivery = self._queue.publish(self._queue.plan(key))
                db.execute("UPDATE mail SET publication=? WHERE id=?", (delivery, key))
            if len(keys) <= limit:
                db.execute(
                    """UPDATE progress SET cursor=staged, staged=NULL, success=?,
                              failures=0, error=NULL, retry=NULL, revision=revision+1""",
                    (time(),),
                )
            return SyncResult(
                min(len(keys), limit), duplicates, held, bool(state[1]) or len(keys) > limit, reset
            )

    def _failure(self, error: MailError, revision: int | None = None) -> None:
        with self._db(write=True) as db:
            state = db.execute("SELECT failures,revision FROM progress").fetchone()
            if revision is not None and state[1] != revision:
                return
            delay = max(_delay(state[0]), error.retry_after or 0)
            db.execute(
                "UPDATE progress SET error=?, failures=failures+1, retry=?",
                (error.code, time() + delay),
            )

    def sync(self, *, limit: int = 25) -> SyncResult:
        """Fetch one bounded page. Resume a staged page before contacting the provider."""
        _limit(limit)
        with self._db() as db:
            state = db.execute("SELECT * FROM progress").fetchone()
            pending = db.execute(
                "SELECT count(*) FROM mail WHERE done=0 AND raw IS NOT NULL"
            ).fetchone()[0]
        if state["staged"] is not None:
            return self._publish(limit)
        if state["retry"] and state["retry"] > time():
            raise MailError(state["error"], retry_after=state["retry"] - time())
        size = min(limit, self._capacity - pending)
        if size <= 0:
            return SyncResult(more=True, backpressured=True)
        reset = False
        try:
            try:
                page = self.provider.fetch(self.folder, state["cursor"], size)
            except MailError as exc:
                if exc.code != "invalid_cursor" or state["cursor"] is None:
                    raise
                reset = True
                page = self.provider.fetch(self.folder, None, size)
            if (
                not page.cursor
                or len(page.messages) > size
                or len(page.cursor) > 1_000_000
                or (page.more and page.cursor == state["cursor"])
            ):
                raise MailError("invalid_response")
            with self._db(write=True) as db:
                if db.execute("SELECT revision FROM progress").fetchone()[0] != state["revision"]:
                    return SyncResult(more=True)
                duplicates, held = self._stage(db, page)
        except MailError as exc:
            self._failure(exc, state["revision"])
            raise
        return self._publish(limit, duplicates, held, reset)

    def pending(self, *, limit: int = 25) -> tuple[str, ...]:
        """Read ready delivery keys in arrival order. Consumers must deduplicate by key."""
        with self._db() as db:
            return tuple(
                row[0]
                for row in db.execute(
                    """SELECT id FROM mail WHERE done=0 AND error IS NULL AND publication IS NOT NULL
                   AND retry<=? ORDER BY rowid LIMIT ?""",
                    (time(), _limit(limit)),
                )
            )

    def _renew(self, topic: str) -> None:
        renew = getattr(self.provider, "renew_watch", None)
        if not renew:
            raise ValueError("provider does not support push")
        with self._db() as db:
            state = db.execute("SELECT watch_topic,renew FROM progress").fetchone()
        if state[0] == topic and state[1] and state[1] > time():
            return
        try:
            expires = renew(self.folder, topic).timestamp()
            if expires <= time():
                raise MailError("watch_failed")
        except MailError as exc:
            with self._db(write=True) as db:
                db.execute(
                    "UPDATE progress SET watch_topic=?,watch_error=?,renew=?",
                    (topic, exc.code, time() + max(60, exc.retry_after or 0)),
                )
        else:
            with self._db(write=True) as db:
                db.execute(
                    "UPDATE progress SET watch_topic=?,expires=?,watch_error=NULL,renew=?",
                    (topic, expires, time() + min(86400, (expires - time()) / 2)),
                )

    def watch(
        self,
        cancel: Event,
        *,
        interval: float = 60,
        limit: int = 25,
        topic: str | None = None,
        wake: Event | None = None,
    ) -> Iterator[Status]:
        """Poll even when notifications are lost. A wake-up never carries a cursor."""
        if not 0 < interval <= 86400:
            raise ValueError("invalid poll interval")
        while not cancel.is_set():
            if topic:
                self._renew(topic)
            try:
                result = self.sync(limit=limit)
            except MailError as exc:
                result = SyncResult()
                delay = max(1.0, exc.retry_after or 0)
                retry = self.status().retry_at
                if retry:
                    delay = max(delay, retry.timestamp() - time())
            else:
                delay = interval
            status = self.status()
            yield status
            if cancel.is_set():
                return
            if result.more and not result.backpressured:
                continue
            wait = getattr(self.provider, "wait", None)
            if wait and not status.retry_at:
                try:
                    wait(self.folder, delay, cancel)
                    continue
                except MailError as exc:
                    self._failure(exc)
            if wake is None:
                cancel.wait(delay)
            else:
                deadline = monotonic() + delay
                while not cancel.is_set() and monotonic() < deadline:
                    if wake.wait(min(0.25, deadline - monotonic())):
                        wake.clear()
                        break

    def _read(self, key: str) -> tuple[RawMessage, Message]:
        with self._db() as db:
            row = db.execute(
                "SELECT * FROM mail WHERE id=? AND raw IS NOT NULL AND publication IS NOT NULL",
                (key,),
            ).fetchone()
        if row is None:
            raise KeyError("unknown or acknowledged delivery")
        item = RawMessage(row["uid"], row["raw"], row["thread"], _utc(row["received"]))
        return item, normalize(
            item, self.account, self.folder, authenticated=bool(row["authenticated"])
        )

    def resolve(self, delivery_id: str) -> Message:
        """Resolve an opaque reference in this account and folder only."""
        return self._read(delivery_id)[1]

    def attachment(self, delivery_id: str, part: int, *, max_bytes: int) -> bytes:
        """Return bytes for one selected part. Never writes a path supplied by mail."""
        raw, message = self._read(delivery_id)
        return attachment(raw, message, part, max_bytes)

    def _ack(self, db: sqlite3.Connection, key: str, publication: str) -> None:
        self._queue.ack(publication, "sha256:" + _digest("ack", key))
        db.execute(
            """UPDATE mail SET done=1, uid=NULL, thread=NULL, raw=NULL,
                      received=NULL, authenticated=NULL, error=NULL, retry=0 WHERE id=?""",
            (key,),
        )

    def ack(self, delivery_id: str) -> None:
        """Acknowledge only after the destination committed its idempotent result."""
        with self._db(write=True) as db:
            row = db.execute("SELECT publication FROM mail WHERE id=?", (delivery_id,)).fetchone()
            if not row or not row[0]:
                raise KeyError("unknown delivery")
            self._ack(db, delivery_id, row[0])

    def retry(self, delivery_id: str) -> bool:
        """Permit one more attempt after reviewing a stopped consumer delivery."""
        with self._db(write=True) as db:
            return (
                db.execute(
                    """UPDATE mail SET error=NULL, retry=0 WHERE id=? AND done=0
                   AND error='consumer_failed' AND publication IS NOT NULL""",
                    (delivery_id,),
                ).rowcount
                == 1
            )

    def _record_failure(self, db: sqlite3.Connection, key: str, attempt: int) -> None:
        held = attempt >= self._attempts
        db.execute(
            "UPDATE mail SET attempts=?,retry=?,error=? WHERE id=?",
            (
                attempt,
                0 if held else time() + _delay(attempt),
                "consumer_failed" if held else None,
                key,
            ),
        )

    def deliver(self, consumer: Consumer, *, limit: int = 25) -> int:
        """Run a short local idempotent callback, with bounded retries per delivery."""
        delivered = 0
        for key in self.pending(limit=limit):
            with self._db(write=True) as db:
                row = db.execute(
                    "SELECT publication,attempts FROM mail WHERE id=? AND done=0 AND error IS NULL AND retry<=?",
                    (key, time()),
                ).fetchone()
                if not row:
                    continue
                publication = row[0]
                delivery = self._queue.delivery(publication)
                if delivery.operation != key or not delivery.current:
                    raise MailError("invalid_message")
                if not delivery.acknowledgment:
                    if delivery.failures > row["attempts"]:
                        self._record_failure(db, key, delivery.failures)
                        continue
                    plan = self._queue.plan(key)
                    payload = self._adapter.load_payload(plan.item)
                    if not isinstance(payload, dict) or payload != _event(key):
                        raise MailError("invalid_message")
                    try:
                        consumer(payload, self.resolve)
                    except Exception:
                        self._queue.delivery_failed(publication)
                        self._record_failure(db, key, delivery.failures + 1)
                        continue
                    delivered += 1
                self._ack(db, key, publication)
        return delivered


def connect(
    account: str,
    provider: Provider,
    *,
    folder: str = "INBOX",
    directory: Path | str | None = None,
    authenticate: Authenticator | None = None,
    max_pending: int = 100,
    max_attempts: int = 3,
) -> Mailbox:
    """Bind a stable local alias to a read-only provider and its private state."""
    return Mailbox(
        account,
        provider,
        folder=folder,
        directory=directory,
        authenticate=authenticate,
        max_pending=max_pending,
        max_attempts=max_attempts,
    )
