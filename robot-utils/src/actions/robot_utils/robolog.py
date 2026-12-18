"""Log through the public Robocorp Log API, leaving output ownership to the runner."""

from __future__ import annotations

import base64
import html
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Literal

from robocorp import log

from .redaction import Redactor

_MAX_BYTES = 2 * 1024 * 1024


class RobotLog:
    """Redact explicitly emitted messages before they reach console or report output."""

    def __init__(self, redactor: Redactor | None = None, *, screenshots: bool = False) -> None:
        self.redactor = redactor or Redactor()
        self.screenshots = screenshots

    def _render(self, message: str, args: tuple[object, ...]) -> str:
        values = tuple(
            self.redactor.payload(v) if isinstance(v, Mapping | list | tuple) else v for v in args
        )
        return self.redactor.text(message % values if args else message)

    def info(self, message: str, *args: object) -> None:
        log.info(self._render(message, args))

    def debug(self, message: str, *args: object) -> None:
        log.debug(self._render(message, args))

    def warning(self, message: str, *args: object) -> None:
        log.warn(self._render(message, args))

    def error(self, message: str, *args: object) -> None:
        log.critical(self._render(message, args))

    critical = error
    warn = warning

    def html(self, message: str, *, level: Literal["INFO", "WARN", "ERROR"] = "INFO") -> None:
        """Emit escaped text as an emphasized report entry."""
        log.html(f"<strong>{html.escape(self.redactor.text(message))}</strong>", level=level)

    def screenshot(
        self,
        source: bytes | str | Path | Callable[[], bytes],
        *,
        title: str = "Screenshot",
        collapsed: bool = True,
    ) -> bool:
        """Embed an approved PNG/JPEG. A callable defers capture until enabled."""
        if not self.screenshots:
            return False
        if isinstance(source, str | Path):
            with Path(source).open("rb") as stream:
                data = stream.read(_MAX_BYTES + 1)
        else:
            data = source() if callable(source) else source
        if len(data) > _MAX_BYTES:
            raise ValueError("image exceeds 2 MiB")
        if data.startswith(b"\x89PNG\r\n\x1a\n"):
            mime = "image/png"
        elif data.startswith(b"\xff\xd8\xff"):
            mime = "image/jpeg"
        else:
            raise ValueError("expected a PNG or JPEG signature")
        caption = html.escape(self.redactor.text(title))
        encoded = base64.b64encode(data).decode("ascii")
        opened = "" if collapsed else " open"
        log.html(
            f"<details{opened}><summary>{caption}</summary>"
            f'<img alt="{caption}" style="max-width:100%" src="data:{mime};base64,{encoded}">'
            "</details>"
        )
        return True


log_message = RobotLog()
