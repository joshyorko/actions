"""Private Linux feasibility fixture for a locally verified connector.

No binary download, provisioning, public listener, or live provider is configured.
An operator-supplied digest/version/architecture is a trust anchor, not a
certificate of provider ownership or ingress readiness.
"""
from __future__ import annotations

import asyncio
import ctypes
import hashlib
import hmac
import math
import os
import platform
import queue
import re
import select
import shutil
import stat
import struct
import subprocess
import sys
import tempfile
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urljoin, urlsplit

import httpx2

from actions.server._community_expose import (
    BaseTunnelProvider,
    CloudflareProvider,
    TunnelInfo,
    TunnelProvider,
    _stop_process_async,
)
from actions.server._community_expose_lifecycle import (
    _actions_home,
    _is_reparse_point,
    _posix_getuid,
    _reject_reparse_ancestors,
)

_MAX_BINARY = 128 * 1024 * 1024
_MAX_TOKEN = 8192
_MAX_DOWNLOAD_REDIRECTS = 3
_REDIRECT_STATUS_CODES = frozenset({301, 302, 303, 307, 308})
_VERSION_TIMEOUT = 3.0
_MAX_VERSION_OUTPUT = 4096
_DEFAULT_MIN_CLOUDFLARED_VERSION: tuple[int, int, int] = (2025, 4, 0)
_CLOUDFLARED_VERSION_RE = re.compile(
    r"cloudflared version ([0-9]+)\.([0-9]+)\.([0-9]+)"
)
_EDGE_REGISTERED_RE = re.compile(
    rb"(?:Registered tunnel connection|Connection\s+\S+\s+registered)",
    re.IGNORECASE,
)
_SAFE_ENV_COMMON = (
    "LANG",
    "LC_ALL",
    "PATH",
    "SSL_CERT_FILE",
    "SSL_CERT_DIR",
    "HTTPS_PROXY",
    "HTTP_PROXY",
    "NO_PROXY",
    "https_proxy",
    "http_proxy",
    "no_proxy",
)
_SAFE_ENV_WINDOWS = (
    "SYSTEMROOT",
    "SystemRoot",
    "COMSPEC",
    "ComSpec",
    "TEMP",
    "TMP",
)


class ConnectorError(RuntimeError):
    """The private connector could not be safely prepared or started."""


def _open_owned(path: Path, *, private: bool, maximum: int) -> int:
    if sys.platform != "linux":
        raise ConnectorError("Checked connector requires Linux sealed descriptors")
    if not path.is_absolute() or ".." in path.parts or len(path.parts) < 2:
        raise ConnectorError("Invalid connector file path")
    directory = os.open("/", os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
    try:
        for component in path.parts[1:-1]:
            child = os.open(
                component,
                os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC,
                dir_fd=directory,
            )
            os.close(directory)
            directory = child
            info = os.fstat(directory)
            writable = info.st_mode & 0o022
            sticky_root = info.st_uid == 0 and info.st_mode & stat.S_ISVTX
            if info.st_uid not in (0, os.getuid()) or (writable and not sticky_root):
                raise ConnectorError("Unsafe connector parent directory")
        descriptor = os.open(
            path.name,
            os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK,
            dir_fd=directory,
        )
        try:
            info = os.fstat(descriptor)
            if (
                not stat.S_ISREG(info.st_mode)
                or info.st_uid != os.getuid()
                or info.st_nlink != 1
                or not 0 < info.st_size <= maximum
                or info.st_mode & (0o077 if private else 0o022)
            ):
                raise ConnectorError("Unsafe connector file")
            return descriptor
        except BaseException:
            os.close(descriptor)
            raise
    except OSError:
        raise ConnectorError("Unable to open connector file safely") from None
    finally:
        os.close(directory)


def _sealed_snapshot(
    source: int, *, maximum: int, name: str, executable: bool
) -> tuple[int, str]:
    if sys.platform != "linux":
        raise ConnectorError("Checked connector requires Linux sealed descriptors")
    import fcntl

    try:
        libc = ctypes.CDLL(None, use_errno=True)
        create = libc.memfd_create
        create.argtypes = [ctypes.c_char_p, ctypes.c_uint]
        create.restype = ctypes.c_int
        target = create(
            name.encode("ascii"), 0x0001 | 0x0002
        )  # MFD_CLOEXEC | MFD_ALLOW_SEALING
        if target < 0:
            raise OSError(ctypes.get_errno(), "memfd_create failed")
    except (AttributeError, OSError):
        raise ConnectorError("Linux sealed descriptors unavailable") from None
    try:
        digest = hashlib.sha256()
        count = 0
        while chunk := os.read(source, min(65536, maximum + 1 - count)):
            count += len(chunk)
            if count > maximum:
                raise ConnectorError("Connector file exceeds size limit")
            digest.update(chunk)
            view = memoryview(chunk)
            while view:
                written = os.write(target, view)
                if written <= 0:
                    raise ConnectorError("Connector snapshot failed")
                view = view[written:]
        if count == 0:
            raise ConnectorError("Connector file is empty")
        os.fchmod(target, 0o500 if executable else 0o400)
        # Linux F_ADD_SEALS and F_SEAL_{SEAL,SHRINK,GROW,WRITE}; the locked
        # standalone Python may omit these standard Linux constants.
        fcntl.fcntl(target, 1033, 0x0001 | 0x0002 | 0x0004 | 0x0008)
        os.lseek(target, 0, os.SEEK_SET)
        return target, digest.hexdigest()
    except BaseException:
        os.close(target)
        raise


def _validate_elf(descriptor: int, architecture: str) -> None:
    if sys.platform != "linux":
        raise ConnectorError("Checked connector requires Linux sealed descriptors")
    header = os.pread(descriptor, 20, 0)
    expected = {"x64": 62, "arm64": 183}[architecture]
    if (
        len(header) != 20
        or header[:4] != b"\x7fELF"
        or header[4:7] != b"\x02\x01\x01"
        or struct.unpack_from("<H", header, 18)[0] != expected
    ):
        raise ConnectorError("Connector architecture mismatch")


def _version(descriptor: int) -> str:
    process = None
    try:
        process = subprocess.Popen(
            [f"/proc/self/fd/{descriptor}", "--version"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            env={"LANG": "C.UTF-8"},
            pass_fds=(descriptor,),
            close_fds=True,
        )
        assert process.stdout is not None
        deadline = time.monotonic() + _VERSION_TIMEOUT
        output = bytearray()
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise ConnectorError("Connector version check timed out")
            readable, _, _ = select.select(
                [process.stdout], [], [], min(remaining, 0.1)
            )
            if not readable:
                continue
            chunk = os.read(
                process.stdout.fileno(), _MAX_VERSION_OUTPUT + 1 - len(output)
            )
            if not chunk:
                break
            output.extend(chunk)
            if len(output) > _MAX_VERSION_OUTPUT:
                raise ConnectorError("Connector version output is too large")
        if process.wait(timeout=max(0.001, deadline - time.monotonic())) != 0:
            raise ConnectorError("Connector version check failed")
        match = re.fullmatch(
            rb"cloudflared version ([0-9]+\.[0-9]+\.[0-9]+)(?:[^\r\n]*)\r?\n?",
            bytes(output),
        )
        if not match:
            raise ConnectorError("Connector version output is invalid")
        return match.group(1).decode("ascii")
    except (OSError, subprocess.SubprocessError):
        raise ConnectorError("Connector version check failed") from None
    finally:
        if process is not None:
            if process.poll() is None:
                process.kill()
                process.wait(timeout=3)
            if process.stdout is not None:
                process.stdout.close()


class CheckedCloudflareConnector(BaseTunnelProvider):
    """Use a pinned Linux executable and private token file, without inheritance."""

    _binary_path: Path
    _token_path: Path
    _sha256: str
    _version: str
    _architecture: str
    _public_url: str
    _reader: CloudflareProvider

    def __init__(
        self,
        *,
        binary_path: Path,
        expected_sha256: str,
        expected_version: str,
        architecture: str,
        token_path: Path,
        public_url: str,
    ):
        if sys.platform != "linux":
            raise ValueError("Checked connector requires Linux sealed descriptors")
        host_arch = {"x86_64": "x64", "aarch64": "arm64"}.get(
            platform.machine().lower()
        )
        if architecture not in ("x64", "arm64") or architecture != host_arch:
            raise ValueError("Unsupported connector architecture")
        if not isinstance(expected_sha256, str) or not re.fullmatch(
            r"[0-9a-f]{64}", expected_sha256
        ):
            raise ValueError("Invalid connector digest")
        if (
            not isinstance(expected_version, str)
            or not re.fullmatch(r"[0-9]{4}\.[0-9]{1,2}\.[0-9]+", expected_version)
            or tuple(map(int, expected_version.split("."))) < (2025, 4, 0)
        ):
            raise ValueError("Unsupported connector version")
        try:
            parsed = urlsplit(public_url)
            valid_url = (
                parsed.scheme == "https"
                and bool(parsed.hostname)
                and parsed.username is None
                and parsed.password is None
                and not parsed.path
                and not parsed.query
                and not parsed.fragment
                and not any(c.isspace() or ord(c) < 32 for c in public_url)
            )
            parsed.port
        except (TypeError, ValueError):
            valid_url = False
        if not valid_url:
            raise ValueError("Invalid connector URL")
        self._binary_path, self._token_path = Path(binary_path), Path(token_path)
        self._sha256, self._version, self._architecture, self._public_url = (
            expected_sha256,
            expected_version,
            architecture,
            public_url,
        )
        self._reader = CloudflareProvider()

    @property
    def name(self) -> TunnelProvider:
        return TunnelProvider.CLOUDFLARE

    def is_available(self) -> bool:
        return sys.platform == "linux"

    def _prepare(self) -> tuple[int, int]:
        binary_fd = token_fd = None
        try:
            with os.fdopen(
                _open_owned(self._binary_path, private=False, maximum=_MAX_BINARY), "rb"
            ) as source:
                binary_fd, digest = _sealed_snapshot(
                    source.fileno(),
                    maximum=_MAX_BINARY,
                    name="connector",
                    executable=True,
                )
            if digest != self._sha256:
                raise ConnectorError("Connector digest mismatch")
            _validate_elf(binary_fd, self._architecture)
            with os.fdopen(
                _open_owned(self._token_path, private=True, maximum=_MAX_TOKEN), "rb"
            ) as source:
                token_fd, _ = _sealed_snapshot(
                    source.fileno(),
                    maximum=_MAX_TOKEN,
                    name="connector-token",
                    executable=False,
                )
            if _version(binary_fd) != self._version:
                raise ConnectorError("Connector version mismatch")
            return binary_fd, token_fd
        except BaseException:
            for descriptor in (binary_fd, token_fd):
                if descriptor is not None:
                    os.close(descriptor)
            raise

    async def start(self, port: int) -> TunnelInfo:
        if (
            isinstance(port, bool)
            or not isinstance(port, int)
            or not 1 <= port <= 65535
        ):
            raise ConnectorError("Invalid connector port")
        setup = asyncio.create_task(asyncio.to_thread(self._prepare))
        try:
            binary_fd, token_fd = await asyncio.shield(setup)
        except asyncio.CancelledError as cancelled:
            while True:
                try:
                    binary_fd, token_fd = await asyncio.shield(setup)
                    os.close(binary_fd)
                    os.close(token_fd)
                    break
                except asyncio.CancelledError:
                    continue
                except Exception:
                    break
            raise cancelled
        try:
            process = subprocess.Popen(
                [
                    f"/proc/self/fd/{binary_fd}",
                    "tunnel",
                    "run",
                    "--token-file",
                    f"/proc/self/fd/{token_fd}",
                ],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                env={"LANG": "C.UTF-8"},
                pass_fds=(binary_fd, token_fd),
                close_fds=True,
            )
        except OSError:
            raise ConnectorError("Unable to start verified connector") from None
        finally:
            os.close(binary_fd)
            os.close(token_fd)
        try:
            await self._reader._wait_for_url(process, configured_url=self._public_url)
        except BaseException as error:
            await _stop_process_async(
                process, cancelling=isinstance(error, asyncio.CancelledError)
            )
            raise
        return TunnelInfo(
            provider=self.name,
            public_url=self._public_url,
            local_port=port,
            process=process,
        )

    async def stop(self, tunnel: TunnelInfo) -> None:
        await _stop_process_async(tunnel.process)


def _validate_https_origin(public_url: str) -> None:
    try:
        parsed = urlsplit(public_url)
        valid_url = (
            parsed.scheme == "https"
            and bool(parsed.hostname)
            and parsed.username is None
            and parsed.password is None
            and not parsed.path
            and not parsed.query
            and not parsed.fragment
            and not any(c.isspace() or ord(c) < 32 for c in public_url)
        )
        parsed.port
    except (TypeError, ValueError):
        valid_url = False
    if not valid_url:
        raise ValueError("Invalid connector URL")


def _normalized_arch() -> str:
    machine = platform.machine().lower()
    return {
        "x86_64": "x64",
        "amd64": "x64",
        "aarch64": "arm64",
        "arm64": "arm64",
    }.get(machine, machine or "unknown")


def _scrubbed_connector_env() -> dict[str, str]:
    """Return a minimal allowlisted environment for cloudflared without secrets."""
    allowed = _SAFE_ENV_COMMON + (_SAFE_ENV_WINDOWS if sys.platform == "win32" else ())
    scrubbed: dict[str, str] = {}
    for key in allowed:
        value = os.environ.get(key)
        if value is not None:
            scrubbed[key] = value
    if "LANG" not in scrubbed:
        scrubbed["LANG"] = "C.UTF-8"
    return scrubbed


@dataclass(frozen=True)
class CloudflaredInfo:
    """Passive local detection result for the cloudflared connector binary."""

    path: Path | None
    version: str | None
    version_tuple: tuple[int, int, int] | None
    supported: bool
    arch: str
    remediation: str | None = None


def _resolve_cloudflared_binary(explicit_path: Path | None = None) -> Path | None:
    if explicit_path is not None:
        candidate = Path(explicit_path)
        return candidate if candidate.exists() else None
    binary_name = "cloudflared.exe" if sys.platform == "win32" else "cloudflared"
    try:
        home_bin = _actions_home(create=False) / "bin" / binary_name
        if home_bin.is_file() and not home_bin.is_symlink():
            return home_bin
    except RuntimeError:
        pass
    which_path = shutil.which("cloudflared")
    return Path(which_path) if which_path else None


def _probe_cloudflared_version(
    binary: Path, *, timeout: float = _VERSION_TIMEOUT
) -> tuple[str, tuple[int, int, int]]:
    """Run `[binary, '--version']` cross-platform with bounded time and output."""
    process: subprocess.Popen[bytes] | None = None
    output = bytearray()
    overflow = False

    def _drain(stream: Any) -> None:
        nonlocal overflow
        try:
            while True:
                chunk = stream.read(1024)
                if not chunk:
                    break
                if len(output) + len(chunk) > _MAX_VERSION_OUTPUT:
                    overflow = True
                    break
                output.extend(chunk)
        except (OSError, ValueError):
            pass

    try:
        process = subprocess.Popen(
            [str(binary), "--version"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            env=_scrubbed_connector_env(),
            close_fds=True,
        )
        assert process.stdout is not None
        reader = threading.Thread(target=_drain, args=(process.stdout,), daemon=True)
        reader.start()
        deadline = time.monotonic() + timeout
        while reader.is_alive():
            remaining = deadline - time.monotonic()
            if remaining <= 0 or overflow:
                process.kill()
                break
            reader.join(timeout=min(0.05, remaining))
        if overflow:
            raise ConnectorError("Connector version output is too large")
        remaining = deadline - time.monotonic()
        if remaining <= 0 and process.poll() is None:
            process.kill()
            raise ConnectorError("Connector version check timed out")
        rc = process.wait(timeout=max(0.1, remaining))
        reader.join(timeout=0.5)
        if rc != 0:
            raise ConnectorError("Connector version check failed")
        text = bytes(output).decode("utf-8", errors="replace").strip()
        match = _CLOUDFLARED_VERSION_RE.search(text)
        if not match:
            raise ConnectorError("Connector version output is invalid")
        version_tuple = (
            int(match.group(1)),
            int(match.group(2)),
            int(match.group(3)),
        )
        version_str = f"{version_tuple[0]}.{version_tuple[1]}.{version_tuple[2]}"
        return version_str, version_tuple
    except ConnectorError:
        raise
    except (OSError, subprocess.SubprocessError):
        raise ConnectorError("Connector version check failed") from None
    finally:
        if process is not None:
            if process.poll() is None:
                process.kill()
                try:
                    process.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    pass
            if process.stdout is not None:
                try:
                    process.stdout.close()
                except (OSError, ValueError):
                    pass


def detect_cloudflared(
    explicit_path: Path | None = None,
    *,
    min_version: tuple[int, int, int] = _DEFAULT_MIN_CLOUDFLARED_VERSION,
) -> CloudflaredInfo:
    """Detect cloudflared and check whether it satisfies the minimum version."""
    arch = _normalized_arch()
    min_str = ".".join(str(part) for part in min_version)
    binary = _resolve_cloudflared_binary(explicit_path)
    if binary is None:
        return CloudflaredInfo(
            path=None,
            version=None,
            version_tuple=None,
            supported=False,
            arch=arch,
            remediation=(
                f"cloudflared >= {min_str} not found. Install cloudflared from "
                "https://developers.cloudflare.com/cloudflare-one/connections/connect-apps/install-and-setup/installation/ "
                "or run the opt-in verified installer."
            ),
        )
    try:
        version_str, version_tuple = _probe_cloudflared_version(binary)
    except ConnectorError as exc:
        return CloudflaredInfo(
            path=binary,
            version=None,
            version_tuple=None,
            supported=False,
            arch=arch,
            remediation=f"Unable to verify cloudflared at {binary}: {exc}. Ensure cloudflared >= {min_str} is executable.",
        )
    if version_tuple < min_version:
        return CloudflaredInfo(
            path=binary,
            version=version_str,
            version_tuple=version_tuple,
            supported=False,
            arch=arch,
            remediation=(
                f"cloudflared {version_str} at {binary} is below minimum {min_str} "
                "(required for --token-file support). Upgrade cloudflared."
            ),
        )
    return CloudflaredInfo(
        path=binary,
        version=version_str,
        version_tuple=version_tuple,
        supported=True,
        arch=arch,
        remediation=None,
    )


def _validate_token_file(token_path: Path) -> Path:
    resolved = Path(os.path.abspath(Path(token_path).expanduser()))
    try:
        _reject_reparse_ancestors(resolved.parent)
    except RuntimeError as exc:
        raise ConnectorError(str(exc)) from exc
    try:
        info = resolved.lstat()
    except OSError:
        raise ConnectorError("Connector token file is missing or unreadable") from None
    if _is_reparse_point(info) or not stat.S_ISREG(info.st_mode):
        raise ConnectorError("Connector token path must be a regular non-symlink file")
    if info.st_nlink != 1:
        raise ConnectorError("Connector token path must not be hardlinked")
    if os.name != "nt":
        if info.st_uid != _posix_getuid() or info.st_mode & 0o077:
            raise ConnectorError(
                "Connector token file must be owner-only (0600) on POSIX"
            )
    if not 0 < info.st_size <= _MAX_TOKEN:
        raise ConnectorError("Connector token file size is invalid")
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(resolved, flags)
        try:
            finfo = os.fstat(fd)
            if (
                not stat.S_ISREG(finfo.st_mode)
                or finfo.st_nlink != 1
                or not os.path.samestat(info, finfo)
                or not 0 < finfo.st_size <= _MAX_TOKEN
            ):
                raise ConnectorError("Connector token file changed during validation")
            if os.name != "nt" and (
                finfo.st_uid != _posix_getuid() or finfo.st_mode & 0o077
            ):
                raise ConnectorError("Connector token file permissions are unsafe")
            raw = os.read(fd, _MAX_TOKEN + 1)
        finally:
            os.close(fd)
    except ConnectorError:
        raise
    except OSError:
        raise ConnectorError("Unable to read connector token file safely") from None
    if len(raw) > _MAX_TOKEN or not raw.strip():
        raise ConnectorError("Connector token file is empty or exceeds limit")
    return resolved


class ManagedCloudflareConnector(BaseTunnelProvider):
    """Cross-platform Cloudflare connector using --token-file and scrubbed env."""

    def __init__(
        self,
        *,
        binary_path: Path | None = None,
        token_path: Path,
        public_url: str,
        min_version: tuple[int, int, int] = _DEFAULT_MIN_CLOUDFLARED_VERSION,
        startup_timeout: float = 30.0,
    ) -> None:
        _validate_https_origin(public_url)
        if (
            isinstance(startup_timeout, bool)
            or not isinstance(startup_timeout, (int, float))
            or not math.isfinite(startup_timeout)
            or startup_timeout <= 0
        ):
            raise ValueError("startup_timeout must be a positive finite number")
        if (
            not isinstance(min_version, tuple)
            or len(min_version) != 3
            or any(
                isinstance(part, bool) or not isinstance(part, int) or part < 0
                for part in min_version
            )
        ):
            raise ValueError("min_version must be a 3-tuple of non-negative ints")
        self._binary_path = Path(binary_path) if binary_path is not None else None
        self._token_path = Path(token_path)
        self._public_url = public_url
        self._min_version = min_version
        self._startup_timeout = float(startup_timeout)
        self.edge_connected: bool = False
        self.connected_at: float | None = None

    @property
    def name(self) -> TunnelProvider:
        return TunnelProvider.CLOUDFLARE

    def is_available(self) -> bool:
        return detect_cloudflared(
            self._binary_path, min_version=self._min_version
        ).supported

    async def start(self, port: int) -> TunnelInfo:
        if (
            isinstance(port, bool)
            or not isinstance(port, int)
            or not 1 <= port <= 65535
        ):
            raise ConnectorError("Invalid connector port")
        self.edge_connected = False
        self.connected_at = None

        token_file = await asyncio.to_thread(_validate_token_file, self._token_path)
        info = await asyncio.to_thread(
            detect_cloudflared, self._binary_path, min_version=self._min_version
        )
        if not info.supported or info.path is None:
            raise ConnectorError(
                info.remediation or "Supported cloudflared binary not available"
            )

        try:
            process = subprocess.Popen(
                [
                    str(info.path),
                    "tunnel",
                    "run",
                    "--token-file",
                    str(token_file),
                ],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                bufsize=-1,
                env=_scrubbed_connector_env(),
                close_fds=True,
            )
        except OSError:
            raise ConnectorError(
                "Unable to start managed cloudflared connector"
            ) from None

        try:
            await self._wait_for_edge_connection(process)
        except BaseException as error:
            self.edge_connected = False
            self.connected_at = None
            await _stop_process_async(
                process, cancelling=isinstance(error, asyncio.CancelledError)
            )
            raise

        return TunnelInfo(
            provider=self.name,
            public_url=self._public_url,
            local_port=port,
            process=process,
        )

    async def _wait_for_edge_connection(self, process: subprocess.Popen[bytes]) -> None:
        chunk_size = 4096
        deadline = time.monotonic() + self._startup_timeout
        output: queue.Queue[tuple[str, bytes | None]] = queue.Queue(maxsize=64)
        cancel_readers = threading.Event()
        connected = threading.Event()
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
                    if connected.is_set():
                        continue
                    while True:
                        if cancel_readers.is_set():
                            return
                        if connected.is_set():
                            break
                        try:
                            output.put((stream_name, chunk), timeout=0.1)
                            break
                        except queue.Full:
                            continue
            finally:
                while not cancel_readers.is_set() and not connected.is_set():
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
                    if os.name != "nt" and hasattr(os, "set_blocking"):
                        os.set_blocking(descriptor, False)
                    reader = threading.Thread(
                        target=read_stream,
                        args=(descriptor, stream_name),
                        name=f"cloudflared-{stream_name}",
                        daemon=True,
                    )
                    reader.start()
                    readers.append(reader)

            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError(
                        f"Timed out waiting for cloudflared edge registration after {self._startup_timeout}s."
                    )
                try:
                    stream_name, chunk = output.get_nowait()
                except queue.Empty:
                    if all(not reader.is_alive() for reader in readers):
                        # Drain one more check in case a chunk landed right before thread exit.
                        try:
                            stream_name, chunk = output.get_nowait()
                        except queue.Empty:
                            raise ConnectorError(
                                "cloudflared exited before registering a tunnel connection."
                            ) from None
                    else:
                        await asyncio.sleep(min(0.025, remaining))
                        continue

                if chunk is None:
                    continue
                pending = pending_by_stream.get(stream_name, b"")
                candidate = pending + chunk
                if _EDGE_REGISTERED_RE.search(candidate):
                    connected.set()
                    self.edge_connected = True
                    self.connected_at = time.time()
                    return
                pending_by_stream[stream_name] = candidate[-512:]
                chunks_since_yield += 1
                if chunks_since_yield >= 8:
                    chunks_since_yield = 0
                    await asyncio.sleep(0)
        except BaseException:
            cancel_readers.set()
            raise

    async def stop(self, tunnel: TunnelInfo) -> None:
        self.edge_connected = False
        await _stop_process_async(tunnel.process)


def _validate_https_download_url(url: str) -> bool:
    if not isinstance(url, str) or not url:
        return False
    try:
        parsed = urlsplit(url)
        valid = (
            parsed.scheme == "https"
            and bool(parsed.hostname)
            and parsed.username is None
            and parsed.password is None
            and not any(c.isspace() or ord(c) < 32 or ord(c) == 127 for c in url)
        )
        parsed.port
        return valid
    except (TypeError, ValueError):
        return False


def install_cloudflared(
    dest_dir: Path,
    *,
    expected_sha256: str,
    download_url: str,
    transport: Any = None,
    max_bytes: int = _MAX_BINARY,
    timeout: float = 60.0,
) -> Path:
    """Opt-in verified HTTPS installer for cloudflared. Never called automatically."""
    if not isinstance(expected_sha256, str) or not re.fullmatch(
        r"[0-9a-fA-F]{64}", expected_sha256
    ):
        raise ValueError("expected_sha256 must be a 64-character hex SHA-256 digest")
    normalized_sha = expected_sha256.lower()
    if not _validate_https_download_url(download_url):
        raise ValueError("download_url must be a valid HTTPS URL")
    if isinstance(max_bytes, bool) or not isinstance(max_bytes, int) or max_bytes <= 0:
        raise ValueError("max_bytes must be a positive integer")

    destination_dir = Path(os.path.abspath(dest_dir))
    _reject_reparse_ancestors(destination_dir)
    destination_dir.mkdir(parents=True, exist_ok=True)
    binary_name = "cloudflared.exe" if sys.platform == "win32" else "cloudflared"
    target_path = destination_dir / binary_name

    fd, tmp_name = tempfile.mkstemp(prefix=".cloudflared-", dir=destination_dir)
    tmp_path = Path(tmp_name)
    try:
        digest = hashlib.sha256()
        total = 0
        with httpx2.Client(
            verify=True,
            follow_redirects=False,
            timeout=timeout,
            transport=transport,
        ) as client:
            current_url = download_url
            redirects = 0
            while True:
                with client.stream("GET", current_url) as response:
                    if response.status_code in _REDIRECT_STATUS_CODES:
                        location = response.headers.get("location")
                        if not location or any(
                            c.isspace() or ord(c) < 32 or ord(c) == 127
                            for c in location
                        ):
                            raise ConnectorError(
                                f"cloudflared download redirect (HTTP {response.status_code}) has missing or invalid Location header"
                            )
                        if redirects >= _MAX_DOWNLOAD_REDIRECTS:
                            raise ConnectorError(
                                f"cloudflared download exceeded maximum redirects ({_MAX_DOWNLOAD_REDIRECTS})"
                            )
                        next_url = urljoin(current_url, location)
                        if not _validate_https_download_url(next_url):
                            raise ConnectorError(
                                "cloudflared download redirect target must be a valid HTTPS URL"
                            )
                        current_url = next_url
                        redirects += 1
                        continue
                    if response.status_code != 200:
                        raise ConnectorError(
                            f"cloudflared download failed with HTTP {response.status_code}"
                        )
                    with os.fdopen(fd, "wb") as stream:
                        fd = -1
                        for chunk in response.iter_bytes(chunk_size=65536):
                            if not chunk:
                                continue
                            total += len(chunk)
                            if total > max_bytes:
                                raise ConnectorError(
                                    "Downloaded cloudflared binary exceeds size limit"
                                )
                            digest.update(chunk)
                            stream.write(chunk)
                        stream.flush()
                        os.fsync(stream.fileno())
                    break
        if total == 0:
            raise ConnectorError("Downloaded cloudflared binary is empty")
        actual_sha = digest.hexdigest()
        if not hmac.compare_digest(actual_sha, normalized_sha):
            raise ConnectorError(
                f"cloudflared SHA-256 mismatch: expected {normalized_sha}, got {actual_sha}"
            )
        if os.name != "nt":
            os.chmod(tmp_path, 0o755)
        os.replace(tmp_path, target_path)
        return target_path
    except BaseException:
        if fd >= 0:
            try:
                os.close(fd)
            except OSError:
                pass
        try:
            tmp_path.unlink()
        except FileNotFoundError:
            pass
        raise
