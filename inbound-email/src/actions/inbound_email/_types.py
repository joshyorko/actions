"""Mail provider boundary. Never put a message or cursor in a diagnostic."""

from dataclasses import dataclass, field
from datetime import datetime
from typing import Protocol

MAX_MESSAGE_BYTES = 4 * 1024 * 1024
MAX_PAGE = 50


class MailError(Exception):
    """A safe category with an optional server-specified delay in seconds."""

    def __init__(self, code: str, *, retry_after: float | None = None):
        if code not in {
            "invalid_request",
            "invalid_cursor",
            "invalid_response",
            "unauthorized",
            "forbidden",
            "rate_limited",
            "disconnected",
            "not_found",
            "gone",
            "message_unavailable",
            "malformed_message",
            "message_too_large",
            "invalid_message",
            "too_large",
            "attachment_too_large",
            "authentication_failed",
            "consumer_failed",
            "watch_failed",
            "busy",
        }:
            code = "invalid_response"
        super().__init__(code)
        self.code = code
        self.retry_after = retry_after


@dataclass(frozen=True, repr=False)
class RawMessage:
    uid: str
    raw: bytes
    thread_id: str | None = None
    received_at: datetime | None = None
    error: str | None = None


@dataclass(frozen=True)
class Page:
    messages: tuple[RawMessage, ...] = field(repr=False)
    cursor: str = field(repr=False)
    more: bool = False


class Provider(Protocol):
    name: str

    def fetch(self, folder: str, cursor: str | None, limit: int) -> Page: ...


class Transport(Protocol):
    def __call__(
        self,
        method: str,
        url: str,
        *,
        params: dict[str, str] | None = None,
        body: dict[str, object] | None = None,
        headers: dict[str, str] | None = None,
    ) -> bytes: ...


@dataclass(frozen=True, repr=False)
class Attachment:
    part: int
    filename: str
    content_type: str
    size: int


@dataclass(frozen=True, repr=False)
class Message:
    account: str
    folder: str
    uid: str
    message_id: str | None
    thread_id: str | None
    in_reply_to: str | None
    references: tuple[str, ...]
    sender: str
    recipients: tuple[str, ...]
    subject: str
    text: str
    received_at: datetime
    attachments: tuple[Attachment, ...]
    authenticated: bool


@dataclass(frozen=True)
class SyncResult:
    enqueued: int = 0
    duplicates: int = 0
    quarantined: int = 0
    more: bool = False
    reset: bool = False
    backpressured: bool = False


@dataclass(frozen=True)
class Status:
    pending: int
    quarantined: int
    lag_seconds: float
    last_success: datetime | None
    retries: int
    last_error: str | None
    retry_at: datetime | None
    watch_expires: datetime | None
    watch_error: str | None
