"""Private feasibility controls. No tunnel provider connects to a network."""

import asyncio
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest
from action_server_tests.test_community_expose import _FakeProvider

from actions.server._community_expose import TunnelManager, TunnelProvider


def connector():
    class LiveFakeProvider(_FakeProvider):
        async def start(self, port):
            tunnel = await super().start(port)
            tunnel.process = SimpleNamespace(poll=lambda: None)
            return tunnel

    provider = LiveFakeProvider(TunnelProvider.CLOUDFLARE)
    manager = TunnelManager(preferred_provider=provider.name)
    manager._providers = [provider]
    return manager, provider


def test_repeated_activation_cannot_lose_the_owned_connector():
    manager, provider = connector()

    async def exercise():
        first = await manager.start(8912)
        with pytest.raises(RuntimeError, match="active"):
            await manager.start(8912)
        assert manager.active_tunnel is first
        await manager.stop()
        await manager.stop()
        assert provider.started_ports == [8912]
        assert provider.stopped_tunnels == [first]

    asyncio.run(exercise())


class Control:
    """The external system owns objects. It never owns retry or teardown logic."""

    def __init__(self):
        self.objects = {"unrelated": ("other-tenant", "example.org")}
        self.calls = []
        self.lose = None
        self.deny = False
        self.offline = False

    async def find(self, role, intent):
        if self.deny:
            raise PermissionError("synthetic")
        if self.offline:
            raise ConnectionError("offline")
        return tuple(
            item
            for item in self.objects.values()
            if getattr(item, "intent", None) == intent and item.role == role
        )

    async def read(self, role, remote_id):
        if self.deny:
            raise PermissionError("denied")
        if self.offline:
            raise ConnectionError("offline")
        return self.objects.get(remote_id)

    async def create(self, role, intent, binding):
        from actions.server._exposure_reconcile import Resource

        self.calls.append(("create", role))
        key = f"remote-{len(self.calls)}"
        item = Resource(role, intent, key, binding, owned=True)
        self.objects[key] = item
        self.fail_after_commit("create", role)
        return item

    async def retirement_pending(self, item, step):
        # This base fixture has no remote replicas or retained credentials.
        return False

    async def retire(self, item, step):
        pytest.fail("Unexpected retirement without an active credential")

    async def remove(self, item):
        assert self.objects[item.remote_id] == item
        self.calls.append(("remove", item.role))
        del self.objects[item.remote_id]
        self.fail_after_commit("remove", item.role)

    def fail_after_commit(self, action, role):
        if self.lose == (action, role):
            self.lose = None
            raise TimeoutError("committed but acknowledgement lost")


def session(control, **kwargs):
    from actions.server._exposure_reconcile import ExposureSession

    return ExposureSession(
        connector()[0],
        control,
        profile="receipts",
        binding="a" * 64,
        endpoint="https://cloudflare.test/mcp",
        **kwargs,
        port=8912,
    )


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("ACTIONS_HOME", str(tmp_path / "private"))
    return tmp_path / "private"


@pytest.mark.parametrize("role", ["tunnel", "policy", "application", "ingress", "dns"])
@pytest.mark.parametrize("operation", ["create", "remove"])
def test_lost_response_restart_reuse_destroy(home: Path, role, operation):
    control = Control()
    unrelated = dict(control.objects)
    control.lose = (operation, role)

    async def exercise():
        current = session(control)
        if operation == "create":
            with pytest.raises(TimeoutError):
                await current.activate(create=True)
            assert not current.manager.is_active
            current = session(
                control
            )  # Fresh local owner using the same private receipt.
        await current.activate(create=operation != "create")
        assert current.manager.public_url == "https://cloudflare.test"
        assert control.calls == [
            ("create", r) for r in ("tunnel", "policy", "application", "ingress", "dns")
        ]
        first = dict(control.objects)
        await current.stop()
        await current.stop()
        assert not current.manager.is_active and control.objects == first
        await current.activate()
        assert control.objects == first and len(control.calls) == 5
        if operation == "remove":
            with pytest.raises(TimeoutError):
                await current.destroy()
            assert not current.manager.is_active
            current = session(control)
            with pytest.raises(RuntimeError):
                await current.activate()
        await current.destroy()
        await current.destroy()
        assert control.objects == unrelated
        assert control.calls[5:] == [
            ("remove", r) for r in ("dns", "ingress", "tunnel", "application", "policy")
        ]

    asyncio.run(exercise())


@pytest.mark.parametrize(
    "obstacle", ["denied", "offline", "shared", "drift", "ambiguous"]
)
def test_uncertain_resources_preserve_protection(home, obstacle):
    control = Control()

    async def exercise():
        current = session(control)
        await current.activate(create=True)
        dns = next(
            item
            for item in control.objects.values()
            if getattr(item, "role", None) == "dns"
        )
        if obstacle == "denied":
            control.deny = True
        if obstacle == "offline":
            control.offline = True
        if obstacle == "shared":
            control.objects[dns.remote_id] = replace(dns, owned=False)
        if obstacle == "drift":
            control.objects[dns.remote_id] = replace(dns, binding="b" * 64)
        if obstacle == "ambiguous":
            control.objects["duplicate"] = replace(dns, remote_id="duplicate")
        before = dict(control.objects)
        with pytest.raises((OSError, RuntimeError)):
            await current.destroy()
        assert not current.manager.is_active
        assert control.objects == before
        assert len(control.calls) == 5
        control.objects.pop("duplicate", None)
        control.objects[dns.remote_id] = dns
        control.deny = control.offline = False
        await current.destroy()
        assert set(control.objects) == {"unrelated"}

    asyncio.run(exercise())


@pytest.mark.parametrize(
    "mode", ["missing_index", "drifted_intent", "forbidden", "missing_after_delete"]
)
def test_exact_route_lookup_must_confirm_absence_before_removing_protection(home, mode):
    class Inconsistent(Control):
        async def find(self, role, intent):
            if self.uncertain and role == "ingress":
                return ()
            return await super().find(role, intent)

        async def read(self, role, remote_id):
            if self.uncertain and role == "ingress" and mode == "forbidden":
                raise PermissionError("denied")
            return await super().read(role, remote_id)

    control = Inconsistent()
    control.uncertain = False

    async def exercise():
        current = session(control)
        await current.activate(create=True)
        route = next(
            item
            for item in control.objects.values()
            if getattr(item, "role", None) == "ingress"
        )
        control.uncertain = True
        if mode == "drifted_intent":
            control.objects[route.remote_id] = replace(route, intent="c" * 32)
        if mode == "missing_after_delete":
            del control.objects[route.remote_id]
            await current.destroy()
            assert set(control.objects) == {"unrelated"}
            return
        with pytest.raises((RuntimeError, PermissionError)):
            await current.destroy()
        assert ("remove", "application") not in control.calls
        assert ("remove", "policy") not in control.calls
        assert route.remote_id in control.objects
        assert not current.manager.is_active
        assert current.status()["cleanup_pending"] is True
        control.uncertain = False
        control.objects[route.remote_id] = route
        await current.destroy()
        assert current.status()["cleanup_pending"] is False

    asyncio.run(exercise())


def test_repeated_cancellation_does_not_abandon_connector(home):
    async def exercise():
        sleeping = asyncio.Event()
        release = asyncio.Event()
        current = session(Control())
        provider = current.manager._providers[0]
        stop = provider.stop

        async def wait(tunnel):
            sleeping.set()
            await release.wait()
            await stop(tunnel)

        provider.stop = wait
        await current.activate(create=True)
        task = asyncio.create_task(current.stop())
        await asyncio.wait_for(sleeping.wait(), 2)
        for _ in range(2):
            task.cancel()
            await asyncio.sleep(0)
            assert current.status()["phase"] == "stopping"
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, 2)
        assert not current.manager.is_active
        assert current.status()["phase"] == "inactive"
        await current.destroy()

    asyncio.run(exercise())


def test_activation_of_missing_profile_never_creates_or_adopts(home):
    current = session(Control())
    before = dict(current.control.objects)
    with pytest.raises(RuntimeError, match="missing"):
        asyncio.run(current.activate())
    assert current.control.objects == before
    assert not current.control.calls


def test_same_profile_cannot_silently_rebind_or_expand(home):
    current = session(Control())

    async def exercise():
        await current.activate(create=True)
        await current.stop()
        other = session(current.control)
        other.binding = "b" * 64
        with pytest.raises(RuntimeError, match="binding changed"):
            await other.activate()
        assert len(current.control.calls) == 5
        await current.destroy()

    asyncio.run(exercise())


def test_warm_restart_needs_no_management_access_and_gets_new_generation(home):
    control = Control()

    async def exercise():
        first = session(control)
        await first.activate(create=True)
        one = first.status()
        await first.stop()
        control.deny = True
        second = session(control)
        await second.activate()
        two = second.status()
        assert len(control.calls) == 5
        assert first.endpoint == second.endpoint
        assert two["generation"] == one["generation"] + 1
        assert two["activation"] != one["activation"]
        with pytest.raises(RuntimeError):
            await first.stop()
        assert second.manager.is_active
        await second.stop()
        control.deny = False
        await second.destroy()

    asyncio.run(exercise())


def test_activation_lease_closes_admission_and_connector_on_clock_change(home):
    wall = [1010.0]
    mono = [20.0]
    revoked = []

    async def exercise():
        current = session(Control(), clock=lambda: wall[0], monotonic=lambda: mono[0])
        await current.activate(create=True, ttl=7)
        current.on_revoke(lambda: revoked.append(True))
        assert current.admitted()
        assert current.status()["expires"] == 1017
        wall[0] = 900
        mono[0] = 27
        assert not current.admitted()
        await current.expire()
        assert not current.manager.is_active and revoked == [True]
        wall[0] = 1012
        assert not current.admitted()
        await current.activate(ttl=10)
        wall[0] = 1023
        assert not current.admitted()
        await current.expire()
        assert not current.manager.is_active
        await current.destroy()

    asyncio.run(exercise())


def test_disposable_cleanup_is_retryable_without_extending_access(home):
    control = Control()

    async def exercise():
        current = session(control)
        await current.activate(create=True, ttl=0.05, disposable=True)
        control.offline = True
        await asyncio.sleep(0.2)
        assert not current.admitted()
        assert not current.manager.is_active
        assert current.status()["cleanup_pending"]
        plan = current.status()
        before = list(control.calls)
        assert plan == current.plan()
        assert control.calls == before
        control.offline = False
        await session(control).destroy()
        assert current.status()["phase"] == "destroyed"

    asyncio.run(exercise())


def test_journal_loss_cannot_keep_the_local_connector_open(home):
    control = Control()
    current = session(control)

    async def exercise():
        await current.activate(create=True)
        revoked = []
        current.on_revoke(lambda: revoked.append(True))
        (home / "exposure-receipts.json").unlink()
        before = dict(control.objects)
        with pytest.raises(RuntimeError, match="missing"):
            await current.destroy()
        assert not current.manager.is_active
        assert not current.admitted()
        assert revoked == [True]
        assert control.objects == before

    asyncio.run(exercise())


def test_journal_write_failure_still_stops_connector(home, monkeypatch):
    control = Control()
    current = session(control)

    async def exercise():
        await current.activate(create=True)

        def failed(*args):
            raise OSError("read-only storage")

        with monkeypatch.context() as patch:
            patch.setattr(current, "_save", failed)
            with pytest.raises(OSError):
                await current.stop()
        assert not current.admitted() and not current.manager.is_active
        await current.destroy()
        assert set(control.objects) == {"unrelated"}

    asyncio.run(exercise())
