"""Convert bounded RFC 822 bytes to private data, without rendering HTML."""

import re
from datetime import datetime, timezone
from email import policy
from email.message import EmailMessage, MIMEPart
from email.parser import BytesParser
from email.utils import getaddresses, parsedate_to_datetime

from ._types import MAX_MESSAGE_BYTES, Attachment, MailError, Message, RawMessage


def _filename(name: str | None, part: int) -> str:
    base = (name or "").replace("\\", "/").split("/")[-1]
    safe = re.sub(r"[^A-Za-z0-9._-]", "_", base).strip(" .")[:120].rstrip(".")
    if not safe or re.fullmatch(r"(?i:con|prn|aux|nul|com[1-9]|lpt[1-9])", safe.split(".")[0]):
        return f"attachment-{part}.bin"
    return safe


def _parse(raw: bytes) -> EmailMessage:
    if len(raw) > MAX_MESSAGE_BYTES:
        raise MailError("message_too_large")
    root = BytesParser(policy=policy.default).parsebytes(raw)
    if not isinstance(root, EmailMessage) or root.defects:
        raise MailError("malformed_message")
    return root


def _parts(root: EmailMessage) -> list[MIMEPart]:
    parts: list[MIMEPart] = []
    stack: list[MIMEPart] = [root]
    while stack:
        part = stack.pop()
        if len(parts) + len(stack) >= 128 or part.defects:
            raise MailError("malformed_message")
        if part.is_multipart() and part.get_content_maintype() == "multipart":
            stack.extend(reversed(list(part.iter_parts())))
        else:
            parts.append(part)
    return parts


def _content(part: MIMEPart) -> bytes:
    data = part.get_payload(decode=True)
    if not isinstance(data, bytes) or part.defects:
        raise MailError("malformed_message")
    return data


def _addresses(root: EmailMessage, fields: tuple[str, ...]) -> tuple[str, ...]:
    headers = [str(h) for key in fields for h in root.get_all(key, [])]
    return tuple(addr for _, addr in getaddresses(headers) if addr)


def normalize(
    item: RawMessage, account: str, folder: str, *, authenticated: bool = False
) -> Message:
    """Parse an untrusted message. Authentication is supplied by the trusted receiver."""
    try:
        root = _parse(item.raw)
        senders = _addresses(root, ("From",))
        if len(senders) != 1 or "@" not in senders[0] or len(root.get_all("From", [])) != 1:
            raise MailError("malformed_message")
        for name in ("Message-ID", "In-Reply-To", "Subject", "Date"):
            if len(root.get_all(name, [])) > 1:
                raise MailError("malformed_message")
        received = item.received_at
        if not received and root["Date"]:
            received = parsedate_to_datetime(str(root["Date"]))
        if received is None:
            received = datetime.now(timezone.utc)
        if received.tzinfo is None:
            received = received.replace(tzinfo=timezone.utc)
        text = ""
        files: list[Attachment] = []
        for number, part in enumerate(_parts(root)):
            filename = part.get_filename()
            kind = part.get_content_type()
            if (
                filename
                or part.get_content_disposition() == "attachment"
                or kind not in {"text/plain", "text/html"}
            ):
                if len(files) >= 32:
                    raise MailError("message_too_large")
                data = _content(part)
                files.append(Attachment(number, _filename(filename, number), kind[:128], len(data)))
            elif kind == "text/plain" and not text:
                text = _content(part).decode(
                    part.get_content_charset() or "utf-8", errors="replace"
                )
        return Message(
            account,
            folder,
            item.uid,
            str(root["Message-ID"]) if root["Message-ID"] else None,
            item.thread_id,
            str(root["In-Reply-To"]) if root["In-Reply-To"] else None,
            tuple(re.findall(r"<[^<>\s]{1,998}>", str(root.get("References", "")))[-64:]),
            senders[0],
            _addresses(root, ("To", "Cc", "Bcc"))[:100],
            str(root.get("Subject", ""))[:2048],
            text[:65536],
            received.astimezone(timezone.utc),
            tuple(files),
            authenticated,
        )
    except MailError:
        raise
    except Exception:
        # Parser errors can embed attacker-controlled header or body values.
        raise MailError("malformed_message") from None


def attachment(item: RawMessage, message: Message, part: int, max_bytes: int) -> bytes:
    if type(max_bytes) is not int or not 1 <= max_bytes <= MAX_MESSAGE_BYTES:
        raise ValueError("invalid attachment byte limit")
    if type(part) is not int or not any(info.part == part for info in message.attachments):
        raise KeyError("unknown attachment")
    data = _content(_parts(_parse(item.raw))[part])
    if len(data) > max_bytes:
        raise MailError("attachment_too_large")
    return data
