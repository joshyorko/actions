"""Check ordinary SQLite cancellation using an already-installed candidate wheel.

Run outside the checkout with the wheel and its independently recorded SHA-256::

    python -I verify_ordinary_cancel.py --wheel PATH --sha256 DIGEST

The temporary database is synthetic. This does not prove an external effect outcome.
"""

import argparse
import dataclasses
import hashlib
import importlib.metadata
import json
import multiprocessing
import sqlite3
import sys
import tempfile
import time
import zipfile
from pathlib import Path
from uuid import uuid4

from actions.work_items import SQLiteAdapter, State
from actions.work_items._adapters import _sqlite
from actions.work_items._exceptions import EmptyQueue
from actions.work_items._fencing import ClaimRejected, WorkItemClaim


def queue(root):
    return SQLiteAdapter(
        str(root / "synthetic.db"), queue_name="offline", files_dir=str(root / "files")
    )


def claim_then_wait(root, started, lease):
    adapter = queue(root)
    claim = adapter.reserve_fenced(str(uuid4()), lease_seconds=lease, reclaim_expired=False)
    (root / "attempt.json").write_text(json.dumps(dataclasses.asdict(claim)))
    with (root / "call-count").open("x") as record:
        record.write("entered\n")
    started.set()
    time.sleep(lease + 15)
    raise AssertionError("worker was not cancelled")


def expect_rejected(call):
    try:
        call()
    except ClaimRejected:
        return
    raise AssertionError("lost attempt was accepted")


def main():
    cli = argparse.ArgumentParser()
    cli.add_argument("--wheel", type=Path, required=True)
    cli.add_argument("--sha256", required=True, help="Expected lowercase SHA-256 of the wheel")
    cli.add_argument("--lease", type=int, choices=range(2, 61), default=3)
    args = cli.parse_args()
    if not __debug__:
        raise RuntimeError("Run without Python optimization")
    dist = importlib.metadata.distribution("actions-work-items")
    digest = hashlib.sha256(args.wheel.read_bytes()).hexdigest()
    if digest != args.sha256:
        raise ValueError("wheel does not match the expected SHA-256")
    direct_url = dist.read_text("direct_url.json")
    if (
        not direct_url
        or json.loads(direct_url).get("archive_info", {}).get("hashes", {}).get("sha256") != digest
    ):
        raise RuntimeError("installed distribution does not identify this wheel")
    members = (
        "actions/work_items/__init__.py",
        "actions/work_items/_adapters/_sqlite.py",
        "actions/work_items/_exceptions.py",
        "actions/work_items/_fencing.py",
        "actions/work_items/_types.py",
    )
    installed = {str(item): item for item in dist.files or ()}
    with zipfile.ZipFile(args.wheel) as wheel:
        for member in members:
            if member not in installed:
                raise RuntimeError(f"installed distribution does not own {member}")
            path = Path(dist.locate_file(installed[member])).resolve()
            if not path.is_relative_to(Path(sys.prefix).resolve()):
                raise RuntimeError(f"module is outside the active environment: {member}")
            if path.read_bytes() != wheel.read(member):
                raise RuntimeError(f"installed module differs from wheel: {member}")
        for member in members:
            module_name = member.removesuffix(".py").replace("/", ".").removesuffix(".__init__")
            module = sys.modules[module_name]
            origin = Path(module.__file__).resolve()
            expected = Path(dist.locate_file(installed[member])).resolve()
            if origin != expected:
                raise RuntimeError(f"loaded module is not the installed wheel member: {member}")
    assert _sqlite.SQLiteAdapter is SQLiteAdapter
    result = {
        "wheel_sha256": digest,
        "sdk_version": dist.version,
        "python": sys.version.split()[0],
        "lease_seconds": args.lease,
    }
    with tempfile.TemporaryDirectory(prefix="ordinary-sqlite-cancel-") as tmp:
        root = Path(tmp)
        initial = queue(root)
        interrupted = initial.seed_input({"job": "synthetic"}, files={"source.txt": b"input"})
        other = initial.seed_input({"job": "untouched"})
        ctx = multiprocessing.get_context("spawn")
        started = ctx.Event()
        child = ctx.Process(target=claim_then_wait, args=(root, started, args.lease))
        child.start()
        try:
            assert started.wait(timeout=10)
            assert child.is_alive()
        finally:
            if child.is_alive():
                child.terminate()
            child.join(timeout=10)
            if child.is_alive():
                child.kill()
                child.join(timeout=5)
        assert not child.is_alive() and child.exitcode != 0
        result["worker_exit"] = child.exitcode
        attempt = (root / "attempt.json").read_bytes()
        prior = WorkItemClaim(**json.loads(attempt))
        assert prior.item_id == interrupted and prior.epoch == 1
        evidence = "sha256:" + hashlib.sha256(attempt).hexdigest()
        restarted = queue(root)
        before_other = restarted.get_item(other)
        deadline = time.monotonic() + args.lease + 8
        with sqlite3.connect(root / "synthetic.db") as read:
            while not read.execute(
                "SELECT claim_deadline_ms<=CAST((julianday('now')-2440587.5)*86400000 AS INTEGER) FROM work_items WHERE id=?",
                (interrupted,),
            ).fetchone()[0]:
                if time.monotonic() > deadline:
                    raise TimeoutError("real lease did not expire")
                time.sleep(0.05)
        read.close()
        expired = queue(root).get_item(interrupted)
        result["observed_expired"] = {"state": expired["state"], "epoch": expired["claim_epoch"]}
        assert expired["state"] == "IN_PROGRESS" and expired["claim_epoch"] == 1
        assert restarted.recover_orphaned_work_items() == []
        assert restarted.get_item(other) == before_other
        pending = restarted.reserve_fenced(str(uuid4()), lease_seconds=3600, reclaim_expired=False)
        assert pending.item_id == other
        try:
            restarted.reserve_fenced(str(uuid4()), lease_seconds=5, reclaim_expired=False)
        except EmptyQueue:
            pass
        else:
            raise AssertionError("expired claim was redelivered despite hold")
        before_other = restarted.get_item(other)
        assert restarted.quarantine_expired_fenced(prior, evidence_sha256=evidence)
        after = queue(root)
        assert after.get_item(other) == before_other
        assert not after.quarantine_expired_fenced(prior, evidence_sha256=evidence)
        final = after.get_item(interrupted)
        assert final["state"] == "FAILED" and final["error_code"] == "EXPIRED_CLAIM_EFFECT_UNKNOWN"
        assert final["claim_owner"] is None and final["claim_deadline_ms"] is None
        assert evidence in final["error_message"]
        assert after.get_file(interrupted, "source.txt") == b"input"
        expect_rejected(lambda: after.renew_fenced(prior, lease_seconds=5))
        expect_rejected(lambda: after.finish_fenced(prior, State.DONE, outputs=({"late": True},)))
        assert after.list_items(queue_name="offline_output") == []
        assert (root / "call-count").read_text() == "entered\n"
        result.update(
            {
                "terminal": final["state"],
                "code": final["error_code"],
                "active_lease": False,
                "prior_epoch": final["claim_epoch"],
                "stale_renew_denied": True,
                "stale_finish_denied": True,
                "peer_claim_unchanged_by_quarantine": True,
                "expired_claim_held": True,
                "attachment_preserved": True,
                "outputs": 0,
                "new_effect_calls": 0,
                "duplicate_transition": False,
            }
        )
        try:
            after.reserve_fenced(str(uuid4()), lease_seconds=5)
        except EmptyQueue:
            pass
        else:
            raise AssertionError("unknown attempt was redelivered")
    print(json.dumps(result, sort_keys=True, indent=2))


if __name__ == "__main__":
    main()
