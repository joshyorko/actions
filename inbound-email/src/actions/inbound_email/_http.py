"""Bounded, origin-pinned HTTP transport with caller-owned OAuth credentials."""

import json
from collections.abc import Callable
from email.utils import parsedate_to_datetime
from http.client import HTTPException
from time import time
from typing import Any
from urllib.error import HTTPError
from urllib.parse import urlencode, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

from ._types import MAX_MESSAGE_BYTES, MailError

_ORIGINS = {"gmail": "gmail.googleapis.com", "graph": "graph.microsoft.com"}
_STATUS = {
    400: "invalid_request",
    401: "unauthorized",
    403: "forbidden",
    404: "not_found",
    410: "gone",
    429: "rate_limited",
}


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args: Any, **kwargs: Any) -> None:
        return None


def _failure(response: HTTPError) -> MailError:
    code = _STATUS.get(
        response.code, "disconnected" if response.code >= 500 else "invalid_response"
    )
    if response.code == 403:
        data = response.read(16384)
        if b"rateLimitExceeded" in data or b"userRateLimitExceeded" in data:
            code = "rate_limited"
    value = response.headers.get("Retry-After", "")
    delay = None
    if value:
        try:
            delay = (
                float(int(value))
                if value.isdigit()
                else parsedate_to_datetime(value).timestamp() - time()
            )
            delay = min(86400, max(0, delay))
        except (TypeError, ValueError, OverflowError, OSError):
            pass
    return MailError(code, retry_after=delay)


class OAuth:
    """Read a token on demand. An optional refresh callback replaces it once on 401."""

    def __init__(
        self,
        provider: str,
        token: Callable[[], str],
        *,
        refresh: Callable[[], str] | None = None,
    ):
        self._host = _ORIGINS[provider]
        self._token = token
        self._refresh = refresh
        self._opener = build_opener(_NoRedirect())

    def __call__(
        self,
        method: str,
        url: str,
        *,
        params: dict[str, str] | None = None,
        body: dict[str, object] | None = None,
        headers: dict[str, str] | None = None,
    ) -> bytes:
        target = urlsplit(url)
        watch = (
            method == "POST"
            and self._host == _ORIGINS["gmail"]
            and target.path == "/gmail/v1/users/me/watch"
        )
        if (
            target.scheme != "https"
            or target.netloc != self._host
            or target.fragment
            or (method != "GET" and not watch)
            or (body is not None and not watch)
            or any(key.lower() not in {"prefer", "accept"} for key in headers or {})
        ):
            raise MailError("invalid_request")
        if params:
            url += ("&" if target.query else "?") + urlencode(params)
        data = json.dumps(body).encode() if body is not None else None
        for attempt, source in enumerate((self._token, self._refresh)):
            if source is None:
                break
            try:
                token = source()
                if not token or not token.isascii() or not token.isprintable():
                    raise ValueError
            except Exception:
                raise MailError("unauthorized") from None
            req = Request(url, data, headers or {}, method=method)
            req.add_unredirected_header("Authorization", f"Bearer {token}")
            if data is not None:
                req.add_header("Content-Type", "application/json")
            bound = MAX_MESSAGE_BYTES if target.path.endswith("/$value") else MAX_MESSAGE_BYTES * 2
            try:
                with self._opener.open(req, timeout=30) as response:
                    raw: bytes = response.read(bound + 1)
                if len(raw) > bound:
                    raise MailError("too_large")
                return raw
            except HTTPError as exc:
                with exc:
                    if exc.code == 401 and attempt == 0 and self._refresh:
                        continue
                    raise _failure(exc) from None
            except (OSError, EOFError, HTTPException):
                raise MailError("disconnected") from None
        raise MailError("unauthorized")
