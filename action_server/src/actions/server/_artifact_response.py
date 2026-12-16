"""File responses for previously authorized, filesystem-backed Run artifacts."""

import os
from collections.abc import Callable
from contextlib import AsyncExitStack
from pathlib import Path
from secrets import token_hex
from typing import BinaryIO

from anyio import to_thread
from fastapi.concurrency import contextmanager_in_threadpool
from starlette.datastructures import Headers
from starlette.responses import FileResponse, JSONResponse
from starlette.staticfiles import NotModifiedResponse
from starlette.types import Receive, Scope, Send

from ._artifact_storage import ArtifactStorageError, open_artifact


class ArtifactFileResponse(FileResponse):
    """Keep the selected file open through Starlette's full or range response."""

    def __init__(
        self,
        *args,
        is_not_modified: Callable[[Headers, Headers], bool] | None = None,
        **kwargs,
    ):
        super().__init__(*args, **kwargs)
        self._is_not_modified = is_not_modified

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        async with AsyncExitStack() as handles:
            path = Path(self.path)
            try:
                stream = await handles.enter_async_context(
                    contextmanager_in_threadpool(open_artifact(path))
                )
                current = os.fstat(stream.fileno())
                if self.stat_result is not None and not os.path.samestat(
                    current, self.stat_result
                ):
                    raise ArtifactStorageError("Artifact replaced")
            except ArtifactStorageError:
                await JSONResponse({"detail": "Artifact unavailable"}, status_code=404)(
                    scope, receive, send
                )
                return

            response = _OpenedFileResponse(
                path,
                stream=stream,
                status_code=self.status_code,
                headers={
                    name: value
                    for name, value in self.headers.items()
                    if name not in ("content-length", "last-modified", "etag")
                },
                media_type=self.media_type,
                stat_result=current,
                background=self.background,
            )
            request_headers = Headers(scope=scope)
            if self._is_not_modified and (
                request_headers.get("if-none-match", "").strip() == "*"
                or self._is_not_modified(response.headers, request_headers)
            ):
                await NotModifiedResponse(response.headers)(scope, receive, send)
                return
            # RFC 9110 section 14.2 defines Range only for GET.
            if scope["method"].upper() != "GET" and "range" in request_headers:
                scope = dict(scope)
                scope["headers"] = [
                    pair for pair in request_headers.raw if pair[0].lower() != b"range"
                ]
            await response(scope, receive, send)


class _OpenedFileResponse(FileResponse):
    """Use Starlette's request and Range parsing, streaming the already open file."""

    def __init__(self, *args, stream: BinaryIO, **kwargs):
        super().__init__(*args, **kwargs)
        self._stream = stream

    async def _segment(self, send: Send, start: int, end: int) -> None:
        await to_thread.run_sync(self._stream.seek, start)
        while start < end:
            data = await to_thread.run_sync(
                self._stream.read, min(self.chunk_size, end - start)
            )
            if not data:
                raise OSError("Artifact shortened during download")
            start += len(data)
            await send({"type": "http.response.body", "body": data, "more_body": True})

    async def _handle_simple(
        self, send: Send, send_header_only: bool, send_pathsend: bool
    ) -> None:
        await send(
            {
                "type": "http.response.start",
                "status": self.status_code,
                "headers": self.raw_headers,
            }
        )
        if not send_header_only:
            await self._segment(send, 0, int(self.headers["content-length"]))
        await send({"type": "http.response.body", "body": b"", "more_body": False})

    async def _handle_single_range(
        self, send: Send, start: int, end: int, file_size: int, send_header_only: bool
    ) -> None:
        self.headers["content-range"] = f"bytes {start}-{end - 1}/{file_size}"
        self.headers["content-length"] = str(end - start)
        await send(
            {"type": "http.response.start", "status": 206, "headers": self.raw_headers}
        )
        if not send_header_only:
            await self._segment(send, start, end)
        await send({"type": "http.response.body", "body": b"", "more_body": False})

    async def _handle_multiple_ranges(
        self,
        send: Send,
        ranges: list[tuple[int, int]],
        file_size: int,
        send_header_only: bool,
    ) -> None:
        boundary = token_hex(16)
        media_type = self.headers["content-type"]
        parts = [
            (
                f"--{boundary}\r\nContent-Type: {media_type}\r\n"
                f"Content-Range: bytes {start}-{end - 1}/{file_size}\r\n\r\n"
            ).encode("latin-1")
            for start, end in ranges
        ]
        closing = f"--{boundary}--\r\n".encode("ascii")
        length = len(closing) + sum(
            len(header) + end - start + 2 for header, (start, end) in zip(parts, ranges)
        )
        self.headers["content-type"] = f"multipart/byteranges; boundary={boundary}"
        self.headers["content-length"] = str(length)
        await send(
            {"type": "http.response.start", "status": 206, "headers": self.raw_headers}
        )
        if not send_header_only:
            for header, (start, end) in zip(parts, ranges):
                await send(
                    {"type": "http.response.body", "body": header, "more_body": True}
                )
                await self._segment(send, start, end)
                await send(
                    {"type": "http.response.body", "body": b"\r\n", "more_body": True}
                )
        await send(
            {
                "type": "http.response.body",
                "body": b"" if send_header_only else closing,
                "more_body": False,
            }
        )
