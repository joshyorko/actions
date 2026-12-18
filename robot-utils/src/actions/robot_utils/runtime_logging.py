"""Scoped output settings and progress checkpoints for synchronous robot runs."""

from __future__ import annotations

import logging
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Literal

from robocorp import log

from .robolog import log_message


class _QuietPrefixes(logging.Filter):
    def __init__(self, prefixes: tuple[str, ...]) -> None:
        super().__init__()
        self.prefixes = prefixes

    def filter(self, record: logging.LogRecord) -> bool:
        return not record.getMessage().startswith(self.prefixes)


@contextmanager
def runtime_logging(
    *,
    level: Literal["debug", "info", "warn", "critical", "none"] = "info",
    handler: logging.Handler | None = None,
    quiet_prefixes: tuple[str, ...] = (),
    report_dir: Path | None = None,
) -> Iterator[None]:
    """Restore console settings and detach only our filter, even after an exception."""
    if isinstance(quiet_prefixes, str) or any(not prefix for prefix in quiet_prefixes):
        raise ValueError("use a tuple of nonempty prefixes")
    if quiet_prefixes and handler is None:
        raise ValueError("quiet_prefixes requires a specific Python logging handler")
    quiet = _QuietPrefixes(quiet_prefixes)
    with log.setup_log(output_log_level=level, output_stream="stdout"):
        if handler is not None and quiet_prefixes:
            handler.addFilter(quiet)
        try:
            if report_dir is None:
                yield
            else:
                report_dir.mkdir(parents=True, exist_ok=True)
                with log.add_log_output(report_dir, log_html=report_dir / "log.html"):
                    yield
        finally:
            if handler is not None and quiet_prefixes:
                handler.removeFilter(quiet)


class ProgressTracker:
    """Report the first item, crossed percentage intervals and completion once."""

    def __init__(
        self,
        label: str,
        total: int,
        interval_percent: int = 10,
        *,
        emit: Callable[[str], None] = log_message.info,
    ) -> None:
        if total < 0 or not 1 <= interval_percent <= 100:
            raise ValueError("use a nonnegative total and an interval between 1 and 100")
        self.label = label
        self.total = total
        self.interval = interval_percent
        self._emit = emit
        self._last = 0

    def update(self, current: int, detail: str | None = None) -> None:
        current = min(current, self.total)
        if current <= self._last:
            return
        percent = current * 100 // self.total
        previous = self._last * 100 // self.total
        if (
            self._last
            and current < self.total
            and previous // self.interval == percent // self.interval
        ):
            return
        bar = ("#" * (percent // 5)).ljust(20, "-")
        suffix = f" | {detail}" if detail else ""
        self._emit(f"{self.label} [{bar}] {percent:3}% ({current}/{self.total}){suffix}")
        self._last = current
