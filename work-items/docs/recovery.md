# Business operation recovery

## Capability audit at community 35c00c02

Paths below are relative to the repository root. The published baseline was
actions-work-items 0.5.0 and actions-runtime 1.2.0.

| Capability | Baseline | Source | Existing evidence and gap |
|---|---|---|---|
| Inputs, outputs, payloads, parent IDs, attachments and aliases | Existing | `work-items/src/actions/work_items/_workitem.py`, `_context.py` in the same directory | `work-items/tests/work_items_tests/test_workitems_compat_api.py`, `test_attachment_paths.py` in the same directory. An item ID alone cannot identify a business operation. |
| Exclusive ownership, heartbeat, retry budget and verified evidence | Partial | `work-items/src/actions/work_items/_fencing.py`, `_adapters/_sqlite.py`, `_adapters/_postgres_fenced.py` | `work-items/tests/work_items_tests/test_fenced_queue_conformance.py` covers expiry, takeover, rollback and verified live-claim retry. No reviewed retry of a terminal result or immutable business outcome history. |
| Managed Run admission, cancellation, review and mutation receipts | Existing within Runtime | `action_server/src/actions/server/managed_work_items/sql_service.py`, `native_completion.py` in the same directory | `action_server/tests/action_server_tests/test_managed_work_items_mutation_recovery.py` covers duplicate requests, audit rollback and stale claims. Runtime owns authenticated Run state. Standalone SQLite has no Runtime identity or Run authority. |
| Independent result projection, publication repair and delivery acknowledgment | Missing in standalone SDK | `work-items/src/actions/work_items/_adapters/_sqlite.py` (`finish_fenced`) | `work-items/tests/work_items_tests/test_sqlite_fencing.py` covers atomic parent/output completion. An output item does not establish a business-effect receipt or downstream acknowledgment. |
| Batch reconciliation and recommended operator actions | Partial | `work-items/src/actions/work_items/_adapters/_sqlite.py` (`get_queue_stats`) | `work-items/tests/work_items_tests/test_sqlite_adapter.py` covers queue state counts. No comparison with expected distinct identities or success threshold. |
| Service backends | Partial | `work-items/src/actions/work_items/_adapters/_redis.py`, `_docdb.py`, `_postgres_fenced.py` in the same directory | `work-items/tests/work_items_tests/test_persistent_backend_services.py` covers legacy Redis and MongoDB. PostgreSQL has its own fenced schema. None has this recovery ledger. MongoDB testing does not qualify AWS DocumentDB. |
| Remote effect execution, artifact purge, circuit breakers, issue publication | Excluded | Application and operator boundary | Applications own effect probes, deduplication and artifact retention. The ledger has no credentials, external client or destructive cleanup API. |

## Candidate compatibility

| Surface | Contract |
|---|---|
| Local SQLite | One database on a local filesystem with SQLite locking. Each enrolled queue is one batch scope. Operation keys, input bindings and downstream IDs are stable across process restarts. |
| Existing ordinary queues | Continue using their existing producer/consumer and attachment APIs. Raw lifecycle writes to enrolled queues fail closed. Existing items must remain in their original queue. |
| PostgreSQL fenced adapter | Enroll an empty named queue with `open_recovery_queue`. Enrollment transactionally upgrades the fenced schema marker and keeps the item rows authoritative. A dedicated schema backup is required for rollback to the older fenced SDK. |
| MongoDB replica set | Candidate transaction-backed ledger opened through `DocumentDBAdapter`. The local replica-set gate covers competing clients, guarded completion, replay, and enrollment races. Ordinary standalone MongoDB lacks multi-document transactions. |
| Floci DocumentDB fixture | The [local provisioning gate](floci-recovery.md) checks AWS management calls and the discovered MongoDB data path. Standalone MongoDB must refuse recovery enrollment. |
| AWS DocumentDB | Native engine unverified. Use the isolated acceptance procedure below before enabling recovery. |
| Redis | Candidate recovery enrollment requires a standalone primary, AOF with `appendfsync always` and `noeviction`. Fsync must continue during AOF rewrites. The local gate exercises competing clients, an owned process crash and a persistent volume restart. |
| File, Yorko, custom adapters | `open_recovery_queue` raises `NotImplementedError`. Ordinary producer/consumer operations remain available. |
| Managed Runtime | The candidate Runtime's SQL service exposes `service.recovery.read(caller, queue, item_id, after=..., limit=...)` and `service.recovery.mutate(caller, intervention)`. Reads join the existing item, request and audit records under current grants. Reviewed retry and cancel use the canonical service. No standalone enrollment occurs. The published Runtime 1.2.0 excludes SDK 0.6.0rc1; use matching candidate wheels for this composition. |

## Run and repair

Run the [offline example](../examples/recover_operation.py) with the installed wheel.
It creates a temporary database, joins an interrupted worker, verifies the synthetic
destination receipt, repairs publication and resumes delivery after restart.

1. Call `actions.work_items.recovery.open_recovery_queue(adapter)` on an empty named queue. Supply a stable business key to `submit` with a JSON payload, schema ID, optional validator, and optional digest referencing independently retained provenance or attachments. Reuse the same key on a duplicate submission. Conflicting input is rejected. Use opaque non-sensitive keys and stage labels.
2. Claim the operation with a canonical worker UUID and lease. Read the immutable input with `queue.read_input(claim)` and renew during work. Record a typed `Outcome` with the digest of retained evidence. The worker owns its receipt validation. A possible external effect with no final receipt calls for `unknown`.
3. Review `plan(key)` or walk `page(after=last.operation, limit=...)`. Apply `retry(reviewed)` only to eligible infrastructure/application failures with safe effect evidence. Policy controls stages, age, attempt count and minimum delay. Requeue and the unique replay intent commit together. The next claim advances the item's fence. The prior attempt remains in `history`. Repeating a committed retry returns false.
4. For an expired claim or unknown effect, supply `resolve(reviewed, probe)` with a trusted probe that verifies the **exact operation and attempt**, establishes final inactivity, and returns a conclusive effect receipt. A momentary “not running” observation cannot establish final inactivity if the host may restart the same attempt. Keep ambiguous work in review. Queue cancellation requires a reviewed pending item. A heartbeat, claim, or another resolution invalidates a stale review.
5. Run `reconcile(expected, minimum_success=1)` before and after repair. This convenience report covers one page of up to 100 operations. For larger batches use the checkpointed accounting procedure below. Reports include duplicates, missing results, unexpected keys, expired claims, historical publications and delivery failures. All failed operations can be fully accounted for. Acknowledgment and success have independent counts. Set the success minimum to zero to disable the success threshold.
6. Pass reviewed plans to `repair_publications`. Each row returns a repair receipt, including stale snapshots, rejected input and storage failures. Publication creates one durable delivery per item and attempt. Workers page through `pending_deliveries`, read the redacted `delivery(id)`, and record `delivery_failed` or `ack(id, receipt_digest)`. Delivery workers may race or crash after sending. The destination must deduplicate by delivery ID **and** conditionally accept increasing attempt sequence for the same operation. Old unacknowledged projections remain inspectable and deliverable with `current=False`. Restart paging at the beginning for subsequent polling rounds.

The SDK retains input and receipt bindings locally. Operator reports include opaque IDs, schema labels and digests. Applications retain raw receipts and enforce the security of their database and files. A digest alone cannot prove a remote effect. No automatic artifact purge or remote side-effect guarantee is provided.

## Migration and rollback

Ordinary use continues to write SQLite schema 6. First enrollment transactionally adds versioned ledger tables, indexes and marker 7 in the same database. An enrollment attempt on a populated queue rolls back. Independent identity per queue and monotonic claim epoch determine authority. When an unknown outcome is resolved, the immutable verified resolution sorts after the original evidence at that epoch.

Prefer a dedicated database for recovery. Before enrolling an empty queue in an existing database, stop all writers (including prior SDK processes), take a consistent SQLite backup and preserve its associated attachment directory. An old SDK refuses a database opened in format 7. For rollback, quiesce all workers and preserve the complete post-enrollment database, outbox, receipts and files. Run the prior SDK against a separate pre-enrollment backup or the previous dedicated database. Review operations completed after the backup before resuming external effects. Never lower the schema marker or restore a stale queue over newer evidence.

For PostgreSQL, stop older clients and retain the dedicated fenced schema and its
data before enrollment. The schema marker advances for the entire schema.
For MongoDB and Redis, use a fresh named queue, quiesce all older clients, and
back up the database and attachment store together. Both engines bind the first
SDK writer to one lifecycle mode. A legacy namespace stays legacy after the last
item is removed. Older MongoDB/Redis clients and raw database clients can bypass
these guards. Restrict database writes to the enrolled SDK clients and retain
the authority markers across restarts and backups.

Redis requires the qualified persistence settings throughout operation. Restrict
configuration and administrative commands, including eviction, flush, expiration,
replica promotion and persistence changes. Its single-primary guarantee covers
a process restart on the same durable volume. Disk loss, rollback to a stale
snapshot, asynchronous replica failover and external delivery without destination
deduplication need operator reconciliation. To roll back on any backend, stop
workers and consumers, retain the new ledger and separately restore the old
scope. Compare post-backup receipts before reenabling effects.

### Accounting across pages

Use `actions.work_items.reconciliation.reconcile_page` for batches of any size.
Supply an offset-based reader of an immutable, sorted expected manifest and a
keyset reader of the operation ledger. Persist the returned checkpoint together
with each page of findings. The final page reports aggregate completeness and
applies the success threshold. A malformed manifest entry contributes a count
without disclosing its contents. Duplicates crossing page boundaries are counted.

For SQLite or PostgreSQL, keep one `with queue.accounting_snapshot() as read` block around
the scan. That snapshot expires when the transaction ends. After restart use a
durable immutable snapshot, or restart the scan. For resumable operation, the
revision callback must identify both the manifest and the exact ledger cut,
including the queue scope. A host can provide immutable inputs or quiesce all
writers across the scan. Supplying a constant label while the ledger changes
invalidates accounting. A changed revision rejects the checkpoint. Memory and
reader requests are bounded by page size (1–100).

### AWS DocumentDB qualification gate

AWS documents multi-document transactions on DocumentDB 4.0 and later, a
one-minute transaction limit, a transaction log under 32 MB, pre-existing
collections and no cursors within transactions. Retryable write and commit
behavior depends on engine version, including changes at 8.0.2. A MongoDB
replica-set receipt alone cannot qualify these paths. An authorized isolated
DocumentDB gate must record engine/driver versions, TLS/connection options,
command and index support, concurrent lease contention, rollback, primary
failover and ambiguous commit/ack replay against the same recovery contract.
No hosted database is needed to run local SDK tests.
[AWS transaction constraints](https://docs.aws.amazon.com/documentdb/latest/developerguide/transactions.html)

FileAdapter rewrites the input/output JSON files and stores attachments separately.
Neither representation provides an atomic conditional commit across a claim,
result and replay intent. Yorko's payload PATCH and output POST have separate
HTTP commit boundaries. Custom runtime adapters implement item-level operations
without a transaction or compare-and-swap contract. Preserve these adapters'
ordinary producer/consumer paths; reject recovery enrollment on them.

For native DocumentDB, serialize index builds per collection, qualify reads
against the current primary, and check retry settings against the chosen engine
version. Record the driver's response to primary failover during commit, then
read back the operation, epoch and receipt by stable identity before retrying.
[AWS functional differences](https://docs.aws.amazon.com/documentdb/latest/developerguide/functional-differences.html)

#### Owner-run native acceptance

Use a disposable native cluster in an isolated test account only after its owner
authorizes the cluster, costs, backups and failover. Record the candidate wheel
SHA-256, engine patch level, topology and PyMongo version. Keep the connection
string, credentials and customer data out of receipts. The direct MongoDB and
Floci gates run locally and do not perform this procedure.

1. Use TLS certificate validation with the current AWS CA, the cluster writer
   endpoint, primary read preference and the connection settings documented for
   that engine. Check the exact retryable-write and session options. Limit the
   test principal to a fresh synthetic database and its required collections.
2. With older writers stopped, create a backup, initialize indexes sequentially
   and enroll an empty queue. Attempt enrollment on a separate populated queue.
   Verify rejection preserves its items. Try the old client against a copy to
   establish its actual migration boundary.
3. Exercise the shared lifecycle in `test_recovery_conformance.py`: two clients
   compete for one operation, crash at reservation and effect boundaries, reject
   the old fence, resolve only against a confirmed receipt, then publish, lose
   the delivery acknowledgment and replay. Confirm one accepted external effect,
   one downstream identity per epoch and both original and resolved history.
4. Compare at least 111 distinct identities with an immutable sorted manifest
   across multiple pages. Include a duplicate crossing a page boundary, a
   missing key, an unexpected key and an all-failed batch. Apply reviewed repair,
   recheck accounting and verify that a changed plan rejects the mutation.
5. During an owner-controlled primary failover, interrupt a commit and separately
   a delivery acknowledgment. Reconnect through the writer endpoint and read
   back the immutable operation, replay and delivery identities. Keep ambiguous
   effects in review. Record elapsed transaction time, command errors and
   recovered counts. A server version, successful ping or replica-set simulation
   alone cannot qualify these behaviors.
6. Quiesce the synthetic writers. Preserve the post-run ledger and acknowledged
   downstream IDs, restore the backup to a separate test database, and reconcile
   the interval before resuming. Remove only the named disposable resources.
   Record which cells passed, failed or were untested for that engine version.

[AWS connection and failover guidance](https://docs.aws.amazon.com/documentdb/latest/developerguide/failover.html)
