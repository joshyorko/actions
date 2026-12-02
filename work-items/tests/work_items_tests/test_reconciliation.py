from dataclasses import asdict

import pytest

from actions.work_items import SQLiteAdapter
from actions.work_items._fencing import ClaimRejected
from actions.work_items.reconciliation import Checkpoint, reconcile_page
from actions.work_items.recovery import RecoveryQueue


def test_manifest_and_ledger_resume_across_unequal_boundaries(tmp_path):
    q = RecoveryQueue(SQLiteAdapter(str(tmp_path / "db"), files_dir=str(tmp_path / "files")))
    keys = [f"row-{i:03}" for i in range(241)]
    for key in keys[1:]:
        q.submit(key, {})
    expected = ["", *keys[:-1], keys[-2]]
    problems = []
    cursor = None
    seen = []
    with q.accounting_snapshot() as read:
        while True:
            page = reconcile_page(
                read,
                lambda offset, size: expected[offset : offset + size],
                lambda: "cut-1",
                checkpoint=cursor,
                limit=13,
                minimum_success=101,
            )
            problems.extend(p.reason for p in page.discrepancies)
            seen.extend(p.operation for p in page.records)
            cursor = Checkpoint(**asdict(page.checkpoint))
            if page.finished:
                break
    assert cursor.expected == 240
    assert seen == keys[1:]
    assert problems.count("missing_result") == 239
    assert all(
        problems.count(reason) == 1
        for reason in ("missing", "unexpected", "duplicate", "malformed")
    )
    assert not page.complete and not page.success_guard_met


def test_revision_changed_during_page_is_rejected():
    cuts = iter(["before", "after"])
    with pytest.raises(ClaimRejected):
        reconcile_page(lambda **_: (), lambda i, n: (), lambda: next(cuts))


def test_snapshot_survives_concurrent_insert(tmp_path):
    q = RecoveryQueue(SQLiteAdapter(str(tmp_path / "db"), files_dir=str(tmp_path / "files")))
    with q.adapter._get_conn() as conn:
        conn.execute("PRAGMA journal_mode=WAL")
    with q.accounting_snapshot() as read:
        q.submit("late", {})
        page = reconcile_page(read, lambda i, n: (), lambda: "snapshot")
        assert page.complete and page.finished
    assert q.page()[0].operation == "late"
