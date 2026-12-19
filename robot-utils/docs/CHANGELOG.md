# Changelog

## actions-robot-utils-0.1.0 (unreleased)

- Add independently installable `actions-robot-utils` package under `actions.robot_utils` without shipping a root `actions/__init__.py`.
- Provide configurable `Redactor` / `mask_id`, escaped `RobotLog` entries, opt-in screenshot capture, `ProgressTracker`, and scoped `runtime_logging()`.
- Provide optional `[work-items]` extra (`require_payload`, `translate_errors`) while preserving `WorkItemException`, `EmptyQueue`, and `ClaimRejected` signals (using the public `actions.work_items.ClaimRejected` export on `>=0.6.1` with fallback for published `0.6.0`) and leaving release/retry/recovery authority with `actions-work-items`.
