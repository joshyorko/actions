# Changelog

## 0.6.1 - Unreleased

- Fix ordinary `DocumentDBAdapter` orphan recovery to return only the caller's own transitioned item IDs (`#391`), keeping native fenced recovery distinct.
- Harden explicit SQLite work-item reconciliation and recovery checks.
- Export `ClaimRejected` publicly from `actions.work_items` (and `actions_work_items`).

## 0.6.0 - 2026-12-03

- Add opt-in operation recovery, fenced replay, independent result publication and delivery acknowledgments. Reconcile large batches using bounded, resumable pages. The adapter matrix identifies the qualification status of each persistence engine. See the [candidate contract and rollback procedure](recovery.md).

## 0.5.0 - 2026-11-12

- Add fenced SQLite/PostgreSQL claim, heartbeat and completion contracts with
  independent ownership epochs and explicit reconciliation controls.
- Preserve FileAdapter and existing aliases; managed Runtime Work Items use a
  separate authenticated, negotiated service contract.

## 0.4.4 - 2026-08-13

- Stop shipping `actions/__init__.py`; `actions-core` exclusively owns the root
  package while Work Items contributes only `actions.work_items`.

## 0.4.3 - 2026-08-07

- Keep the public package version aliases synchronized with the built distribution.

## 0.4.2 - 2026-08-07

- Normalize historic Redis naive reservation timestamps as UTC during orphan recovery.
- Preserve Yorko failed-release exception types when the runtime passes its legacy string form.
- Keep contract-port provenance strict while recognizing the documented adapter-neutral failed-release assertion.

## 0.4.1 - 2026-08-07

- Fix FileAdapter direct-file selection so existing files and paths ending in `.json` use the top-level-list representation instead of being passed to directory creation.
- Run the pinned upstream FileAdapter contracts against their real direct paths, preserve sibling attachment references and metadata-only removal, and retain the 0.3.1 directory/envelope representation.
- Accept both upstream and split-field release/add-file call forms in both FileAdapter representations.

## 0.4.0 - 2026-08-07

- Restore the Robocorp Work Items runtime, lifecycle, email, attachment, and canonical `COMPLETED` semantics while preserving all Actions aliases and management helpers.
- Include an incomplete direct top-level-list JSON FileAdapter implementation whose public selector remained unreachable; fixed in 0.4.1.
- Migrate historical custom/current SQLite data transactionally and preserve historical Redis and MongoDB records.
- Add mandatory Redis 7 and MongoDB 7 service-backed release coverage.
- Add the optional experimental Yorko adapter; the official Robocorp Control Room adapter remains excluded.

## 0.3.1 - 2026-08-05

- Fix the tag publication workflow to validate the package version without relying on an undeclared Invoke dependency.
- Supersede the failed pre-publication 0.3.0 tag; no 0.3.0 artifact was accepted by PyPI.

## 0.3.0 - 2026-08-05

- Harden attachment confinement, item-directory validation, and persisted-path checks against traversal and symlink escapes.
- Make SQLite reservation atomic and deterministic with immediate transactions, FIFO ordering, conditional claims, and rollback on errors.
- Preserve valid JSON payload shapes exactly and reject malformed stored JSON.
- Load Work Items privately in Action Server paths to resist project-root shadowing, and seed producer integrations from the server-owned datadir.
- Apply Ruff cleanup compatible with the Python 3.10 floor.
- Add the pinned Dev Container bootstrap and Poetry-based release gate, including strict artifact and clean-wheel alias/version checks.
- Publish complete PyPI documentation covering lifecycle, safety, compatibility, and backend boundaries.
- Redis and MongoDB/DocumentDB remain experimental pending service-backed reliability coverage.

## 0.2.4 - 2026-05-01

- Add `from actions import workitems` as a Robocorp-style module API for `workitems.inputs`, `workitems.outputs`, `item.done()`, and `item.fail(...)` workflows.
- Add `actions_work_items` as an import-safe alias for the hyphenated `actions-work-items` PyPI distribution name.
- Update producer-consumer templates and examples to use the module-shaped workitems API.
- Add regression coverage proving the Robocorp-style interaction loop works through the alias modules.

## 0.2.3 - 2026-05-01

- Add a Redis work item adapter for distributed queues, inline/file-backed attachments, queue stats, and orphan recovery.
- Add a DocumentDB work item adapter with MongoDB-compatible queue storage, GridFS-backed large attachments, queue stats, and file metadata cleanup.
- Add dynamic adapter loading and environment configuration helpers for selecting custom work item backends at runtime.
- Extend SQLite with environment-driven paths, input seeding, output queue creation, queue listing/stats, orphan recovery, normalized state/payload handling, and stricter file errors.
- Bump package version to 0.2.3.

## 0.2.0 - 2025-01-18

- Initial release with robocorp-workitems compatible API
- SQLiteAdapter for local persistent storage
- FileAdapter for Control Room JSON format
- Context manager pattern for automatic release
- Email parsing and glob file patterns
