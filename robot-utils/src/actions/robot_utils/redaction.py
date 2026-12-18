"""Explicit redaction at the boundary between robot data and log messages."""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from typing import Any

_HIDDEN = "[REDACTED]"
_KEYS = {
    "password",
    "passwd",
    "secret",
    "token",
    "accesstoken",
    "refreshtoken",
    "authorization",
    "apikey",
    "cookie",
    "sessionid",
    "privatekey",
    "clientsecret",
    "authtoken",
    "setcookie",
    "ssn",
    "email",
    "phone",
    "dob",
    "mrn",
}
_PATTERNS = (
    r"(?i)\b(?:dob|date of birth|mrn|medical record)\b[: #]*[a-z0-9/-]+\b",
    r"(?i)(?<![\w.+%-])[\w.+%-]+@[\w.-]+\.[a-z]{2,}",
    r"(?<!\d)\d{3}[ -]?\d{2}[ -]?\d{4}(?!\d)",
    r"(?<!\d)(?:\+?1[ .-]?)?\(?\d{3}\)?[ .-]?\d{3}[ .-]?\d{4}(?!\d)",
)


def mask_id(value: str | int | None, *, visible: int = 0) -> str:
    """Reveal a suffix only when the caller explicitly allows it."""
    if visible < 0:
        raise ValueError("visible must be nonnegative")
    text = "" if value is None else str(value)
    if not visible or len(text) <= visible:
        return _HIDDEN
    return text[-visible:].rjust(len(text), "*")


def _key(name: str) -> str:
    return re.sub(r"[-_\s]", "", name.casefold())


class Redactor:
    """Extend default field and text rules with job-specific keys, literals or regexes."""

    def __init__(
        self,
        *,
        keys: Iterable[str] = (),
        literals: Iterable[str] = (),
        patterns: Iterable[str] = (),
    ) -> None:
        if any(isinstance(option, str) for option in (keys, literals, patterns)):
            raise TypeError("pass an iterable of strings for each option, e.g. keys=['id']")
        self._keys = _KEYS.union(map(_key, keys))
        self._literals = sorted(set(literals) - {""}, key=len, reverse=True)
        self._patterns = tuple(re.compile(p) for p in (*patterns, *_PATTERNS))

    def text(self, message: str) -> str:
        """Filter a rendered message. Use payload() for structured secrets."""
        for literal in self._literals:
            message = message.replace(literal, _HIDDEN)
        for pattern in self._patterns:
            message = pattern.sub(_HIDDEN, message)
        return message

    def payload(self, value: Any) -> Any:
        """Copy JSON-like data for logging. Never pass this copy on to a worker."""
        if isinstance(value, Mapping):
            return {
                k: _HIDDEN if _key(k) in self._keys else self.payload(v) for k, v in value.items()
            }
        if isinstance(value, tuple | list):
            return [self.payload(element) for element in value]
        if isinstance(value, str):
            return self.text(value)
        if value is None or isinstance(value, bool | int | float):
            return value
        return _HIDDEN
