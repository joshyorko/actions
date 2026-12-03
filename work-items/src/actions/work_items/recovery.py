"""Opt-in, queue-scoped business recovery. All external effects belong to the host."""

import json
import re
import sqlite3
from collections import Counter
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Literal, Protocol
from uuid import uuid4

from ._adapters._sqlite import SQLiteAdapter
from ._fencing import (
    ClaimRejected,
    WorkItemClaim,
    payload_fingerprint,
    validate_lease,
    validate_owner,
)
from ._types import JSONType, State

_KEY = re.compile(r"[A-Za-z0-9_-]{1,96}")
_DIGEST = re.compile(r"sha256:[0-9a-f]{64}")
_SCHEMA = (
    "CREATE TABLE recovery_scope_v1 (queue TEXT PRIMARY KEY NOT NULL)",
    """CREATE TABLE recovery_operation_v1 (
        queue TEXT NOT NULL, operation TEXT NOT NULL, item TEXT UNIQUE NOT NULL,
        schema_id TEXT NOT NULL, input_digest TEXT NOT NULL, provenance TEXT,
        created_ms INTEGER NOT NULL, PRIMARY KEY(queue,operation))""",
    """CREATE TABLE recovery_claim_v1 (
        item TEXT NOT NULL, epoch INTEGER NOT NULL, owner TEXT NOT NULL,
        PRIMARY KEY(item,epoch))""",
    """CREATE TABLE recovery_result_v1 (
        item TEXT NOT NULL, epoch INTEGER NOT NULL, resolved INTEGER NOT NULL,
        category TEXT NOT NULL, stage TEXT NOT NULL, effect TEXT NOT NULL,
        digest TEXT NOT NULL, at_ms INTEGER NOT NULL, PRIMARY KEY(item,epoch,resolved))""",
    """CREATE TABLE recovery_outbox_v1 (
        queue TEXT NOT NULL, item TEXT NOT NULL, epoch INTEGER NOT NULL, delivery TEXT UNIQUE NOT NULL,
        ack TEXT, failures INTEGER NOT NULL DEFAULT 0, PRIMARY KEY(item,epoch))""",
    "CREATE INDEX recovery_pending_v1 ON recovery_outbox_v1(queue,delivery) WHERE ack IS NULL",
    """CREATE TABLE recovery_retry_v1 (
        item TEXT NOT NULL, epoch INTEGER NOT NULL, PRIMARY KEY(item,epoch))""",
)


def _key(value: str) -> str:
    if not isinstance(value, str) or not _KEY.fullmatch(value):
        raise ValueError("bounded opaque identity required")
    return value


def _digest(value: str) -> str:
    if not isinstance(value, str) or not _DIGEST.fullmatch(value):
        raise ValueError("SHA-256 receipt digest required")
    return value


def _bounded(value: int, low: int, high: int) -> int:
    if type(value) is not int or not low <= value <= high:
        raise ValueError("integer outside supported bounds")
    return value


@dataclass(frozen=True)
class Outcome:
    """Digest of the retained application receipt, never its contents."""

    category: Literal["success", "business", "application", "infrastructure", "cancelled"]
    stage: str
    effect: Literal["not_attempted", "confirmed", "failed", "unknown"]
    receipt: str

    def __post_init__(self):
        if self.category not in (
            "success",
            "business",
            "application",
            "infrastructure",
            "cancelled",
        ):
            raise ValueError("unknown result category")
        if self.effect not in ("not_attempted", "confirmed", "failed", "unknown"):
            raise ValueError("unknown effect status")
        if self.category == "success" and self.effect not in ("confirmed", "not_attempted"):
            raise ValueError("success requires a known successful disposition")
        _key(self.stage)
        _digest(self.receipt)


@dataclass(frozen=True)
class Evidence:
    """Host attests the exact attempt can no longer run and supplies a verified receipt."""

    inactive: bool
    outcome: Outcome


@dataclass(frozen=True)
class RetryPolicy:
    max_attempts: int = 3
    max_age_seconds: int = 86400
    delay_seconds: int = 0
    abandonment_grace_seconds: int = 0
    stages: tuple[str, ...] = ("execute",)

    def __post_init__(self):
        _bounded(self.max_attempts, 1, 100)
        _bounded(self.max_age_seconds, 1, 365 * 86400)
        _bounded(self.abandonment_grace_seconds, 0, 365 * 86400)
        _bounded(self.delay_seconds, 0, self.max_age_seconds)
        if not isinstance(self.stages, tuple) or not 1 <= len(self.stages) <= 32:
            raise ValueError("one through 32 eligible stages required")
        for stage in self.stages:
            _key(stage)


@dataclass(frozen=True)
class AttemptResult:
    sequence: int
    resolved: bool
    outcome: Outcome
    owner: str | None


@dataclass(frozen=True)
class Plan:
    """Redacted, versioned review snapshot for one exact operation."""

    version: int
    queue: str
    operation: str
    item: str
    sequence: int
    attempts: int
    schema_id: str
    input_digest: str
    provenance: str | None
    state: str
    deadline_ms: int | None
    outcome: Outcome | None
    published: bool
    acknowledged: bool
    delivery_failures: int
    superseded_publications: int
    action: str
    reason: str


@dataclass(frozen=True)
class Delivery:
    id: str
    operation: str
    sequence: int
    outcome: Outcome
    acknowledgment: str | None
    failures: int
    current: bool


@dataclass(frozen=True)
class RepairReceipt:
    operation: str
    status: Literal["published", "unchanged", "changed", "ineligible", "storage_error"]
    delivery: str | None = None


@dataclass(frozen=True)
class Accounting:
    complete: bool
    success_guard_met: bool
    expected: int
    results: int
    successful: int
    published: int
    acknowledged: int
    duplicates: int
    malformed: int
    missing: tuple[str, ...]
    unexpected: tuple[str, ...]
    missing_results: tuple[str, ...]
    unpublished: tuple[str, ...]
    stranded: tuple[str, ...]
    records: tuple[Plan, ...]
    attempt_counts: tuple[tuple[int, int], ...]


def _account_batch(
    expected: Sequence[str], minimum_success: int, read: Callable[[], tuple[Plan, ...]]
) -> Accounting:
    """Compute the single-page report from one bounded backend read."""
    if isinstance(expected, str | bytes) or len(expected) > 100:
        raise ValueError("bounded expected identity sequence required")
    _bounded(minimum_success, 0, 100)
    keys = [k for k in expected if isinstance(k, str) and _KEY.fullmatch(k)]
    distinct = set(keys)
    records = read()
    if len(records) > 100:
        raise ValueError("batch exceeds single-page accounting limit; use reconcile_page")
    actual = {p.operation for p in records}
    matching = [p for p in records if p.operation in distinct]
    terminal = [
        p for p in matching if p.outcome and p.state in (State.DONE.value, State.FAILED.value)
    ]
    success = sum(p.outcome.category == "success" for p in terminal if p.outcome)
    published = sum(p.published for p in terminal)
    duplicates, malformed = len(keys) - len(distinct), len(expected) - len(keys)
    complete = (
        not duplicates and not malformed and distinct == actual and published == len(distinct)
    )
    return Accounting(
        complete,
        success >= minimum_success,
        len(distinct),
        len(terminal),
        success,
        published,
        sum(p.acknowledged for p in terminal),
        duplicates,
        malformed,
        tuple(sorted(distinct - actual)),
        tuple(sorted(actual - distinct)),
        tuple(sorted(distinct - {p.operation for p in terminal})),
        tuple(p.operation for p in terminal if not p.published),
        tuple(p.operation for p in matching if p.reason == "expired_lease"),
        records,
        tuple(sorted(Counter(p.attempts for p in matching).items())),
    )


def _plan_from_row(queue: str, operation: str, row, policy: RetryPolicy, now: int) -> Plan:
    """Apply the common eligibility and publication policy to a fenced ledger read."""
    outcome = (
        Outcome(row["category"], row["stage"], row["effect"], row["digest"])
        if row["category"]
        else None
    )
    state = row["state"]
    published = row["delivery"] is not None
    if state == State.PENDING:
        action, reason = "queued", "await_claim"
    elif state == State.IN_PROGRESS:
        action, reason = (
            ("active", "current_lease")
            if row["claim_deadline_ms"] > now
            else ("reconcile_effect", "expired_lease")
        )
        if (
            action == "reconcile_effect"
            and now < row["claim_deadline_ms"] + policy.abandonment_grace_seconds * 1000
        ):
            action, reason = "wait", "abandonment_grace"
    elif outcome is None:
        action, reason = "review", "missing_result"
    elif outcome.effect == "unknown":
        action, reason = "reconcile_effect", "unknown_effect"
    elif outcome.category in ("application", "infrastructure") and outcome.effect in (
        "failed",
        "not_attempted",
    ):
        if (
            row["claim_epoch"] >= policy.max_attempts
            or now - row["created_ms"] > 1000 * policy.max_age_seconds
        ):
            action, reason = "review", "retry_budget"
        elif outcome.stage not in policy.stages:
            action, reason = "review", "retry_stage"
        elif now < row["at_ms"] + 1000 * policy.delay_seconds:
            action, reason = "wait", "retry_not_before"
        else:
            action, reason = "retry", "verified_failure"
    elif outcome.category != "success":
        action, reason = "review", outcome.category
    elif not published:
        action, reason = "publish", "missing_projection"
    elif row["ack"] is None:
        action, reason = "deliver", "delivery_failed" if row["failures"] else "await_ack"
    else:
        action, reason = "none", "acknowledged"
    return Plan(
        1,
        queue,
        operation,
        row["item"],
        row["claim_epoch"],
        row["attempts"],
        row["schema_id"],
        row["input_digest"],
        row["provenance"],
        state,
        row["claim_deadline_ms"],
        outcome,
        published,
        row["ack"] is not None,
        row["failures"] or 0,
        row["superseded"],
        action,
        reason,
    )


class RecoveryBackend(Protocol):
    """Portable business recovery operations for a single enrolled queue."""

    def submit(
        self,
        operation: str,
        payload: JSONType,
        *,
        schema_id: str = "v1",
        validate: Callable[[JSONType], bool] | None = None,
        provenance: str | None = None,
    ) -> str: ...

    def claim(self, operation: str, owner: str, *, lease_seconds: int) -> WorkItemClaim: ...

    def read_input(self, claim: WorkItemClaim) -> JSONType: ...

    def renew(self, claim: WorkItemClaim, *, lease_seconds: int) -> None: ...

    def finish(self, claim: WorkItemClaim, outcome: Outcome) -> None: ...

    def history(self, operation: str) -> tuple[AttemptResult, ...]: ...

    def plan(self, operation: str) -> Plan: ...

    def retry(self, plan: Plan) -> bool: ...

    def resolve(self, plan: Plan, probe: Callable[[Plan], Evidence]) -> None: ...

    def cancel(self, plan: Plan) -> None: ...

    def publish(self, plan: Plan) -> str: ...

    def repair_publications(self, plans: Sequence[Plan]) -> tuple[RepairReceipt, ...]: ...

    def pending_deliveries(self, *, after: str = "", limit: int = 100) -> list[str]: ...

    def delivery(self, delivery: str) -> Delivery: ...

    def delivery_failed(self, delivery: str) -> None: ...

    def ack(self, delivery: str, receipt: str) -> None: ...

    def page(self, *, after: str = "", limit: int = 100) -> tuple[Plan, ...]: ...

    def reconcile(self, expected: Sequence[str], *, minimum_success: int = 0) -> Accounting: ...


class RecoveryQueue:
    """Trusted local SDK over one explicitly enrolled SQLite queue.

    Operation IDs, stage names and schema IDs must be non-sensitive labels.
    A worker may perform effects only after claim() returns and while it owns
    that attempt. Downstream deduplication uses the immutable delivery ID.
    """

    def __init__(self, adapter: object, *, policy: RetryPolicy | None = None):
        if not isinstance(adapter, SQLiteAdapter):
            raise NotImplementedError("business recovery requires the standalone SQLite adapter")
        self.adapter = adapter
        self.queue = _key(adapter._queue_name)
        self.policy = RetryPolicy() if policy is None else policy
        with self._transaction(write=True) as conn:
            version = conn.execute("SELECT max(version) FROM schema_version").fetchone()[0]
            if version == 6:
                for statement in _SCHEMA:
                    conn.execute(statement)
                conn.execute("INSERT INTO schema_version(version) VALUES (7)")
            elif version != 7:
                raise ValueError("unsupported recovery schema")
            if not conn.execute(
                "SELECT 1 FROM recovery_scope_v1 WHERE queue=?", (self.queue,)
            ).fetchone():
                if conn.execute(
                    "SELECT 1 FROM work_items WHERE queue_name=? LIMIT 1", (self.queue,)
                ).fetchone():
                    raise ValueError(
                        "enroll an empty queue; existing items require explicit import"
                    )
                conn.execute("INSERT INTO recovery_scope_v1 VALUES (?)", (self.queue,))

    @contextmanager
    def _transaction(self, *, write: bool = False) -> Iterator[sqlite3.Connection]:
        conn = self.adapter._get_conn()
        try:
            with conn:
                conn.execute("BEGIN IMMEDIATE" if write else "BEGIN")
                yield conn
        finally:
            conn.close()

    def submit(
        self,
        operation: str,
        payload: JSONType,
        *,
        schema_id: str = "v1",
        validate: Callable[[JSONType], bool] | None = None,
        provenance: str | None = None,
    ) -> str:
        """Bind an immutable input to the caller's key; identical resubmission reuses it."""
        _key(operation)
        _key(schema_id)
        if provenance is not None:
            _digest(provenance)
        encoded = json.dumps(payload, allow_nan=False)
        if len(encoded.encode()) > 256 * 1024:
            raise ValueError("input exceeds 256 KiB")
        decoded = json.loads(encoded)
        if decoded != payload:
            raise ValueError("payload must round-trip as JSON without changing identity")
        if validate is not None and validate(json.loads(encoded)) is not True:
            raise ValueError("input rejected by schema validator")
        identity = (schema_id, payload_fingerprint(decoded), provenance)
        with self._transaction(write=True) as conn:
            row = conn.execute(
                "SELECT item,schema_id,input_digest,provenance FROM recovery_operation_v1 "
                "WHERE queue=? AND operation=?",
                (self.queue, operation),
            ).fetchone()
            if row:
                if tuple(row)[1:] != identity:
                    raise ValueError("operation already bound to a different input")
                return row["item"]
            item = str(uuid4())
            now = self.adapter._now()
            conn.execute(
                "INSERT INTO work_items(id,queue_name,state,payload,created_at,updated_at) "
                "VALUES (?,?,'PENDING',?,?,?)",
                (item, self.queue, encoded, now, now),
            )
            conn.execute(
                "INSERT INTO recovery_operation_v1 VALUES (?,?,?,?,?,?,?)",
                (self.queue, operation, item, *identity, self.adapter._clock_ms(conn)),
            )
            return item

    def claim(self, operation: str, owner: str, *, lease_seconds: int) -> WorkItemClaim:
        """Only a queued attempt can start. Expiry requires a separately reviewed probe."""
        validate_owner(owner)
        validate_lease(lease_seconds)
        with self._transaction(write=True) as conn:
            row = conn.execute(
                "SELECT w.id,w.claim_epoch FROM recovery_operation_v1 o "
                "JOIN work_items w ON w.id=o.item AND w.queue_name=o.queue "
                "WHERE o.queue=? AND o.operation=? AND w.state='PENDING'",
                (self.queue, _key(operation)),
            ).fetchone()
            if row is None:
                raise ClaimRejected("operation is not queued")
            claim = self.adapter._claim_row(conn, row, owner, lease_seconds)
            conn.execute(
                "INSERT INTO recovery_claim_v1 VALUES (?,?,?)", (claim.item_id, claim.epoch, owner)
            )
            return claim

    def read_input(self, claim: WorkItemClaim) -> JSONType:
        """Read the immutable business input under a current claim."""
        with self._transaction() as conn:
            self.adapter._require_claim(conn, claim)
            row = conn.execute(
                "SELECT payload FROM work_items WHERE id=?", (claim.item_id,)
            ).fetchone()
            return json.loads(row["payload"])

    def renew(self, claim: WorkItemClaim, *, lease_seconds: int) -> None:
        self.adapter.renew_fenced(claim, lease_seconds=lease_seconds)

    def _finish(
        self,
        conn,
        item: str,
        sequence: int,
        outcome: Outcome,
        *,
        resolved: bool,
        claim: WorkItemClaim | None = None,
    ) -> None:
        if not isinstance(outcome, Outcome):
            raise ValueError("typed outcome required")
        conn.execute(
            "INSERT INTO recovery_result_v1 VALUES (?,?,?,?,?,?,?,?)",
            (
                item,
                sequence,
                int(resolved),
                outcome.category,
                outcome.stage,
                outcome.effect,
                outcome.receipt,
                self.adapter._clock_ms(conn),
            ),
        )
        state = State.DONE if outcome.category == "success" else State.FAILED
        now = self.adapter._now()
        predicate = ""
        fence: tuple[int, str] | tuple[()] = ()
        if claim is not None:
            predicate = (
                " AND state='IN_PROGRESS' AND claim_epoch=? AND claim_owner=? AND "
                "claim_deadline_ms>CAST((julianday('now')-2440587.5)*86400000 AS INTEGER)"
            )
            fence = (claim.epoch, claim.owner_id)
        changed = conn.execute(
            "UPDATE work_items SET state=?,error_code=?,released_at=?,updated_at=?,"
            "claim_owner=NULL,claim_deadline_ms=NULL WHERE id=?" + predicate,
            (state.value, outcome.category, now, now, item, *fence),
        )
        if changed.rowcount != 1:
            raise ClaimRejected("claim changed or expired during completion")

    def finish(self, claim: WorkItemClaim, outcome: Outcome) -> None:
        with self._transaction(write=True) as conn:
            self.adapter._require_claim(conn, claim)
            self._finish(conn, claim.item_id, claim.epoch, outcome, resolved=False, claim=claim)

    def history(self, operation: str) -> tuple[AttemptResult, ...]:
        with self._transaction() as conn:
            rows = conn.execute(
                "SELECT r.*,c.owner FROM recovery_result_v1 r LEFT JOIN recovery_claim_v1 c "
                "ON c.item=r.item AND c.epoch=r.epoch JOIN recovery_operation_v1 o "
                "ON o.item=r.item WHERE o.queue=? AND o.operation=? ORDER BY r.epoch,r.resolved",
                (self.queue, _key(operation)),
            )
            return tuple(
                AttemptResult(r["epoch"], bool(r["resolved"]), self._outcome(r), r["owner"])
                for r in rows
            )

    @staticmethod
    def _outcome(row) -> Outcome:
        return Outcome(row["category"], row["stage"], row["effect"], row["digest"])

    def _plan(self, conn, operation: str, now: int | None = None) -> Plan:
        row = conn.execute(
            """SELECT o.item,o.created_ms,o.schema_id,o.input_digest,o.provenance,
            (SELECT count(*) FROM recovery_claim_v1 c WHERE c.item=o.item) AS attempts,
            (SELECT count(*) FROM recovery_outbox_v1 prev WHERE prev.item=o.item AND
             (prev.epoch<w.claim_epoch OR (prev.epoch=w.claim_epoch AND w.state='PENDING'))) AS superseded,
            w.state,w.claim_epoch,w.claim_deadline_ms,
            r.category,r.stage,r.effect,r.digest,r.at_ms,d.delivery,d.ack,d.failures
            FROM recovery_operation_v1 o JOIN work_items w ON w.id=o.item AND w.queue_name=o.queue
            LEFT JOIN recovery_result_v1 r ON r.item=o.item AND r.epoch=w.claim_epoch AND w.state!='PENDING'
            LEFT JOIN recovery_outbox_v1 d ON d.item=o.item AND d.epoch=w.claim_epoch AND w.state!='PENDING'
            WHERE o.queue=? AND o.operation=? ORDER BY r.resolved DESC LIMIT 1""",
            (self.queue, _key(operation)),
        ).fetchone()
        if row is None:
            raise KeyError("operation missing")
        if now is None:
            now = self.adapter._clock_ms(conn)
        return _plan_from_row(self.queue, operation, row, self.policy, now)

    def plan(self, operation: str) -> Plan:
        with self._transaction() as conn:
            return self._plan(conn, operation)

    def _check(self, conn, plan: Plan) -> None:
        if self._plan(conn, plan.operation) != plan:
            raise ClaimRejected("review snapshot changed")

    def retry(self, plan: Plan) -> bool:
        """A single transaction requeues the original item and records its replay intent."""
        if plan.version != 1 or plan.queue != self.queue or plan.action != "retry":
            raise ClaimRejected("reviewed eligible retry required")
        with self._transaction(write=True) as conn:
            existing = conn.execute(
                "SELECT 1 FROM recovery_retry_v1 t JOIN recovery_operation_v1 o "
                "ON o.item=t.item WHERE o.queue=? AND o.operation=? AND t.item=? AND t.epoch=?",
                (self.queue, plan.operation, plan.item, plan.sequence),
            ).fetchone()
            if existing:
                return False
            self._check(conn, plan)
            conn.execute("INSERT INTO recovery_retry_v1 VALUES (?,?)", (plan.item, plan.sequence))
            conn.execute(
                "UPDATE work_items SET state='PENDING',reserved_at=NULL,released_at=NULL,updated_at=? "
                "WHERE id=?",
                (self.adapter._now(), plan.item),
            )
            return True

    def resolve(self, plan: Plan, probe: Callable[[Plan], Evidence]) -> None:
        """Verify final inactivity and effect evidence outside the write transaction."""
        if plan.action != "reconcile_effect" or self.plan(plan.operation) != plan:
            raise ClaimRejected("current ambiguous or abandoned attempt required")
        evidence = probe(plan)
        if (
            not isinstance(evidence, Evidence)
            or evidence.inactive is not True
            or not isinstance(evidence.outcome, Outcome)
            or evidence.outcome.effect == "unknown"
        ):
            raise ClaimRejected("final inactivity and conclusive effect evidence required")
        with self._transaction(write=True) as conn:
            self._check(conn, plan)
            self._finish(conn, plan.item, plan.sequence, evidence.outcome, resolved=True)

    def cancel(self, plan: Plan) -> None:
        """Cancel queued work, retaining all preceding results and input evidence."""
        with self._transaction(write=True) as conn:
            self._check(conn, plan)
            if plan.action != "queued":
                raise ClaimRejected("only queued work may be cancelled")
            receipt = payload_fingerprint([plan.item, plan.sequence, "cancel"])
            # A released retry still has its predecessor's fence until the next claim.
            sequence = plan.sequence + 1
            conn.execute("UPDATE work_items SET claim_epoch=? WHERE id=?", (sequence, plan.item))
            self._finish(
                conn,
                plan.item,
                sequence,
                Outcome("cancelled", "queue", "not_attempted", receipt),
                resolved=False,
            )

    def publish(self, plan: Plan) -> str:
        """Publish only the current terminal result. Re-publication preserves delivery state."""
        with self._transaction(write=True) as conn:
            current = self._plan(conn, plan.operation)
            if current != plan and not (
                current.published
                and current.version == plan.version
                and current.queue == plan.queue
                and current.item == plan.item
                and current.sequence == plan.sequence
                and current.outcome == plan.outcome
                and current.state == plan.state
            ):
                raise ClaimRejected("review snapshot changed")
            if (
                plan.state not in (State.DONE.value, State.FAILED.value)
                or not plan.outcome
                or plan.outcome.effect == "unknown"
            ):
                raise ClaimRejected("unambiguous terminal result required")
            conn.execute(
                "INSERT INTO recovery_outbox_v1(queue,item,epoch,delivery) VALUES (?,?,?,?) "
                "ON CONFLICT(item,epoch) DO NOTHING",
                (self.queue, plan.item, plan.sequence, str(uuid4())),
            )
            return conn.execute(
                "SELECT delivery FROM recovery_outbox_v1 WHERE item=? AND epoch=?",
                (plan.item, plan.sequence),
            ).fetchone()[0]

    def repair_publications(self, plans: Sequence[Plan]) -> tuple[RepairReceipt, ...]:
        """Apply an operator-reviewed bounded batch with one commit and recheck per row."""
        _bounded(len(plans), 0, 100)
        receipts = []
        for plan in plans:
            try:
                current = self.plan(plan.operation)
                if current != plan:
                    receipt = RepairReceipt(plan.operation, "changed")
                elif (
                    not plan.outcome
                    or plan.outcome.effect == "unknown"
                    or plan.state not in (State.DONE, State.FAILED)
                ):
                    receipt = RepairReceipt(plan.operation, "ineligible")
                else:
                    delivery = self.publish(plan)
                    checked = self.delivery(delivery)
                    if checked.current and checked.outcome == plan.outcome:
                        receipt = RepairReceipt(
                            plan.operation, "unchanged" if plan.published else "published", delivery
                        )
                    else:
                        receipt = RepairReceipt(plan.operation, "changed", delivery)
            except (KeyError, ClaimRejected):
                receipt = RepairReceipt(plan.operation, "changed")
            except sqlite3.DatabaseError:
                receipt = RepairReceipt(plan.operation, "storage_error")
            receipts.append(receipt)
        return tuple(receipts)

    def pending_deliveries(self, *, after: str = "", limit: int = 100) -> list[str]:
        with self._transaction() as conn:
            return [
                r[0]
                for r in conn.execute(
                    "SELECT delivery FROM recovery_outbox_v1 WHERE queue=? AND ack IS NULL "
                    "AND delivery>? ORDER BY delivery LIMIT ?",
                    (self.queue, after, _bounded(limit, 1, 100)),
                )
            ]

    def delivery(self, delivery: str) -> Delivery:
        """Retrieve the exact historical projection for downstream conditional upsert."""
        with self._transaction() as conn:
            row = self._delivery(conn, delivery)
            return Delivery(
                delivery,
                row["operation"],
                row["epoch"],
                self._outcome(row),
                row["ack"],
                row["failures"],
                bool(row["is_current"]),
            )

    def _delivery(self, conn, delivery: str):
        row = conn.execute(
            "SELECT o.operation,d.*,r.category,r.stage,r.effect,r.digest,"
            "(w.claim_epoch=d.epoch AND w.state IN ('COMPLETED','FAILED')) AS is_current "
            "FROM recovery_outbox_v1 d JOIN recovery_operation_v1 o ON o.item=d.item "
            "JOIN work_items w ON w.id=o.item JOIN recovery_result_v1 r ON r.item=d.item AND r.epoch=d.epoch "
            "WHERE o.queue=? AND d.delivery=? ORDER BY r.resolved DESC LIMIT 1",
            (self.queue, delivery),
        ).fetchone()
        if row is None:
            raise KeyError("delivery missing")
        return row

    def delivery_failed(self, delivery: str) -> None:
        with self._transaction(write=True) as conn:
            self._delivery(conn, delivery)
            conn.execute(
                "UPDATE recovery_outbox_v1 SET failures=failures+1 WHERE delivery=? AND ack IS NULL",
                (delivery,),
            )

    def ack(self, delivery: str, receipt: str) -> None:
        _digest(receipt)
        with self._transaction(write=True) as conn:
            row = self._delivery(conn, delivery)
            if row["ack"] not in (None, receipt):
                raise ClaimRejected("conflicting downstream receipt")
            conn.execute(
                "UPDATE recovery_outbox_v1 SET ack=? WHERE delivery=? AND ack IS NULL",
                (receipt, delivery),
            )

    def page(self, *, after: str = "", limit: int = 100) -> tuple[Plan, ...]:
        with self._transaction() as conn:
            return self._page(conn, after, _bounded(limit, 1, 100))

    def _page(self, conn, after: str, limit: int, now: int | None = None) -> tuple[Plan, ...]:
        return tuple(
            self._plan(conn, row[0], now)
            for row in conn.execute(
                "SELECT operation FROM recovery_operation_v1 WHERE queue=? AND operation>? ORDER BY operation LIMIT ?",
                (self.queue, after, limit),
            )
        )

    @contextmanager
    def accounting_snapshot(self):
        """Yield a keyset reader on one SQLite read transaction for an unbounded batch."""
        with self._transaction() as conn:
            # Establish the read cut before yielding to the caller.
            conn.execute(
                "SELECT queue FROM recovery_scope_v1 WHERE queue=?", (self.queue,)
            ).fetchone()

            now = self.adapter._clock_ms(conn)

            def read(*, after: str, limit: int) -> tuple[Plan, ...]:
                return self._page(conn, after, _bounded(limit, 1, 100), now)

            yield read

    def reconcile(self, expected: Sequence[str], *, minimum_success: int = 0) -> Accounting:
        """Compare a bounded batch in one read snapshot; refuse a truncated total."""
        with self._transaction() as conn:
            return _account_batch(expected, minimum_success, lambda: self._page(conn, "", 101))


def open_recovery_queue(adapter: object, *, policy: RetryPolicy | None = None) -> RecoveryBackend:
    """Explicitly enroll a supported adapter. Legacy-only adapters fail closed."""
    if isinstance(adapter, SQLiteAdapter):
        return RecoveryQueue(adapter, policy=policy)
    from ._adapters._docdb import DocumentDBAdapter
    from ._adapters._postgres_fenced import PostgreSQLFencedQueue
    from ._adapters._redis import RedisAdapter

    if isinstance(adapter, DocumentDBAdapter):
        from ._mongo_recovery import MongoRecoveryQueue

        return MongoRecoveryQueue(adapter, policy=policy)
    if isinstance(adapter, RedisAdapter):
        from ._redis_recovery import RedisRecoveryQueue

        return RedisRecoveryQueue(adapter, policy=policy)

    if isinstance(adapter, PostgreSQLFencedQueue):
        from ._postgres_recovery import PostgreSQLRecoveryQueue

        return PostgreSQLRecoveryQueue(adapter, policy=policy)
    raise NotImplementedError("adapter does not provide transactional business recovery")
