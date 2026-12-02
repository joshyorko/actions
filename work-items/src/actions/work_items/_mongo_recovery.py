"""Replica-set transaction implementation of the opt-in business recovery API."""

import json
from collections import Counter
from collections.abc import Sequence
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from functools import wraps
from time import sleep
from uuid import uuid4

from ._adapters._docdb import DocumentDBAdapter, ProcessingState
from ._fencing import (
    ClaimRejected,
    WorkItemClaim,
    payload_fingerprint,
    validate_lease,
    validate_owner,
)
from ._types import JSONType
from .recovery import (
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
)

try:
    from pymongo import ReadPreference, WriteConcern
    from pymongo.errors import DuplicateKeyError, PyMongoError
    from pymongo.read_concern import ReadConcern
except ImportError:  # pragma: no cover - exercised by the optional-dependency test
    ReadPreference = WriteConcern = ReadConcern = None
    DuplicateKeyError = PyMongoError = Exception


def _retry_transaction_conflicts(method):
    """Retry database-only transaction work; callers must keep callbacks outside."""
    @wraps(method)
    def wrapped(*args, **kwargs):
        for attempt in range(5):
            try:
                return method(*args, **kwargs)
            except PyMongoError as exc:
                retryable = isinstance(exc, DuplicateKeyError) or exc.has_error_label(
                    "TransientTransactionError"
                )
                if not retryable or attempt == 4:
                    raise
                sleep(0.01 * (2**attempt))

    return wrapped


class MongoRecoveryQueue:
    """Business recovery ledger over one explicitly enrolled MongoDB queue.

    Requires a MongoDB replica set supporting multi-document transactions. It
    records evidence and retry intent; it never runs application effects.
    """

    def __init__(self, adapter: object, *, policy: RetryPolicy | None = None):
        if not isinstance(adapter, DocumentDBAdapter):
            raise NotImplementedError("business recovery requires the DocumentDB/MongoDB adapter")
        if ReadConcern is None:
            raise ImportError("Mongo recovery requires actions-work-items[docdb]")
        self.adapter = adapter
        self.queue = _key(adapter.queue_name)
        self.policy = RetryPolicy() if policy is None else policy
        self._work = adapter._db[f"{self.queue}_work_items"]
        prefix = f"recovery_{self.queue}_"
        self._ops = adapter._db[f"{prefix}operation_v1"]
        self._claims = adapter._db[f"{prefix}claim_v1"]
        self._results = adapter._db[f"{prefix}result_v1"]
        self._outbox = adapter._db[f"{prefix}outbox_v1"]
        self._retries = adapter._db[f"{prefix}retry_v1"]
        self._scope = adapter._db["recovery_scope_v1"]
        self._require_replica_set()
        self._ensure_indexes()
        self._enroll()

    def _ensure_indexes(self):
        self._ops.create_index([("queue", 1), ("operation", 1)], unique=True)
        self._ops.create_index("item", unique=True)
        self._claims.create_index([("item", 1), ("epoch", 1)], unique=True)
        self._results.create_index([("item", 1), ("epoch", 1), ("resolved", 1)], unique=True)
        self._outbox.create_index("delivery", unique=True)
        self._outbox.create_index([("item", 1), ("epoch", 1)], unique=True)
        self._retries.create_index([("item", 1), ("epoch", 1)], unique=True)
        self._outbox.create_index([("queue", 1), ("delivery", 1)])

    def _require_replica_set(self):
        """Refuse standalone or non-primary topology before creating recovery state."""
        topology = getattr(self.adapter._client, "topology_description", None)
        if getattr(topology, "topology_type_name", None) != "ReplicaSetWithPrimary":
            raise NotImplementedError("Mongo recovery requires a replica set with a primary")
        hello = self.adapter._client.admin.command("hello")
        if (
            not hello.get("setName")
            or not hello.get("isWritablePrimary", hello.get("ismaster"))
            or hello.get("maxWireVersion", 0) < 7
            or hello.get("logicalSessionTimeoutMinutes") is None
        ):
            raise NotImplementedError("Mongo recovery requires a writable replica-set primary")

    @_retry_transaction_conflicts
    def _enroll(self):
        with self._transaction() as session:
            scope = self._scope.find_one({"_id": self.queue}, session=session)
            if scope is not None and scope.get("format") != 1:
                raise ValueError("unsupported Mongo recovery scope format")
            if scope is None:
                if self._work.count_documents({"queue_name": self.queue}, limit=1, session=session):
                    raise ValueError("enroll an empty queue; existing items require explicit import")
                self._scope.insert_one({"_id": self.queue, "format": 1}, session=session)

    @contextmanager
    def _transaction(self):
        with self.adapter._client.start_session() as session:
            session.start_transaction(
                read_concern=ReadConcern("snapshot"),
                write_concern=WriteConcern("majority"),
                read_preference=ReadPreference.PRIMARY,
            )
            try:
                yield session
            except BaseException:
                try:
                    session.abort_transaction()
                except PyMongoError:
                    pass
                raise
            # Retry only commit acknowledgement; never replay a transaction body here.
            for attempt in range(5):
                try:
                    session.commit_transaction()
                    break
                except PyMongoError as exc:
                    if not exc.has_error_label("UnknownTransactionCommitResult") or attempt == 4:
                        raise
                    sleep(0.01 * (2**attempt))

    def _server_now(self, session):
        if self._scope.find_one({"_id": self.queue}, session=session) is None:
            raise ClaimRejected("recovery queue is not enrolled")
        # The primary supplies localTime on MongoDB and DocumentDB; this avoids
        # aggregation variables and update-pipeline operators unsupported by DocDB.
        value = self.adapter._client.admin.command("hello").get("localTime")
        if not isinstance(value, datetime):
            raise NotImplementedError("Mongo primary hello must provide server localTime")
        return self._as_utc(value)

    @staticmethod
    def _as_utc(value):
        # PyMongo decodes BSON datetimes as naive UTC unless tz_aware=True.
        return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value

    def submit(
        self, operation: str, payload: JSONType, *, schema_id="v1", validate=None, provenance=None
    ) -> str:
        operation, schema_id = _key(operation), _key(schema_id)
        if provenance is not None:
            _digest(provenance)
        encoded = json.dumps(payload, allow_nan=False, separators=(",", ":"))
        if len(encoded.encode()) > 256 * 1024 or json.loads(encoded) != payload:
            raise ValueError("input must round-trip as JSON and fit within 256 KiB")
        decoded = json.loads(encoded)
        if validate is not None and validate(decoded) is not True:
            raise ValueError("input rejected by schema validator")
        schema_digest = payload_fingerprint(decoded)
        return self._submit_transaction(operation, decoded, schema_id, schema_digest, provenance)

    @_retry_transaction_conflicts
    def _submit_transaction(self, operation, decoded, schema_id, schema_digest, provenance):
        with self._transaction() as session:
            existing = self._ops.find_one(
                {"queue": self.queue, "operation": operation}, session=session
            )
            binding = (schema_id, schema_digest, provenance)
            if existing:
                if (
                    existing["schema_id"],
                    existing["input_digest"],
                    existing.get("provenance"),
                ) != binding:
                    raise ValueError("operation already bound to a different input")
                return existing["item"]
            item, now = str(uuid4()), self._server_now(session)
            self._work.insert_one(
                {
                    "item_id": item,
                    "queue_name": self.queue,
                    "state": "PENDING",
                    "payload": decoded,
                    "files": {},
                    "claim_epoch": 0,
                    "timestamps": {"created_at": now},
                },
                session=session,
            )
            self._ops.insert_one(
                {
                    "queue": self.queue,
                    "operation": operation,
                    "item": item,
                    "schema_id": schema_id,
                    "input_digest": schema_digest,
                    "provenance": provenance,
                    "created_at": now,
                },
                session=session,
            )
            return item

    @_retry_transaction_conflicts
    def claim(self, operation: str, owner: str, *, lease_seconds: int) -> WorkItemClaim:
        validate_owner(owner)
        validate_lease(lease_seconds)
        with self._transaction() as session:
            op = self._ops.find_one(
                {"queue": self.queue, "operation": _key(operation)}, session=session
            )
            if op is None:
                raise ClaimRejected("operation is not queued")
            current = self._work.find_one(
                {"item_id": op["item"], "queue_name": self.queue}, session=session
            )
            if current is None or current["state"] != "PENDING":
                raise ClaimRejected("operation is not queued")
            now = self._server_now(session)
            doc = self._work.find_one_and_update(
                {
                    "item_id": op["item"],
                    "queue_name": self.queue,
                    "state": "PENDING",
                    "claim_epoch": current.get("claim_epoch", 0),
                },
                {
                    "$set": {
                        "state": ProcessingState.RESERVED.value,
                        "claim_owner": owner,
                        "claim_deadline": now + timedelta(seconds=lease_seconds),
                        "timestamps.reserved_at": now,
                    },
                    "$inc": {"claim_epoch": 1},
                },
                return_document=True,
                session=session,
            )
            if doc is None:
                raise ClaimRejected("operation is not queued")
            claim = WorkItemClaim(op["item"], owner, doc["claim_epoch"])
            self._claims.insert_one(
                {"item": claim.item_id, "epoch": claim.epoch, "owner": owner}, session=session
            )
            return claim

    def _require_claim(self, session, claim):
        now = self._server_now(session)
        doc = self._work.find_one(
            {
                "item_id": claim.item_id,
                "queue_name": self.queue,
                "state": "RESERVED",
                "claim_epoch": claim.epoch,
                "claim_owner": claim.owner_id,
            },
            session=session,
        )
        if doc is None or self._as_utc(doc.get("claim_deadline", now)) <= now:
            raise ClaimRejected("claim changed or expired")
        return doc

    def read_input(self, claim: WorkItemClaim) -> JSONType:
        with self._transaction() as session:
            return self._require_claim(session, claim)["payload"]

    @_retry_transaction_conflicts
    def renew(self, claim: WorkItemClaim, *, lease_seconds: int):
        validate_lease(lease_seconds)
        with self._transaction() as session:
            doc = self._require_claim(session, claim)
            now = self._server_now(session)
            changed = self._work.update_one(
                {
                    "item_id": claim.item_id,
                    "queue_name": self.queue,
                    "state": "RESERVED",
                    "claim_epoch": claim.epoch,
                    "claim_owner": claim.owner_id,
                    "claim_deadline": doc["claim_deadline"],
                },
                {"$set": {"claim_deadline": now + timedelta(seconds=lease_seconds)}},
                session=session,
            )
            if changed.modified_count != 1:
                raise ClaimRejected("claim changed or expired")

    def _finish(self, session, item, epoch, outcome, resolved=False, claim=None):
        if not isinstance(outcome, Outcome):
            raise ValueError("typed outcome required")
        now = self._server_now(session)
        current = self._work.find_one(
            {"item_id": item, "queue_name": self.queue}, session=session
        )
        if current is None or current.get("claim_epoch", 0) != epoch:
            raise ClaimRejected("claim changed or expired during completion")
        query = {"item_id": item, "queue_name": self.queue, "claim_epoch": epoch}
        if claim:
            deadline = current.get("claim_deadline")
            if current.get("state") != "RESERVED" or current.get("claim_owner") != claim.owner_id:
                raise ClaimRejected("claim changed or expired during completion")
            if deadline is None or self._as_utc(deadline) <= now:
                raise ClaimRejected("claim changed or expired during completion")
            query.update({"state": "RESERVED", "claim_owner": claim.owner_id, "claim_deadline": deadline})
        elif resolved:
            deadline = current.get("claim_deadline")
            if current.get("state") == "RESERVED" and (
                deadline is None or self._as_utc(deadline) > now
            ):
                raise ClaimRejected("claim changed or expired during completion")
            query["state"] = current["state"]
            if deadline is not None:
                query["claim_deadline"] = deadline
        self._results.insert_one(
            {
                "item": item,
                "epoch": epoch,
                "resolved": bool(resolved),
                "category": outcome.category,
                "stage": outcome.stage,
                "effect": outcome.effect,
                "digest": outcome.receipt,
                "at": now,
            },
            session=session,
        )
        changed = self._work.update_one(
            query,
            {
                "$set": {
                    "state": "COMPLETED" if outcome.category == "success" else "FAILED",
                    "error_code": outcome.category,
                    "claim_owner": None,
                    "timestamps.released_at": now,
                },
                "$inc": {"_recovery_finish_revision": 1},
                "$unset": {"claim_deadline": ""},
            },
            session=session,
        )
        if changed.modified_count != 1:
            raise ClaimRejected("claim changed or expired during completion")

    @_retry_transaction_conflicts
    def finish(self, claim: WorkItemClaim, outcome: Outcome):
        with self._transaction() as session:
            self._require_claim(session, claim)
            self._finish(session, claim.item_id, claim.epoch, outcome, claim=claim)

    @_retry_transaction_conflicts
    def history(self, operation: str) -> tuple[AttemptResult, ...]:
        with self._transaction() as session:
            op = self._ops.find_one(
                {"queue": self.queue, "operation": _key(operation)}, session=session
            )
            if not op:
                raise KeyError("operation missing")
            claims = {
                c["epoch"]: c["owner"]
                for c in self._claims.find({"item": op["item"]}, session=session)
                .sort("epoch", 1)
                .limit(101)
                .batch_size(100)
            }
            if len(claims) > 100:
                raise ValueError("history exceeds the bounded 100-attempt recovery limit")
            rows = self._results.find({"item": op["item"]}, session=session).sort(
                [("epoch", 1), ("resolved", 1)]
            ).limit(201).batch_size(100)
            history = tuple(
                AttemptResult(
                    r["epoch"],
                    r["resolved"],
                    Outcome(r["category"], r["stage"], r["effect"], r["digest"]),
                    claims.get(r["epoch"]),
                )
                for r in rows
            )
            if len(history) > 200:
                raise ValueError("history exceeds the bounded recovery result limit")
            return history

    @staticmethod
    def _outcome(row):
        return Outcome(row["category"], row["stage"], row["effect"], row["digest"])

    def _plan(self, session, operation):
        op = self._ops.find_one(
            {"queue": self.queue, "operation": _key(operation)}, session=session
        )
        if not op:
            raise KeyError("operation missing")
        w = self._work.find_one({"item_id": op["item"], "queue_name": self.queue}, session=session)
        epoch = w.get("claim_epoch", 0)
        results = list(
            self._results.find({"item": op["item"], "epoch": epoch}, session=session)
            .sort("resolved", -1)
            .limit(1)
            .batch_size(1)
        )
        result = results[0] if results else None
        delivery = self._outbox.find_one({"item": op["item"], "epoch": epoch}, session=session)
        attempts = self._claims.count_documents({"item": op["item"]}, session=session)
        oldpub = self._outbox.count_documents(
            {"item": op["item"], "epoch": {"$lt": epoch}}, session=session
        )
        now = self._server_now(session)
        state = w["state"]
        outcome = self._outcome(result) if result else None
        deadline = w.get("claim_deadline")
        if deadline is not None:
            deadline = self._as_utc(deadline)
        created_at = self._as_utc(op["created_at"])
        if state == "PENDING":
            action, reason = "queued", "await_claim"
        elif state == "RESERVED":
            expired = deadline is None or deadline <= now
            action, reason = (
                ("reconcile_effect", "expired_lease") if expired else ("active", "current_lease")
            )
            if (
                deadline is not None
                and expired
                and now < deadline + timedelta(seconds=self.policy.abandonment_grace_seconds)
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
            result_at = self._as_utc(result["at"])
            if (
                epoch >= self.policy.max_attempts
                or (now - created_at).total_seconds() > self.policy.max_age_seconds
            ):
                action, reason = "review", "retry_budget"
            elif outcome.stage not in self.policy.stages:
                action, reason = "review", "retry_stage"
            elif now < result_at + timedelta(seconds=self.policy.delay_seconds):
                action, reason = "wait", "retry_not_before"
            else:
                action, reason = "retry", "verified_failure"
        elif outcome.category != "success":
            action, reason = "review", outcome.category
        elif not delivery:
            action, reason = "publish", "missing_projection"
        elif delivery.get("ack") is None:
            action, reason = (
                "deliver",
                "delivery_failed" if delivery.get("failures") else "await_ack",
            )
        else:
            action, reason = "none", "acknowledged"
        return Plan(
            1,
            self.queue,
            operation,
            op["item"],
            epoch,
            attempts,
            op["schema_id"],
            op["input_digest"],
            op.get("provenance"),
            state,
            int(deadline.timestamp() * 1000) if deadline else None,
            outcome,
            delivery is not None,
            bool(delivery and delivery.get("ack")),
            delivery.get("failures", 0) if delivery else 0,
            oldpub,
            action,
            reason,
        )

    @_retry_transaction_conflicts
    def plan(self, operation):
        with self._transaction() as session:
            return self._plan(session, operation)

    def _check(self, session, plan):
        if self._plan(session, plan.operation) != plan:
            raise ClaimRejected("review snapshot changed")

    @_retry_transaction_conflicts
    def retry(self, plan):
        if plan.version != 1 or plan.queue != self.queue or plan.action != "retry":
            raise ClaimRejected("reviewed eligible retry required")
        with self._transaction() as session:
            key = {"item": plan.item, "epoch": plan.sequence}
            if self._retries.find_one(key, session=session):
                return False
            self._check(session, plan)
            self._retries.insert_one(key, session=session)
            changed = self._work.update_one(
                {
                    "item_id": plan.item,
                    "queue_name": self.queue,
                    "state": {"$in": ["COMPLETED", "FAILED"]},
                    "claim_epoch": plan.sequence,
                },
                {
                    "$set": {"state": "PENDING", "claim_owner": None},
                    "$unset": {"claim_deadline": "", "timestamps.released_at": ""},
                },
                session=session,
            )
            if changed.modified_count != 1:
                raise ClaimRejected("review snapshot changed")
            return True

    def resolve(self, plan, probe):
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
        # The host callback is deliberately evaluated once, outside every
        # transaction/retry boundary.
        self._resolve_evidence(plan, evidence.outcome)

    @_retry_transaction_conflicts
    def _resolve_evidence(self, plan, outcome):
        with self._transaction() as session:
            self._check(session, plan)
            self._finish(session, plan.item, plan.sequence, outcome, resolved=True)

    @_retry_transaction_conflicts
    def cancel(self, plan):
        with self._transaction() as session:
            self._check(session, plan)
            if plan.action != "queued":
                raise ClaimRejected("only queued work may be cancelled")
            epoch = plan.sequence + 1
            changed = self._work.update_one(
                {"item_id": plan.item, "queue_name": self.queue, "state": "PENDING"},
                {"$set": {"claim_epoch": epoch}},
                session=session,
            )
            if changed.modified_count != 1:
                raise ClaimRejected("review snapshot changed")
            receipt = payload_fingerprint([plan.item, plan.sequence, "cancel"])
            self._finish(
                session, plan.item, epoch, Outcome("cancelled", "queue", "not_attempted", receipt)
            )

    @_retry_transaction_conflicts
    def publish(self, plan):
        with self._transaction() as session:
            current = self._plan(session, plan.operation)
            if current != plan and not (
                current.published
                and current.queue == plan.queue
                and current.item == plan.item
                and current.sequence == plan.sequence
                and current.outcome == plan.outcome
                and current.state == plan.state
            ):
                raise ClaimRejected("review snapshot changed")
            if (
                plan.state not in ("COMPLETED", "FAILED")
                or not plan.outcome
                or plan.outcome.effect == "unknown"
            ):
                raise ClaimRejected("unambiguous terminal result required")
            fenced = self._work.update_one(
                {
                    "item_id": plan.item,
                    "queue_name": self.queue,
                    "claim_epoch": plan.sequence,
                    "state": plan.state,
                },
                {"$inc": {"_recovery_publish_revision": 1}},
                session=session,
            )
            if fenced.modified_count != 1:
                raise ClaimRejected("review snapshot changed")
            doc = self._outbox.find_one_and_update(
                {"item": plan.item, "epoch": plan.sequence},
                {
                    "$setOnInsert": {
                        "queue": self.queue,
                        "item": plan.item,
                        "epoch": plan.sequence,
                        "delivery": str(uuid4()),
                        "failures": 0,
                    }
                },
                upsert=True,
                return_document=True,
                session=session,
            )
            return doc["delivery"]

    def repair_publications(self, plans: Sequence[Plan]):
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
                    or plan.state not in ("COMPLETED", "FAILED")
                ):
                    receipt = RepairReceipt(plan.operation, "ineligible")
                else:
                    delivery = self.publish(plan)
                    check = self.delivery(delivery)
                    receipt = (
                        RepairReceipt(
                            plan.operation, "unchanged" if plan.published else "published", delivery
                        )
                        if check.current and check.outcome == plan.outcome
                        else RepairReceipt(plan.operation, "changed", delivery)
                    )
            except (KeyError, ClaimRejected):
                receipt = RepairReceipt(plan.operation, "changed")
            except Exception:
                receipt = RepairReceipt(plan.operation, "storage_error")
            receipts.append(receipt)
        return tuple(receipts)

    @_retry_transaction_conflicts
    def pending_deliveries(self, *, after="", limit=100):
        _bounded(limit, 1, 100)
        with self._transaction() as session:
            return [
                d["delivery"]
                for d in self._outbox.find(
                    {"queue": self.queue, "ack": None, "delivery": {"$gt": after}},
                    {"delivery": 1},
                    session=session,
                )
                .sort("delivery", 1)
                .limit(limit)
                .batch_size(limit)
            ]

    def _delivery(self, session, delivery):
        row = self._outbox.find_one({"queue": self.queue, "delivery": delivery}, session=session)
        if not row:
            raise KeyError("delivery missing")
        op = self._ops.find_one({"queue": self.queue, "item": row["item"]}, session=session)
        res = self._results.find_one(
            {"item": row["item"], "epoch": row["epoch"]}, session=session, sort=[("resolved", -1)]
        )
        w = self._work.find_one({"item_id": row["item"], "queue_name": self.queue}, session=session)
        return row, op, res, w

    @_retry_transaction_conflicts
    def delivery(self, delivery):
        with self._transaction() as session:
            row, op, res, w = self._delivery(session, delivery)
            return Delivery(
                delivery,
                op["operation"],
                row["epoch"],
                self._outcome(res),
                row.get("ack"),
                row.get("failures", 0),
                w.get("claim_epoch") == row["epoch"] and w["state"] in ("COMPLETED", "FAILED"),
            )

    @_retry_transaction_conflicts
    def delivery_failed(self, delivery):
        with self._transaction() as session:
            row, _, _, _ = self._delivery(session, delivery)
            if row.get("ack") is None:
                self._outbox.update_one(
                    {"_id": row["_id"], "ack": None}, {"$inc": {"failures": 1}}, session=session
                )

    @_retry_transaction_conflicts
    def ack(self, delivery, receipt):
        _digest(receipt)
        with self._transaction() as session:
            row, _, _, _ = self._delivery(session, delivery)
            if row.get("ack") not in (None, receipt):
                raise ClaimRejected("conflicting downstream receipt")
            self._outbox.update_one(
                {"_id": row["_id"], "ack": None}, {"$set": {"ack": receipt}}, session=session
            )

    @_retry_transaction_conflicts
    def page(self, *, after="", limit=100):
        with self._transaction() as session:
            _bounded(limit, 1, 100)
            return tuple(
                self._plan(session, o["operation"])
                for o in self._ops.find(
                    {"queue": self.queue, "operation": {"$gt": after}},
                    {"operation": 1},
                    session=session,
                )
                .sort("operation", 1)
                .limit(limit)
                .batch_size(limit)
            )

    def reconcile(self, expected: Sequence[str], *, minimum_success=0):
        if isinstance(expected, str | bytes) or len(expected) > 100:
            raise ValueError("bounded expected identity sequence required")
        _bounded(minimum_success, 0, 100)
        keys = [
            k
            for k in expected
            if isinstance(k, str)
            and len(k) <= 96
            and k.isascii()
            and all(c.isalnum() or c in "_-" for c in k)
            and k
        ]
        distinct = set(keys)
        with self._transaction() as session:
            records = tuple(
                self._plan(session, o["operation"])
                for o in self._ops.find({"queue": self.queue}, {"operation": 1}, session=session)
                .sort("operation", 1)
                .limit(101)
                .batch_size(100)
            )
        if len(records) > 100:
            raise ValueError("batch exceeds accounting limit; use dedicated bounded batch queues")
        actual = {p.operation for p in records}
        matching = [p for p in records if p.operation in distinct]
        terminal = [p for p in matching if p.outcome and p.state in ("COMPLETED", "FAILED")]
        success = sum(p.outcome.category == "success" for p in terminal if p.outcome)
        published = sum(p.published for p in terminal)
        duplicates = len(keys) - len(distinct)
        malformed = len(expected) - len(keys)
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
