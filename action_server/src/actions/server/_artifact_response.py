"""File responses for previously authorized, filesystem-backed Run artifacts."""

import os
import sys
from contextlib import AsyncExitStack
from pathlib import Path

from fastapi.concurrency import contextmanager_in_threadpool
from starlette.responses import FileResponse, JSONResponse
from starlette.types import Receive, Scope, Send

from ._artifact_storage import ArtifactStorageError, open_artifact


class ArtifactFileResponse(FileResponse):
    """Keep the selected file open through Starlette's full or range response."""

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

            if sys.platform == "linux":
                # A server-side path transfer could outlive the descriptor.
                extensions = dict(scope.get("extensions", {}))
                extensions.pop("http.response.pathsend", None)
                scope = {**scope, "extensions": extensions}
                path = Path("/proc/self/fd") / str(stream.fileno())
            response = FileResponse(
                path,
                status_code=self.status_code,
                headers=self.headers,
                media_type=self.media_type,
                stat_result=current,
                background=self.background,
            )
            await response(scope, receive, send)
