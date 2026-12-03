"""Offline installed-SDK example. Run with the candidate wheel's Python."""

import hashlib
import json
import subprocess
import sys
import time
from dataclasses import asdict
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

from actions.work_items import SQLiteAdapter
from actions.work_items.recovery import Evidence, Outcome, RecoveryQueue


def digest(data: bytes) -> str:
    return "sha256:" + hashlib.sha256(data).hexdigest()


def open_queue(directory: Path) -> RecoveryQueue:
    return RecoveryQueue(
        SQLiteAdapter(str(directory / "queue.db"), "batch", files_dir=str(directory / "files"))
    )


def interrupted_worker(directory: Path) -> None:
    queue = open_queue(directory)
    claim = queue.claim("sample", str(uuid4()), lease_seconds=1)
    assert queue.read_input(claim) == {"units": 2}
    # The synthetic destination records the operation before the worker exits.
    with (directory / "sample.receipt").open("xb") as dest:
        dest.write(b"synthetic accepted sample")
    # The process exits without recording a local result or releasing the claim.


def example(directory: Path) -> None:
    queue = open_queue(directory)
    queue.submit("sample", {"units": 2}, validate=lambda value: value == {"units": 2})
    first = queue.claim("sample", str(uuid4()), lease_seconds=30)
    queue.finish(first, Outcome("infrastructure", "execute", "not_attempted", digest(b"offline")))
    reviewed = queue.plan("sample")
    assert reviewed.action == "retry"
    assert queue.retry(reviewed)
    subprocess.run([sys.executable, "-I", __file__, str(directory)], check=True)
    time.sleep(1.1)
    queue = open_queue(directory)
    abandoned = queue.plan("sample")
    assert abandoned.reason == "expired_lease"

    def verify(plan):
        # subprocess.run joined this exact worker. This fixture owns the destination.
        assert plan.item == first.item_id and plan.sequence == 2
        receipt = (directory / "sample.receipt").read_bytes()
        return Evidence(True, Outcome("success", "execute", "confirmed", digest(receipt)))

    queue.resolve(abandoned, verify)
    assert queue.reconcile(["sample"]).unpublished == ("sample",)
    (published,) = queue.repair_publications([queue.plan("sample")])
    assert published.status == "published"
    (delivery,) = queue.pending_deliveries()
    queue.delivery_failed(delivery)
    assert queue.plan("sample").reason == "delivery_failed"
    # A downstream conditional write uses (operation, sequence) and deduplicates this ID.
    received = {delivery: digest(b"synthetic downstream receipt")}
    restarted = open_queue(directory)
    (redelivery,) = restarted.pending_deliveries()
    restarted.ack(redelivery, received[redelivery])
    final = restarted.reconcile(["sample"], minimum_success=1)
    assert final.complete and final.success_guard_met and final.acknowledged == 1
    print(json.dumps(asdict(final), sort_keys=True))


if __name__ == "__main__":
    if len(sys.argv) == 2:
        interrupted_worker(Path(sys.argv[1]))
    else:
        with TemporaryDirectory() as temporary:
            example(Path(temporary))
