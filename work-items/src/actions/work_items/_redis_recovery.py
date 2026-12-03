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
    _account_batch,
    _bounded,
    _digest,
    _key,
    _plan_from_row,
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
        # Discovery stays client-side and bounded; the marker CAS below closes
        # the race with adapter writers that mark legacy use before writing.
        marker = self.client.get(self.marker)
        existing_marker = self.adapter._decode(marker) if marker is not None else None
        if existing_marker == "legacy":
            raise ValueError("legacy Redis adapter use detected; enroll a fresh recovery scope")
        if existing_marker not in (None, "v1"):
            raise ValueError("unsupported Redis recovery authority marker")
        found_payload = False
        if existing_marker is None:
            cursor = 0
            while True:
                cursor, keys = self.client.scan(cursor, match=f"{self.queue}:payload:*", count=100)
                if keys:
                    found_payload = True
                    break
                if not cursor:
                    break
        enrollment = self.client.eval(
            """local marker = redis.call('GET', KEYS[1])
               if marker then
                 if marker == 'v1' then return 2 end
                 return -1
               end
               if ARGV[1] == '1' or redis.call('LLEN', KEYS[2]) > 0
                  or redis.call('LLEN', KEYS[3]) > 0
                  or redis.call('SCARD', KEYS[4]) > 0
                  or redis.call('SCARD', KEYS[5]) > 0 then return 0 end
               redis.call('SET', KEYS[1], 'v1')
               return 1""",
            5,
            self.marker,
            adapter._key("pending"),
            adapter._key("processing"),
            adapter._key("done"),
            adapter._key("failed"),
            int(found_payload),
        )
        if enrollment == 0:
            raise ValueError(
                "enroll a fresh empty queue; existing or legacy-marked items require explicit import"
            )
        if enrollment == -1:
            raise ValueError("unsupported Redis recovery authority marker")

    def _qualify(self) -> None:
        """Reject configurations that cannot support the recovery durability contract."""
        try:
            info = self.client.info()
            config = {}
            for setting in (
                "appendonly",
                "appendfsync",
                "no-appendfsync-on-rewrite",
                "maxmemory-policy",
            ):
                config.update(self.client.config_get(setting))
        except Exception:
            raise ValueError(
                "Redis recovery requires INFO and CONFIG inspection permission"
            ) from None
        if info.get("role") != "master" or info.get("cluster_enabled", 0) not in (0, "0"):
            raise ValueError("Redis recovery supports standalone primaries only")
        if int(info.get("connected_slaves", 0)) != 0:
            raise ValueError("Redis recovery does not support replicated or mixed-writer topology")
        config = {
            self.adapter._decode(k).lower(): self.adapter._decode(v) for k, v in config.items()
        }
        if str(config.get("appendonly", "")).lower() not in ("yes", "true", "1"):
            raise ValueError("Redis recovery requires appendonly yes")
        if str(config.get("appendfsync", "")).lower() != "always":
            raise ValueError("Redis recovery requires appendfsync always")
        if str(config.get("maxmemory-policy", "")).lower() != "noeviction":
            raise ValueError("Redis recovery requires maxmemory-policy noeviction")
        if config.get("no-appendfsync-on-rewrite") != "no":
            raise ValueError("Redis recovery requires fsync during AOF rewrite")
        if info.get("aof_enabled") != 1 or info.get("aof_last_write_status") != "ok":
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

    def _operation_lock_key(self, operation: str) -> str:
        return f"{self.prefix}:operation-lock:{operation}"

    def _delivery_lock_key(self, delivery: str) -> str:
        return f"{self.prefix}:delivery-lock:{delivery}"

    def submit(
        self,
        operation: str,
        payload: JSONType,
        *,
        schema_id: str = "v1",
        validate: Callable[[JSONType], bool] | None = None,
        provenance: str | None = None,
    ) -> str:
        from ._fencing import payload_fingerprint

        _key(operation)
        _key(schema_id)
        if provenance is not None:
            _digest(provenance)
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
        item = str(uuid4())
        now = self._now_ms()
        doc = {
            "version": 1,
            "operation": operation,
            "item": item,
            "schema_id": schema_id,
            "input_digest": binding[1],
            "provenance": provenance,
            "created_ms": now,
            "payload": encoded,
            "state": State.PENDING.value,
            "sequence": 0,
            "deadline_ms": None,
            "owner": None,
            "attempts": [],
            "deliveries": [],
            "ver": 1,
        }
        # One watched transaction creates authority and the legacy-compatible queue projection.
        pipe = self.client.pipeline(transaction=True)
        try:
            operation_key = self.ops_key
            lock_key = self._operation_lock_key(operation)
            pipe.watch(lock_key)
            current = pipe.hget(operation_key, operation)
            if current is not None:
                existing = json.loads(current)
                if (
                    existing["schema_id"],
                    existing["input_digest"],
                    existing["provenance"],
                ) != binding:
                    raise ValueError("operation already bound to a different input")
                return existing["item"]
            pipe.multi()
            pipe.hset(operation_key, operation, self._encode(doc))
            pipe.incr(lock_key)
            pipe.zadd(self.items_key, {operation: 0})
            pipe.hset(
                self.adapter._key("payload", item_id=item),
                mapping={
                    "payload": encoded,
                    "queue_name": self.queue,
                    "state": "PENDING",
                    "recovery": "v1",
                    "operation": operation,
                },
            )
            pipe.hset(
                self.adapter._key("timestamps", item_id=item),
                "created_at",
                time.strftime("%Y-%m-%dT%H:%M:%S+00:00", time.gmtime()),
            )
            pipe.lpush(self.adapter._key("pending"), item)
            pipe.set(f"origin:{item}", self.queue)
            pipe.execute()
            return item
        except Exception as exc:
            if exc.__class__.__name__ == "WatchError":
                try:
                    existing = self._get(operation)
                except KeyError:
                    raise ClaimRejected("concurrent recovery submit") from None
                if (
                    existing["schema_id"],
                    existing["input_digest"],
                    existing["provenance"],
                ) != binding:
                    raise ValueError("operation already bound to a different input") from None
                return existing["item"]
            raise
        finally:
            pipe.reset()

    def claim(self, operation: str, owner: str, *, lease_seconds: int) -> WorkItemClaim:
        validate_owner(owner)
        validate_lease(lease_seconds)
        old = self._get(_key(operation))
        if old["state"] != State.PENDING.value:
            raise ClaimRejected("operation is not queued")
        now = self._now_ms()
        seq = old["sequence"] + 1
        new = dict(
            old,
            state=State.IN_PROGRESS.value,
            sequence=seq,
            owner=owner,
            deadline_ms=now + lease_seconds * 1000,
            attempts=old["attempts"]
            + [{"sequence": seq, "owner": owner, "outcome": None, "resolved": False}],
            ver=old["ver"] + 1,
        )
        pipe = self.client.pipeline(transaction=True)
        try:
            operation_key = self.ops_key
            lock_key = self._operation_lock_key(operation)
            pipe.watch(lock_key)
            cur = pipe.hget(operation_key, operation)
            if cur is None or json.loads(cur) != old:
                raise ClaimRejected("operation changed")
            pipe.multi()
            pipe.hset(operation_key, operation, self._encode(new))
            pipe.incr(lock_key)
            pipe.lrem(self.adapter._key("pending"), 1, old["item"])
            pipe.lpush(self.adapter._key("processing"), old["item"])
            pipe.hset(
                self.adapter._key("timestamps", item_id=old["item"]),
                "reserved_at",
                time.strftime("%Y-%m-%dT%H:%M:%S+00:00", time.gmtime()),
            )
            pipe.hset(self.adapter._key("payload", item_id=old["item"]), "state", "RESERVED")
            pipe.execute()
            return WorkItemClaim(old["item"], owner, seq)
        except Exception as exc:
            if exc.__class__.__name__ == "WatchError":
                raise ClaimRejected("concurrent claim") from None
            raise
        finally:
            pipe.reset()

    def read_input(self, claim: WorkItemClaim) -> JSONType:
        return json.loads(self._find_claim(claim)["payload"])

    def renew(self, claim: WorkItemClaim, *, lease_seconds: int) -> None:
        validate_lease(lease_seconds)
        old = self._find_claim(claim)
        self._claim_transition(claim, old, lease_seconds=lease_seconds)

    def _find_claim(self, claim: WorkItemClaim) -> dict:
        if not isinstance(claim, WorkItemClaim):
            raise ClaimRejected("typed claim required")
        operation = self.client.hget(
            self.adapter._key("payload", item_id=claim.item_id), "operation"
        )
        if operation is None:
            raise ClaimRejected("claim missing")
        doc = self._get(self.adapter._decode(operation))
        if doc["item"] != claim.item_id:
            raise ClaimRejected("claim index mismatch")
        if (
            doc["sequence"] != claim.epoch
            or doc["owner"] != claim.owner_id
            or doc["state"] != State.IN_PROGRESS.value
        ):
            raise ClaimRejected("claim superseded")
        if doc["deadline_ms"] <= self._now_ms():
            raise ClaimRejected("claim expired")
        return doc

    def _claim_transition(
        self,
        claim: WorkItemClaim,
        old: dict,
        *,
        lease_seconds: int | None = None,
        outcome: Outcome | None = None,
    ) -> None:
        operation = old["operation"]
        new = json.loads(self._encode(old))
        new["ver"] += 1
        if outcome is None:
            new["deadline_ms"] = 0  # Redis replaces this with its own clock.
        else:
            new["state"] = State.DONE.value if outcome.category == "success" else State.FAILED.value
            new["deadline_ms"] = None
            new["owner"] = None
            attempt = new["attempts"][-1]
            attempt["outcome"] = outcome.__dict__
            attempt["at_ms"] = 0  # Redis replaces this with its own clock.
        new_raw = self._encode(new)
        result = self.client.eval(
            """local raw = redis.call('HGET', KEYS[1], ARGV[1])
               if not raw then return 0 end
               local doc = cjson.decode(raw)
               local t = redis.call('TIME')
               local now = tonumber(t[1]) * 1000 + math.floor(tonumber(t[2]) / 1000)
               if doc.state ~= 'IN_PROGRESS' or doc.owner ~= ARGV[2]
                  or doc.sequence ~= tonumber(ARGV[3]) or doc.ver ~= tonumber(ARGV[4]) then return 0 end
               if tonumber(doc.deadline_ms) <= now then return -1 end
               local replacement = ARGV[5]
               local state
               if tonumber(ARGV[6]) > 0 then
                 local deadline = now + tonumber(ARGV[6]) * 1000
                 replacement = string.gsub(replacement, '"deadline_ms":0', '"deadline_ms":' .. deadline)
                 state = 'RESERVED'
               else
                 replacement = string.gsub(replacement, '"at_ms":0', '"at_ms":' .. now)
                 state = ARGV[7]
               end
               redis.call('HSET', KEYS[1], ARGV[1], replacement)
               redis.call('INCR', KEYS[8])
               if tonumber(ARGV[6]) > 0 then
                 redis.call('HSET', KEYS[3], 'state', state)
                 redis.call('HSET', KEYS[7], 'reserved_at', ARGV[8])
               else
                 redis.call('LREM', KEYS[2], 0, ARGV[9]); redis.call('HSET', KEYS[3], 'state', state)
                 redis.call('SET', KEYS[4], state); redis.call('HSET', KEYS[7], 'released_at', ARGV[8])
                 if state == 'COMPLETED' then
                   redis.call('SADD', KEYS[5], ARGV[9]); redis.call('SREM', KEYS[6], ARGV[9])
                 else
                   redis.call('SADD', KEYS[6], ARGV[9]); redis.call('SREM', KEYS[5], ARGV[9])
                 end
               end
               return 1""",
            8,
            self.ops_key,
            self.adapter._key("processing"),
            self.adapter._key("payload", item_id=claim.item_id),
            self.adapter._key("state", item_id=claim.item_id),
            self.adapter._key("done"),
            self.adapter._key("failed"),
            self.adapter._key("timestamps", item_id=claim.item_id),
            self._operation_lock_key(operation),
            operation,
            claim.owner_id,
            claim.epoch,
            old["ver"],
            new_raw,
            lease_seconds or 0,
            State.DONE.value if outcome and outcome.category == "success" else State.FAILED.value,
            time.strftime("%Y-%m-%dT%H:%M:%S+00:00", time.gmtime()),
            claim.item_id,
        )
        if result != 1:
            raise ClaimRejected("claim changed or expired")

    def finish(self, claim: WorkItemClaim, outcome: Outcome) -> None:
        if not isinstance(outcome, Outcome):
            raise ValueError("typed outcome required")
        old = self._find_claim(claim)
        self._claim_transition(claim, old, outcome=outcome)

    @staticmethod
    def _outcome(value: dict | None) -> Outcome | None:
        return Outcome(**value) if value else None

    def history(self, operation: str) -> tuple[AttemptResult, ...]:
        doc = self._get(_key(operation))
        results = []
        for a in doc["attempts"]:
            if a["outcome"]:
                results.append(
                    AttemptResult(a["sequence"], a["resolved"], Outcome(**a["outcome"]), a["owner"])
                )
            if a.get("resolution"):
                results.append(
                    AttemptResult(a["sequence"], True, Outcome(**a["resolution"]), a["owner"])
                )
        return tuple(results)

    def _plan(self, doc: dict, now: int | None = None) -> Plan:
        attempt = next(
            (a for a in reversed(doc["attempts"]) if a["sequence"] == doc["sequence"]), None
        )
        outcome = (
            self._outcome(attempt.get("resolution") or attempt["outcome"]) if attempt else None
        )
        current_delivery = next(
            (d for d in reversed(doc["deliveries"]) if d["sequence"] == doc["sequence"]), None
        )
        if doc["state"] == State.PENDING.value:
            outcome = current_delivery = None
        published = current_delivery is not None
        ack = current_delivery.get("ack") if current_delivery else None
        failures = current_delivery.get("failures", 0) if current_delivery else 0
        superseded = sum(
            1
            for delivery in doc["deliveries"]
            if delivery["sequence"] < doc["sequence"]
            or (delivery["sequence"] == doc["sequence"] and doc["state"] == State.PENDING.value)
        )
        current = current_delivery if published else {}
        now = self._now_ms() if now is None else now
        row = {
            "category": outcome.category if outcome else None,
            "stage": outcome.stage if outcome else None,
            "effect": outcome.effect if outcome else None,
            "digest": outcome.receipt if outcome else None,
            "state": doc["state"],
            "delivery": current.get("id"),
            "claim_deadline_ms": doc["deadline_ms"],
            "claim_epoch": doc["sequence"],
            "created_ms": doc["created_ms"],
            "at_ms": attempt.get("at_ms", now) if attempt else now,
            "ack": ack,
            "failures": failures,
            "item": doc["item"],
            "attempts": sum(a["owner"] is not None for a in doc["attempts"]),
            "schema_id": doc["schema_id"],
            "input_digest": doc["input_digest"],
            "provenance": doc["provenance"],
            "superseded": superseded,
        }
        return _plan_from_row(self.queue, doc["operation"], row, self.policy, now)

    def plan(self, operation: str) -> Plan:
        return self._plan(self._get(_key(operation)))

    def _check(self, plan: Plan) -> dict:
        doc = self._get(plan.operation)
        if self._plan(doc) != plan:
            raise ClaimRejected("review snapshot changed")
        return doc

    def retry(self, plan: Plan) -> bool:
        if plan.version != 1 or plan.queue != self.queue or plan.action != "retry":
            raise ClaimRejected("reviewed eligible retry required")
        old = self._get(_key(plan.operation))

        def already_retried(doc):
            return doc["item"] == plan.item and any(
                receipt["sequence"] == plan.sequence for receipt in doc.get("retry_receipts", ())
            )

        if already_retried(old):
            return False
        if self._plan(old) != plan:
            raise ClaimRejected("review snapshot changed")
        new = json.loads(self._encode(old))
        new.update(state=State.PENDING.value, deadline_ms=None, owner=None, ver=old["ver"] + 1)
        new.setdefault("retry_receipts", []).append({"sequence": plan.sequence, "at_ms": 0})
        new_raw = self._encode(new)
        result = self.client.eval(
            """local raw = redis.call('HGET', KEYS[1], ARGV[1])
               if not raw then return 0 end
               local doc = cjson.decode(raw)
               local t = redis.call('TIME')
               local now = tonumber(t[1]) * 1000 + math.floor(tonumber(t[2]) / 1000)
               if doc.ver ~= tonumber(ARGV[2]) or doc.sequence ~= tonumber(ARGV[3])
                  or doc.state ~= 'FAILED' then return 0 end
               local attempt = doc.attempts[#doc.attempts]
               local result = attempt and (attempt.resolution or attempt.outcome) or nil
               if not result or (result.category ~= 'application' and result.category ~= 'infrastructure')
                  or (result.effect ~= 'failed' and result.effect ~= 'not_attempted') then return 0 end
               if doc.sequence >= tonumber(ARGV[4]) or now - tonumber(doc.created_ms) > tonumber(ARGV[5]) then return 0 end
               if now < tonumber(attempt.at_ms) + tonumber(ARGV[6]) then return 0 end
               local stages = cjson.decode(ARGV[7]); local eligible = false
               for _, stage in ipairs(stages) do if result.stage == stage then eligible = true end end
               if not eligible then return 0 end
               local replacement = string.gsub(ARGV[8], '"at_ms":0', '"at_ms":' .. now)
               redis.call('HSET', KEYS[1], ARGV[1], replacement)
               redis.call('INCR', KEYS[6])
               redis.call('LREM', KEYS[2], 0, ARGV[9]); redis.call('LPUSH', KEYS[2], ARGV[9])
               redis.call('SREM', KEYS[3], ARGV[9]); redis.call('SREM', KEYS[4], ARGV[9])
               redis.call('HSET', KEYS[5], 'state', 'PENDING')
               return 1""",
            6,
            self.ops_key,
            self.adapter._key("pending"),
            self.adapter._key("done"),
            self.adapter._key("failed"),
            self.adapter._key("payload", item_id=old["item"]),
            self._operation_lock_key(plan.operation),
            plan.operation,
            old["ver"],
            plan.sequence,
            self.policy.max_attempts,
            self.policy.max_age_seconds * 1000,
            self.policy.delay_seconds * 1000,
            json.dumps(self.policy.stages),
            new_raw,
            old["item"],
        )
        if result != 1:
            if already_retried(self._get(plan.operation)):
                return False
            raise ClaimRejected("retry snapshot changed or retry budget expired")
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
        old = self._check(plan)
        # The attempt rows are nested mutable dictionaries; copy them before
        # adding resolution evidence so the watched comparison uses the exact
        # persisted snapshot.
        new = json.loads(self._encode(old))
        new["ver"] += 1
        attempt = next(a for a in new["attempts"] if a["sequence"] == plan.sequence)
        attempt.update(resolution=evidence.outcome.__dict__, at_ms=self._now_ms())
        new["state"] = (
            State.DONE.value if evidence.outcome.category == "success" else State.FAILED.value
        )
        new["owner"] = None
        new["deadline_ms"] = None
        self._replace_snapshot(plan, old, new)

    def _replace_snapshot(
        self, plan: Plan, old: dict, new: dict, extra: Callable | None = None
    ) -> None:
        pipe = self.client.pipeline(transaction=True)
        try:
            operation_key = self.ops_key
            lock_key = self._operation_lock_key(plan.operation)
            pipe.watch(lock_key)
            raw = pipe.hget(operation_key, plan.operation)
            if raw is None or json.loads(raw) != old:
                raise ClaimRejected("review snapshot changed")
            pipe.multi()
            pipe.hset(operation_key, plan.operation, self._encode(new))
            pipe.incr(lock_key)
            if extra:
                extra(pipe)
            else:
                pipe.lrem(self.adapter._key("processing"), 0, old["item"])
                pipe.lrem(self.adapter._key("pending"), 0, old["item"])
                pipe.hset(
                    self.adapter._key("payload", item_id=old["item"]),
                    "state",
                    "COMPLETED" if new["state"] == State.DONE.value else "FAILED",
                )
                pipe.set(self.adapter._key("state", item_id=old["item"]), new["state"])
                pipe.hset(
                    self.adapter._key("timestamps", item_id=old["item"]),
                    "released_at",
                    time.strftime("%Y-%m-%dT%H:%M:%S+00:00", time.gmtime()),
                )
                if new["state"] == State.DONE.value:
                    pipe.sadd(self.adapter._key("done"), old["item"])
                else:
                    pipe.sadd(self.adapter._key("failed"), old["item"])
                if new["state"] == State.DONE.value:
                    pipe.srem(self.adapter._key("failed"), old["item"])
                else:
                    pipe.srem(self.adapter._key("done"), old["item"])
            pipe.execute()
        except Exception as exc:
            if exc.__class__.__name__ == "WatchError":
                raise ClaimRejected("review snapshot changed") from None
            raise
        finally:
            pipe.reset()

    def cancel(self, plan: Plan) -> None:
        old = self._check(plan)
        if plan.action != "queued":
            raise ClaimRejected("only queued work may be cancelled")
        import hashlib

        digest = (
            "sha256:" + hashlib.sha256(f"{plan.item}:{plan.sequence}:cancel".encode()).hexdigest()
        )
        outcome = Outcome("cancelled", "queue", "not_attempted", digest)
        new = dict(
            old,
            sequence=old["sequence"] + 1,
            state=State.FAILED.value,
            ver=old["ver"] + 1,
            attempts=old["attempts"]
            + [
                {
                    "sequence": old["sequence"] + 1,
                    "owner": None,
                    "outcome": outcome.__dict__,
                    "resolved": False,
                    "at_ms": self._now_ms(),
                }
            ],
        )
        self._replace_snapshot(plan, old, new)

    def publish(self, plan: Plan) -> str:
        old = self._get(plan.operation)
        current = self._plan(old)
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
        prior = next((d for d in old["deliveries"] if d["sequence"] == plan.sequence), None)
        if prior:
            return prior["id"]
        delivery = str(uuid4())
        entry = {
            "id": delivery,
            "sequence": plan.sequence,
            "outcome": plan.outcome.__dict__,
            "ack": None,
            "failures": 0,
        }
        new = dict(old, deliveries=old["deliveries"] + [entry], ver=old["ver"] + 1)

        def add_delivery(pipe):
            pipe.hset(self.outbox_key, delivery, json.dumps({"operation": plan.operation, **entry}))
            pipe.incr(self._delivery_lock_key(delivery))
            pipe.zadd(self._delivery_index(), {delivery: 0})

        try:
            self._replace_snapshot(plan, old, new, add_delivery)
        except ClaimRejected:
            current = self._get(plan.operation)
            prior = next((d for d in current["deliveries"] if d["sequence"] == plan.sequence), None)
            if (
                prior is not None
                and current["sequence"] == plan.sequence
                and current["state"] == plan.state
            ):
                return prior["id"]
            raise
        return delivery

    def repair_publications(self, plans: Sequence[Plan]) -> tuple[RepairReceipt, ...]:
        _bounded(len(plans), 0, 100)
        out = []
        for plan in plans:
            try:
                if self.plan(plan.operation) != plan:
                    out.append(RepairReceipt(plan.operation, "changed"))
                    continue
                if (
                    not plan.outcome
                    or plan.outcome.effect == "unknown"
                    or plan.state not in (State.DONE.value, State.FAILED.value)
                ):
                    out.append(RepairReceipt(plan.operation, "ineligible"))
                    continue
                delivery = self.publish(plan)
                checked = self.delivery(delivery)
                if not checked.current or checked.outcome != plan.outcome:
                    out.append(RepairReceipt(plan.operation, "changed", delivery))
                    continue
                out.append(
                    RepairReceipt(
                        plan.operation, "unchanged" if plan.published else "published", delivery
                    )
                )
            except (KeyError, ClaimRejected):
                out.append(RepairReceipt(plan.operation, "changed"))
            except Exception:
                out.append(RepairReceipt(plan.operation, "storage_error"))
        return tuple(out)

    def pending_deliveries(self, *, after: str = "", limit: int = 100) -> list[str]:
        limit = _bounded(limit, 1, 100)
        if after:
            after = _key(after)
        if not self.client.exists(self._delivery_index()):
            return []
        return [
            self.adapter._decode(x)
            for x in self.client.zrangebylex(
                self._delivery_index(), f"({after}" if after else "-", "+", start=0, num=limit
            )
        ]

    def _delivery_index(self) -> str:
        return f"{self.prefix}:pending"

    def delivery(self, delivery: str) -> Delivery:
        records = self.client.eval(
            """local row = redis.call('HGET', KEYS[1], ARGV[1])
               if not row then return {} end
               return {row, redis.call('HGET', KEYS[2], cjson.decode(row).operation)}""",
            2,
            self.outbox_key,
            self.ops_key,
            _key(delivery),
        )
        if not records:
            raise KeyError("delivery missing")
        row, operation = (json.loads(raw) for raw in records)
        return Delivery(
            delivery,
            row["operation"],
            row["sequence"],
            Outcome(**row["outcome"]),
            row.get("ack"),
            row["failures"],
            operation["sequence"] == row["sequence"]
            and operation["state"] in (State.DONE.value, State.FAILED.value),
        )

    def delivery_failed(self, delivery: str) -> None:
        pipe = self.client.pipeline(transaction=True)
        try:
            delivery_key = _key(delivery)
            delivery_lock = self._delivery_lock_key(delivery_key)
            row_key_raw = self.client.hget(self.outbox_key, delivery_key)
            if row_key_raw is None:
                raise KeyError("delivery missing")
            operation = json.loads(row_key_raw)["operation"]
            operation_key = self.ops_key
            lock_key = self._operation_lock_key(operation)
            pipe.watch(delivery_lock, lock_key)
            raw = pipe.hget(self.outbox_key, delivery_key)
            if raw is None:
                raise KeyError("delivery missing")
            row = json.loads(raw)
            if row.get("ack") is not None:
                return
            doc_raw = pipe.hget(operation_key, operation)
            if doc_raw is None:
                raise KeyError("operation missing")
            doc = json.loads(doc_raw)
            row["failures"] += 1
            for item in doc["deliveries"]:
                if item["id"] == delivery:
                    item["failures"] = row["failures"]
            doc["ver"] += 1
            pipe.multi()
            pipe.hset(self.outbox_key, delivery_key, json.dumps(row))
            pipe.incr(delivery_lock)
            pipe.hset(operation_key, operation, self._encode(doc))
            pipe.incr(lock_key)
            pipe.execute()
        except Exception as exc:
            if exc.__class__.__name__ == "WatchError":
                raise ClaimRejected("delivery changed") from None
            raise
        finally:
            pipe.reset()

    def _delivery_row(self, delivery: str) -> dict:
        raw = self.client.hget(self.outbox_key, _key(delivery))
        if raw is None:
            raise KeyError("delivery missing")
        return json.loads(raw)

    def ack(self, delivery: str, receipt: str) -> None:
        _digest(receipt)
        pipe = self.client.pipeline(transaction=True)
        try:
            delivery_key = _key(delivery)
            delivery_lock = self._delivery_lock_key(delivery_key)
            row_key_raw = self.client.hget(self.outbox_key, delivery_key)
            if row_key_raw is None:
                raise KeyError("delivery missing")
            operation = json.loads(row_key_raw)["operation"]
            operation_key = self.ops_key
            lock_key = self._operation_lock_key(operation)
            pipe.watch(delivery_lock, lock_key)
            raw = pipe.hget(self.outbox_key, delivery_key)
            if raw is None:
                raise KeyError("delivery missing")
            row = json.loads(raw)
            if row.get("ack") == receipt:
                return
            if row.get("ack") is not None:
                raise ClaimRejected("conflicting downstream receipt")
            doc_raw = pipe.hget(operation_key, operation)
            if doc_raw is None:
                raise KeyError("operation missing")
            doc = json.loads(doc_raw)
            row["ack"] = receipt
            for item in doc["deliveries"]:
                if item["id"] == delivery:
                    item["ack"] = receipt
            doc["ver"] += 1
            pipe.multi()
            pipe.hset(self.outbox_key, delivery_key, json.dumps(row))
            pipe.incr(delivery_lock)
            pipe.hset(operation_key, operation, self._encode(doc))
            pipe.incr(lock_key)
            pipe.zrem(self._delivery_index(), delivery)
            pipe.execute()
        except Exception as exc:
            if exc.__class__.__name__ == "WatchError":
                try:
                    latest = self._delivery_row(delivery)
                except KeyError:
                    raise ClaimRejected("delivery changed") from None
                if latest.get("ack") == receipt:
                    return
                raise ClaimRejected("delivery changed") from None
            raise
        finally:
            pipe.reset()

    def _page(self, after: str, limit: int) -> tuple[Plan, ...]:
        # The index, operation documents and evaluation time share one Redis command.
        result = self.client.eval(
            """local keys = redis.call('ZRANGEBYLEX', KEYS[1], ARGV[1], '+', 'LIMIT', 0, ARGV[2])
               local rows = {}
               if #keys > 0 then rows = redis.call('HMGET', KEYS[2], unpack(keys)) end
               return {redis.call('TIME'), rows}""",
            2,
            self.items_key,
            self.ops_key,
            f"({_key(after)}" if after else "-",
            limit,
        )
        (seconds, micros), rows = result
        now = int(seconds) * 1000 + int(micros) // 1000
        return tuple(self._plan(json.loads(row), now) for row in rows)

    def page(self, *, after: str = "", limit: int = 100) -> tuple[Plan, ...]:
        return self._page(after, _bounded(limit, 1, 100))

    def reconcile(self, expected: Sequence[str], *, minimum_success: int = 0) -> Accounting:
        return _account_batch(expected, minimum_success, lambda: self._page("", 101))
