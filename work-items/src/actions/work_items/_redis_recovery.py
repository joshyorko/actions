"""Fenced business recovery backed by a qualified standalone Redis primary.

Enrollment uses Lua under the Redis command lock; lifecycle commits use
WATCH/MULTI/EXEC conditions on the canonical authority record. Recovery is enabled
only when Redis can prove AOF fsync-on-every-write, no eviction, and standalone
primary topology.  Redis is still responsible for its own disk and restore
operations; this module cannot protect against raw clients bypassing the SDK.
"""

from __future__ import annotations

import json
import time
from collections import Counter
from collections.abc import Callable, Sequence
from uuid import uuid4

from ._adapters._redis import RedisAdapter
from ._fencing import ClaimRejected, WorkItemClaim, validate_lease, validate_owner
from ._types import JSONType, State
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

class RedisRecoveryQueue:
    """Opt-in queue recovery sharing the public models and policy of RecoveryQueue."""

    def __init__(self, adapter: object, *, policy: RetryPolicy | None = None):
        if not isinstance(adapter, RedisAdapter):
            raise NotImplementedError("Redis recovery requires the standalone Redis adapter")
        self.adapter = adapter
        self.client = adapter._client
        self.queue = _key(adapter.queue_name)
        self.policy = RetryPolicy() if policy is None else policy
        self.prefix = f"{self.queue}:recovery:v1"
        self.ops_key = f"{self.prefix}:operations"
        self.items_key = f"{self.prefix}:items"
        self.outbox_key = f"{self.prefix}:deliveries"
        self.marker = f"{self.queue}:recovery:authority"
        self._qualify()
        enrollment = self.client.eval(
            """if redis.call('GET', KEYS[1]) then
                 if redis.call('GET', KEYS[1]) == 'v1' then return 2 else return -1 end
               end
               if redis.call('LLEN', KEYS[2]) > 0 or redis.call('LLEN', KEYS[3]) > 0
                  or redis.call('SCARD', KEYS[4]) > 0 or redis.call('SCARD', KEYS[5]) > 0 then return 0 end
               local cursor = '0'
               repeat
                 local result = redis.call('SCAN', cursor, 'MATCH', ARGV[1], 'COUNT', 100)
                 cursor = result[1]
                 if #result[2] > 0 then return 0 end
               until cursor == '0'
               redis.call('SET', KEYS[1], 'v1')
               return 1""",
            5,
            self.marker,
            adapter._key("pending"),
            adapter._key("processing"),
            adapter._key("done"),
            adapter._key("failed"),
            f"{self.queue}:payload:*",
        )
        if enrollment == 0:
            raise ValueError("enroll an empty queue; existing items require explicit import")
        if enrollment == -1:
            raise ValueError("unsupported Redis recovery authority marker")

    def _qualify(self) -> None:
        """Reject configurations that cannot support the recovery durability contract."""
        try:
            info = self.client.info()
            config = self.client.config_get("*")
        except Exception:
            raise ValueError("Redis recovery requires INFO and CONFIG inspection permission") from None
        if info.get("role") != "master" or info.get("cluster_enabled", 0) not in (0, "0"):
            raise ValueError("Redis recovery supports standalone primaries only")
        if int(info.get("connected_slaves", 0)) != 0:
            raise ValueError("Redis recovery does not support replicated or mixed-writer topology")
        config = {self.adapter._decode(k).lower(): self.adapter._decode(v) for k, v in config.items()}
        if str(config.get("appendonly", "")).lower() not in ("yes", "true", "1"):
            raise ValueError("Redis recovery requires appendonly yes")
        if str(config.get("appendfsync", "")).lower() != "always":
            raise ValueError("Redis recovery requires appendfsync always")
        if str(config.get("maxmemory-policy", "")).lower() != "noeviction":
            raise ValueError("Redis recovery requires maxmemory-policy noeviction")
        if str(info.get("aof_last_write_status", "ok")).lower() != "ok":
            raise ValueError("Redis AOF reports an unsuccessful last write")

    @staticmethod
    def _encode(value: dict) -> str:
        return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)

    def _now_ms(self) -> int:
        seconds, microseconds = self.client.time()
        return seconds * 1000 + microseconds // 1000

    def _get(self, operation: str) -> dict:
        raw = self.client.hget(self.ops_key, operation)
        if raw is None:
            raise KeyError("operation missing")
        return json.loads(raw)

    def _list(self, limit: int = 101) -> list[str]:
        """Return at most one accounting page plus the overflow sentinel."""
        return [self.adapter._decode(x) for x in self.client.zrange(self.items_key, 0, limit - 1)]

    def submit(self, operation: str, payload: JSONType, *, schema_id: str = "v1",
               validate: Callable[[JSONType], bool] | None = None,
               provenance: str | None = None) -> str:
        from ._fencing import payload_fingerprint

        _key(operation); _key(schema_id)
        if provenance is not None: _digest(provenance)
        encoded = json.dumps(payload, allow_nan=False)
        if len(encoded.encode()) > 256 * 1024 or json.loads(encoded) != payload:
            raise ValueError("input must round-trip as JSON within 256 KiB")
        if validate is not None and validate(json.loads(encoded)) is not True:
            raise ValueError("input rejected by schema validator")
        binding = (schema_id, payload_fingerprint(payload), provenance)
        try:
            old = self._get(operation)
        except KeyError:
            old = None
        if old is not None:
            if (old["schema_id"], old["input_digest"], old["provenance"]) != binding:
                raise ValueError("operation already bound to a different input")
            return old["item"]
        item = str(uuid4()); now = self._now_ms()
        doc = {"version": 1, "operation": operation, "item": item, "schema_id": schema_id,
               "input_digest": binding[1], "provenance": provenance, "created_ms": now,
               "payload": encoded, "state": State.PENDING.value, "sequence": 0,
               "deadline_ms": None, "owner": None, "attempts": [], "deliveries": [], "ver": 1}
        # One watched transaction creates authority and the legacy-compatible queue projection.
        pipe = self.client.pipeline(transaction=True)
        try:
            pipe.watch(self.ops_key)
            current = pipe.hget(self.ops_key, operation)
            if current is not None:
                existing = json.loads(current)
                if (existing["schema_id"], existing["input_digest"], existing["provenance"]) != binding:
                    raise ValueError("operation already bound to a different input")
                return existing["item"]
            pipe.multi()
            pipe.hset(self.ops_key, operation, self._encode(doc))
            pipe.zadd(self.items_key, {operation: 0})
            pipe.hset(self.adapter._key("payload", item_id=item), mapping={
                "payload": encoded, "queue_name": self.queue, "state": "PENDING",
                "recovery": "v1", "operation": operation})
            pipe.hset(self.adapter._key("timestamps", item_id=item), "created_at", time.strftime("%Y-%m-%dT%H:%M:%S+00:00", time.gmtime()))
            pipe.lpush(self.adapter._key("pending"), item)
            pipe.set(f"origin:{item}", self.queue)
            pipe.execute()
            return item
        except Exception as exc:
            if exc.__class__.__name__ == "WatchError": raise ClaimRejected("concurrent recovery submit") from None
            raise
        finally: pipe.reset()

    def claim(self, operation: str, owner: str, *, lease_seconds: int) -> WorkItemClaim:
        validate_owner(owner); validate_lease(lease_seconds)
        old = self._get(_key(operation))
        if old["state"] != State.PENDING.value: raise ClaimRejected("operation is not queued")
        now = self._now_ms(); seq = old["sequence"] + 1
        new = dict(old, state=State.IN_PROGRESS.value, sequence=seq, owner=owner,
                   deadline_ms=now + lease_seconds * 1000, attempts=old["attempts"] + [{"sequence": seq, "owner": owner, "outcome": None, "resolved": False}], ver=old["ver"] + 1)
        pipe = self.client.pipeline(transaction=True)
        try:
            pipe.watch(self.ops_key)
            cur = pipe.hget(self.ops_key, operation)
            if cur is None or json.loads(cur) != old: raise ClaimRejected("operation changed")
            pipe.multi()
            pipe.hset(self.ops_key, operation, self._encode(new))
            pipe.lrem(self.adapter._key("pending"), 1, old["item"])
            pipe.lpush(self.adapter._key("processing"), old["item"])
            pipe.hset(self.adapter._key("timestamps", item_id=old["item"]), "reserved_at", time.strftime("%Y-%m-%dT%H:%M:%S+00:00", time.gmtime()))
            pipe.hset(self.adapter._key("payload", item_id=old["item"]), "state", "RESERVED")
            pipe.execute()
            return WorkItemClaim(old["item"], owner, seq)
        except Exception as exc:
            if exc.__class__.__name__ == "WatchError": raise ClaimRejected("concurrent claim") from None
            raise
        finally: pipe.reset()

    def read_input(self, claim: WorkItemClaim) -> JSONType:
        return json.loads(self._find_claim(claim)["payload"])

    def renew(self, claim: WorkItemClaim, *, lease_seconds: int) -> None:
        validate_lease(lease_seconds)
        old = self._find_claim(claim)
        self._claim_transition(claim, old, lease_seconds=lease_seconds)

    def _find_claim(self, claim: WorkItemClaim) -> dict:
        if not isinstance(claim, WorkItemClaim): raise ClaimRejected("typed claim required")
        operation = self.client.hget(
            self.adapter._key("payload", item_id=claim.item_id), "operation"
        )
        if operation is None:
            raise ClaimRejected("claim missing")
        doc = self._get(self.adapter._decode(operation))
        if doc["item"] != claim.item_id:
            raise ClaimRejected("claim index mismatch")
        if doc["sequence"] != claim.epoch or doc["owner"] != claim.owner_id or doc["state"] != State.IN_PROGRESS.value:
            raise ClaimRejected("claim superseded")
        if doc["deadline_ms"] <= self._now_ms(): raise ClaimRejected("claim expired")
        return doc

    def _claim_transition(self, claim: WorkItemClaim, old: dict, *, lease_seconds: int | None = None,
                          outcome: Outcome | None = None) -> None:
        operation = old["operation"]
        result = self.client.eval(
            """local raw = redis.call('HGET', KEYS[1], ARGV[1])
               if raw ~= ARGV[2] then return 0 end
               local doc = cjson.decode(raw)
               local t = redis.call('TIME')
               local now = tonumber(t[1]) * 1000 + math.floor(tonumber(t[2]) / 1000)
               if doc.state ~= 'IN_PROGRESS' or doc.owner ~= ARGV[3]
                  or doc.sequence ~= tonumber(ARGV[4]) then return 0 end
               if tonumber(doc.deadline_ms) <= now then return -1 end
               if ARGV[5] == '' then
                 doc.deadline_ms = now + tonumber(ARGV[6]) * 1000
                 doc.ver = doc.ver + 1
                 redis.call('HSET', KEYS[1], ARGV[1], cjson.encode(doc))
                 redis.call('HSET', KEYS[7], 'reserved_at', ARGV[7])
               else
                 local outcome = cjson.decode(ARGV[5])
                 doc.state = outcome.category == 'success' and 'COMPLETED' or 'FAILED'
                 doc.deadline_ms = cjson.null; doc.owner = cjson.null; doc.ver = doc.ver + 1
                 local attempt = doc.attempts[#doc.attempts]
                 attempt.outcome = outcome; attempt.at_ms = now
                 redis.call('HSET', KEYS[1], ARGV[1], cjson.encode(doc))
                 redis.call('LREM', KEYS[2], 0, ARGV[8]); redis.call('HSET', KEYS[3], 'state', doc.state)
                 redis.call('SET', KEYS[4], doc.state); redis.call('HSET', KEYS[7], 'released_at', ARGV[7])
                 if doc.state == 'COMPLETED' then
                   redis.call('SADD', KEYS[5], ARGV[8]); redis.call('SREM', KEYS[6], ARGV[8])
                 else
                   redis.call('SADD', KEYS[6], ARGV[8]); redis.call('SREM', KEYS[5], ARGV[8])
                 end
               end
               return 1""",
            7,
            self.ops_key,
            self.adapter._key("processing"),
            self.adapter._key("payload", item_id=claim.item_id),
            self.adapter._key("state", item_id=claim.item_id),
            self.adapter._key("done"),
            self.adapter._key("failed"),
            self.adapter._key("timestamps", item_id=claim.item_id),
            operation,
            self._encode(old),
            claim.owner_id,
            claim.epoch,
            json.dumps(outcome.__dict__) if outcome else "",
            lease_seconds or 0,
            time.strftime("%Y-%m-%dT%H:%M:%S+00:00", time.gmtime()),
            claim.item_id,
        )
        if result != 1:
            raise ClaimRejected("claim changed or expired")

    def finish(self, claim: WorkItemClaim, outcome: Outcome) -> None:
        if not isinstance(outcome, Outcome): raise ValueError("typed outcome required")
        old = self._find_claim(claim)
        self._claim_transition(claim, old, outcome=outcome)

    @staticmethod
    def _outcome(value: dict | None) -> Outcome | None:
        return Outcome(**value) if value else None

    def history(self, operation: str) -> tuple[AttemptResult, ...]:
        doc = self._get(_key(operation)); results = []
        for a in doc["attempts"]:
            if a["outcome"]:
                results.append(AttemptResult(a["sequence"], a["resolved"], Outcome(**a["outcome"]), a["owner"]))
            if a.get("resolution"):
                results.append(AttemptResult(a["sequence"], True, Outcome(**a["resolution"]), a["owner"]))
        return tuple(results)

    def _plan(self, doc: dict) -> Plan:
        attempt = next((a for a in reversed(doc["attempts"]) if a["sequence"] == doc["sequence"]), None)
        outcome = (
            self._outcome(attempt.get("resolution") or attempt["outcome"])
            if attempt else None
        )
        current_delivery = next((d for d in reversed(doc["deliveries"]) if d["sequence"] == doc["sequence"]), None)
        published = current_delivery is not None
        ack = current_delivery.get("ack") if current_delivery else None
        failures = current_delivery.get("failures", 0) if current_delivery else 0
        superseded = sum(
            1 for delivery in doc["deliveries"]
            if delivery["sequence"] < doc["sequence"]
            or (delivery["sequence"] == doc["sequence"] and doc["state"] == State.PENDING.value)
        )
        now = self._now_ms()
        if doc["state"] == State.PENDING.value: action, reason = "queued", "await_claim"
        elif doc["state"] == State.IN_PROGRESS.value:
            action, reason = ("active", "current_lease") if doc["deadline_ms"] > now else ("reconcile_effect", "expired_lease")
            if action == "reconcile_effect" and now < doc["deadline_ms"] + self.policy.abandonment_grace_seconds * 1000: action, reason = "wait", "abandonment_grace"
        elif outcome is None: action, reason = "review", "missing_result"
        elif outcome.effect == "unknown": action, reason = "reconcile_effect", "unknown_effect"
        elif outcome.category in ("application", "infrastructure") and outcome.effect in ("failed", "not_attempted"):
            if doc["sequence"] >= self.policy.max_attempts or now - doc["created_ms"] > self.policy.max_age_seconds * 1000: action, reason = "review", "retry_budget"
            elif outcome.stage not in self.policy.stages: action, reason = "review", "retry_stage"
            elif now < attempt.get("at_ms", now) + self.policy.delay_seconds * 1000: action, reason = "wait", "retry_not_before"
            else: action, reason = "retry", "verified_failure"
        elif outcome.category != "success": action, reason = "review", outcome.category
        elif not published: action, reason = "publish", "missing_projection"
        elif ack is None: action, reason = "deliver", "delivery_failed" if failures else "await_ack"
        else: action, reason = "none", "acknowledged"
        return Plan(1, self.queue, doc["operation"], doc["item"], doc["sequence"], len(doc["attempts"]), doc["schema_id"], doc["input_digest"], doc["provenance"], doc["state"], doc["deadline_ms"], outcome, published, ack is not None, failures, superseded, action, reason)

    def plan(self, operation: str) -> Plan: return self._plan(self._get(_key(operation)))

    def _check(self, plan: Plan) -> dict:
        doc = self._get(plan.operation)
        if self._plan(doc) != plan: raise ClaimRejected("review snapshot changed")
        return doc

    def retry(self, plan: Plan) -> bool:
        if plan.version != 1 or plan.queue != self.queue or plan.action != "retry": raise ClaimRejected("reviewed eligible retry required")
        old = self._check(plan)
        if old.get("last_retry") == plan.sequence: return False
        new = dict(old, state=State.PENDING.value, deadline_ms=None, owner=None, last_retry=plan.sequence, ver=old["ver"] + 1)
        pipe = self.client.pipeline(transaction=True)
        try:
            pipe.watch(self.ops_key)
            current = json.loads(pipe.hget(self.ops_key, plan.operation))
            if current != old or self._plan(current) != plan: raise ClaimRejected("review snapshot changed")
            pipe.multi(); pipe.hset(self.ops_key, plan.operation, self._encode(new))
            pipe.lpush(self.adapter._key("pending"), old["item"])
            pipe.srem(self.adapter._key("done"), old["item"]); pipe.srem(self.adapter._key("failed"), old["item"])
            pipe.hset(self.adapter._key("payload", item_id=old["item"]), "state", "PENDING")
            pipe.execute(); return True
        except Exception as exc:
            if exc.__class__.__name__ == "WatchError": raise ClaimRejected("review snapshot changed") from None
            raise
        finally: pipe.reset()

    def resolve(self, plan: Plan, probe: Callable[[Plan], Evidence]) -> None:
        if plan.action != "reconcile_effect" or self.plan(plan.operation) != plan: raise ClaimRejected("current ambiguous or abandoned attempt required")
        evidence = probe(plan)
        if not isinstance(evidence, Evidence) or evidence.inactive is not True or not isinstance(evidence.outcome, Outcome) or evidence.outcome.effect == "unknown": raise ClaimRejected("final inactivity and conclusive effect evidence required")
        old = self._check(plan)
        # The attempt rows are nested mutable dictionaries; copy them before
        # adding resolution evidence so the watched comparison uses the exact
        # persisted snapshot.
        new = json.loads(self._encode(old))
        new["ver"] += 1
        attempt = next(a for a in new["attempts"] if a["sequence"] == plan.sequence)
        attempt.update(resolution=evidence.outcome.__dict__, at_ms=self._now_ms())
        new["state"] = State.DONE.value if evidence.outcome.category == "success" else State.FAILED.value
        new["owner"] = None; new["deadline_ms"] = None
        self._replace_snapshot(plan, old, new)

    def _replace_snapshot(self, plan: Plan, old: dict, new: dict, extra: Callable | None = None) -> None:
        pipe = self.client.pipeline(transaction=True)
        try:
            pipe.watch(self.ops_key)
            if json.loads(pipe.hget(self.ops_key, plan.operation)) != old: raise ClaimRejected("review snapshot changed")
            pipe.multi(); pipe.hset(self.ops_key, plan.operation, self._encode(new))
            pipe.lrem(self.adapter._key("processing"), 0, old["item"])
            pipe.lrem(self.adapter._key("pending"), 0, old["item"])
            pipe.hset(self.adapter._key("payload", item_id=old["item"]), "state", "COMPLETED" if new["state"] == State.DONE.value else "FAILED")
            pipe.set(self.adapter._key("state", item_id=old["item"]), new["state"])
            pipe.hset(self.adapter._key("timestamps", item_id=old["item"]), "released_at", time.strftime("%Y-%m-%dT%H:%M:%S+00:00", time.gmtime()))
            if new["state"] == State.DONE.value: pipe.sadd(self.adapter._key("done"), old["item"])
            else: pipe.sadd(self.adapter._key("failed"), old["item"])
            if new["state"] == State.DONE.value: pipe.srem(self.adapter._key("failed"), old["item"])
            else: pipe.srem(self.adapter._key("done"), old["item"])
            if extra: extra(pipe)
            pipe.execute()
        except Exception as exc:
            if exc.__class__.__name__ == "WatchError": raise ClaimRejected("review snapshot changed") from None
            raise
        finally: pipe.reset()

    def cancel(self, plan: Plan) -> None:
        old = self._check(plan)
        if plan.action != "queued": raise ClaimRejected("only queued work may be cancelled")
        import hashlib

        digest = "sha256:" + hashlib.sha256(f"{plan.item}:{plan.sequence}:cancel".encode()).hexdigest()
        outcome = Outcome("cancelled", "queue", "not_attempted", digest)
        new = dict(old, sequence=old["sequence"] + 1, state=State.FAILED.value, ver=old["ver"] + 1, attempts=old["attempts"] + [{"sequence": old["sequence"] + 1, "owner": None, "outcome": outcome.__dict__, "resolved": False, "at_ms": self._now_ms()}])
        self._replace_snapshot(plan, old, new)

    def publish(self, plan: Plan) -> str:
        old = self._get(plan.operation)
        current = self._plan(old)
        if current != plan and not (
            current.published and current.version == plan.version and current.queue == plan.queue
            and current.item == plan.item and current.sequence == plan.sequence
            and current.outcome == plan.outcome and current.state == plan.state
        ):
            raise ClaimRejected("review snapshot changed")
        if plan.state not in (State.DONE.value, State.FAILED.value) or not plan.outcome or plan.outcome.effect == "unknown": raise ClaimRejected("unambiguous terminal result required")
        prior = next((d for d in old["deliveries"] if d["sequence"] == plan.sequence), None)
        if prior: return prior["id"]
        delivery = str(uuid4()); entry = {"id": delivery, "sequence": plan.sequence, "outcome": plan.outcome.__dict__, "ack": None, "failures": 0}
        new = dict(old, deliveries=old["deliveries"] + [entry], ver=old["ver"] + 1)
        def add_delivery(pipe):
            pipe.hset(self.outbox_key, delivery, json.dumps({"operation": plan.operation, **entry}))
            pipe.zadd(self._delivery_index(), {delivery: 0})

        self._replace_snapshot(plan, old, new, add_delivery)
        return delivery

    def repair_publications(self, plans: Sequence[Plan]) -> tuple[RepairReceipt, ...]:
        _bounded(len(plans), 0, 100); out = []
        for plan in plans:
            try:
                if self.plan(plan.operation) != plan: out.append(RepairReceipt(plan.operation, "changed")); continue
                if not plan.outcome or plan.outcome.effect == "unknown" or plan.state not in (State.DONE.value, State.FAILED.value): out.append(RepairReceipt(plan.operation, "ineligible")); continue
                delivery = self.publish(plan); out.append(RepairReceipt(plan.operation, "unchanged" if plan.published else "published", delivery))
            except (KeyError, ClaimRejected): out.append(RepairReceipt(plan.operation, "changed"))
            except Exception: out.append(RepairReceipt(plan.operation, "storage_error"))
        return tuple(out)

    def pending_deliveries(self, *, after: str = "", limit: int = 100) -> list[str]:
        limit = _bounded(limit, 1, 100)
        if not self.client.exists(self._delivery_index()): return []
        return [self.adapter._decode(x) for x in self.client.zrangebylex(
            self._delivery_index(), f"({after}" if after else "-", "+", start=0, num=limit
        )]

    def _delivery_index(self) -> str: return f"{self.prefix}:pending"

    def delivery(self, delivery: str) -> Delivery:
        raw = self.client.hget(self.outbox_key, _key(delivery))
        if raw is None: raise KeyError("delivery missing")
        row = json.loads(raw); plan = self.plan(row["operation"])
        return Delivery(delivery, row["operation"], row["sequence"], Outcome(**row["outcome"]), row.get("ack"), row["failures"], plan.sequence == row["sequence"] and plan.state in (State.DONE.value, State.FAILED.value))

    def delivery_failed(self, delivery: str) -> None:
        pipe = self.client.pipeline(transaction=True)
        try:
            pipe.watch(self.outbox_key, self.ops_key)
            row = json.loads(pipe.hget(self.outbox_key, delivery))
            if row.get("ack") is not None: return
            doc = json.loads(pipe.hget(self.ops_key, row["operation"]))
            row["failures"] += 1
            for item in doc["deliveries"]:
                if item["id"] == delivery: item["failures"] = row["failures"]
            doc["ver"] += 1
            pipe.multi(); pipe.hset(self.outbox_key, delivery, json.dumps(row)); pipe.hset(self.ops_key, row["operation"], self._encode(doc)); pipe.execute()
        except Exception as exc:
            if exc.__class__.__name__ == "WatchError": raise ClaimRejected("delivery changed") from None
            raise
        finally: pipe.reset()

    def _delivery_row(self, delivery: str) -> dict:
        raw = self.client.hget(self.outbox_key, _key(delivery))
        if raw is None: raise KeyError("delivery missing")
        return json.loads(raw)

    def ack(self, delivery: str, receipt: str) -> None:
        _digest(receipt); pipe = self.client.pipeline(transaction=True)
        try:
            pipe.watch(self.outbox_key, self.ops_key)
            row = json.loads(pipe.hget(self.outbox_key, delivery))
            if row.get("ack") not in (None, receipt): raise ClaimRejected("conflicting downstream receipt")
            doc = json.loads(pipe.hget(self.ops_key, row["operation"]))
            row["ack"] = receipt
            for item in doc["deliveries"]:
                if item["id"] == delivery: item["ack"] = receipt
            doc["ver"] += 1
            pipe.multi(); pipe.hset(self.outbox_key, delivery, json.dumps(row)); pipe.hset(self.ops_key, row["operation"], self._encode(doc)); pipe.zrem(self._delivery_index(), delivery); pipe.execute()
        except Exception as exc:
            if exc.__class__.__name__ == "WatchError": raise ClaimRejected("delivery changed") from None
            raise
        finally: pipe.reset()

    def page(self, *, after: str = "", limit: int = 100) -> tuple[Plan, ...]:
        limit = _bounded(limit, 1, 100)
        return tuple(self.plan(op) for op in self.client.zrangebylex(self.items_key, f"({after}" if after else "-", "+", start=0, num=limit))

    def reconcile(self, expected: Sequence[str], *, minimum_success: int = 0) -> Accounting:
        if isinstance(expected, str | bytes) or len(expected) > 100: raise ValueError("bounded expected identity sequence required")
        _bounded(minimum_success, 0, 100)
        keys = []
        for value in expected:
            try: keys.append(_key(value))
            except ValueError: pass
        distinct = set(keys); records = self.page(limit=100)
        if len(self._list(101)) > 100: raise ValueError("batch exceeds accounting limit; use dedicated bounded batch queues")
        actual = {p.operation for p in records}; matching = [p for p in records if p.operation in distinct]
        terminal = [p for p in matching if p.outcome and p.state in (State.DONE.value, State.FAILED.value)]
        success = sum(p.outcome.category == "success" for p in terminal if p.outcome)
        published = sum(p.published for p in terminal); duplicates = len(keys) - len(distinct); malformed = len(expected) - len(keys)
        complete = not duplicates and not malformed and distinct == actual and published == len(distinct)
        return Accounting(complete, success >= minimum_success, len(distinct), len(terminal), success, published, sum(p.acknowledged for p in terminal), duplicates, malformed, tuple(sorted(distinct-actual)), tuple(sorted(actual-distinct)), tuple(sorted(distinct-{p.operation for p in terminal})), tuple(p.operation for p in terminal if not p.published), tuple(p.operation for p in matching if p.reason == "expired_lease"), tuple(records), tuple(sorted(Counter(p.attempts for p in matching).items())))

