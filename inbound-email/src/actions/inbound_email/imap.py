"""Read-only IMAP adapter with UIDVALIDITY-scoped message identities."""

from __future__ import annotations

import imaplib
import re
import ssl
import threading
import time
from collections.abc import Callable
from typing import Any

from ._types import MAX_MESSAGE_BYTES, MAX_PAGE, MailError, Page, RawMessage

_CURSOR = re.compile(r"^v1:([0-9]+):([0-9]+)$")


class Imap:
    """Read an IMAP folder using TLS and read-only mailbox selection.

    Supply an already authenticated session or a host, username and callable
    password or XOAUTH2 token source. A reconnect reads fresh credentials.
    """

    name = "imap"

    def __init__(
        self,
        host: str | None = None,
        *,
        port: int = 993,
        username: str | None = None,
        password: Callable[[], str] | None = None,
        access_token: Callable[[], str] | None = None,
        session: Any | None = None,
        session_factory: Callable[..., Any] | None = None,
    ) -> None:
        self._host = host
        self._port = port
        self._session = session
        self._session_factory = session_factory or imaplib.IMAP4_SSL
        self._username, self._password, self._token = username, password, access_token
        self._lock = threading.RLock()

    def _connect(self) -> Any:
        if self._session is not None:
            return self._session
        if not self._host or not self._username or bool(self._password) == bool(self._token):
            raise MailError("invalid_request")
        try:
            session = self._session_factory(
                self._host, self._port, ssl_context=ssl.create_default_context(), timeout=30
            )
        except (OSError, imaplib.IMAP4.error):
            raise MailError("disconnected") from None
        self._session = session
        try:
            if self._token:
                auth = f"user={self._username}\x01auth=Bearer {self._token()}\x01\x01".encode()
                result = session.authenticate(
                    "XOAUTH2", lambda challenge: b"" if challenge else auth
                )
            else:
                assert self._password is not None
                result = session.login(self._username, self._password())
            if not self._ok(result):
                raise MailError("unauthorized")
        except (OSError, imaplib.IMAP4.abort):
            self.close()
            raise MailError("disconnected") from None
        except Exception:
            self.close()
            raise MailError("unauthorized") from None
        return session

    def close(self) -> None:
        """End the connection without issuing CLOSE or expunging mail."""
        with self._lock:
            session, self._session = self._session, None
            if session is not None:
                try:
                    session.logout()
                except Exception:
                    pass

    @staticmethod
    def _ok(result: Any) -> bool:
        return isinstance(result, tuple) and len(result) >= 2 and result[0] == "OK"

    @staticmethod
    def _uidvalidity(session: Any) -> int:
        try:
            response = session.response("UIDVALIDITY")
            values = response[1] if isinstance(response, tuple) and len(response) > 1 else None
            if isinstance(values, list | tuple):
                value = values[0]
            else:
                value = values
            if isinstance(value, bytes):
                value = value.decode("ascii")
            parsed = int(value)
            if parsed < 1:
                raise ValueError
            return parsed
        except (ValueError, TypeError, IndexError):
            raise MailError("disconnected") from None

    @staticmethod
    def _parse_cursor(cursor: str | None) -> tuple[int | None, int]:
        if cursor is None:
            return None, 0
        match = _CURSOR.fullmatch(cursor)
        if not match or len(cursor) > 24:
            raise MailError("invalid_cursor")
        validity, uid = int(match.group(1)), int(match.group(2))
        if validity < 1:
            raise MailError("invalid_cursor")
        return validity, uid

    @staticmethod
    def _select(session: Any, folder: str) -> None:
        if not folder or any(ord(ch) < 32 for ch in folder):
            raise MailError("invalid_request")
        if not re.fullmatch(r"[\w./-]+", folder):
            folder = '"' + folder.replace("\\", "\\\\").replace('"', '\\"') + '"'
        if not Imap._ok(session.select(folder, readonly=True)):
            raise MailError("not_found")

    def fetch(self, folder: str, cursor: str | None, limit: int) -> Page:
        if type(limit) is not int or not 1 <= limit <= MAX_PAGE:
            raise MailError("invalid_request")
        expected, last = self._parse_cursor(cursor)
        with self._lock:
            session = self._connect()
            try:
                self._select(session, folder)
                validity = self._uidvalidity(session)
                if expected is not None and expected != validity:
                    raise MailError("invalid_cursor")
                # A sequence-number range silently skips mail after expunges. Use
                # UID as the search criterion too, and bound sparse UID scans.
                highest = int(session.response("UIDNEXT")[1][0]) - 1
                if highest < last:
                    raise MailError("invalid_cursor")
                end = min(highest, last + 4096)
                ids: list[int] = []
                if last < end:
                    status, found = session.uid("SEARCH", None, "UID", f"{last + 1}:{end}")
                    if status != "OK" or not isinstance(found[0], bytes):
                        raise MailError("disconnected")
                    ids = sorted({n for n in map(int, found[0].split()) if last < n <= end})
                messages = []
                for uid in ids[:limit]:
                    status, rows = session.uid(
                        "FETCH", str(uid), f"(UID BODY.PEEK[]<0.{MAX_MESSAGE_BYTES + 1}>)"
                    )
                    if status != "OK":
                        raise MailError("disconnected")
                    identity = f"{validity}:{uid}"
                    raw = next(
                        (
                            part[1]
                            for part in rows or ()
                            if isinstance(part, tuple)
                            and len(part) == 2
                            and isinstance(part[1], bytes)
                        ),
                        None,
                    )
                    if raw is None:
                        messages.append(RawMessage(identity, b"", error="message_unavailable"))
                    elif len(raw) > MAX_MESSAGE_BYTES:
                        messages.append(RawMessage(identity, b"", error="message_too_large"))
                    else:
                        messages.append(RawMessage(identity, raw))
                through = ids[limit - 1] if len(ids) > limit else end
                return Page(tuple(messages), f"v1:{validity}:{through}", more=through < highest)
            except MailError as exc:
                if exc.code == "disconnected":
                    self.close()
                raise
            except (OSError, imaplib.IMAP4.abort, EOFError, ValueError, TypeError, IndexError):
                self.close()
                raise MailError("disconnected") from None
            except imaplib.IMAP4.error:
                self.close()
                raise MailError("unauthorized") from None

    def wait(self, folder: str, timeout: float, cancel: threading.Event) -> None:
        """Use stdlib IDLE when both endpoints support it, otherwise poll on timeout."""
        if cancel.is_set():
            return
        deadline = time.monotonic() + timeout
        with self._lock:
            session = self._connect()
            idle = getattr(session, "idle", None)
            if not callable(idle) or b"IDLE" not in session.capabilities:
                cancel.wait(timeout)
                return
            try:
                self._select(session, folder)
                while not cancel.is_set() and (remaining := deadline - time.monotonic()) > 0:
                    context = idle(duration=min(remaining, 1.0))
                    if context is None:
                        return
                    with context as responses:
                        if next(iter(responses), None) is not None:
                            return
            except (OSError, imaplib.IMAP4.error, EOFError):
                self.close()
                raise MailError("disconnected") from None
