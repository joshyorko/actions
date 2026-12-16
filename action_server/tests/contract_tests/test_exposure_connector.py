import asyncio
import hashlib
import json
import os
import platform
import sys

import pytest

if sys.platform == "linux":
    from actions.server import _exposure_connector as module


pytestmark = pytest.mark.skipif(sys.platform != "linux", reason="Linux-only fixture")


@pytest.fixture
def fixture(tmp_path, monkeypatch):
    # The fake program checks token delivery but writes only booleans, never token bytes.
    marker = tmp_path / "receipt.json"
    binary = tmp_path / "cloudflared"
    token = tmp_path / "credential"
    token.write_text("synthetic-connector-token")
    token.chmod(0o600)
    script = f"""#!{sys.executable}
import json, os, sys, time
from pathlib import Path
if sys.argv[1:] == ['--version']:
    assert not any('TOKEN' in x or 'SECRET' in x for x in os.environ)
    for fd in os.listdir('/proc/self/fd'):
        try:
            assert 'connector-token' not in os.readlink('/proc/self/fd/' + fd)
        except FileNotFoundError:
            pass
    print('cloudflared version 2025.4.0')
    raise SystemExit(0)
args = sys.argv[1:]
assert args[:3] == ['tunnel', 'run', '--token-file']
value = Path(args[3]).read_text()
data = b'x' * 65536
for _ in range(20):
    os.write(1, data); os.write(2, data)
Path({str(marker)!r}).write_text(json.dumps({{'token_ok': value == 'synthetic-connector-token', 'secret_env_present': any('TOKEN' in x or 'SECRET' in x for x in os.environ), 'args_safe': 'synthetic-connector-token' not in ' '.join(args)}}))
time.sleep(30)
"""
    binary.write_text(script)
    binary.chmod(0o700)
    digest = hashlib.sha256(binary.read_bytes()).hexdigest()
    monkeypatch.setattr(module, "_validate_elf", lambda *_args: None)
    monkeypatch.setenv("TUNNEL_TOKEN", "synthetic-leak-canary")
    monkeypatch.setenv("CLOUDFLARE_TUNNEL_TOKEN", "synthetic-leak-canary")
    monkeypatch.setenv("OTHER_SECRET", "synthetic-leak-canary")
    arch = {"x86_64": "x64", "aarch64": "arm64"}.get(platform.machine())
    if arch is None:
        pytest.skip("unsupported Linux architecture")

    def make(**changes):
        options = dict(
            binary_path=binary,
            expected_sha256=digest,
            expected_version="2025.4.0",
            architecture=arch,
            token_path=token,
            public_url="https://runtime.example.test",
        )
        options.update(changes)
        return module.CheckedCloudflareConnector(**options)

    return make, binary, token, marker


def test_checked_connector_keeps_token_out_of_argv_and_environment_and_drains(fixture):
    make, _, _, marker = fixture

    async def exercise():
        connector = make()
        tunnel = await connector.start(9876)
        try:
            for _ in range(200):
                if marker.exists():
                    break
                await asyncio.sleep(0.01)
            assert marker.exists()
            assert json.loads(marker.read_text()) == {
                "token_ok": True,
                "secret_env_present": False,
                "args_safe": True,
            }
            assert tunnel.process.poll() is None
            assert tunnel.local_port == 9876
        finally:
            await connector.stop(tunnel)
        assert tunnel.process.poll() is not None
        assert all(
            not reader.is_alive() for reader in tunnel.process._cloudflared_readers
        )

    asyncio.run(exercise())


@pytest.mark.parametrize(
    "failure",
    [
        "digest",
        "version",
        "architecture",
        "token-mode",
        "token-symlink",
        "token-hardlink",
        "binary-symlink",
        "url",
        "unsupported-version",
    ],
)
def test_invalid_configuration_is_rejected_without_starting_connector(
    fixture, tmp_path, failure
):
    make, binary, token, marker = fixture
    changes = {}
    if failure == "digest":
        changes["expected_sha256"] = "0" * 64
    if failure == "version":
        changes["expected_version"] = "2025.5.0"
    if failure == "architecture":
        changes["architecture"] = "invalid"
    if failure == "token-mode":
        token.chmod(0o644)
    if failure == "token-symlink":
        link = tmp_path / "credential-link"
        link.symlink_to(token)
        changes["token_path"] = link
    if failure == "token-hardlink":
        os.link(token, tmp_path / "other-link")
    if failure == "binary-symlink":
        link = tmp_path / "bin-link"
        link.symlink_to(binary)
        changes["binary_path"] = link
    if failure == "url":
        changes["public_url"] = "https://user:secret@runtime.example.test"
    if failure == "unsupported-version":
        changes["expected_version"] = "2024.12.2"
    with pytest.raises((module.ConnectorError, ValueError)) as exc:
        asyncio.run(make(**changes).start(9876))
    assert "synthetic-connector-token" not in str(exc.value)
    assert not marker.exists()


def test_sealed_snapshot_executes_exact_verified_bytes_and_rejects_write(tmp_path):
    import fcntl
    import struct

    source_path = tmp_path / "binary"
    header = b"\x7fELF\x02\x01\x01" + bytes(11) + struct.pack("<H", 62)
    source_path.write_bytes(header + b"original")
    with source_path.open("rb") as source:
        descriptor, digest = module._sealed_snapshot(
            source.fileno(), maximum=100, name="test", executable=True
        )
    try:
        module._validate_elf(descriptor, "x64")
        with pytest.raises(module.ConnectorError):
            module._validate_elf(descriptor, "arm64")
        source_path.write_bytes(b"substituted")
        assert os.pread(descriptor, 100, 0) == header + b"original"
        assert digest == hashlib.sha256(header + b"original").hexdigest()
        assert fcntl.fcntl(descriptor, 1034) & 15 == 15  # F_GET_SEALS
        with pytest.raises(OSError):
            os.write(descriptor, b"tampered")
    finally:
        os.close(descriptor)


def test_cancelled_preparation_waits_and_closes_sealed_descriptors(
    fixture, monkeypatch
):
    import threading

    make, _, _, marker = fixture
    connector = make()
    original = connector._prepare
    entered, release = threading.Event(), threading.Event()
    descriptors = []

    def prepare():
        entered.set()
        assert release.wait(2)
        result = original()
        descriptors.extend(result)
        return result

    monkeypatch.setattr(connector, "_prepare", prepare)

    async def exercise():
        task = asyncio.create_task(connector.start(9876))
        try:
            assert await asyncio.to_thread(entered.wait, 1)
            task.cancel()
            await asyncio.sleep(0)
            task.cancel()
            release.set()
            with pytest.raises(asyncio.CancelledError):
                await task
            assert not marker.exists()
            assert len(descriptors) == 2
            for descriptor in descriptors:
                with pytest.raises(OSError):
                    os.fstat(descriptor)
        finally:
            release.set()

    asyncio.run(exercise())


def test_version_probe_timeout_kills_owned_child(fixture, monkeypatch):
    make, binary, _, marker = fixture
    binary.write_text(f"#!{sys.executable}\nimport time; time.sleep(30)\n")
    binary.chmod(0o700)
    connector = make(expected_sha256=hashlib.sha256(binary.read_bytes()).hexdigest())
    started = []
    popen = module.subprocess.Popen

    def observe(*args, **kwargs):
        result = popen(*args, **kwargs)
        started.append(result)
        return result

    monkeypatch.setattr(module.subprocess, "Popen", observe)
    monkeypatch.setattr(module, "_VERSION_TIMEOUT", 0.05)
    with pytest.raises(module.ConnectorError, match="timed out"):
        asyncio.run(connector.start(9876))
    assert len(started) == 1 and started[0].poll() is not None
    assert not marker.exists()


def test_version_probe_output_limit_reaps_child(fixture, monkeypatch):
    make, binary, _, marker = fixture
    binary.write_text(
        f"#!{sys.executable}\nimport os,time\nwhile True: os.write(1, b'x' * 65536)\n"
    )
    binary.chmod(0o700)
    connector = make(expected_sha256=hashlib.sha256(binary.read_bytes()).hexdigest())
    started = []
    popen = module.subprocess.Popen

    def observe(*args, **kwargs):
        result = popen(*args, **kwargs)
        started.append(result)
        return result

    monkeypatch.setattr(module.subprocess, "Popen", observe)
    with pytest.raises(module.ConnectorError, match="too large"):
        asyncio.run(connector.start(9876))
    assert len(started) == 1 and started[0].poll() is not None
    assert not marker.exists()


def test_token_parent_symlink_and_binary_hardlink_are_rejected(fixture, tmp_path):
    make, binary, token, marker = fixture
    alias = tmp_path / "alias"
    alias.symlink_to(tmp_path, target_is_directory=True)
    with pytest.raises(module.ConnectorError):
        asyncio.run(make(token_path=alias / token.name).start(9876))
    os.link(binary, tmp_path / "binary-link")
    with pytest.raises(module.ConnectorError):
        asyncio.run(make().start(9876))
    assert not marker.exists()
