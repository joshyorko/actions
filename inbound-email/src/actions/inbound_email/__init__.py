"""Read-only mail ingestion for local robots."""

from ._http import OAuth
from ._mailbox import Mailbox, connect
from ._types import Attachment, MailError, Message, Page, Provider, RawMessage, Status, SyncResult
from .gmail import Gmail
from .graph import Graph
from .imap import Imap

__version__ = "0.1.0"
__all__ = [
    "Attachment",
    "Gmail",
    "Graph",
    "Imap",
    "MailError",
    "Mailbox",
    "Message",
    "Page",
    "Provider",
    "OAuth",
    "RawMessage",
    "Status",
    "SyncResult",
    "connect",
]
