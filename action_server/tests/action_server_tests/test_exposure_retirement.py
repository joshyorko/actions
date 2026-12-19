"""Provider-independent teardown ordering and response-loss controls."""

import asyncio

import pytest
from action_server_tests.test_exposure_reconcile import Control, session


class Replicas(Control):
    def __init__(self):
        super().__init__()
        self.connected = True
        self.valid_token = True
        self.app_grants = True
        self.relay_credential = True
        self.retired = []
        self.unrelated = "unchanged"
        self.stall = None

    async def retirement_pending(self, item, step):
        assert item.owned and self.objects[item.remote_id] == item
        return {
            "invalidate-connector": self.valid_token,
            "disconnect": self.connected,
            "revoke-app": self.app_grants,
            "forget-connector": self.relay_credential,
        }[step]

    async def retire(self, item, step):
        assert self.objects[item.remote_id] == item
        assert not any(
            getattr(i, "role", None) in ("dns", "ingress")
            for i in self.objects.values()
        )
        self.retired.append(step)
        if step == self.stall:
            return
        if step == "invalidate-connector":
            assert item.role == "tunnel"
            self.valid_token = False
            assert self.connected
        elif step == "disconnect":
            assert item.role == "tunnel" and not self.valid_token
            self.connected = False
        elif step == "forget-connector":
            assert item.role == "tunnel" and not self.connected and not self.valid_token
            self.relay_credential = False
        elif step == "revoke-app":
            assert item.role == "application" and not self.connected
            self.app_grants = False
        else:
            pytest.fail("unexpected retirement")
        self.fail_after_commit("retire", step)

    async def remove(self, item):
        if item.role == "tunnel":
            assert (
                not self.valid_token
                and not self.connected
                and not self.relay_credential
            )
        if item.role in ("policy", "application"):
            assert not self.app_grants
        await super().remove(item)


STEPS = ["invalidate-connector", "disconnect", "forget-connector", "revoke-app"]


@pytest.mark.parametrize("lost", STEPS)
def test_response_lost_during_retirement(tmp_path, monkeypatch, lost):
    monkeypatch.setenv("ACTIONS_HOME", str(tmp_path / "home"))
    control = Replicas()

    async def exercise():
        current = session(control)
        await current.activate(create=True)
        await current.stop()
        assert control.valid_token and control.app_grants and not control.retired
        await current.activate()
        control.lose = ("retire", lost)
        with pytest.raises(TimeoutError):
            await current.destroy()
        assert not current.admitted() and current.status()["cleanup_pending"]
        second = session(control)
        await second.destroy()
        await second.destroy()
        assert control.retired == STEPS
        assert control.unrelated == "unchanged"
        assert len(control.objects) == 1
        assert second.status()["phase"] == "destroyed"

    asyncio.run(exercise())


@pytest.mark.parametrize("stalled", STEPS)
def test_stop_with_unverified_retirement_preserves_protection(
    tmp_path, monkeypatch, stalled
):
    monkeypatch.setenv("ACTIONS_HOME", str(tmp_path / "home"))
    control = Replicas()

    async def exercise():
        current = session(control)
        await current.activate(create=True)
        control.stall = stalled
        with pytest.raises(RuntimeError, match="unconfirmed"):
            await current.destroy()
        assert current.status()["cleanup_pending"]
        assert ("remove", "application") not in control.calls
        assert ("remove", "policy") not in control.calls
        assert not current.manager.is_active
        control.stall = None
        await current.destroy()
        assert len(control.objects) == 1

    asyncio.run(exercise())


@pytest.mark.parametrize("role", ["tunnel", "application"])
def test_missing_resource_without_retirement_receipt_keeps_cleanup_pending(
    tmp_path, monkeypatch, role
):
    monkeypatch.setenv("ACTIONS_HOME", str(tmp_path / "home"))
    control = Replicas()

    async def exercise():
        current = session(control)
        await current.activate(create=True)
        item = next(
            obj
            for obj in control.objects.values()
            if getattr(obj, "role", None) == role
        )
        del control.objects[item.remote_id]
        with pytest.raises(RuntimeError, match="unconfirmed"):
            await current.destroy()
        assert current.status()["cleanup_pending"] and not current.admitted()
        assert ("remove", "policy") not in control.calls
        control.objects[item.remote_id] = item
        await current.destroy()
        assert control.unrelated == "unchanged"

    asyncio.run(exercise())
