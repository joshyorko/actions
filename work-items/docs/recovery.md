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
| PostgreSQL fenced adapter, Redis, MongoDB, AWS DocumentDB, File, Yorko, custom adapters | Opening the recovery API raises `NotImplementedError`. Their existing queue contracts are independent. |
| Managed Runtime | Run admission, scoped SQL, review, cancellation and publication remain Runtime-owned. Runtime 1.2.0 declares SDK `>=0.5.0,<0.6.0`. Install this standalone candidate in a separate worker environment. |

## Run and repair

Run the [offline example](../examples/recover_operation.py) with the installed wheel.
It creates a temporary database, joins an interrupted worker, verifies the synthetic
destination receipt, repairs publication and resumes delivery after restart.

1. Call `RecoveryQueue(SQLiteAdapter(...))` on a new named queue. Supply a stable business key to `submit` with a JSON payload, schema ID, optional validator, and optional digest referencing independently retained provenance or attachments. Reuse the same key on a duplicate submission. Conflicting input is rejected. Use opaque non-sensitive keys and stage labels.
2. Claim the operation with a canonical worker UUID and lease. Read input through the adapter and renew during work. Record a typed `Outcome` with the digest of retained evidence. The worker owns its receipt validation. A possible external effect with no final receipt calls for `unknown`.
3. Review `plan(key)` or walk `page(after=last.operation, limit=...)`. Apply `retry(reviewed)` only to eligible infrastructure/application failures with safe effect evidence. Policy controls stages, age, attempt count and minimum delay. Requeue and the unique replay intent commit together. The next claim advances the item's fence. The prior attempt remains in `history`. Repeating a committed retry returns false.
4. For an expired claim or unknown effect, supply `resolve(reviewed, probe)` with a trusted probe that verifies the **exact operation and attempt**, establishes final inactivity, and returns a conclusive effect receipt. A momentary “not running” observation cannot establish final inactivity if the host may restart the same attempt. Keep ambiguous work in review. Queue cancellation requires a reviewed pending item. A heartbeat, claim, or another resolution invalidates a stale review.
5. Run `reconcile(expected, minimum_success=1)` before and after repair. Reports cover at most 100 expected entries and 100 stored operations per batch, including duplicates, missing results, unexpected keys, expired claims, historical publications and delivery failures. All failed operations can be fully accounted for. Acknowledgment and success have independent counts. Set the success minimum to zero to disable the success threshold.
6. Pass reviewed plans to `repair_publications`. Each row returns a repair receipt, including stale snapshots, rejected input and storage failures. Publication creates one durable delivery per item and attempt. Workers page through `pending_deliveries`, read the redacted `delivery(id)`, and record `delivery_failed` or `ack(id, receipt_digest)`. Delivery workers may race or crash after sending. The destination must deduplicate by delivery ID **and** conditionally accept increasing attempt sequence for the same operation. Old unacknowledged projections remain inspectable and deliverable with `current=False`. Restart paging at the beginning for subsequent polling rounds.

The SDK retains input and receipt bindings locally. Operator reports include opaque IDs, schema labels and digests. Applications retain raw receipts and enforce the security of their database and files. A digest alone cannot prove a remote effect. No automatic artifact purge or remote side-effect guarantee is provided.

## Migration and rollback

Ordinary use continues to write SQLite schema 6. First enrollment transactionally adds versioned ledger tables, indexes and marker 7 in the same database. An enrollment attempt on a populated queue rolls back. Independent identity per queue and monotonic claim epoch determine authority. When an unknown outcome is resolved, the immutable verified resolution sorts after the original evidence at that epoch.

Prefer a dedicated database for recovery. Before enrolling an empty queue in an existing database, stop all writers (including prior SDK processes), take a consistent SQLite backup and preserve its associated attachment directory. An old SDK refuses a database opened in format 7. For rollback, quiesce all workers and preserve the complete post-enrollment database, outbox, receipts and files. Run the prior SDK against a separate pre-enrollment backup or the previous dedicated database. Review operations completed after the backup before resuming external effects. Never lower the schema marker or restore a stale queue over newer evidence.
