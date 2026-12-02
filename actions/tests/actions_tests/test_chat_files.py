from pathlib import Path
from unittest.mock import patch

import pytest


@pytest.fixture
def dummy_server(tmpdir):
    from actions_tests.files_dummy_server import FilesDummyServer

    ret = FilesDummyServer(Path(tmpdir) / "files")
    ret.start()
    yield ret
    ret.stop()


def test_client_local_mode(tmpdir):
    from actions.chat import _client

    p = Path(tmpdir)
    uri = p.as_uri()
    client = _client._Client(uri)
    assert client.is_local_mode()

    client.set_bytes("test.txt", b"some-content", thread_id="some-thread-id")
    assert client.get_bytes("test.txt", thread_id="some-thread-id") == b"some-content"


def test_local_profile_accepts_synthetic_resume_and_documents_shared_scope(tmpdir):
    from actions.chat import _client

    client = _client._Client(Path(tmpdir).as_uri())
    resume = b"Name: Example Person\nExperience: Synthetic test data\n"
    client.set_bytes("synthetic-resume.txt", resume, thread_id="thread-a")
    assert client.get_bytes("synthetic-resume.txt", thread_id="thread-b") == resume


def test_client_local_mode_list_files(tmpdir):
    from actions.chat import _client

    p = Path(tmpdir)
    uri = p.as_uri()
    client = _client._Client(uri)
    assert client.is_local_mode()

    # Initially empty
    files = client.list_files(thread_id="some-thread-id")
    assert files == []

    # Add some files
    client.set_bytes("test1.txt", b"content1", thread_id="some-thread-id")
    client.set_bytes("test2.json", b"content2", thread_id="some-thread-id")
    client.set_bytes("test3.pdf", b"content3", thread_id="some-thread-id")

    # List files
    files = client.list_files(thread_id="some-thread-id")
    assert len(files) == 3
    assert "test1.txt" in files
    assert "test2.json" in files
    assert "test3.pdf" in files


def test_client_server_write_to_local(dummy_server):
    from actions.chat import _client

    uri = f"http://localhost:{dummy_server.get_port()}"
    client = _client._Client(uri)
    assert not client.is_local_mode()

    client.set_bytes("test.txt", b"some-content", thread_id="some-thread-id")
    assert client.get_bytes("test.txt", thread_id="some-thread-id") == b"some-content"


def test_client_server_list_files(dummy_server):
    from actions.chat import _client

    uri = f"http://localhost:{dummy_server.get_port()}"
    client = _client._Client(uri)
    assert not client.is_local_mode()

    # Initially empty
    files = client.list_files(thread_id="some-thread-id")
    assert files == []

    # Add some files
    client.set_bytes("test1.txt", b"content1", thread_id="some-thread-id")
    client.set_bytes("test2.json", b"content2", thread_id="some-thread-id")
    client.set_bytes("test3.pdf", b"content3", thread_id="some-thread-id")

    # List files
    files = client.list_files(thread_id="some-thread-id")
    assert len(files) == 3
    assert "test1.txt" in files
    assert "test2.json" in files
    assert "test3.pdf" in files


def test_client_server_write_to_url(dummy_server):
    from actions.chat import _client

    dummy_server.set_write_to_local(False)

    uri = f"http://localhost:{dummy_server.get_port()}"
    client = _client._Client(uri)
    assert not client.is_local_mode()

    client.set_bytes("test.txt", b"some-content", thread_id="some-thread-id")
    assert client.get_bytes("test.txt", thread_id="some-thread-id") == b"some-content"


def test_client_remote_round_trip_preserves_file_bytes_and_content_type(dummy_server):
    from actions.chat import _client

    client = _client._Client(f"http://localhost:{dummy_server.get_port()}")
    csv_bytes = b"id,name\n1,synthetic\n"
    json_bytes = b'{"ok":true,"sample":"synthetic"}'
    client.set_bytes("export.csv", csv_bytes, "thread-one", "text/csv")
    client.set_bytes("export.json", json_bytes, "thread-one", "application/json")

    assert client.list_files("thread-one") == ["export.csv", "export.json"]
    assert client.get_bytes("export.csv", "thread-one") == csv_bytes
    assert client.get_bytes("export.json", "thread-one") == json_bytes
    assert dummy_server.upload_metadata["export.csv"]["content_type"] == "text/csv"
    assert (
        dummy_server.upload_metadata["export.json"]["content_type"]
        == "application/json"
    )
    client.set_bytes("export.csv", b"id,name\n2,replaced\n", "thread-one", "text/csv")
    assert client.get_bytes("export.csv", "thread-one") == b"id,name\n2,replaced\n"


def test_failed_remote_upload_does_not_confirm_publication(monkeypatch):
    from actions.chat import _client

    class Response:
        def __init__(self, status, body=None):
            self.status = status
            self._body = body

        def json(self):
            return self._body

    calls = []

    def post(url, **kwargs):
        calls.append((url, kwargs))
        if url.endswith("request-upload"):
            return Response(
                200,
                {
                    "url": "https://storage.example.test/upload",
                    "form_data": {},
                    "file_id": "synthetic-id",
                    "file_ref": "export.csv",
                },
            )
        return Response(500)

    monkeypatch.setattr("actions_http.post", post)
    client = _client._Client("https://attachments.example.test")
    with pytest.raises(ValueError, match="Status: 500"):
        client.set_bytes("export.csv", b"id,status\n1,synthetic\n", "thread")
    assert len(calls) == 2
    assert "confirm-upload" not in calls[-1][0]
    assert calls[0][1]["redirect"] is False
    assert calls[1][1]["redirect"] is False


def test_native_config_precedes_deprecated_aliases(monkeypatch, tmpdir):
    from actions import _uris
    from actions.chat import _client

    monkeypatch.setenv("ACTIONS_FILE_MANAGEMENT_URL", Path(tmpdir, "native").as_uri())
    monkeypatch.setenv("SEMA4AI_FILE_MANAGEMENT_URL", Path(tmpdir, "legacy").as_uri())
    monkeypatch.setenv("FILE_MANAGEMENT_URL", Path(tmpdir, "old").as_uri())
    client = _client._Client()
    assert client._local_path == _uris.to_fs_path(Path(tmpdir, "native").as_uri())


@pytest.mark.parametrize(
    "alias", ["SEMA4AI_FILE_MANAGEMENT_URL", "FILE_MANAGEMENT_URL"]
)
def test_deprecated_config_aliases_remain_supported(monkeypatch, tmpdir, alias):
    from actions.chat import _client

    monkeypatch.delenv("ACTIONS_FILE_MANAGEMENT_URL", raising=False)
    monkeypatch.delenv("SEMA4AI_FILE_MANAGEMENT_URL", raising=False)
    monkeypatch.delenv("FILE_MANAGEMENT_URL", raising=False)
    monkeypatch.setenv(alias, Path(tmpdir).as_uri())
    assert _client._Client().is_local_mode()


@pytest.mark.parametrize(
    "name", ["../outside", "..\\outside", "nested/name", "nested\\name"]
)
def test_local_client_rejects_path_components(tmpdir, name):
    from actions.chat import _client

    client = _client._Client(Path(tmpdir).as_uri())
    with pytest.raises(ValueError, match="safe filename"):
        client.set_bytes(name, b"synthetic", "ignored")


def test_local_client_rejects_symlink_escape(tmp_path):
    from actions.chat import _client

    root = tmp_path / "attachments"
    root.mkdir()
    outside = tmp_path / "outside.txt"
    outside.write_bytes(b"private")
    (root / "link.txt").symlink_to(outside)
    client = _client._Client(root.as_uri())
    with pytest.raises(ValueError, match="symlink|escapes"):
        client.get_bytes("link.txt", "ignored")
    with pytest.raises(ValueError, match="escapes"):
        client.set_bytes("link.txt", b"synthetic", "ignored")


@pytest.mark.parametrize(
    "file_url",
    [
        "file:///etc/passwd",
        "http://127.0.0.1:22/private",
        "https://user:secret@example.com/file",
    ],
)
def test_remote_protocol_rejects_unsafe_file_urls(monkeypatch, file_url):
    from actions.chat import _client

    client = _client._Client("https://attachments.example.test")
    monkeypatch.setattr(
        "actions_http.get",
        lambda *args, **kwargs: type(
            "Response", (), {"status": 200, "json": lambda self: {"file_url": file_url}}
        )(),
    )
    with pytest.raises(ValueError, match="unsafe URL|HTTPS"):
        client.get_bytes("file.txt", "thread")


def test_actions_file_api(monkeypatch, tmpdir):
    monkeypatch.setenv("ACTIONS_FILE_MANAGEMENT_URL", Path(tmpdir).as_uri())

    from actions import chat

    chat.attach_file_content("my-file.txt", b"some text")
    assert chat.get_file_content("my-file.txt") == b"some text"

    # Repeated names replace the existing file atomically.
    chat.attach_file_content("my-file.txt", b"another text")

    # Previous content is preserved
    assert chat.get_file_content("my-file.txt") == b"another text"


def test_actions_list_files_api(monkeypatch, tmpdir):
    monkeypatch.setenv("ACTIONS_FILE_MANAGEMENT_URL", Path(tmpdir).as_uri())

    from actions import chat

    # Initially empty
    files = chat.list_files()
    assert files == []

    # Add some files
    chat.attach_file_content("file3.pdf", b"content3")
    chat.attach_file_content("file1.txt", b"content1")
    chat.attach_file_content("file2.json", b"content2")

    # List files
    files = chat.list_files()
    assert len(files) == 3
    assert "file1.txt" in files
    assert "file2.json" in files
    assert "file3.pdf" in files
    assert files == ["file1.txt", "file2.json", "file3.pdf"]


def test_actions_api_round_trips_synthetic_resume_and_exports(monkeypatch, tmp_path):
    monkeypatch.setenv("ACTIONS_FILE_MANAGEMENT_URL", tmp_path.as_uri())
    from actions import chat

    resume = b"Name: Example Person\nExperience: Synthetic test data\n"
    chat.attach_file_content("synthetic-resume.txt", resume, "text/plain")
    chat.attach_file_content("export.csv", b"id,status\n1,synthetic\n", "text/csv")
    chat.attach_file_content(
        "export.json", b'{"status":"synthetic"}', "application/json"
    )

    assert chat.get_file_content("synthetic-resume.txt") == resume
    assert chat.get_file_content("export.csv") == b"id,status\n1,synthetic\n"
    assert chat.get_file_content("export.json") == b'{"status":"synthetic"}'


def test_actions_with_agent_headers_call_from_agent_server(datadir: Path):
    import json

    from devutils.fixtures import actions_run

    # Specifies the request in the json input.
    json_output = datadir / "json.output"
    json_input_contents = {
        "custom_cls": {"filename": str(json_output), "price": 100},
        "request": {
            "headers": {
                "x-action_invocation_id": "call-id-3vvrnSc",
                "x-invoked_by_assistant_id": "assistant-id-36eb74b3",
                "x-invoked_for_thread_id": "thread-id-95542b5c",
                "x-invoked_on_behalf_of_user_id": "user-id-7b89641f",
            }
        },
    }

    input_json = datadir / "json.input"
    input_json.write_text(json.dumps(json_input_contents))

    args = [
        "run",
        "-a",
        "action_with_agent_headers",
        datadir,
        f"--json-input={input_json}",
        "--print-input",
        "--print-result",
    ]

    env = {
        "SEMA4AI_FILE_MANAGEMENT_URL": "http://localhost:8000",
    }
    result = actions_run(args, returncode=0, cwd=str(datadir), additional_env=env)
    # assert json_output.read_text() == "value-in-header"
    output = result.stdout.decode("utf-8")
    assert "thread_id: thread-id-95542b5c" in output


def test_actions_with_agent_headers_call_with_invocation_context(datadir: Path):
    import base64
    import json

    from devutils.fixtures import actions_run

    # Specifies the request in the json input.
    json_output = datadir / "json.output"

    invocation_context = base64.b64encode(
        json.dumps(
            {
                "agent_id": "agent-id-123",
                "invoked_on_behalf_of_user_id": "user-id-123",
                "thread_id": "thread-id-123",
                "tenant_id": "tenant-id-123",
                "action_invocation_id": "action-invocation-id-123",
            }
        ).encode("utf-8")
    ).decode("ascii")

    json_input_contents = {
        "custom_cls": {"filename": str(json_output), "price": 100},
        "request": {"headers": {"x-action-invocation-context": invocation_context}},
    }

    input_json = datadir / "json.input"
    input_json.write_text(json.dumps(json_input_contents))

    args = [
        "run",
        "-a",
        "action_with_agent_headers",
        datadir,
        f"--json-input={input_json}",
        "--print-input",
        "--print-result",
    ]

    env = {
        "SEMA4AI_FILE_MANAGEMENT_URL": "http://localhost:8000",
    }
    result = actions_run(args, returncode=0, cwd=str(datadir), additional_env=env)
    # assert json_output.read_text() == "value-in-header"
    output = result.stdout.decode("utf-8")
    assert "thread_id: thread-id-123" in output


class TestFilenameValidationWindows:
    """Test filename validation on Windows platform."""

    @patch("sys.platform", new="win32")
    def test_valid_names(self):
        """Test valid filenames that should pass on Windows."""
        from actions.chat import _check_that_name_is_valid_in_filesystem

        valid_names = [
            "valid_name.txt",
            "my-file.json",
            "file123.pdf",
            "file_with_underscores.doc",
            "file-with-dashes.txt",
            "CaseSensitive.TXT",
            "unicode_文件.txt",
        ]
        for name in valid_names:
            _check_that_name_is_valid_in_filesystem(name)  # Should not raise

    @pytest.mark.parametrize(
        "filename",
        [
            "report<draft>.txt",
            "output>final.log",
            "meeting:notes.doc",
            'project"alpha".json',
            "docs/readme.txt",
            "path\\to\\file.pdf",
            "data|backup.csv",
            "query?results.xml",
            "search*.txt",
        ],
        ids=[
            "less-than",
            "greater-than",
            "colon",
            "quote",
            "forward-slash",
            "backslash",
            "pipe",
            "question",
            "asterisk",
        ],
    )
    @patch("sys.platform", new="win32")
    def test_invalid_characters(self, filename):
        """Test rejection of invalid characters on Windows."""
        from actions.chat import _check_that_name_is_valid_in_filesystem

        with pytest.raises(ValueError, match="invalid characters"):
            _check_that_name_is_valid_in_filesystem(filename)

    @patch("sys.platform", new="win32")
    def test_control_characters(self):
        """Test rejection of control characters on Windows."""
        from actions.chat import _check_that_name_is_valid_in_filesystem

        # Test various control characters
        for i in range(32):
            with pytest.raises(ValueError, match="control characters"):
                _check_that_name_is_valid_in_filesystem(f"file{chr(i)}name.txt")

    @pytest.mark.parametrize(
        "invalid_name",
        [
            "CON",
            "PRN",
            "AUX",
            "NUL",
            "COM1",
            "COM2",
            "COM3",
            "COM4",
            "COM5",
            "COM6",
            "COM7",
            "COM8",
            "COM9",
            "LPT1",
            "LPT2",
            "LPT3",
            "LPT4",
            "LPT5",
            "LPT6",
            "LPT7",
            "LPT8",
            "LPT9",
            "CON.txt",
            "PRN.doc",
            "LPT1.pdf",
            "filename.txt ",
            "filename.txt.",
        ],
    )
    @patch("sys.platform", new="win32")
    def test_invalid_names(self, invalid_name):
        """Test rejection of Windows invalid names."""
        from actions.chat import _check_that_name_is_valid_in_filesystem

        # Test uppercase
        with pytest.raises(ValueError):
            _check_that_name_is_valid_in_filesystem(invalid_name)

        # Test lowercase
        with pytest.raises(ValueError):
            _check_that_name_is_valid_in_filesystem(invalid_name.lower())

        # Test mixed case
        with pytest.raises(ValueError):
            _check_that_name_is_valid_in_filesystem(invalid_name.capitalize())


class TestFilenameValidationUnix:
    """Test filename validation on Unix-like platforms (Linux, macOS)."""

    @pytest.mark.parametrize(
        "valid_name",
        [
            "valid_name.txt",
            "file:with:colons.txt",
            "file*with*stars.txt",
            "file?with?questions.txt",
            "file<with>brackets.txt",
            'file"with"quotes.txt',
            "file|with|pipes.txt",
            "filename ",
            "filename.txt ",
            "filename.",
            "filename.txt.",
            "CON",
            "PRN",
            "AUX",
            "NUL",
            "COM1",
            "COM2",
            "COM3",
            "COM4",
            "COM5",
            "COM6",
            "COM7",
            "COM8",
            "COM9",
            "LPT1",
            "LPT2",
            "LPT3",
            "LPT4",
            "LPT5",
            "LPT6",
            "LPT7",
            "LPT8",
            "LPT9",
            "file:with:colons.txt",
        ],
    )
    @patch("sys.platform", new="linux")
    def test_valid_unix_names(self, valid_name):
        """Test that Unix allows characters restricted on Windows."""
        from actions.chat import _check_that_name_is_valid_in_filesystem

        _check_that_name_is_valid_in_filesystem(valid_name)  # Should not raise

    @pytest.mark.parametrize(
        "invalid_name",
        [
            "file/name.txt",
            "file\0name.txt",
        ],
    )
    @patch("sys.platform", new="linux")
    def test_invalid_unix_names(self, invalid_name):
        """Test rejection of forward slash on Unix."""
        from actions.chat import _check_that_name_is_valid_in_filesystem

        with pytest.raises(ValueError):
            _check_that_name_is_valid_in_filesystem(invalid_name)

    @patch("sys.platform", new="linux")
    def test_backslash_is_not_a_portable_filename(self):
        from actions.chat import _check_that_name_is_valid_in_filesystem

        with pytest.raises(ValueError, match="invalid characters"):
            _check_that_name_is_valid_in_filesystem("nested\\file.txt")


class TestFilenameValidationEdgeCases:
    """Test edge cases for filename validation."""

    @patch("sys.platform", new="linux")
    def test_empty_string(self):
        """Test rejection of empty string."""
        from actions.chat import _check_that_name_is_valid_in_filesystem

        with pytest.raises(ValueError, match="is not valid"):
            _check_that_name_is_valid_in_filesystem("")

    @patch("sys.platform", new="linux")
    def test_current_directory_dot(self):
        """Test rejection of current directory reference."""
        from actions.chat import _check_that_name_is_valid_in_filesystem

        with pytest.raises(ValueError, match="is not valid"):
            _check_that_name_is_valid_in_filesystem(".")

    @patch("sys.platform", new="linux")
    def test_parent_directory_dotdot(self):
        """Test rejection of parent directory reference."""
        from actions.chat import _check_that_name_is_valid_in_filesystem

        with pytest.raises(ValueError, match="is not valid"):
            _check_that_name_is_valid_in_filesystem("..")

    @patch("sys.platform", new="linux")
    def test_unicode_characters(self):
        """Test that Unicode characters are allowed."""
        from actions.chat import _check_that_name_is_valid_in_filesystem

        unicode_names = [
            "文件.txt",
            "файл.pdf",
            "αρχείο.doc",
            "ファイル.json",
            "🎉celebration.txt",
        ]
        for name in unicode_names:
            _check_that_name_is_valid_in_filesystem(name)  # Should not raise

    @patch("sys.platform", new="linux")
    def test_very_long_name(self):
        """Test very long filename (most filesystems have limits, but we don't enforce them)."""
        from actions.chat import _check_that_name_is_valid_in_filesystem

        # Most filesystems limit to 255 bytes, but we don't enforce that
        long_name = "a" * 300 + ".txt"
        _check_that_name_is_valid_in_filesystem(long_name)  # Should not raise

    @patch("sys.platform", new="win32")
    def test_windows_backslash_rejected(self):
        """Test that backslash is rejected on Windows."""
        from actions.chat import _check_that_name_is_valid_in_filesystem

        with pytest.raises(ValueError, match="invalid characters"):
            _check_that_name_is_valid_in_filesystem("file\\name.txt")
