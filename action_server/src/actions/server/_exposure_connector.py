"""Private Linux feasibility fixture for a locally verified connector.

No binary download, provisioning, public listener, or live provider is configured.
An operator-supplied digest/version/architecture is a trust anchor, not a
certificate of provider ownership or ingress readiness.
"""
from __future__ import annotations

import asyncio
import ctypes
import hashlib
import os
import platform
import re
import select
import stat
import struct
import subprocess
import sys
import time

from pathlib import Path
from urllib.parse import urlsplit

from actions.server._community_expose import (
    BaseTunnelProvider,
    CloudflareProvider,
    TunnelInfo,
    TunnelProvider,
    _stop_process_async,
)

_MAX_BINARY = 128 * 1024 * 1024
_MAX_TOKEN = 8192
_VERSION_TIMEOUT = 3.0
_MAX_VERSION_OUTPUT = 4096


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
