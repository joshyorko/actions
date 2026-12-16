"""
Community tunnel providers for --expose functionality.

This module provides open-source alternatives for exposing the action server
to the internet. Automatic selection tries installed HTTPS providers in order;
the plain-HTTP Bore provider requires explicit provider selection.

1. localhost.run - SSH-based, zero dependencies, HTTPS included
2. Cloudflare Tunnel - quick or configured mode, requires cloudflared
3. bore - Rust binary, plain HTTP, explicit selection only

Usage:
    tunnel = TunnelManager()
    url = await tunnel.start(port=8080)
    # ... use url ...
    await tunnel.stop()
"""

import asyncio
import logging
import os
import platform
import queue
import re
import shutil
import subprocess
import sys
import threading
import time
from abc import ABC, abstractmethod
from collections.abc import Callable
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from typing import Optional
from urllib.parse import urlsplit

log = logging.getLogger(__name__)

# Bore version to download
BORE_VERSION = "0.5.2"

# Cloudflared version to download
CLOUDFLARED_VERSION = "2024.12.2"


def get_default_bore_location() -> Path:
    """Get the default location for the bore binary.

    Downloads to package bin/ directory (same location as RCC).
    """
    CURDIR = Path(__file__).parent.absolute()
    if sys.platform == "win32":
        bore_path = CURDIR / "bin" / f"bore-{BORE_VERSION}.exe"
    else:
        bore_path = CURDIR / "bin" / f"bore-{BORE_VERSION}"
    return bore_path


def download_bore(target: Optional[str] = None, force: bool = False) -> Path:
    """
    Downloads bore binary if not available.

    Bore releases: https://github.com/ekzhang/bore/releases
    """
    if target:
        bore_path = Path(target)
    else:
        bore_path = get_default_bore_location()

    if not force and bore_path.exists():
        return bore_path

    log.info(f"bore not available at: {bore_path}. Downloading.")
    bore_path.parent.mkdir(parents=True, exist_ok=True)

    machine = platform.machine().lower()

    # Map platform to bore release asset names
    # Assets: bore-v0.5.2-x86_64-unknown-linux-musl.tar.gz
    #         bore-v0.5.2-x86_64-apple-darwin.tar.gz
    #         bore-v0.5.2-aarch64-apple-darwin.tar.gz
    #         bore-v0.5.2-x86_64-pc-windows-msvc.zip
    if sys.platform == "win32":
        asset_name = f"bore-v{BORE_VERSION}-x86_64-pc-windows-msvc.zip"
        is_zip = True
    elif sys.platform == "darwin":
        if machine in ("arm64", "aarch64"):
            asset_name = f"bore-v{BORE_VERSION}-aarch64-apple-darwin.tar.gz"
        else:
            asset_name = f"bore-v{BORE_VERSION}-x86_64-apple-darwin.tar.gz"
        is_zip = False
    else:  # Linux
        asset_name = f"bore-v{BORE_VERSION}-x86_64-unknown-linux-musl.tar.gz"
        is_zip = False

    bore_url = f"https://github.com/ekzhang/bore/releases/download/v{BORE_VERSION}/{asset_name}"

    try:
        import actions_http

        from actions.server._common.system_mutex import timed_acquire_mutex

        timeout = 120.0
        with timed_acquire_mutex(
            "action_server_bore_download", timeout=timeout, raise_error_on_timeout=True
        ):
            if not force and bore_path.exists():
                return bore_path

            # Download to temp file
            import tempfile

            with tempfile.TemporaryDirectory() as tmpdir:
                archive_path = Path(tmpdir) / asset_name

                log.info(f"Downloading bore from {bore_url}")
                status = actions_http.download_with_resume(
                    bore_url,
                    archive_path,
                    make_executable=False,
                    overwrite_existing=True,
                )

                if status.status in (
                    actions_http.DownloadStatus.HTTP_ERROR,
                    actions_http.DownloadStatus.PARTIAL,
                ):
                    raise RuntimeError(f"Failed to download bore: {status.status}")

                # Extract the binary
                if is_zip:
                    import zipfile

                    with zipfile.ZipFile(archive_path, "r") as zf:
                        # Find bore executable in archive
                        for name in zf.namelist():
                            if name.endswith("bore.exe") or name == "bore":
                                zf.extract(name, tmpdir)
                                extracted = Path(tmpdir) / name
                                shutil.move(str(extracted), str(bore_path))
                                break
                else:
                    import tarfile

                    with tarfile.open(archive_path, "r:gz") as tf:
                        for member in tf.getmembers():
                            if member.name.endswith("bore") or member.name == "bore":
                                tf.extract(member, tmpdir)
                                extracted = Path(tmpdir) / member.name
                                shutil.move(str(extracted), str(bore_path))
                                break

                # Make executable on Unix
                if sys.platform != "win32":
                    os.chmod(bore_path, 0o755)

                log.info(f"bore downloaded successfully to {bore_path}")

    except ImportError:
        # Fallback without actions_http - use urllib
        import tarfile
        import tempfile
        import urllib.request
        import zipfile

        log.info(f"Downloading bore from {bore_url}")

        with tempfile.TemporaryDirectory() as tmpdir:
            archive_path = Path(tmpdir) / asset_name
            urllib.request.urlretrieve(bore_url, archive_path)

            if is_zip:
                with zipfile.ZipFile(archive_path, "r") as zf:
                    for name in zf.namelist():
                        if name.endswith("bore.exe") or name == "bore":
                            zf.extract(name, tmpdir)
                            extracted = Path(tmpdir) / name
                            shutil.move(str(extracted), str(bore_path))
                            break
            else:
                with tarfile.open(archive_path, "r:gz") as tf:
                    for member in tf.getmembers():
                        if member.name.endswith("bore") or member.name == "bore":
                            tf.extract(member, tmpdir)
                            extracted = Path(tmpdir) / member.name
                            shutil.move(str(extracted), str(bore_path))
                            break

            if sys.platform != "win32":
                os.chmod(bore_path, 0o755)

            log.info(f"bore downloaded successfully to {bore_path}")

    return bore_path


def get_default_cloudflared_location() -> Path:
    """Get the default location for the cloudflared binary.

    Downloads to package bin/ directory (same location as RCC).
    """
    CURDIR = Path(__file__).parent.absolute()
    if sys.platform == "win32":
        cf_path = CURDIR / "bin" / f"cloudflared-{CLOUDFLARED_VERSION}.exe"
    else:
        cf_path = CURDIR / "bin" / f"cloudflared-{CLOUDFLARED_VERSION}"
    return cf_path


def download_cloudflared(target: Optional[str] = None, force: bool = False) -> Path:
    """
    Downloads cloudflared binary if not available.

    Cloudflared releases: https://github.com/cloudflare/cloudflared/releases
    """
    if target:
        cf_path = Path(target)
    else:
        cf_path = get_default_cloudflared_location()

    if not force and cf_path.exists():
        return cf_path

    log.info(f"cloudflared not available at: {cf_path}. Downloading.")
    cf_path.parent.mkdir(parents=True, exist_ok=True)

    machine = platform.machine().lower()

    # Map platform to cloudflared release asset names
    # https://github.com/cloudflare/cloudflared/releases
    if sys.platform == "win32":
        asset_name = "cloudflared-windows-amd64.exe"
        direct_binary = True
    elif sys.platform == "darwin":
        if machine in ("arm64", "aarch64"):
            asset_name = "cloudflared-darwin-arm64.tgz"
        else:
            asset_name = "cloudflared-darwin-amd64.tgz"
        direct_binary = False
    else:  # Linux
        if machine in ("arm64", "aarch64"):
            asset_name = "cloudflared-linux-arm64"
        else:
            asset_name = "cloudflared-linux-amd64"
        direct_binary = True

    cf_url = f"https://github.com/cloudflare/cloudflared/releases/download/{CLOUDFLARED_VERSION}/{asset_name}"

    try:
        import actions_http

        from actions.server._common.system_mutex import timed_acquire_mutex

        timeout = 120.0
        with timed_acquire_mutex(
            "action_server_cloudflared_download",
            timeout=timeout,
            raise_error_on_timeout=True,
        ):
            if not force and cf_path.exists():
                return cf_path

            import tempfile

            with tempfile.TemporaryDirectory() as tmpdir:
                if direct_binary:
                    # Direct binary download
                    log.info(f"Downloading cloudflared from {cf_url}")
                    status = actions_http.download_with_resume(
                        cf_url, cf_path, make_executable=True, overwrite_existing=True
                    )
                    if status.status in (
                        actions_http.DownloadStatus.HTTP_ERROR,
                        actions_http.DownloadStatus.PARTIAL,
                    ):
                        raise RuntimeError(
                            f"Failed to download cloudflared: {status.status}"
                        )
                else:
                    # Tarball download (macOS)
                    archive_path = Path(tmpdir) / asset_name
                    log.info(f"Downloading cloudflared from {cf_url}")
                    status = actions_http.download_with_resume(
                        cf_url,
                        archive_path,
                        make_executable=False,
                        overwrite_existing=True,
                    )
                    if status.status in (
                        actions_http.DownloadStatus.HTTP_ERROR,
                        actions_http.DownloadStatus.PARTIAL,
                    ):
                        raise RuntimeError(
                            f"Failed to download cloudflared: {status.status}"
                        )

                    import tarfile

                    with tarfile.open(archive_path, "r:gz") as tf:
                        for member in tf.getmembers():
                            if "cloudflared" in member.name:
                                tf.extract(member, tmpdir)
                                extracted = Path(tmpdir) / member.name
                                shutil.move(str(extracted), str(cf_path))
                                break

                if sys.platform != "win32":
                    os.chmod(cf_path, 0o755)

                log.info(f"cloudflared downloaded successfully to {cf_path}")

    except ImportError:
        # Fallback without actions_http
        import tempfile
        import urllib.request

        log.info(f"Downloading cloudflared from {cf_url}")

        with tempfile.TemporaryDirectory() as tmpdir:
            if direct_binary:
                urllib.request.urlretrieve(cf_url, cf_path)
            else:
                import tarfile

                archive_path = Path(tmpdir) / asset_name
                urllib.request.urlretrieve(cf_url, archive_path)

                with tarfile.open(archive_path, "r:gz") as tf:
                    for member in tf.getmembers():
                        if "cloudflared" in member.name:
                            tf.extract(member, tmpdir)
                            extracted = Path(tmpdir) / member.name
                            shutil.move(str(extracted), str(cf_path))
                            break

            if sys.platform != "win32":
                os.chmod(cf_path, 0o755)

            log.info(f"cloudflared downloaded successfully to {cf_path}")

    return cf_path


class TunnelProvider(str, Enum):
    """Available tunnel providers."""

    LOCALHOST_RUN = "localhost.run"
    BORE = "bore"
    CLOUDFLARE = "cloudflare"
    AUTO = "auto"  # Auto-detect best available


@dataclass
class TunnelInfo:
    """Information about an active tunnel."""

    provider: TunnelProvider
    public_url: str
    local_port: int
    process: Optional[subprocess.Popen] = None
    task: Optional[asyncio.Task] = None


class BaseTunnelProvider(ABC):
    """Base class for tunnel providers."""

    @property
    @abstractmethod
    def name(self) -> TunnelProvider:
        """Return the provider name."""
        pass

    @abstractmethod
    def is_available(self) -> bool:
        """Check if this provider is available on the system."""
        pass

    @abstractmethod
    async def start(self, port: int) -> TunnelInfo:
        """Start the tunnel and return the public URL."""
        pass

    @abstractmethod
    async def stop(self, tunnel: TunnelInfo) -> None:
        """Stop the tunnel."""
        pass


def _stop_process(process: Optional[subprocess.Popen]) -> None:
    """Reap an owned provider process once, including forced termination."""
    if process is None:
        return
    reader_cancel = getattr(process, "_cloudflared_reader_cancel", None)
    if reader_cancel is not None:
        reader_cancel.set()
    if process.poll() is None:
        process.terminate()
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=5)
    lingering_readers = []
    for reader in getattr(process, "_cloudflared_readers", ()):
        reader.join(timeout=1)
        if reader.is_alive():
            lingering_readers.append(reader.name)
    if lingering_readers:
        raise RuntimeError("cloudflared-output-reader-shutdown-timeout")
    # Nonblocking readers have relinquished the descriptors before closure.
    # Closing a BufferedReader during a blocked read can itself wait forever.
    for stream in (getattr(process, "stdout", None), getattr(process, "stderr", None)):
        if stream is not None:
            try:
                stream.close()
            except (OSError, ValueError):
                pass


async def _stop_process_async(process, *, cancelling: bool = False) -> None:
    """Finish owned-process cleanup off-loop, even if cancellation repeats."""
    cleanup = asyncio.create_task(asyncio.to_thread(_stop_process, process))
    cancellation = None
    while True:
        try:
            await asyncio.shield(cleanup)
            break
        except asyncio.CancelledError as error:
            if cleanup.cancelled():
                raise
            cancellation = error
        except Exception:
            if not cancelling and cancellation is None:
                raise
            log.warning("Cloudflare cleanup failed during cancellation.")
            break
    if cancellation is not None:
        raise cancellation


class LocalhostRunProvider(BaseTunnelProvider):
    """
    localhost.run tunnel provider.

    Uses SSH to create a tunnel - no additional software needed.
    Provides HTTPS URLs automatically.

    Usage: ssh -R 80:localhost:{port} nokey@localhost.run
    """

    @property
    def name(self) -> TunnelProvider:
        return TunnelProvider.LOCALHOST_RUN

    def is_available(self) -> bool:
        """Check if SSH is available."""
        return shutil.which("ssh") is not None

    async def start(self, port: int) -> TunnelInfo:
        """Start localhost.run tunnel via SSH."""
        log.info("Starting localhost.run tunnel...")

        process = subprocess.Popen(
            [
                "ssh",
                "-o",
                "StrictHostKeyChecking=yes",
                "-o",
                "BatchMode=yes",
                "-o",
                "ServerAliveInterval=30",
                "-o",
                "ServerAliveCountMax=3",
                "-R",
                f"80:localhost:{port}",
                "nokey@localhost.run",
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            bufsize=1,
        )

        # Parse output to get the URL
        try:
            public_url = await self._wait_for_url(process)
        except BaseException:
            _stop_process(process)
            raise

        return TunnelInfo(
            provider=self.name,
            public_url=public_url,
            local_port=port,
            process=process,
        )

    async def _wait_for_url(
        self, process: subprocess.Popen, timeout: float = 30.0
    ) -> str:
        """Wait for localhost.run to output the public URL."""
        import asyncio

        # localhost.run uses .lhr.life domain for tunnel URLs
        # Exclude admin.localhost.run which is their website
        url_pattern = re.compile(r"https://[a-zA-Z0-9-]+\.lhr\.life")

        start_time = asyncio.get_event_loop().time()

        while True:
            if process.poll() is not None:
                raise RuntimeError(
                    f"localhost.run process exited with code {process.returncode}"
                )

            if asyncio.get_event_loop().time() - start_time > timeout:
                process.terminate()
                raise TimeoutError("Timed out waiting for localhost.run URL")

            # Read line with timeout
            remaining = max(
                0.01, timeout - (asyncio.get_event_loop().time() - start_time)
            )
            line = await asyncio.wait_for(
                asyncio.get_event_loop().run_in_executor(
                    None,
                    process.stdout.readline,  # type: ignore[union-attr]
                ),
                timeout=remaining,
            )

            if line:
                log.debug("localhost.run returned startup output.")
                match = url_pattern.search(line)
                if match:
                    return match.group(0).rstrip(",").rstrip()

            await asyncio.sleep(0.1)

    async def stop(self, tunnel: TunnelInfo) -> None:
        """Stop the SSH tunnel."""
        _stop_process(tunnel.process)


class BoreProvider(BaseTunnelProvider):
    """
    bore tunnel provider.

    Uses the bore binary to create TCP tunnels.
    Simple and lightweight (~500KB Rust binary).
    Will auto-download if not available.

    Note: bore.pub doesn't provide HTTPS, just HTTP over the tunnel port.

    Usage: bore local {port} --to bore.pub
    """

    def __init__(self, server: str = "bore.pub"):
        self.server = server
        self._bore_path: Optional[str] = None

    @property
    def name(self) -> TunnelProvider:
        return TunnelProvider.BORE

    def _get_bore_path(self) -> Optional[str]:
        """Resolve an installed bore binary; discovery never installs tools."""
        return shutil.which("bore")

    def is_available(self) -> bool:
        """Check for an installed binary without downloading or changing state."""
        return shutil.which("bore") is not None

    async def start(self, port: int) -> TunnelInfo:
        """Start bore tunnel."""
        if not self._bore_path:
            self._bore_path = self._get_bore_path()
        if not self._bore_path:
            raise RuntimeError("bore binary not available")

        log.info(f"Starting bore tunnel to {self.server}...")

        process = subprocess.Popen(
            [self._bore_path, "local", str(port), "--to", self.server],
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            bufsize=1,
        )

        # Parse output to get the URL
        try:
            public_url = await self._wait_for_url(process)
        except BaseException:
            _stop_process(process)
            raise

        return TunnelInfo(
            provider=self.name,
            public_url=public_url,
            local_port=port,
            process=process,
        )

    async def _wait_for_url(
        self, process: subprocess.Popen, timeout: float = 30.0
    ) -> str:
        """Wait for bore to output the public URL."""
        # bore outputs: "listening at bore.pub:12345"
        url_pattern = re.compile(rf"{re.escape(self.server)}:(\d+)")

        start_time = asyncio.get_event_loop().time()

        while True:
            if process.poll() is not None:
                raise RuntimeError(
                    f"bore process exited with code {process.returncode}"
                )

            if asyncio.get_event_loop().time() - start_time > timeout:
                process.terminate()
                raise TimeoutError("Timed out waiting for bore URL")

            line = await asyncio.get_event_loop().run_in_executor(
                None,
                process.stdout.readline,  # type: ignore[union-attr]
            )

            if line:
                log.debug("bore returned startup output.")
                match = url_pattern.search(line)
                if match:
                    return f"http://{self.server}:{match.group(1)}"

            await asyncio.sleep(0.1)

    async def stop(self, tunnel: TunnelInfo) -> None:
        """Stop the bore tunnel."""
        _stop_process(tunnel.process)


class CloudflareProvider(BaseTunnelProvider):
    """
    Cloudflare Tunnel provider.

    Uses an installed cloudflared binary.
    Requires either:
    1. Pre-configured tunnel (CLOUDFLARE_TUNNEL_TOKEN env var)
    2. Quick tunnel mode (no config, temporary URL)

    Usage: cloudflared tunnel --url http://localhost:{port}
    """

    def __init__(self):
        self._cloudflared_path: Optional[str] = None

    @property
    def name(self) -> TunnelProvider:
        return TunnelProvider.CLOUDFLARE

    def _get_cloudflared_path(self) -> Optional[str]:
        """Resolve an installed cloudflared binary; discovery never installs tools."""
        return shutil.which("cloudflared")

    def is_available(self) -> bool:
        """Check for an installed binary without downloading or changing state."""
        return shutil.which("cloudflared") is not None

    async def start(self, port: int) -> TunnelInfo:
        """Start Cloudflare tunnel."""
        if not self._cloudflared_path:
            self._cloudflared_path = self._get_cloudflared_path()
        if not self._cloudflared_path:
            raise RuntimeError("cloudflared binary not available")

        log.info("Starting Cloudflare tunnel...")

        # Check for pre-configured tunnel token
        tunnel_token = os.environ.get("CLOUDFLARE_TUNNEL_TOKEN")

        if tunnel_token:
            public_url = os.environ.get("CLOUDFLARE_TUNNEL_URL", "")
            try:
                parsed_url = urlsplit(public_url)
                valid_url = (
                    parsed_url.scheme == "https"
                    and bool(parsed_url.hostname)
                    and parsed_url.username is None
                    and parsed_url.password is None
                    and not parsed_url.query
                    and not parsed_url.fragment
                    and not any(
                        character.isspace() or ord(character) < 32
                        for character in public_url
                    )
                )
                parsed_url.port  # Validate an explicitly supplied port.
            except ValueError:
                valid_url = False
            if not valid_url:
                raise RuntimeError("Configured Cloudflare tunnel URL is invalid.")

            # Use pre-configured tunnel
            child_env = os.environ.copy()
            child_env.pop("CLOUDFLARE_TUNNEL_TOKEN", None)
            child_env["TUNNEL_TOKEN"] = tunnel_token
            process = subprocess.Popen(
                [self._cloudflared_path, "tunnel", "run"],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,  # Capture stderr separately
                bufsize=-1,
                env=child_env,
            )
            del child_env
            del tunnel_token
            await self._wait_for_url(process, configured_url=public_url)
        else:
            # Use quick tunnel (temporary URL)
            process = subprocess.Popen(
                [self._cloudflared_path, "tunnel", "--url", f"http://localhost:{port}"],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,  # Capture stderr separately for error reporting
                bufsize=-1,
            )
            try:
                public_url = await self._wait_for_url(process)
            except BaseException as error:
                await _stop_process_async(
                    process, cancelling=isinstance(error, asyncio.CancelledError)
                )
                raise

        return TunnelInfo(
            provider=self.name,
            public_url=public_url,
            local_port=port,
            process=process,
        )

    async def _wait_for_url(
        self,
        process: subprocess.Popen,
        timeout: float = 60.0,
        *,
        configured_url: str | None = None,
    ) -> str:
        """Wait for cloudflared to output the public URL."""
        # Match cloudflared quick tunnel URLs like https://random-words.trycloudflare.com
        # Exclude www.cloudflare.com which appears in privacy policy messages
        url_pattern = re.compile(rb"https://(?!www\.)[a-zA-Z0-9-]+\.trycloudflare\.com")

        chunk_size = 4096
        deadline = time.monotonic() + timeout
        output: queue.Queue[tuple[str, bytes | None]] = queue.Queue(maxsize=64)
        cancel_readers = threading.Event()
        url_found = threading.Event()
        if configured_url is not None:
            url_found.set()
        streams = (
            (getattr(process, "stdout", None), "stdout"),
            (getattr(process, "stderr", None), "stderr"),
        )

        def read_stream(descriptor: int, stream_name: str) -> None:
            try:
                while not cancel_readers.is_set():
                    try:
                        chunk = os.read(descriptor, chunk_size)
                    except BlockingIOError:
                        cancel_readers.wait(0.025)
                        continue
                    except (OSError, ValueError):
                        break
                    if not chunk:
                        break
                    if url_found.is_set():
                        continue
                    while True:
                        if cancel_readers.is_set():
                            return
                        if url_found.is_set():
                            break
                        try:
                            output.put((stream_name, chunk), timeout=0.1)
                            break
                        except queue.Full:
                            continue
            finally:
                while not cancel_readers.is_set() and not url_found.is_set():
                    try:
                        output.put((stream_name, None), timeout=0.1)
                        break
                    except queue.Full:
                        continue

        readers: list[threading.Thread] = []
        setattr(process, "_cloudflared_reader_cancel", cancel_readers)
        setattr(process, "_cloudflared_readers", readers)

        pending_by_stream: dict[str, bytes] = {}
        chunks_since_yield = 0

        try:
            for stream, stream_name in streams:
                if stream is not None:
                    descriptor = stream.fileno()
                    # Python >=3.12 supports nonblocking anonymous pipes on
                    # Windows as well as POSIX; no select() or buffered read.
                    os.set_blocking(descriptor, False)
                    reader = threading.Thread(
                        target=read_stream,
                        args=(descriptor, stream_name),
                        name=f"cloudflared-{stream_name}",
                        daemon=True,
                    )
                    reader.start()
                    readers.append(reader)
            if configured_url is not None:
                if process.poll() is not None:
                    raise RuntimeError("cloudflared exited before tunnel startup.")
                return configured_url
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError(
                        f"Timed out waiting for Cloudflare URL after {timeout}s."
                    )
                try:
                    stream_name, chunk = output.get_nowait()
                except queue.Empty:
                    if all(not reader.is_alive() for reader in readers):
                        raise RuntimeError(
                            "cloudflared exited before a public URL was observed."
                        )
                    await asyncio.sleep(min(0.025, remaining))
                    continue

                if chunk is None:
                    continue
                pending = pending_by_stream.get(stream_name, b"")
                candidate = pending + chunk
                match = url_pattern.search(candidate)
                if match:
                    url_found.set()
                    log.debug("cloudflared returned startup output on %s.", stream_name)
                    return match.group(0).decode("ascii")
                pending_by_stream[stream_name] = candidate[-512:]
                chunks_since_yield += 1
                if chunks_since_yield >= 8:
                    chunks_since_yield = 0
                    await asyncio.sleep(0)
        except BaseException as error:
            cancel_readers.set()
            await _stop_process_async(
                process, cancelling=isinstance(error, asyncio.CancelledError)
            )
            raise

    async def stop(self, tunnel: TunnelInfo) -> None:
        """Stop the Cloudflare tunnel."""
        await _stop_process_async(tunnel.process)


class TunnelManager:
    """
    Manages tunnel lifecycle with automatic provider selection and fallback.

    Usage:
        manager = TunnelManager()
        tunnel = await manager.start(port=8080)
        print(f"Public URL: {tunnel.public_url}")
        # ... use the tunnel ...
        await manager.stop()
    """

    def __init__(self, preferred_provider: TunnelProvider = TunnelProvider.AUTO):
        self.preferred_provider = preferred_provider
        self.active_tunnel: Optional[TunnelInfo] = None
        self._stop_callbacks: list[Callable[[], None]] = []
        self._transition = asyncio.Lock()
        self._providers = [
            LocalhostRunProvider(),
            BoreProvider(),
            CloudflareProvider(),
        ]

    def add_stop_callback(self, callback: Callable[[], None]) -> None:
        """Register idempotent cleanup for resources scoped to this manager."""
        self._stop_callbacks.append(callback)

    def get_available_providers(self) -> list[BaseTunnelProvider]:
        """Return installed providers using passive local checks only."""
        return [p for p in self._providers if p.is_available()]

    def list_providers(self) -> list[dict[str, str | bool]]:
        """Return bounded capability data without starting providers."""
        security = {
            TunnelProvider.LOCALHOST_RUN: "https",
            TunnelProvider.BORE: "http",
            TunnelProvider.CLOUDFLARE: "https",
        }
        return [
            {
                "provider": provider.name.value,
                "available": provider.is_available(),
                "transport": security[provider.name],
            }
            for provider in self._providers
        ]

    def _get_provider(
        self, provider_type: TunnelProvider
    ) -> Optional[BaseTunnelProvider]:
        """Get a specific provider by type."""
        for p in self._providers:
            if p.name == provider_type:
                return p
        return None

    async def start(
        self, port: int, provider: Optional[TunnelProvider] = None
    ) -> TunnelInfo:
        """
        Start a tunnel to expose the given port.

        Args:
            port: Local port to expose
            provider: Specific provider to use, or None for auto-detection

        Returns:
            TunnelInfo with the public URL and connection details

        Raises:
            RuntimeError: If no tunnel provider is available or all fail
        """
        async with self._transition:
            if self.active_tunnel is not None:
                raise RuntimeError(
                    "A tunnel is already active. Stop it before starting again."
                )
            return await self._start(port, provider or self.preferred_provider)

    async def _start(self, port: int, provider_to_use: TunnelProvider) -> TunnelInfo:
        if provider_to_use != TunnelProvider.AUTO:
            # Use specific provider
            p = self._get_provider(provider_to_use)
            if p is None or not p.is_available():
                raise RuntimeError(f"Provider {provider_to_use.value} is not available")

            self.active_tunnel = await p.start(port)
            return self.active_tunnel

        # Auto selects only HTTPS providers. Bore remains available by explicit
        # selection because bore.pub serves plain HTTP.
        available = [
            candidate
            for candidate in self.get_available_providers()
            if candidate.name is not TunnelProvider.BORE
        ]
        if not available:
            raise RuntimeError(
                "No HTTPS tunnel providers available for automatic selection. Install one of:\n"
                "  - SSH (for localhost.run) - usually pre-installed\n"
                "  - cloudflared for automatic HTTPS selection: https://developers.cloudflare.com/cloudflare-one/connections/connect-apps/install-and-setup/installation/\n"
                "  - bore: https://github.com/ekzhang/bore (plain HTTP; explicit only)\n"
            )

        errors: list[tuple[str, str]] = []
        for provider in available:  # type: ignore[assignment]
            try:
                log.info(f"Trying {provider.name.value}...")  # type: ignore[union-attr]
                self.active_tunnel = await provider.start(port)  # type: ignore[union-attr]
                log.info(f"Successfully started tunnel with {provider.name.value}")  # type: ignore[union-attr]
                return self.active_tunnel
            except Exception as e:
                reason = type(e).__name__
                log.warning("Failed to start %s (%s).", provider.name.value, reason)  # type: ignore[union-attr]
                errors.append((provider.name.value, reason))  # type: ignore[union-attr]

        error_msg = "\n".join([f"  - {name}: {err}" for name, err in errors])
        raise RuntimeError(f"All tunnel providers failed:\n{error_msg}")

    async def stop(self) -> None:
        """Stop the active tunnel."""
        async with self._transition:
            await self._stop()

    async def _stop(self) -> None:
        try:
            if self.active_tunnel:
                provider = self._get_provider(self.active_tunnel.provider)
                if provider:
                    await provider.stop(self.active_tunnel)
                self.active_tunnel = None
        finally:
            callbacks, self._stop_callbacks = self._stop_callbacks, []
            for callback in callbacks:
                callback()

    @property
    def public_url(self) -> Optional[str]:
        """Get the public URL of the active tunnel."""
        return self.active_tunnel.public_url if self.active_tunnel else None

    @property
    def is_active(self) -> bool:
        """Check if a tunnel is currently active."""
        return self.active_tunnel is not None


# Convenience function for simple usage
async def expose_port(
    port: int, provider: TunnelProvider = TunnelProvider.AUTO
) -> TunnelInfo:
    """
    Simple function to expose a port.

    Args:
        port: Local port to expose
        provider: Tunnel provider to use (default: auto-detect)

    Returns:
        TunnelInfo with connection details
    """
    manager = TunnelManager(preferred_provider=provider)
    return await manager.start(port)
