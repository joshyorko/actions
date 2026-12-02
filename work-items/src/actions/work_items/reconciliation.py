"""Bounded merge of an ordered manifest and an ordered operation ledger."""

from collections import Counter
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Protocol

from ._fencing import ClaimRejected
from ._types import State
from .recovery import Plan, _bounded, _key


class PageReader(Protocol):
    def __call__(self, *, after: str, limit: int) -> Sequence[Plan]: ...


@dataclass(frozen=True)
class Checkpoint:
    """Persist this with the emitted discrepancies. Resume against the same cut."""

    revision: str
    offset: int = 0
    last_expected: str = ""
    after: str = ""
    expected: int = 0
    results: int = 0
    successful: int = 0
    published: int = 0
    acknowledged: int = 0
    discrepancies: int = 0
    stranded: int = 0
    delivery_failures: int = 0
    superseded_publications: int = 0
    attempt_counts: tuple[tuple[int, int], ...] = ()


@dataclass(frozen=True)
class Discrepancy:
    reason: str
    operation: str | None


@dataclass(frozen=True)
class AccountingPage:
    checkpoint: Checkpoint
    finished: bool
    complete: bool
    success_guard_met: bool
    discrepancies: tuple[Discrepancy, ...]
    records: tuple[Plan, ...]


def reconcile_page(
    read: PageReader,
    expected: Callable[[int, int], Sequence[str]],
    revision: Callable[[], str],
    *,
    checkpoint: Checkpoint | None = None,
    limit: int = 100,
    minimum_success: int = 0,
) -> AccountingPage:
    """Resume one globally ordered merge with O(limit) memory.

    The caller supplies a trustworthy revision covering BOTH sources, including
    scope, policy and manifest. Use a pinned snapshot or quiesce writers across
    pages. A live revision must change monotonically on every relevant mutation.
    Both readers fill the requested page unless exhausted. Manifest keys are
    sorted; duplicate or malformed entries count as discrepancies without
    retaining their raw values. Restart from scratch when the revision changes.
    """
    _bounded(limit, 1, 100)
    if type(minimum_success) is not int or minimum_success < 0:
        raise ValueError("nonnegative minimum success required")
    cut = revision()
    if not isinstance(cut, str) or not 1 <= len(cut) <= 256:
        raise ValueError("bounded revision required")
    prior = checkpoint or Checkpoint(cut)
    if cut != prior.revision:
        raise ClaimRejected("reconciliation revision changed")
    manifest = expected(prior.offset, limit)
    actual = read(after=prior.after, limit=limit)
    if len(manifest) > limit or len(actual) > limit:
        raise ValueError("reader exceeded requested limit")
    last_expected, after = prior.last_expected, prior.after
    count, results, success = prior.expected, prior.results, prior.successful
    published, acknowledged = prior.published, prior.acknowledged
    stranded = prior.stranded
    delivery_failures = prior.delivery_failures
    superseded_publications = prior.superseded_publications
    attempts = Counter(dict(prior.attempt_counts))
    problems: list[Discrepancy] = []
    i = j = 0
    for _ in range(limit):
        key = None
        if i < len(manifest):
            try:
                key = _key(manifest[i])
            except ValueError:
                problems.append(Discrepancy("malformed", None))
                i += 1
                continue
            if key < last_expected:
                raise ValueError("manifest must be ordered")
            if key == last_expected:
                problems.append(Discrepancy("duplicate", key))
                i += 1
                continue
        row = actual[j] if j < len(actual) else None
        if row and _key(row.operation) <= after:
            raise ValueError("operation page did not advance")
        if key is None and row is None:
            break
        if row and (key is None or row.operation < key):
            after = row.operation
            problems.append(Discrepancy("unexpected", after))
            j += 1
            continue
        assert key is not None
        last_expected = key
        count += 1
        i += 1
        if row is None or row.operation != key:
            problems.append(Discrepancy("missing", key))
            continue
        after = row.operation
        j += 1
        attempts[row.attempts] += 1
        stranded += row.reason == "expired_lease"
        delivery_failures += row.delivery_failures
        superseded_publications += row.superseded_publications
        if row.state not in (State.DONE, State.FAILED) or row.outcome is None:
            problems.append(Discrepancy("missing_result", key))
            continue
        results += 1
        success += row.outcome.category == "success"
        published += row.published
        acknowledged += row.acknowledged
        if not row.published:
            problems.append(Discrepancy("unpublished", key))
    if revision() != cut:
        raise ClaimRejected("reconciliation revision changed during page")
    done = i == len(manifest) < limit and j == len(actual) < limit
    cursor = Checkpoint(
        cut,
        prior.offset + i,
        last_expected,
        after,
        count,
        results,
        success,
        published,
        acknowledged,
        prior.discrepancies + len(problems),
        stranded,
        delivery_failures,
        superseded_publications,
        tuple(sorted(attempts.items())),
    )
    return AccountingPage(
        cursor,
        done,
        done and not cursor.discrepancies,
        done and success >= minimum_success,
        tuple(problems),
        tuple(actual[:j]),
    )
