"""Optional Work Items adapter. The SDK owns the item lifecycle and retry policy."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

import actions.work_items as _work_items
from actions.work_items import (
    ApplicationException,
    BusinessException,
    EmptyQueue,
    WorkItemException,
)

_public_claim_rejected = getattr(_work_items, "ClaimRejected", None)
if _public_claim_rejected is not None:
    ClaimRejected: type[Exception] = _public_claim_rejected
else:
    from actions.work_items._fencing import ClaimRejected as _FencingClaimRejected

    ClaimRejected = _FencingClaimRejected


def require_payload(payload: object, *fields: str) -> dict[str, Any]:
    """Validate an object payload and keep all original fields, including 0 and False."""
    if not isinstance(payload, dict):
        raise BusinessException(code="INVALID_PAYLOAD", message="Expected an object payload")
    missing = []
    for name in fields:
        value = payload.get(name)
        if value is None or (isinstance(value, str) and not value.strip()):
            missing.append(name)
    if missing:
        raise BusinessException(
            code="MISSING_FIELDS", message="Missing required fields: " + ", ".join(missing)
        )
    return payload


@contextmanager
def translate_errors(
    *errors: type[Exception],
    code: str,
    message: str = "Operation failed",
    business: bool = False,
) -> Iterator[None]:
    """Map selected exceptions to a stable SDK error with a caller-approved message."""
    if not errors:
        raise ValueError("specify the exception types to translate")
    try:
        yield
    except (WorkItemException, EmptyQueue, ClaimRejected):
        raise
    except errors:
        target = BusinessException if business else ApplicationException
        raise target(code=code, message=message) from None
