"""Exercise startup persistence, selection and shutdown through owner operations."""

import asyncio
from pathlib import Path
from types import SimpleNamespace

import httpx2
import pytest
from action_server_tests.mcp.test_exposure_profile import catalog
from action_server_tests.test_exposure_runtime_listener import _make_static_profile
from contract_tests.test_exposure_cloudflare import (
    ACCOUNT_ID,
    API_TOKEN,
    ZONE_ID,
    FakeCloudflareState,
)

from actions.server._exposure_cloudflare import CloudflareApiError
from actions.server._exposure_runtime import (
    ExposureRuntimeController,
    control_request,
    prepare_profile_for_start,
)
from actions.server._exposure_store import (
    ConnectionRecord,
    CredentialSource,
    load_activation,
    load_profile,
    save_activation,
    save_connection,
)
from actions.server._settings import Settings


@pytest.fixture
def startup(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("ACTIONS_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("TEST_CF_API_TOKEN", API_TOKEN)
    helper, _ = catalog([])
    routes = SimpleNamespace(
        action_package_id_to_action_package={"p": SimpleNamespace(name="one", id="p")},
        mcp_server_setup_helper=helper,
    )
    save_connection(
        ConnectionRecord(
            name="office",
            provider="cloudflare",
            account_id=ACCOUNT_ID,
            zone_id=ZONE_ID,
            hostname_base="example.test",
            team_domain="https://team.cloudflareaccess.com",
            approved_email="owner@example.test",
            credential_source=CredentialSource(kind="env", env_var="TEST_CF_API_TOKEN"),
            allowed_redirect_uris=["https://client.example.test/oauth"],
        )
    )
    settings = Settings(
        datadir=tmp_path / "data",
        artifacts_dir=tmp_path / "artifacts",
        expose_profile="reports",
        expose_create_profile=True,
        expose_capabilities=["hello"],
    )
    return settings, routes, FakeCloudflareState()


def test_partial_provisioning_is_recoverable_and_never_republished(startup):
    settings, routes, state = startup
    state.fail_after_commit = ("POST", "application")

    def start():
        return asyncio.run(
            prepare_profile_for_start(
                settings, routes, cf_transport=httpx2.MockTransport(state.handler)
            )
        )

    with pytest.raises(CloudflareApiError):
        start()
    pending = load_profile("reports")
    assert pending is not None and pending.provisioning_pending
    assert pending.resources["tunnel"].remote_id
    assert pending.resources["application"].intent_key
    assert pending.oauth_discovery is not None
    assert pending.oauth_discovery.allowed_callbacks == [
        "https://client.example.test/oauth"
    ]
    calls = list(state.calls)
    with pytest.raises(RuntimeError, match="teardown"):
        start()
    assert state.calls == calls


def test_selection_and_package_identity_before_publish(startup):
    settings, routes, state = startup
    settings.expose_capabilities = None
    with pytest.raises(ValueError, match="--expose-capabilities"):
        asyncio.run(
            prepare_profile_for_start(
                settings, routes, cf_transport=httpx2.MockTransport(state.handler)
            )
        )
    assert not state.calls
    settings.expose_capabilities = ["hello"]
    record = asyncio.run(
        prepare_profile_for_start(
            settings, routes, cf_transport=httpx2.MockTransport(state.handler)
        )
    )
    assert record.bearer_secret_ref is None
    assert record.connector_secret_ref and record.secret_ref is None
    routes.action_package_id_to_action_package["p"].id = "replacement"
    with pytest.raises(RuntimeError, match="identity"):
        asyncio.run(prepare_profile_for_start(settings, routes))


def test_control_stop_does_not_wait_for_itself_or_overwrite_teardown(startup):
    _, routes, _ = startup
    helper = routes.mcp_server_setup_helper
    profile, _ = _make_static_profile(helper)

    async def exercise():
        controller = ExposureRuntimeController(profile, helper)
        activation = await controller.start()
        try:
            receipt = await asyncio.to_thread(
                control_request,
                activation,
                "POST",
                "/_control/stop",
                {"reason": "shutdown"},
            )
            assert receipt["reason"] == "cli-stop"
            stopped = load_activation(profile.profile)
            assert stopped is not None
            stopped.phase = "destroyed"
            stopped.control_port = None
            stopped.control_secret_ref = None
            save_activation(stopped)
        finally:
            await controller.shutdown()
        final = load_activation(profile.profile)
        assert final is not None and final.phase == "destroyed"

    asyncio.run(exercise())


def test_restarting_after_stop_preserves_new_control_channel(startup):
    _, routes, _ = startup
    helper = routes.mcp_server_setup_helper
    profile, _ = _make_static_profile(helper)

    async def exercise():
        first = ExposureRuntimeController(profile, helper)
        second = ExposureRuntimeController(profile, helper)
        await first.start()
        try:
            await first.stop_remote_exposure("cli-stop")
            current = await second.start()
            await first.shutdown()
            status = await asyncio.to_thread(
                control_request, current, "GET", "/_control/status"
            )
            assert status["active"]
        finally:
            await first.shutdown()
            await second.shutdown()

    asyncio.run(exercise())


def test_oauth_config_cannot_be_silently_ignored(startup, tmp_path):
    settings, routes, state = startup
    settings.expose_oauth_config = tmp_path / "oauth.json"
    with pytest.raises(ValueError, match="--expose-oauth-config"):
        asyncio.run(
            prepare_profile_for_start(
                settings, routes, cf_transport=httpx2.MockTransport(state.handler)
            )
        )
    assert not state.calls
