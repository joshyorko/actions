"""Queue-scoped business recovery over the canonical PostgreSQL fenced rows."""

import json
from collections import Counter
from collections.abc import Callable, Sequence
from contextlib import contextmanager
from typing import Any
from uuid import uuid4

from ._adapters._postgres_fenced import _CLOCK_MS, PostgreSQLFencedQueue
from ._fencing import (
    ClaimRejected,
    QueueStorageError,
    WorkItemClaim,
    payload_fingerprint,
    validate_lease,
    validate_owner,
)
from ._types import JSONType, State
from .recovery import (
    _KEY,
    Accounting,
    AttemptResult,
    Delivery,
    Evidence,
    Outcome,
    Plan,
    RepairReceipt,
    RetryPolicy,
    _bounded,
    _digest,
    _key,
    _plan_from_row,
)

_FORMAT = "actions.work-items.recovery-postgresql/v1"
_COLUMN_TYPES = {
    "recovery_schema_v1": {
        "singleton": ("integer", "NO"),
        "version": ("integer", "NO"),
        "format": ("text", "NO"),
    },
    "recovery_scope_v1": {"queue": ("text", "NO")},
    "recovery_operation_v1": {
        "queue": ("text", "NO"),
        "operation": ("text", "NO"),
        "item": ("text", "NO"),
        "schema_id": ("text", "NO"),
        "input_digest": ("text", "NO"),
        "provenance": ("text", "YES"),
        "created_ms": ("bigint", "NO"),
    },
    "recovery_claim_v1": {
        "item": ("text", "NO"),
        "epoch": ("bigint", "NO"),
        "owner": ("text", "NO"),
    },
    "recovery_result_v1": {
        "item": ("text", "NO"),
        "epoch": ("bigint", "NO"),
        "resolved": ("boolean", "NO"),
        "category": ("text", "NO"),
        "stage": ("text", "NO"),
        "effect": ("text", "NO"),
        "digest": ("text", "NO"),
        "at_ms": ("bigint", "NO"),
    },
    "recovery_outbox_v1": {
        "queue": ("text", "NO"),
        "item": ("text", "NO"),
        "epoch": ("bigint", "NO"),
        "delivery": ("text", "NO"),
        "ack": ("text", "YES"),
        "failures": ("integer", "NO"),
    },
    "recovery_retry_v1": {"item": ("text", "NO"), "epoch": ("bigint", "NO")},
}


class PostgreSQLRecoveryQueue:
    """Recovery API for one explicitly enrolled queue in a fenced PostgreSQL schema."""

    def __init__(self, adapter: PostgreSQLFencedQueue, *, policy: RetryPolicy | None = None):
        if not isinstance(adapter, PostgreSQLFencedQueue):
            raise NotImplementedError("business recovery requires PostgreSQLFencedQueue")
        self.adapter = adapter
        self.queue = _key(adapter._queue_name)
        self.policy = RetryPolicy() if policy is None else policy
        self._prefix = f'"{adapter._schema}".'
        with adapter._transaction(check_schema=False) as conn:
            conn.execute(
                "SELECT pg_advisory_xact_lock(hashtextextended(%s,0))",
                ("recovery-migration:" + adapter._schema,),
            )
            conn.execute(f"SELECT singleton FROM {adapter._metadata} WHERE singleton=1 FOR UPDATE")
            adapter._check_schema(conn)
            self._lock_scope(conn)
            exists = conn.execute(
                "SELECT to_regclass(%s) AS relation",
                (f'"{adapter._schema}".recovery_schema_v1',),
            ).fetchone()["relation"]
            if exists is None:
                tables = conn.execute(
                    "SELECT tablename FROM pg_tables WHERE schemaname=%s AND tablename LIKE %s",
                    (adapter._schema, "recovery_%_v1"),
                ).fetchall()
                if tables:
                    raise ValueError("unsupported partial PostgreSQL recovery migration")
                conn.execute(
                    f"UPDATE {adapter._metadata} SET version=2,format=%s WHERE singleton=1",
                    ("actions.work-items.fenced-postgresql/recovery-v1",),
                )
                for statement in self._schema_statements():
                    conn.execute(statement)
                conn.execute(
                    f"INSERT INTO {self._prefix}recovery_schema_v1 VALUES (1,1,%s)", (_FORMAT,)
                )
            else:
                marker = conn.execute(
                    f"SELECT version,format FROM {self._prefix}recovery_schema_v1 WHERE singleton=1 FOR UPDATE"
                ).fetchone()
                if marker is None or marker["version"] != 1 or marker["format"] != _FORMAT:
                    raise ValueError("unsupported PostgreSQL recovery schema")
            self._validate_schema(conn)
            enrolled = conn.execute(
                f"SELECT 1 FROM {self._prefix}recovery_scope_v1 WHERE queue=%s", (self.queue,)
            ).fetchone()
            if not enrolled:
                item = conn.execute(
                    f"SELECT 1 FROM {adapter._table} WHERE queue_name=%s LIMIT 1", (self.queue,)
                ).fetchone()
                if item:
                    raise ValueError(
                        "enroll an empty queue; existing items require explicit import"
                    )
                conn.execute(
                    f"INSERT INTO {self._prefix}recovery_scope_v1(queue) VALUES (%s)", (self.queue,)
                )

    def _lock_scope(self, conn: Any) -> None:
        conn.execute(
            "SELECT pg_advisory_xact_lock(hashtextextended(%s,0))",
            (f"actions.work-items.recovery:{self.adapter._schema}:{self.queue}",),
        )

    def _validate_schema(self, conn: Any) -> None:
        rows = conn.execute(
            "SELECT table_name,column_name,data_type,is_nullable FROM information_schema.columns WHERE table_schema=%s AND table_name=ANY(%s::text[])",
            (self.adapter._schema, list(_COLUMN_TYPES)),
        ).fetchall()
        observed: dict[str, dict[str, tuple[str, str]]] = {name: {} for name in _COLUMN_TYPES}
        for row in rows:
            observed[row["table_name"]][row["column_name"]] = (row["data_type"], row["is_nullable"])
        if observed != _COLUMN_TYPES:
            raise ValueError("unsupported PostgreSQL recovery column layout")

    def _schema_statements(self) -> tuple[str, ...]:
        p = self._prefix
        return (
            f"CREATE TABLE {p}recovery_schema_v1(singleton INTEGER PRIMARY KEY CHECK(singleton=1),version INTEGER NOT NULL,format TEXT NOT NULL)",
            f"CREATE TABLE {p}recovery_scope_v1(queue TEXT PRIMARY KEY NOT NULL)",
            f'CREATE TABLE {p}recovery_operation_v1(queue TEXT NOT NULL,operation TEXT COLLATE "C" NOT NULL,item TEXT UNIQUE NOT NULL REFERENCES {p}work_items(id),schema_id TEXT NOT NULL,input_digest TEXT NOT NULL,provenance TEXT,created_ms BIGINT NOT NULL,PRIMARY KEY(queue,operation))',
            f"CREATE TABLE {p}recovery_claim_v1(item TEXT NOT NULL REFERENCES {p}work_items(id),epoch BIGINT NOT NULL,owner TEXT NOT NULL,PRIMARY KEY(item,epoch))",
            f"CREATE TABLE {p}recovery_result_v1(item TEXT NOT NULL REFERENCES {p}work_items(id),epoch BIGINT NOT NULL,resolved BOOLEAN NOT NULL,category TEXT NOT NULL,stage TEXT NOT NULL,effect TEXT NOT NULL,digest TEXT NOT NULL,at_ms BIGINT NOT NULL,PRIMARY KEY(item,epoch,resolved))",
            f"CREATE TABLE {p}recovery_outbox_v1(queue TEXT NOT NULL,item TEXT NOT NULL REFERENCES {p}work_items(id),epoch BIGINT NOT NULL,delivery TEXT UNIQUE NOT NULL,ack TEXT,failures INTEGER NOT NULL DEFAULT 0,PRIMARY KEY(item,epoch))",
            f"CREATE INDEX recovery_pending_v1 ON {p}recovery_outbox_v1(queue,delivery) WHERE ack IS NULL",
            f"CREATE TABLE {p}recovery_retry_v1(item TEXT NOT NULL REFERENCES {p}work_items(id),epoch BIGINT NOT NULL,PRIMARY KEY(item,epoch))",
        )

    def submit(
        self,
        operation: str,
        payload: JSONType,
        *,
        schema_id: str = "v1",
        validate: Callable[[JSONType], bool] | None = None,
        provenance: str | None = None,
    ) -> str:
        _key(operation)
        _key(schema_id)
        if provenance is not None:
            _digest(provenance)
        encoded = json.dumps(payload, allow_nan=False)
        if len(encoded.encode()) > 256 * 1024 or json.loads(encoded) != payload:
            raise ValueError("input must round-trip as bounded JSON")
        if validate is not None and validate(json.loads(encoded)) is not True:
            raise ValueError("input rejected by schema validator")
        identity = (schema_id, payload_fingerprint(payload), provenance)
        p = self._prefix
        with self.adapter._transaction() as conn:
            self._lock_scope(conn)
            row = conn.execute(
                f"SELECT item,schema_id,input_digest,provenance FROM {p}recovery_operation_v1 WHERE queue=%s AND operation=%s FOR UPDATE",
                (self.queue, operation),
            ).fetchone()
            if row:
                if (row["schema_id"], row["input_digest"], row["provenance"]) != identity:
                    raise ValueError("operation already bound to a different input")
                return row["item"]
            item = str(uuid4())
            conn.execute(
                f"INSERT INTO {self.adapter._table}(id,queue_name,state,payload) VALUES (%s,%s,%s,%s::jsonb)",
                (item, self.queue, State.PENDING.value, encoded),
            )
            conn.execute(
                f"INSERT INTO {p}recovery_operation_v1 VALUES (%s,%s,%s,%s,%s,%s,{_CLOCK_MS})",
                (self.queue, operation, item, *identity),
            )
            return item

    def claim(self, operation: str, owner: str, *, lease_seconds: int) -> WorkItemClaim:
        validate_owner(owner)
        validate_lease(lease_seconds)
        p = self._prefix
        with self.adapter._transaction() as conn:
            self._lock_scope(conn)
            row = conn.execute(
                f"SELECT w.id,w.claim_epoch FROM {p}recovery_operation_v1 o JOIN {self.adapter._table} w ON w.id=o.item AND w.queue_name=o.queue WHERE o.queue=%s AND o.operation=%s AND w.state=%s FOR UPDATE OF w",
                (self.queue, _key(operation), State.PENDING.value),
            ).fetchone()
            if row is None:
                raise ClaimRejected("operation is not queued")
            changed = conn.execute(
                f"UPDATE {self.adapter._table} SET state=%s,claim_owner=%s,claim_epoch=claim_epoch+1,claim_deadline_ms={_CLOCK_MS}+%s,reserved_at=clock_timestamp(),updated_at=clock_timestamp() WHERE id=%s AND state=%s RETURNING claim_epoch",
                (
                    State.IN_PROGRESS.value,
                    owner,
                    lease_seconds * 1000,
                    row["id"],
                    State.PENDING.value,
                ),
            ).fetchone()
            if changed is None:
                raise ClaimRejected("operation changed during claim")
            claim = WorkItemClaim(row["id"], owner, changed["claim_epoch"])
            conn.execute(
                f"INSERT INTO {p}recovery_claim_v1 VALUES (%s,%s,%s)",
                (claim.item_id, claim.epoch, owner),
            )
            return claim

    def read_input(self, claim: WorkItemClaim) -> JSONType:
        with self.adapter._transaction() as conn:
            self.adapter._require_claim(conn, claim)
            row = conn.execute(
                f"SELECT payload FROM {self.adapter._table} WHERE id=%s", (claim.item_id,)
            ).fetchone()
            return row["payload"]

    def renew(self, claim: WorkItemClaim, *, lease_seconds: int) -> None:
        validate_lease(lease_seconds)
        with self.adapter._transaction() as conn:
            self._lock_scope(conn)
            self.adapter._require_claim(conn, claim)
            changed = conn.execute(
                f"UPDATE {self.adapter._table} SET claim_deadline_ms={_CLOCK_MS}+%s WHERE id=%s AND claim_deadline_ms>{_CLOCK_MS}",
                (lease_seconds * 1000, claim.item_id),
            )
            if changed.rowcount != 1:
                raise ClaimRejected("claim changed or expired during renewal")

    @staticmethod
    def _outcome(row: Any) -> Outcome:
        return Outcome(row["category"], row["stage"], row["effect"], row["digest"])

    def _finish(
        self,
        conn: Any,
        item: str,
        sequence: int,
        outcome: Outcome,
        *,
        resolved: bool,
        claim: WorkItemClaim | None = None,
    ) -> None:
        if not isinstance(outcome, Outcome):
            raise ValueError("typed outcome required")
        p = self._prefix
        conn.execute(
            f"INSERT INTO {p}recovery_result_v1 VALUES (%s,%s,%s,%s,%s,%s,%s,{_CLOCK_MS})",
            (
                item,
                sequence,
                resolved,
                outcome.category,
                outcome.stage,
                outcome.effect,
                outcome.receipt,
            ),
        )
        state = State.DONE if outcome.category == "success" else State.FAILED
        predicate = (
            " AND state=%s AND claim_epoch=%s AND claim_owner=%s AND claim_deadline_ms>" + _CLOCK_MS
            if claim
            else ""
        )
        params = (
            (
                state.value,
                outcome.category,
                item,
                State.IN_PROGRESS.value,
                claim.epoch,
                claim.owner_id,
            )
            if claim
            else (state.value, outcome.category, item)
        )
        changed = conn.execute(
            f"UPDATE {self.adapter._table} SET state=%s,error_message=%s,released_at=clock_timestamp(),updated_at=clock_timestamp(),claim_owner=NULL,claim_deadline_ms=NULL WHERE id=%s{predicate}",
            params,
        )
        if changed.rowcount != 1:
            raise ClaimRejected("claim changed or expired during completion")

    def finish(self, claim: WorkItemClaim, outcome: Outcome) -> None:
        with self.adapter._transaction() as conn:
            self._lock_scope(conn)
            self.adapter._require_claim(conn, claim)
            self._finish(conn, claim.item_id, claim.epoch, outcome, resolved=False, claim=claim)

    def history(self, operation: str) -> tuple[AttemptResult, ...]:
        p = self._prefix
        with self.adapter._transaction() as conn:
            rows = conn.execute(
                f"SELECT r.*,c.owner FROM {p}recovery_result_v1 r LEFT JOIN {p}recovery_claim_v1 c ON c.item=r.item AND c.epoch=r.epoch JOIN {p}recovery_operation_v1 o ON o.item=r.item WHERE o.queue=%s AND o.operation=%s ORDER BY r.epoch,r.resolved",
                (self.queue, _key(operation)),
            ).fetchall()
            return tuple(
                AttemptResult(r["epoch"], r["resolved"], self._outcome(r), r["owner"]) for r in rows
            )

    def _plan(self, conn: Any, operation: str) -> Plan:
        p = self._prefix
        row = conn.execute(
            f"""SELECT o.item,o.created_ms,o.schema_id,o.input_digest,o.provenance,
            (SELECT count(*) FROM {p}recovery_claim_v1 c WHERE c.item=o.item) attempts,
            (SELECT count(*) FROM {p}recovery_outbox_v1 prev WHERE prev.item=o.item AND (prev.epoch<w.claim_epoch OR (prev.epoch=w.claim_epoch AND w.state=%s))) superseded,
            w.state,w.claim_epoch,w.claim_deadline_ms,r.category,r.stage,r.effect,r.digest,r.at_ms,d.delivery,d.ack,d.failures
            FROM {p}recovery_operation_v1 o JOIN {self.adapter._table} w ON w.id=o.item AND w.queue_name=o.queue
            LEFT JOIN {p}recovery_result_v1 r ON r.item=o.item AND r.epoch=w.claim_epoch AND w.state<>%s
            LEFT JOIN {p}recovery_outbox_v1 d ON d.item=o.item AND d.epoch=w.claim_epoch AND w.state<>%s
            WHERE o.queue=%s AND o.operation=%s ORDER BY r.resolved DESC LIMIT 1""",
            (
                State.PENDING.value,
                State.PENDING.value,
                State.PENDING.value,
                self.queue,
                _key(operation),
            ),
        ).fetchone()
        if row is None:
            raise KeyError("operation missing")
        now = conn.execute(f"SELECT {_CLOCK_MS} now_ms").fetchone()["now_ms"]
        return _plan_from_row(self.queue, operation, row, self.policy, now)

    def plan(self, operation: str) -> Plan:
        with self.adapter._transaction() as conn:
            return self._plan(conn, operation)

    def _check(self, conn: Any, plan: Plan) -> None:
        if self._plan(conn, plan.operation) != plan:
            raise ClaimRejected("review snapshot changed")

    def retry(self, plan: Plan) -> bool:
        if plan.version != 1 or plan.queue != self.queue or plan.action != "retry":
            raise ClaimRejected("reviewed eligible retry required")
        p = self._prefix
        with self.adapter._transaction() as conn:
            self._lock_scope(conn)
            existing = conn.execute(
                f"SELECT 1 FROM {p}recovery_retry_v1 WHERE item=%s AND epoch=%s",
                (plan.item, plan.sequence),
            ).fetchone()
            if existing:
                return False
            self._check(conn, plan)
            conn.execute(
                f"INSERT INTO {p}recovery_retry_v1 VALUES (%s,%s)", (plan.item, plan.sequence)
            )
            conn.execute(
                f"UPDATE {self.adapter._table} SET state=%s,reserved_at=NULL,released_at=NULL,updated_at=clock_timestamp() WHERE id=%s",
                (State.PENDING.value, plan.item),
            )
            return True

    def resolve(self, plan: Plan, probe: Callable[[Plan], Evidence]) -> None:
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
        with self.adapter._transaction() as conn:
            self._lock_scope(conn)
            self._check(conn, plan)
            self._finish(conn, plan.item, plan.sequence, evidence.outcome, resolved=True)

    def cancel(self, plan: Plan) -> None:
        with self.adapter._transaction() as conn:
            self._lock_scope(conn)
            self._check(conn, plan)
            if plan.action != "queued":
                raise ClaimRejected("only queued work may be cancelled")
            sequence = plan.sequence + 1
            conn.execute(
                f"UPDATE {self.adapter._table} SET claim_epoch=%s WHERE id=%s",
                (sequence, plan.item),
            )
            self._finish(
                conn,
                plan.item,
                sequence,
                Outcome(
                    "cancelled",
                    "queue",
                    "not_attempted",
                    payload_fingerprint([plan.item, plan.sequence, "cancel"]),
                ),
                resolved=False,
            )

    def publish(self, plan: Plan) -> str:
        p = self._prefix
        with self.adapter._transaction() as conn:
            self._lock_scope(conn)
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
                f"INSERT INTO {p}recovery_outbox_v1(queue,item,epoch,delivery) VALUES (%s,%s,%s,%s) ON CONFLICT(item,epoch) DO NOTHING",
                (self.queue, plan.item, plan.sequence, str(uuid4())),
            )
            return conn.execute(
                f"SELECT delivery FROM {p}recovery_outbox_v1 WHERE item=%s AND epoch=%s",
                (plan.item, plan.sequence),
            ).fetchone()["delivery"]

    def repair_publications(self, plans: Sequence[Plan]) -> tuple[RepairReceipt, ...]:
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
                    or plan.state not in (State.DONE.value, State.FAILED.value)
                ):
                    receipt = RepairReceipt(plan.operation, "ineligible")
                else:
                    delivery = self.publish(plan)
                    checked = self.delivery(delivery)
                    receipt = RepairReceipt(
                        plan.operation,
                        "unchanged"
                        if checked.current and plan.published
                        else "published"
                        if checked.current
                        else "changed",
                        delivery,
                    )
            except (KeyError, ClaimRejected):
                receipt = RepairReceipt(plan.operation, "changed")
            except QueueStorageError:
                receipt = RepairReceipt(plan.operation, "storage_error")
            receipts.append(receipt)
        return tuple(receipts)

    def pending_deliveries(self, *, after: str = "", limit: int = 100) -> list[str]:
        with self.adapter._transaction() as conn:
            return [
                r["delivery"]
                for r in conn.execute(
                    f"SELECT delivery FROM {self._prefix}recovery_outbox_v1 WHERE queue=%s AND ack IS NULL AND delivery>%s ORDER BY delivery LIMIT %s",
                    (self.queue, after, _bounded(limit, 1, 100)),
                ).fetchall()
            ]

    def _delivery(self, conn: Any, delivery: str):
        row = conn.execute(
            f"SELECT o.operation,d.*,r.category,r.stage,r.effect,r.digest,(w.claim_epoch=d.epoch AND w.state IN (%s,%s)) is_current FROM {self._prefix}recovery_outbox_v1 d JOIN {self._prefix}recovery_operation_v1 o ON o.item=d.item JOIN {self.adapter._table} w ON w.id=o.item JOIN {self._prefix}recovery_result_v1 r ON r.item=d.item AND r.epoch=d.epoch WHERE o.queue=%s AND d.delivery=%s ORDER BY r.resolved DESC LIMIT 1",
            (State.DONE.value, State.FAILED.value, self.queue, delivery),
        ).fetchone()
        if row is None:
            raise KeyError("delivery missing")
        return row

    def delivery(self, delivery: str) -> Delivery:
        with self.adapter._transaction() as conn:
            row = self._delivery(conn, delivery)
            return Delivery(
                delivery,
                row["operation"],
                row["epoch"],
                self._outcome(row),
                row["ack"],
                row["failures"],
                row["is_current"],
            )

    def delivery_failed(self, delivery: str) -> None:
        with self.adapter._transaction() as conn:
            self._lock_scope(conn)
            self._delivery(conn, delivery)
            conn.execute(
                f"UPDATE {self._prefix}recovery_outbox_v1 SET failures=failures+1 WHERE delivery=%s AND ack IS NULL",
                (delivery,),
            )

    def ack(self, delivery: str, receipt: str) -> None:
        _digest(receipt)
        with self.adapter._transaction() as conn:
            self._lock_scope(conn)
            row = self._delivery(conn, delivery)
            if row["ack"] not in (None, receipt):
                raise ClaimRejected("conflicting downstream receipt")
            conn.execute(
                f"UPDATE {self._prefix}recovery_outbox_v1 SET ack=%s WHERE delivery=%s AND ack IS NULL",
                (receipt, delivery),
            )

    @contextmanager
    def _snapshot(self):
        with self.adapter._transaction(check_schema=False) as conn:
            conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
            self.adapter._check_schema(conn)
            yield conn

    @contextmanager
    def accounting_snapshot(self):
        """Pin a single PostgreSQL MVCC snapshot for the sorted accounting merge."""
        with self._snapshot() as conn:

            def read(*, after: str, limit: int) -> tuple[Plan, ...]:
                return self._page(conn, after, _bounded(limit, 1, 100))

            yield read

    def page(self, *, after: str = "", limit: int = 100) -> tuple[Plan, ...]:
        with self._snapshot() as conn:
            return self._page(conn, after, _bounded(limit, 1, 100))

    def _page(self, conn: Any, after: str, limit: int) -> tuple[Plan, ...]:
        operations = conn.execute(
            f"SELECT operation FROM {self._prefix}recovery_operation_v1 WHERE queue=%s AND operation>%s ORDER BY operation LIMIT %s",
            (self.queue, after, limit),
        ).fetchall()
        return tuple(self._plan(conn, row["operation"]) for row in operations)

    def reconcile(self, expected: Sequence[str], *, minimum_success: int = 0) -> Accounting:
        if isinstance(expected, str | bytes) or len(expected) > 100:
            raise ValueError("bounded expected identity sequence required")
        _bounded(minimum_success, 0, 100)
        keys = [k for k in expected if isinstance(k, str) and _KEY.fullmatch(k)]
        distinct = set(keys)
        with self._snapshot() as conn:
            records = self._page(conn, "", 101)
        if len(records) > 100:
            raise ValueError("batch exceeds accounting limit; use reconcile_page")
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
