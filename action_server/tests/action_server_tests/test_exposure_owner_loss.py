"""Actual process lock and lost-owner refusal; no provider or listener."""
import asyncio
import multiprocessing
import sys

import pytest
from action_server_tests.test_exposure_reconcile import Control, session

pytestmark = pytest.mark.skipif(
    sys.platform != "linux", reason="Linux flock process proof"
)


def owner(connection):
    async def go():
        control = Control()
        current = session(control)
        await current.activate(create=True)
        with current._lock():
            connection.send((control.objects, control.calls, current.status()))
            connection.recv()

    try:
        asyncio.run(go())
    finally:
        connection.close()


def test_process_contention_and_owner_loss_refuse_foreign_mutation(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("ACTIONS_HOME", str(tmp_path / "private"))
    ctx = multiprocessing.get_context("spawn")
    parent, child = ctx.Pipe()
    process = ctx.Process(target=owner, args=(child,))
    process.start()
    child.close()
    try:
        assert parent.poll(10), "owner never reached held-lock barrier"
        objects, calls, status = parent.recv()
        assert status["phase"] == "active" and status["owned_connector"]
        journal = tmp_path / "private" / "exposure-receipts.json"
        original = journal.read_bytes()
        control = Control()
        control.objects = objects.copy()
        control.calls = calls.copy()
        now = status["expires"] - 30
        contender = session(control, clock=lambda: now)
        assert contender.status()["owner_unverified"]
        assert not contender.status()["cleanup_pending"]

        async def exercise():
            for method in (contender.activate, contender.stop, contender.destroy):
                with pytest.raises(RuntimeError, match="Could not get mutex"):
                    await method()

        asyncio.run(exercise())
        assert control.objects == objects and control.calls == calls
        assert journal.read_bytes() == original
        process.terminate()
        process.join(10)
        assert not process.is_alive() and process.exitcode is not None

        async def after_loss():
            with pytest.raises(RuntimeError, match="Profile unavailable"):
                await contender.activate()
            for method in (contender.stop, contender.destroy):
                with pytest.raises(RuntimeError, match="Cannot confirm ownership"):
                    await method()

        asyncio.run(after_loss())
        assert control.objects == objects and control.calls == calls
        assert control.objects["unrelated"] == ("other-tenant", "example.org")
        assert journal.read_bytes() == original
        assert contender.status()["phase"] == "active"
        now = status["expires"]
        assert contender.status()["cleanup_pending"]
        assert contender.status()["owner_unverified"]
        assert not contender.status()["owned_connector"]
        assert journal.read_bytes() == original
        assert not contender.admitted()
    finally:
        if process.is_alive():
            process.terminate()
        process.join(10)
        if process.is_alive():
            process.kill()
            process.join(5)
        parent.close()
