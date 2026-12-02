from actions._action import get_x_action_invocation_context

FileId = str
_MAX_FILE_SIZE = 50 * 1024 * 1024


def _remote_url(value: str, *, allow_http_loopback: bool = False) -> str:
    """Validate a service or presigned URL before sending data to it."""
    import urllib.parse

    parsed = urllib.parse.urlparse(value)
    if (
        parsed.scheme not in {"https", "http"}
        or not parsed.hostname
        or parsed.username is not None
        or parsed.password is not None
        or parsed.fragment
    ):
        raise ValueError("Attachment service returned an unsafe URL")
    if parsed.scheme == "http" and (
        not allow_http_loopback
        or parsed.hostname not in {"localhost", "127.0.0.1", "::1"}
    ):
        raise ValueError("Attachment service URLs must use HTTPS")
    return value


class _Client:
    _local_path: str | None = None

    def __init__(self, file_management_url_value: str = ""):
        """

        :param file_management_url_value: Service URL or explicit local file URI.
            Otherwise ACTIONS_FILE_MANAGEMENT_URL is used, followed by the
            deprecated SEMA4AI_FILE_MANAGEMENT_URL and FILE_MANAGEMENT_URL aliases.
        """
        import os
        import urllib

        from actions import _uris

        if not file_management_url_value:
            file_management_url_value = os.environ.get(
                "ACTIONS_FILE_MANAGEMENT_URL", ""
            )
            if not file_management_url_value:
                file_management_url_value = os.environ.get(
                    "SEMA4AI_FILE_MANAGEMENT_URL", ""
                )
            if not file_management_url_value:
                file_management_url_value = os.environ.get("FILE_MANAGEMENT_URL", "")
        else:
            file_management_url_value = file_management_url_value

        self._url = file_management_url_value
        if not self._url:
            raise ValueError(
                """Set ACTIONS_FILE_MANAGEMENT_URL to an HTTPS attachment service
or an explicit local file URI (file:///path/to/directory)."""
            )

        parsed_url = urllib.parse.urlparse(self._url)
        self._is_local_mode: bool = parsed_url.scheme == "file"
        if self._is_local_mode:
            self._local_path = _uris.to_fs_path(self._url)
        else:
            if parsed_url.query or parsed_url.fragment:
                raise ValueError(
                    "Attachment service URL must not contain query or fragment"
                )
            self._url = _remote_url(
                self._url,
                allow_http_loopback=parsed_url.scheme == "http"
                and parsed_url.hostname in {"localhost", "127.0.0.1", "::1"},
            ).rstrip("/")
            self._local_path = None

    def is_local_mode(self) -> bool:
        return self._is_local_mode

    def get_bytes(self, filename: str, thread_id: str) -> bytes:
        self._validate_filename(filename)
        if self.is_local_mode():
            assert (
                self._local_path is not None
            ), "Expected local_path to be set when in local mode."
            p = self._local_file_path(filename, create_parent=False)
            return self._read_local_bounded(p)
        else:
            # In this case we have the following protocol to follow: a GET request
            # is done to the server (to <_url>/threads) sending the `x-action-invocation-context`
            # header with a body with a json with {"file_name": <filename>}. The server
            # will then respond with a body with:
            # response.body {
            # file_url: HTTPS presigned-get URL (HTTP is accepted only for a same-origin loopback development service)
            # }
            # The client will then do a GET request to the file_url with the content of the file and
            # should later send the upload complete notification.
            from urllib.parse import quote

            import actions_http

            url = f"{self._url}/threads/{quote(thread_id, safe='')}/file-by-ref"
            headers = {
                "Content-Type": "application/json",
                "x-action-invocation-context": get_x_action_invocation_context(),
            }

            # Send the initial request
            response = actions_http.get(
                url, fields={"file_ref": filename}, headers=headers, redirect=False
            )
            self._raise_for_status(
                f"Failed to get file {filename} from {self._url}.", response, (200,)
            )

            response_data = response.json()
            file_url = response_data.get("file_url")
            if not file_url:
                raise ValueError(
                    f"Failed to get file {filename}: attachment service omitted file_url"
                )

            file_url = _remote_url(
                file_url,
                allow_http_loopback=self._allow_http_loopback_url(file_url),
            )
            response = actions_http.get(file_url, preload_content=False, redirect=False)
            self._raise_for_status(
                f"Failed to get file {filename} from the attachment service.",
                response,
                (200,),
            )
            return self._read_bounded(response)

    @staticmethod
    def _read_bounded(response) -> bytes:
        length = response.headers.get("Content-Length")
        if length and int(length) > _MAX_FILE_SIZE:
            response.close()
            raise ValueError("Attachment exceeds the 50 MiB size limit")
        chunks = []
        size = 0
        try:
            for chunk in response.stream(64 * 1024):
                size += len(chunk)
                if size > _MAX_FILE_SIZE:
                    raise ValueError("Attachment exceeds the 50 MiB size limit")
                chunks.append(chunk)
        finally:
            response.close()
        return b"".join(chunks)

    @staticmethod
    def _read_local_bounded(path) -> bytes:
        import os

        descriptor = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
        chunks = []
        size = 0
        try:
            while chunk := os.read(descriptor, 64 * 1024):
                size += len(chunk)
                if size > _MAX_FILE_SIZE:
                    raise ValueError("Attachment exceeds the 50 MiB size limit")
                chunks.append(chunk)
        finally:
            os.close(descriptor)
        return b"".join(chunks)

    def _local_file_path(self, filename: str, *, create_parent: bool):
        from pathlib import Path

        self._validate_filename(filename)
        assert self._local_path is not None
        root = Path(self._local_path).resolve()
        candidate = root / filename
        if create_parent:
            root.mkdir(parents=True, exist_ok=True)
            root = root.resolve()
        try:
            candidate.resolve(strict=False).relative_to(root)
        except ValueError as error:
            raise ValueError(
                "Attachment path escapes the configured local root"
            ) from error
        if candidate.is_symlink():
            raise ValueError("Attachment path must not be a symlink")
        return candidate

    @staticmethod
    def _validate_filename(filename: str) -> None:
        if (
            not filename
            or filename in {".", ".."}
            or "/" in filename
            or "\\" in filename
            or "\0" in filename
            or any(ord(char) < 32 for char in filename)
        ):
            raise ValueError("Attachment name must be a single safe filename")

    def _allow_http_loopback_url(self, value: str) -> bool:
        import urllib.parse

        base = urllib.parse.urlparse(self._url)
        candidate = urllib.parse.urlparse(value)
        return (
            base.scheme == "http"
            and base.hostname in {"localhost", "127.0.0.1", "::1"}
            and candidate.scheme == "http"
            and candidate.netloc == base.netloc
        )

    def _raise_for_status(
        self, message: str, response, valid_statuses: tuple[int, ...]
    ):
        if response.status not in valid_statuses:
            close = getattr(response, "close", None)
            if close is not None:
                close()
            raise ValueError(f"{message}\nStatus: {response.status}")

    def set_bytes(
        self,
        filename: str,
        content: bytes,
        thread_id: str,
        content_type: str = "application/octet-stream",
    ) -> FileId:
        """
        Returns the file id (which uniquely identifies the file in the file management
        service -- usually it's the same as the filename, but it's possible that it gets
        changed by the file management service to avoid conflicts).
        """
        import os
        import tempfile

        self._validate_filename(filename)
        if not isinstance(content, bytes) or len(content) > _MAX_FILE_SIZE:
            raise ValueError("Attachment must be bytes no larger than 50 MiB")
        if self.is_local_mode():
            # Join the filename to the uri
            assert (
                self._local_path is not None
            ), "Expected local_path to be set when in local mode."
            path = self._local_file_path(filename, create_parent=True)
            with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as stream:
                temporary = stream.name
                stream.write(content)
            try:
                os.replace(temporary, path)
            finally:
                if os.path.exists(temporary):
                    os.unlink(temporary)
            file_id = filename
        else:
            # In this case we have the following protocol to follow: a POST request
            # is done to the server (to <_url>/threads/:threadId/files/request-upload) sending the `x-action-invocation-context`
            # header with a body with a json with {"file_name": <filename>}. The server
            # will then respond with a body with:
            # response.body {
            #   url: HTTPS presigned-POST URL (HTTP is accepted only for a same-origin loopback development service)
            #   form_data: {} // form data to be used in the PUT request to the url
            #   file_id: string // used for the upload complete notification
            #   file_ref: string // possibly different than the request, to handle duplicate names
            # }
            # The client will then do a POST request to the url with the content of the file and
            # should later send the upload complete notification.
            import json
            from urllib.parse import quote

            import actions_http

            thread = quote(thread_id, safe="")
            url = f"{self._url}/threads/{thread}/files/request-upload"
            headers = {
                "Content-Type": "application/json",
                "x-action-invocation-context": get_x_action_invocation_context(),
            }
            data = json.dumps(
                {
                    "file_name": filename,
                    "file_size": len(content),
                    "content_type": content_type,
                }
            ).encode("utf-8")

            # Send the initial request
            response = actions_http.post(
                url, body=data, headers=headers, redirect=False
            )
            self._raise_for_status(
                f"Failed when requesting upload for file {filename}.",
                response,
                (200,),
            )

            response_data = response.json()
            file_url = response_data["url"]
            file_id = response_data["file_id"]
            file_ref = response_data["file_ref"]

            file_url = _remote_url(
                file_url,
                allow_http_loopback=self._allow_http_loopback_url(file_url),
            )
            # Send the file as multipart/form-data with the signed form fields.
            from urllib3.filepost import encode_multipart_formdata

            fields = list(response_data["form_data"].items())
            fields.append(("file", (filename, content)))
            encoded_data, multipart_content_type = encode_multipart_formdata(fields)
            response = actions_http.post(
                file_url,
                body=encoded_data,
                headers={"Content-Type": multipart_content_type},
                redirect=False,
            )
            self._raise_for_status(
                f"Failed when uploading file {filename} to attachment storage.",
                response,
                (200, 204),
            )

            # Send the upload complete notification
            url = f"{self._url}/threads/{thread}/files/confirm-upload"
            headers = {
                "Content-Type": "application/json",
                "x-action-invocation-context": get_x_action_invocation_context(),
            }
            data = json.dumps({"file_ref": file_ref, "file_id": file_id}).encode(
                "utf-8"
            )
            response = actions_http.post(
                url, body=data, headers=headers, redirect=False
            )
            self._raise_for_status(
                f"Failed when completing upload for file {filename}.",
                response,
                (303, 200),
            )

        return file_id

    def list_files(self, thread_id: str) -> list[str]:
        """
        Lists all files in the specified thread.

        Args:
            thread_id: The thread identifier.

        Returns:
            A list of filenames in the thread.

        Raises:
            ValueError: If the API request fails in remote mode.
        """
        from pathlib import Path

        if self.is_local_mode():
            # In local mode, list files from the filesystem
            local_path = self._local_path
            if not local_path:
                raise RuntimeError("Local path is not set in client")

            path = Path(local_path)
            files = []

            if path.exists() and path.is_dir():
                for file_path in path.iterdir():
                    if file_path.is_file() and not file_path.is_symlink():
                        files.append(file_path.name)

            return sorted(files)
        else:
            # In remote mode, call the file management server API
            from urllib.parse import quote

            import actions_http

            url = f"{self._url}/threads/{quote(thread_id, safe='')}/files"
            headers = {
                "Content-Type": "application/json",
                "x-action-invocation-context": get_x_action_invocation_context(),
            }

            response = actions_http.get(url, headers=headers, redirect=False)
            self._raise_for_status(
                f"Failed to list files from thread {thread_id}.", response, (200,)
            )

            response_data = response.json()
            files = []
            for entry in response_data:
                file_ref = entry["file_ref"]
                self._validate_filename(file_ref)
                files.append(file_ref)

            return sorted(files)
