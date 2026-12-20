"""Contract tests for cross-platform ManagedCloudflareConnector and verified installer."""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import stat
import subprocess
import sys
from pathlib import Path

import httpx2
import pytest

from actions.server._exposure_connector import (
    ConnectorError,
    ManagedCloudflareConnector,
    detect_cloudflared,
    install_cloudflared,
)


def _write_fake_cloudflared(
    path: Path,
    *,
    version: str = "2025.4.0",
    mode: str = "register",
    marker: Path | None = None,
) -> Path:
    script = f"""
import json, os, sys, time
from pathlib import Path

args = sys.argv[1:]
if args == ["--version"]:
    print("cloudflared version {version} (built 2025-04-01)")
    raise SystemExit(0)

marker_path = {str(marker)!r}
if marker_path != "None":
    token_val = ""
    if len(args) >= 4 and args[:3] == ["tunnel", "run", "--token-file"]:
        token_val = Path(args[3]).read_text(encoding="utf-8").strip()
    Path(marker_path).write_text(
        json.dumps(
            {{
                "argv": args,
                "token_ok": token_val == "synthetic-managed-token-value",
                "env_keys": sorted(os.environ.keys()),
                "has_proxy": os.environ.get("HTTPS_PROXY"),
            }}
        ),
        encoding="utf-8",
    )

mode = {mode!r}
if mode == "early_exit":
    sys.stderr.write("ERR failed to connect\\n")
    sys.stderr.flush()
    raise SystemExit(1)
elif mode == "hang":
    sys.stderr.write("INF starting tunnel...\\n")
    sys.stderr.flush()
    time.sleep(30)
elif mode == "register_alt":
    sys.stderr.write("INF Connection abc123 registered connIndex=0\\n")
    sys.stderr.flush()
    time.sleep(30)
else:
    # Write heavy output to BOTH stdout and stderr around registration to verify draining
    sys.stdout.write("x" * 32768 + "\\n")
    sys.stdout.flush()
    sys.stderr.write("2025-04-01T00:00:00Z INF Registered tunnel connection connIndex=0\\n")
    sys.stderr.flush()
    for _ in range(10):
        os.write(1, b"y" * 16384)
        os.write(2, b"z" * 16384)
    time.sleep(30)
"""
    path.write_text(script, encoding="utf-8")
    return path


def _write_token(path: Path, value: str = "synthetic-managed-token-value") -> Path:
    path.write_text(value, encoding="utf-8")
    if os.name != "nt":
        path.chmod(0o600)
    return path


@pytest.fixture
def fake_cloudflared(monkeypatch):
    """Launch only registered fixture scripts with Python, including on Windows."""
    scripts: set[str] = set()
    popen = subprocess.Popen
    interpreter = getattr(sys, "_base_executable", None) or sys.executable

    def launch(args, *positional, **kwargs):
        if isinstance(args, list) and args and args[0] in scripts:
            args = [interpreter, "-I", *args]
        return popen(args, *positional, **kwargs)

    def write(path: Path, **options) -> Path:
        script = _write_fake_cloudflared(path.with_suffix(".py"), **options)
        scripts.add(str(script))
        return script

    monkeypatch.setattr(subprocess, "Popen", launch)
    return write


def test_detect_cloudflared_enforces_min_version_2025_4_0(
    tmp_path: Path, fake_cloudflared
):
    old_bin = fake_cloudflared(tmp_path / "cloudflared-old", version="2024.12.2")
    info_old = detect_cloudflared(old_bin)
    assert info_old.supported is False
    assert info_old.version == "2024.12.2"
    assert info_old.remediation is not None
    assert "2025.4.0" in info_old.remediation

    new_bin = fake_cloudflared(tmp_path / "cloudflared-new", version="2025.4.0")
    info_new = detect_cloudflared(new_bin)
    assert info_new.supported is True
    assert info_new.version == "2025.4.0"
    assert info_new.version_tuple == (2025, 4, 0)
    assert info_new.remediation is None

    missing = detect_cloudflared(tmp_path / "does-not-exist")
    assert missing.supported is False
    assert missing.path is None
    assert missing.remediation is not None


def test_managed_connector_scrubs_env_uses_token_file_and_detects_edge(
    tmp_path: Path, monkeypatch, fake_cloudflared
):
    marker = tmp_path / "marker.json"
    binary = fake_cloudflared(tmp_path / "cloudflared", marker=marker)
    token_file = _write_token(tmp_path / "token")

    # Inject sensitive secrets into parent env that MUST NEVER leak to cloudflared
    monkeypatch.setenv("CLOUDFLARE_API_TOKEN", "canary-cf-api")
    monkeypatch.setenv("CLOUDFLARE_TUNNEL_TOKEN", "canary-cf-tunnel")
    monkeypatch.setenv("TUNNEL_TOKEN", "canary-tunnel-tok")
    monkeypatch.setenv("ACTION_SERVER_API_KEY", "canary-action-key")
    monkeypatch.setenv("API_KEY", "canary-api-key")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "canary-aws")
    monkeypatch.setenv("OPENAI_API_KEY", "canary-openai")
    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:8888")

    connector = ManagedCloudflareConnector(
        binary_path=binary,
        token_path=token_file,
        public_url="https://mcp.yorko.io",
        startup_timeout=10.0,
    )
    assert connector.is_available() is True

    async def exercise():
        tunnel = await connector.start(8912)
        try:
            assert connector.edge_connected is True
            assert connector.connected_at is not None
            assert tunnel.public_url == "https://mcp.yorko.io"
            assert tunnel.local_port == 8912
            assert tunnel.process is not None and tunnel.process.poll() is None

            observed = json.loads(marker.read_text(encoding="utf-8"))
            assert observed["argv"] == [
                "tunnel",
                "run",
                "--token-file",
                str(token_file),
            ]
            assert "synthetic-managed-token-value" not in " ".join(observed["argv"])
            assert observed["token_ok"] is True
            assert observed["has_proxy"] == "http://127.0.0.1:8888"

            leaked = {
                "CLOUDFLARE_API_TOKEN",
                "CLOUDFLARE_TUNNEL_TOKEN",
                "TUNNEL_TOKEN",
                "ACTION_SERVER_API_KEY",
                "API_KEY",
                "AWS_SECRET_ACCESS_KEY",
                "OPENAI_API_KEY",
            }.intersection(observed["env_keys"])
            assert leaked == set(), f"Secrets leaked to child env: {leaked}"
        finally:
            await connector.stop(tunnel)

        assert connector.edge_connected is False
        assert tunnel.process is not None and tunnel.process.poll() is not None
        assert all(
            not reader.is_alive() for reader in tunnel.process._cloudflared_readers
        )

    asyncio.run(exercise())


def test_managed_connector_accepts_alt_registered_log_format(
    tmp_path: Path, fake_cloudflared
):
    binary = fake_cloudflared(tmp_path / "cloudflared", mode="register_alt")
    token_file = _write_token(tmp_path / "token")
    connector = ManagedCloudflareConnector(
        binary_path=binary,
        token_path=token_file,
        public_url="https://mcp.yorko.io",
        startup_timeout=10.0,
    )

    async def exercise():
        tunnel = await connector.start(8912)
        try:
            assert connector.edge_connected is True
        finally:
            await connector.stop(tunnel)

    asyncio.run(exercise())


def test_managed_connector_rejects_old_version_and_unsafe_token_files(
    tmp_path: Path, fake_cloudflared
):
    old_bin = fake_cloudflared(tmp_path / "cloudflared-old", version="2025.3.9")
    good_bin = fake_cloudflared(tmp_path / "cloudflared-good", version="2025.4.0")
    token_file = _write_token(tmp_path / "token")

    # Old cloudflared refused
    old_connector = ManagedCloudflareConnector(
        binary_path=old_bin,
        token_path=token_file,
        public_url="https://mcp.yorko.io",
    )
    with pytest.raises(ConnectorError, match="2025.4.0"):
        asyncio.run(old_connector.start(8912))

    # Symlink token refused
    link = tmp_path / "token-link"
    link.symlink_to(token_file)
    with pytest.raises(ConnectorError, match="regular non-symlink"):
        asyncio.run(
            ManagedCloudflareConnector(
                binary_path=good_bin,
                token_path=link,
                public_url="https://mcp.yorko.io",
            ).start(8912)
        )

    # Empty token refused
    empty = _write_token(tmp_path / "empty", value="   ")
    with pytest.raises(ConnectorError, match="empty"):
        asyncio.run(
            ManagedCloudflareConnector(
                binary_path=good_bin,
                token_path=empty,
                public_url="https://mcp.yorko.io",
            ).start(8912)
        )

    # Loose POSIX permissions refused
    if os.name != "nt":
        loose = _write_token(tmp_path / "loose")
        loose.chmod(0o644)
        with pytest.raises(ConnectorError, match="0600"):
            asyncio.run(
                ManagedCloudflareConnector(
                    binary_path=good_bin,
                    token_path=loose,
                    public_url="https://mcp.yorko.io",
                ).start(8912)
            )

        # Hardlinked token file refused (st_nlink != 1)
        hardlink_src = _write_token(tmp_path / "hardlink-src")
        hardlink_alias = tmp_path / "hardlink-alias"
        os.link(hardlink_src, hardlink_alias)
        with pytest.raises(ConnectorError, match="hardlinked"):
            asyncio.run(
                ManagedCloudflareConnector(
                    binary_path=good_bin,
                    token_path=hardlink_alias,
                    public_url="https://mcp.yorko.io",
                ).start(8912)
            )

        # Symlinked parent directory ancestor refused
        real_dir = tmp_path / "real-dir"
        real_dir.mkdir()
        nested_tok = _write_token(real_dir / "nested-token")
        symlink_dir = tmp_path / "symlink-dir"
        symlink_dir.symlink_to(real_dir)
        with pytest.raises(ConnectorError, match="links"):
            asyncio.run(
                ManagedCloudflareConnector(
                    binary_path=good_bin,
                    token_path=symlink_dir / nested_tok.name,
                    public_url="https://mcp.yorko.io",
                ).start(8912)
            )


def test_managed_connector_handles_early_exit_timeout_and_cancellation(
    tmp_path: Path, fake_cloudflared
):
    token_file = _write_token(tmp_path / "token")

    # Early exit
    exiting_bin = fake_cloudflared(tmp_path / "exit-bin", mode="early_exit")
    conn_exit = ManagedCloudflareConnector(
        binary_path=exiting_bin,
        token_path=token_file,
        public_url="https://mcp.yorko.io",
        startup_timeout=5.0,
    )
    with pytest.raises(ConnectorError, match="exited before registering"):
        asyncio.run(conn_exit.start(8912))
    assert conn_exit.edge_connected is False

    # Timeout
    hanging_bin = fake_cloudflared(tmp_path / "hang-bin", mode="hang")
    conn_timeout = ManagedCloudflareConnector(
        binary_path=hanging_bin,
        token_path=token_file,
        public_url="https://mcp.yorko.io",
        startup_timeout=0.2,
    )
    with pytest.raises(TimeoutError, match="Timed out"):
        asyncio.run(conn_timeout.start(8912))
    assert conn_timeout.edge_connected is False

    # Cancellation during startup reaps child cleanly
    async def exercise_cancel():
        conn_cancel = ManagedCloudflareConnector(
            binary_path=hanging_bin,
            token_path=token_file,
            public_url="https://mcp.yorko.io",
            startup_timeout=10.0,
        )
        task = asyncio.create_task(conn_cancel.start(8912))
        await asyncio.sleep(0.15)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert conn_cancel.edge_connected is False

    asyncio.run(exercise_cancel())


def test_install_cloudflared_verifies_sha256_and_rejects_tampering(tmp_path: Path):
    payload = b"#!/bin/sh\necho 'cloudflared version 2025.4.0'\n"
    expected_sha = hashlib.sha256(payload).hexdigest()
    dest = tmp_path / "bin"

    # Happy path
    transport_ok = httpx2.MockTransport(
        lambda _req: httpx2.Response(200, content=payload)
    )
    installed = install_cloudflared(
        dest,
        expected_sha256=expected_sha,
        download_url="https://github.com/cloudflare/cloudflared/releases/download/2025.4.0/cloudflared-linux-amd64",
        transport=transport_ok,
    )
    assert installed.is_file()
    assert installed.read_bytes() == payload
    if os.name != "nt":
        assert stat.S_IMODE(installed.stat().st_mode) == 0o755

    # SHA-256 mismatch refuses and leaves existing binary intact with zero temp files left
    bad_transport = httpx2.MockTransport(
        lambda _req: httpx2.Response(200, content=b"tampered-binary-bytes")
    )
    with pytest.raises(ConnectorError, match="SHA-256 mismatch"):
        install_cloudflared(
            dest,
            expected_sha256=expected_sha,
            download_url="https://github.com/cloudflare/cloudflared/releases/download/2025.4.0/cloudflared-linux-amd64",
            transport=bad_transport,
        )
    assert installed.read_bytes() == payload
    assert [p.name for p in dest.iterdir()] == [installed.name]

    # Non-HTTPS URL rejected
    with pytest.raises(ValueError, match="HTTPS"):
        install_cloudflared(
            dest,
            expected_sha256=expected_sha,
            download_url="http://example.test/cloudflared",
            transport=transport_ok,
        )

    # Follows HTTPS 302 redirect (GitHub Releases -> objects.githubusercontent.com)
    seen_urls: list[str] = []

    def _https_redirect_handler(request: httpx2.Request) -> httpx2.Response:
        seen_urls.append(str(request.url))
        if request.url.host == "github.com":
            return httpx2.Response(
                302,
                headers={
                    "location": "https://objects.githubusercontent.com/releases/cloudflared?sig=abc"
                },
            )
        if request.url.host == "objects.githubusercontent.com":
            return httpx2.Response(200, content=payload)
        return httpx2.Response(404)

    dest_redir = tmp_path / "bin-redir"
    installed_redir = install_cloudflared(
        dest_redir,
        expected_sha256=expected_sha,
        download_url="https://github.com/cloudflare/cloudflared/releases/download/2025.4.0/cloudflared",
        transport=httpx2.MockTransport(_https_redirect_handler),
    )
    assert installed_redir.read_bytes() == payload
    assert seen_urls == [
        "https://github.com/cloudflare/cloudflared/releases/download/2025.4.0/cloudflared",
        "https://objects.githubusercontent.com/releases/cloudflared?sig=abc",
    ]

    # Rejects HTTP downgrade on redirect
    downgrade_transport = httpx2.MockTransport(
        lambda _req: httpx2.Response(
            302, headers={"location": "http://mirror.example.test/cloudflared"}
        )
    )
    with pytest.raises(ConnectorError, match="HTTPS"):
        install_cloudflared(
            dest,
            expected_sha256=expected_sha,
            download_url="https://github.com/cloudflare/cloudflared/releases/download/2025.4.0/cloudflared",
            transport=downgrade_transport,
        )

    # Rejects redirect containing embedded credentials
    userinfo_transport = httpx2.MockTransport(
        lambda _req: httpx2.Response(
            302,
            headers={"location": "https://user:pass@mirror.example.test/cloudflared"},
        )
    )
    with pytest.raises(ConnectorError, match="HTTPS"):
        install_cloudflared(
            dest,
            expected_sha256=expected_sha,
            download_url="https://github.com/cloudflare/cloudflared/releases/download/2025.4.0/cloudflared",
            transport=userinfo_transport,
        )

    # Rejects >3 redirect hops
    hop_count = 0

    def _too_many_hops(request: httpx2.Request) -> httpx2.Response:
        nonlocal hop_count
        hop_count += 1
        return httpx2.Response(
            302,
            headers={"location": f"https://mirror.example.test/hop-{hop_count}"},
        )

    with pytest.raises(ConnectorError, match="maximum redirects"):
        install_cloudflared(
            dest,
            expected_sha256=expected_sha,
            download_url="https://github.com/cloudflare/cloudflared/releases/download/2025.4.0/cloudflared",
            transport=httpx2.MockTransport(_too_many_hops),
        )
    assert hop_count == 4

    # Oversized binary rejected
    with pytest.raises(ConnectorError, match="size limit"):
        install_cloudflared(
            dest,
            expected_sha256=expected_sha,
            download_url="https://github.com/cloudflare/cloudflared/releases/download/2025.4.0/cloudflared",
            transport=transport_ok,
            max_bytes=8,
        )
