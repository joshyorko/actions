"""A lost local connector closes admission without losing cleanup ownership."""
import asyncio
import selectors
import subprocess
import sys

import pytest
from action_server_tests.test_exposure_reconcile import Control

from actions.server._community_expose import TunnelInfo, TunnelManager, TunnelProvider
from actions.server._exposure_reconcile import ExposureSession


@pytest.mark.skipif(sys.platform != "linux", reason="Linux owned-process test")
@pytest.mark.parametrize("cleanup", ["explicit", "watcher"])
def test_dead_connector_closes_admission_and_retires_owned_handle(
    tmp_path, monkeypatch, cleanup
):
    monkeypatch.setenv("ACTIONS_HOME", str(tmp_path / "private"))
    control = Control()
    manager = TunnelManager(preferred_provider=TunnelProvider.CLOUDFLARE)
    child = None
    stopped = []

    class Provider:
        name = TunnelProvider.CLOUDFLARE

        def is_available(self):
            return True

        async def start(self, port):
            nonlocal child
            child = subprocess.Popen(
                [
                    sys.executable,
                    "-c",
                    "import signal; print('ready', flush=True); signal.pause()",
                ],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
            )
            with selectors.DefaultSelector() as selector:
                selector.register(child.stdout, selectors.EVENT_READ)
                assert selector.select(timeout=5), "connector did not start"
                assert child.stdout.readline() == b"ready\n"
            return TunnelInfo(self.name, "https://cloudflare.test", port, process=child)

        async def stop(self, tunnel):
            assert tunnel.process is child
            stopped.append(tunnel)
            child.wait(timeout=5)

    manager._providers = [Provider()]

    async def exercise():
        current = ExposureSession(
            manager,
            control,
            profile="receipts",
            binding="a" * 64,
            endpoint="https://cloudflare.test/mcp",
            port=8912,
        )
        await current.activate(create=True, ttl=60)
        revoked = asyncio.Event()
        current.on_revoke(revoked.set)
        watcher = current._watcher
        before = current.status()
        objects, calls = dict(control.objects), list(control.calls)
        assert before["connector_running"] is True and current.admitted()
        child.terminate()
        child.wait(timeout=5)
        assert not current.admitted()
        pending = current.status()
        assert pending["phase"] == "active"
        assert pending["activation"] == before["activation"]
        assert pending["owned_connector"] is True
        assert pending["connector_running"] is False
        assert pending["cleanup_pending"] is True
        assert control.objects == objects and control.calls == calls
        if cleanup == "watcher":
            await asyncio.wait_for(revoked.wait(), timeout=3)
            await asyncio.wait_for(watcher, timeout=3)
        else:
            await current.stop()
            assert revoked.is_set()
        assert len(stopped) == 1
        assert not manager.is_active
        assert current.status()["phase"] == "inactive"
        assert not current.status()["cleanup_pending"]
        assert control.objects == objects and control.calls == calls
        await current.stop()
        assert len(stopped) == 1

    try:
        asyncio.run(exercise())
    finally:
        if child is not None:
            if child.poll() is None:
                child.kill()
            child.wait(timeout=5)
            child.stdout.close()


def test_unverifiable_connector_refuses_activation(tmp_path, monkeypatch):
    from action_server_tests.test_community_expose import _FakeProvider

    monkeypatch.setenv("ACTIONS_HOME", str(tmp_path / "private"))
    control = Control()
    provider = _FakeProvider(TunnelProvider.CLOUDFLARE)
    manager = TunnelManager(preferred_provider=provider.name)
    manager._providers = [provider]

    async def exercise():
        current = ExposureSession(
            manager,
            control,
            profile="receipts",
            binding="a" * 64,
            endpoint="https://cloudflare.test/mcp",
            port=8912,
        )
        with pytest.raises(RuntimeError, match="connector unavailable"):
            await current.activate(create=True)
        assert not current.admitted()
        assert not manager.is_active
        assert len(provider.stopped_tunnels) == 1
        assert current.status()["phase"] == "inactive"

    asyncio.run(exercise())


def test_poll_failure_closes_admission_even_if_a_later_probe_succeeds(
    tmp_path, monkeypatch
):
    from action_server_tests.test_exposure_reconcile import session

    monkeypatch.setenv("ACTIONS_HOME", str(tmp_path / "private"))

    def unavailable():
        raise OSError("synthetic process observation failure")

    async def exercise():
        current = session(Control())
        await current.activate(create=True)
        process = current.manager.active_tunnel.process
        with monkeypatch.context() as patch:
            patch.setattr(process, "poll", unavailable)
            assert not current.admitted()
            status = current.status()
            assert status["connector_running"] is None
            assert status["cleanup_pending"] and status["owned_connector"]
        assert not current.admitted()
        await current.stop()
        assert current.status()["phase"] == "inactive"

    asyncio.run(exercise())
