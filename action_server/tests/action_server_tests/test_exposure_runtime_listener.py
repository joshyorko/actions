"""Integration tests for dedicated exposure listener, local control channel, and _server.py wiring."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import signal
import socket
from pathlib import Path
from types import SimpleNamespace
from typing import cast

import httpx2
import pytest
import uvicorn
from action_server_tests.mcp.test_exposure_profile import catalog
from contract_tests.test_exposure_assertion import jwks, oauth_jwks, oauth_token, token
from contract_tests.test_exposure_cloudflare import (
    ACCOUNT_ID,
    API_TOKEN,
    ZONE_ID,
    FakeCloudflareState,
)
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi import FastAPI

from actions.server._exposure_runtime import (
    ExposureRuntimeController,
    _ExposureUvicornServer,
    bind_loopback_socket,
    control_request,
    prepare_profile_for_start,
)
from actions.server._exposure_store import (
    AccessConfigRecord,
    ActivationRecord,
    CapabilityPin,
    ConnectionRecord,
    CredentialSource,
    OAuthResourceServerConfig,
    ProfileRecord,
    compute_profile_binding,
    generate_static_bearer_secret,
    load_activation,
    load_profile,
    save_connection,
    save_profile,
    write_private_secret,
)
from actions.server._protocols import ArgumentsNamespaceStart
from actions.server._settings import Settings
from actions.server.mcp._exposure import catalog_capability_pins

HOST = "receipts.example.test"
ACCESS_ISSUER = "https://team.cloudflareaccess.com"
ACCESS_AUD = "test-access-aud-123"
OAUTH_ISSUER = "https://auth.example.test"
OAUTH_RESOURCE = f"https://{HOST}/mcp"


@pytest.fixture(scope="module")
def rsa_key():
    return rsa.generate_private_key(public_exponent=65537, key_size=2048)


def _free_loopback_port() -> int:
    sock, port = bind_loopback_socket("127.0.0.1", 0)
    sock.close()
    return port


def _make_static_profile(
    helper,
    *,
    profile: str = "receipts",
    listen_port: int | None = None,
    names: list[str] | None = None,
    disposable: bool = False,
) -> tuple[ProfileRecord, str]:
    port = listen_port if listen_port is not None else _free_loopback_port()
    secret = generate_static_bearer_secret()
    secret_path = write_private_secret(f"bearer-{profile}", secret)
    pins = [
        CapabilityPin.model_validate(p)
        for p in catalog_capability_pins(helper, "one", names or ["hello"])
    ]
    record = ProfileRecord(
        profile=profile,
        connection="local-static",
        provider="static",
        auth_mode="static-bearer",
        hostname=HOST,
        endpoint=f"https://{HOST}/mcp",
        listen_host="127.0.0.1",
        listen_port=port,
        package_name="one",
        capabilities=pins,
        policy_revision="rev1",
        binding=compute_profile_binding(profile, HOST, "one", "local-static"),
        disposable=disposable,
        secret_ref=str(secret_path),
    )
    save_profile(record)
    return record, secret


async def _start_local_main_server() -> (
    tuple[_ExposureUvicornServer, asyncio.Task[None], socket.socket, int]
):
    app = FastAPI()

    @app.get("/config")
    async def get_config():
        return {"auth_enabled": True, "mtime_uuid": "local-main-uuid"}

    @app.get("/api/runs")
    async def get_runs():
        return {"runs": ["run-1"]}

    @app.get("/oauth2/login")
    async def oauth2_login():
        return {"login": "local-only"}

    @app.get("/artifacts/demo")
    async def artifacts_demo():
        return {"artifact": "local-only"}

    sock, port = bind_loopback_socket("127.0.0.1", 0)
    config = uvicorn.Config(app, log_config=None, lifespan="off")
    server = _ExposureUvicornServer(config)
    task = asyncio.create_task(server.serve(sockets=[sock]))
    while not server.started:
        await asyncio.sleep(0.01)
    return server, task, sock, port


async def _stop_local_main_server(
    server: _ExposureUvicornServer,
    task: asyncio.Task[None],
    sock: socket.socket,
) -> None:
    server.should_exit = True
    await asyncio.wait_for(task, timeout=5.0)
    try:
        sock.close()
    except OSError:
        pass


def _mcp_call_payload(tool_name: str = "hello") -> dict:
    return {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "tools/call",
        "params": {"name": tool_name, "arguments": {}},
    }


def _mcp_list_payload() -> dict:
    return {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "tools/list",
        "params": {},
    }


def test_bind_loopback_socket_validation_and_collision():
    with pytest.raises(ValueError, match="127.0.0.1"):
        bind_loopback_socket("0.0.0.0", 0)
    with pytest.raises(ValueError, match="127.0.0.1"):
        bind_loopback_socket("localhost", 0)
    with pytest.raises(ValueError, match="127.0.0.1"):
        bind_loopback_socket("::", 0)
    with pytest.raises(ValueError, match="port"):
        bind_loopback_socket("127.0.0.1", -1)

    sock, port = bind_loopback_socket("127.0.0.1", 0)
    try:
        assert 1 <= port <= 65535
        assert sock.getsockname()[:2] == ("127.0.0.1", port)
        # Active collision on exact bound port MUST fail fast!
        with pytest.raises(OSError, match="Cannot bind exposure listener"):
            bind_loopback_socket("127.0.0.1", port)
    finally:
        sock.close()


def test_exposure_uvicorn_server_does_not_hijack_signal_handlers():
    async def dummy_app(scope, receive, send):
        return

    async def exercise():
        original_sigint = signal.getsignal(signal.SIGINT)
        original_sigterm = signal.getsignal(signal.SIGTERM)
        sock, _ = bind_loopback_socket("127.0.0.1", 0)
        server = _ExposureUvicornServer(
            uvicorn.Config(dummy_app, log_config=None, lifespan="off")
        )
        task = asyncio.create_task(server.serve(sockets=[sock]))
        try:
            while not server.started:
                await asyncio.sleep(0.01)
            assert signal.getsignal(signal.SIGINT) == original_sigint
            assert signal.getsignal(signal.SIGTERM) == original_sigterm
        finally:
            server.should_exit = True
            await asyncio.wait_for(task, timeout=5.0)
            sock.close()

    asyncio.run(exercise())


def test_dedicated_listener_isolation_control_stop_and_local_survival(
    tmp_path: Path, monkeypatch
):
    monkeypatch.setenv("ACTIONS_HOME", str(tmp_path / "home"))
    calls: list = []
    helper, _ = catalog(calls)
    profile, secret = _make_static_profile(helper, names=["hello"])

    async def exercise():
        main_srv, main_task, main_sock, main_port = await _start_local_main_server()
        controller = ExposureRuntimeController(profile, helper, ttl=300.0)
        try:
            activation = await controller.start()
            assert activation.phase == "active"
            assert activation.readiness.stage == "connectable"
            assert activation.control_port is not None
            assert activation.control_secret_ref is not None
            assert Path(activation.control_secret_ref).exists()

            async with httpx2.AsyncClient(
                follow_redirects=False, timeout=5.0, trust_env=False
            ) as client:
                # 1. Local main server serves all local endpoints independently
                assert (
                    await client.get(f"http://127.0.0.1:{main_port}/config")
                ).status_code == 200
                assert (
                    await client.get(f"http://127.0.0.1:{main_port}/api/runs")
                ).status_code == 200

                pub_base = f"http://127.0.0.1:{profile.listen_port}"
                pub_headers = {
                    "Host": HOST,
                    "Accept": "application/json, text/event-stream",
                    "Content-Type": "application/json",
                }

                # 2. Public listener returns 404 on EVERY non-/mcp route
                for forbidden_path in (
                    "/config",
                    "/api/runs",
                    "/openapi.json",
                    "/docs",
                    "/artifacts",
                    "/artifacts/demo",
                    "/oauth2/login",
                    "/.well-known/oauth-protected-resource/mcp",
                ):
                    res = await client.get(
                        f"{pub_base}{forbidden_path}", headers={"Host": HOST}
                    )
                    assert (
                        res.status_code == 404
                    ), f"Expected 404 on {forbidden_path}, got {res.status_code}"

                # Spoofed Host on /mcp returns 404
                res = await client.post(
                    f"{pub_base}/mcp",
                    headers={**pub_headers, "Host": "evil.example.test"},
                    json=_mcp_list_payload(),
                )
                assert res.status_code == 404

                # Missing / wrong bearer on /mcp returns 401
                assert (
                    await client.post(
                        f"{pub_base}/mcp",
                        headers=pub_headers,
                        json=_mcp_list_payload(),
                    )
                ).status_code == 401
                assert (
                    await client.post(
                        f"{pub_base}/mcp",
                        headers={
                            **pub_headers,
                            "Authorization": "Bearer wrong-token-value",
                        },
                        json=_mcp_list_payload(),
                    )
                ).status_code == 401

                # Valid StaticBearer calls pinned tool 'hello' and excludes unpinned 'excluded'
                list_res = await client.post(
                    f"{pub_base}/mcp",
                    headers={**pub_headers, "Authorization": f"Bearer {secret}"},
                    json=_mcp_list_payload(),
                )
                assert list_res.status_code == 200
                assert "hello" in list_res.text
                assert "excluded" not in list_res.text
                assert "hidden" not in list_res.text

                call_res = await client.post(
                    f"{pub_base}/mcp",
                    headers={**pub_headers, "Authorization": f"Bearer {secret}"},
                    json=_mcp_call_payload("hello"),
                )
                assert call_res.status_code == 200
                assert "result-hello" in call_res.text

                # Readiness promoted to 'ready' after first observed authenticated call
                persisted = load_activation(profile.profile)
                assert persisted is not None
                assert persisted.readiness.stage == "ready"
                assert persisted.readiness.ready_at is not None

                # WebSocket upgrade on public listener is rejected (close 1008 / non-101)
                ws_res = await client.get(
                    f"{pub_base}/mcp",
                    headers={
                        "Host": HOST,
                        "Connection": "Upgrade",
                        "Upgrade": "websocket",
                        "Sec-WebSocket-Key": "dGhlIHNhbXBsZSBub25jZQ==",
                        "Sec-WebSocket-Version": "13",
                    },
                )
                assert ws_res.status_code != 101

                # 3. Control channel rejects missing / wrong bearer with 401 + no-store
                ctrl_base = f"http://127.0.0.1:{activation.control_port}"
                unauth_status = await client.get(f"{ctrl_base}/_control/status")
                assert unauth_status.status_code == 401
                assert unauth_status.headers["cache-control"] == "no-store"

                wrong_stop = await client.post(
                    f"{ctrl_base}/_control/stop",
                    headers={"Authorization": "Bearer wrong-control-secret"},
                )
                assert wrong_stop.status_code == 401

                # Authenticated status via control_request helper
                status_payload = await asyncio.to_thread(
                    control_request, activation, "GET", "/_control/status"
                )
                assert status_payload["active"] is True
                assert status_payload["phase"] == "active"
                assert status_payload["readiness"]["stage"] == "ready"
                assert status_payload["observed_at"] is not None
                assert status_payload["listen_host"] == "127.0.0.1"
                assert status_payload["listen_port"] == profile.listen_port

                # Unknown control path returns 404 after authentication
                secret_text = Path(activation.control_secret_ref).read_text(
                    encoding="utf-8"
                )
                unknown = await client.get(
                    f"{ctrl_base}/_control/nope",
                    headers={"Authorization": f"Bearer {secret_text}"},
                )
                assert unknown.status_code == 404
                assert unknown.headers["cache-control"] == "no-store"

                # 4. Authenticated POST /_control/stop stops public exposure ONLY
                stop_receipt = await asyncio.to_thread(
                    control_request, activation, "POST", "/_control/stop"
                )
                assert stop_receipt["active"] is False
                assert stop_receipt["phase"] == "inactive"
                assert stop_receipt["reason"] == "cli-stop"
                assert stop_receipt["cleanup_receipt"]["local_denied_at"] is not None
                assert stop_receipt["cleanup_receipt"]["streams_closed_at"] is not None

                # Persisted activation reflects stopped state and receipt
                stopped_act = load_activation(profile.profile)
                assert stopped_act is not None
                assert stopped_act.phase == "inactive"
                assert stopped_act.readiness.stage == "stopped"
                assert stopped_act.cleanup_receipt is not None
                assert stopped_act.cleanup_receipt.local_denied_at is not None

                # Public listener is closed (connection refused)
                with pytest.raises(httpx2.HTTPError):
                    await client.post(
                        f"{pub_base}/mcp",
                        headers={**pub_headers, "Authorization": f"Bearer {secret}"},
                        json=_mcp_list_payload(),
                    )

                # Local main Action Server is STILL ALIVE and serving traffic!
                still_alive = await client.get(f"http://127.0.0.1:{main_port}/config")
                assert still_alive.status_code == 200
                assert still_alive.json()["mtime_uuid"] == "local-main-uuid"

            # 5. Full shutdown tears down control server and deletes control secret
            secret_file = Path(activation.control_secret_ref)
            await controller.shutdown()
            assert not secret_file.exists()
        finally:
            await controller.shutdown()
            await _stop_local_main_server(main_srv, main_task, main_sock)

    asyncio.run(exercise())


def test_port_collision_fails_fast_without_starting_exposure(
    tmp_path: Path, monkeypatch
):
    monkeypatch.setenv("ACTIONS_HOME", str(tmp_path / "home"))
    calls: list = []
    helper, _ = catalog(calls)
    blocker, busy_port = bind_loopback_socket("127.0.0.1", 0)
    profile, _ = _make_static_profile(helper, listen_port=busy_port)

    async def exercise():
        controller = ExposureRuntimeController(profile, helper, ttl=120.0)
        with pytest.raises(OSError, match="Cannot bind exposure listener"):
            await controller.start()
        assert controller.is_active is False
        assert controller.control_port is None
        assert load_activation(profile.profile) is None

    try:
        asyncio.run(exercise())
    finally:
        blocker.close()


def test_lease_expiry_closes_public_exposure_and_reload_cannot_extend_lease(
    tmp_path: Path, monkeypatch
):
    monkeypatch.setenv("ACTIONS_HOME", str(tmp_path / "home"))
    calls: list = []
    helper, _ = catalog(calls)
    profile, secret = _make_static_profile(helper, names=["hello"])
    now = [10_000.0]

    async def exercise():
        main_srv, main_task, main_sock, main_port = await _start_local_main_server()
        controller = ExposureRuntimeController(
            profile,
            helper,
            ttl=60.0,
            clock=lambda: now[0],
            monotonic=lambda: now[0],
        )
        try:
            activation = await controller.start()
            initial_expires = activation.expires_epoch
            assert initial_expires == 10_060.0

            # Simulate a live catalog reload (replaces helper._catalog)
            now[0] = 10_030.0
            new_helper, _ = catalog(calls)
            helper._catalog = new_helper._catalog

            # Reload MUST NOT extend the exposure lease!
            assert controller.view is not None
            assert controller.view.expires == 10_060.0
            assert controller.activation is not None
            assert controller.activation.expires_epoch == 10_060.0

            # Advance clock past lease expiry -> watcher closes public listener automatically
            now[0] = 10_065.0
            assert controller.is_active is False
            persisted = None
            for _ in range(100):
                persisted = load_activation(profile.profile)
                if persisted is not None and persisted.phase == "inactive":
                    break
                await asyncio.sleep(0.02)
            assert persisted is not None
            assert persisted.phase == "inactive"
            assert persisted.readiness.stage == "stopped"

            async with httpx2.AsyncClient(
                follow_redirects=False, timeout=5.0, trust_env=False
            ) as client:
                with pytest.raises(httpx2.HTTPError):
                    await client.post(
                        f"http://127.0.0.1:{profile.listen_port}/mcp",
                        headers={
                            "Host": HOST,
                            "Authorization": f"Bearer {secret}",
                            "Accept": "application/json, text/event-stream",
                            "Content-Type": "application/json",
                        },
                        json=_mcp_list_payload(),
                    )
                # Local main server remains completely unaffected
                res = await client.get(f"http://127.0.0.1:{main_port}/config")
                assert res.status_code == 200
        finally:
            await controller.shutdown()
            await _stop_local_main_server(main_srv, main_task, main_sock)

    asyncio.run(exercise())


def test_cloudflare_access_and_enrollment_control_endpoints(
    tmp_path: Path, monkeypatch, rsa_key
):
    monkeypatch.setenv("ACTIONS_HOME", str(tmp_path / "home"))
    calls: list = []
    helper, _ = catalog(calls)
    port = _free_loopback_port()
    pins = [
        CapabilityPin.model_validate(p)
        for p in catalog_capability_pins(helper, "one", ["hello"])
    ]
    jwks_bytes = jwks(("k1", rsa_key))
    jwks_transport = httpx2.MockTransport(
        lambda req: httpx2.Response(
            200, content=jwks_bytes, headers={"Content-Type": "application/json"}
        )
    )
    now = [20_000.0]

    profile = ProfileRecord(
        profile="cf-demo",
        connection="cf-conn",
        provider="cloudflare",
        auth_mode="cloudflare-access",
        hostname=HOST,
        endpoint=f"https://{HOST}/mcp",
        listen_host="127.0.0.1",
        listen_port=port,
        package_name="one",
        capabilities=pins,
        policy_revision="rev1",
        binding=compute_profile_binding("cf-demo", HOST, "one", "cf-conn"),
        access=AccessConfigRecord(
            issuer=ACCESS_ISSUER,
            audience=ACCESS_AUD,
            certs_url=f"{ACCESS_ISSUER}/cdn-cgi/access/certs",
            approved_email="owner@example.test",
        ),
    )
    save_profile(profile)

    def make_assertion(sub: str = "human-1", email: str = "owner@example.test") -> str:
        return token(
            rsa_key,
            kid="k1",
            iss=ACCESS_ISSUER,
            aud=ACCESS_AUD,
            sub=sub,
            email=email,
            type="app",
            identity_nonce="nonce-1",
            iat=int(now[0]) - 10,
            exp=int(now[0]) + 600,
        )

    async def exercise():
        controller = ExposureRuntimeController(
            profile,
            helper,
            ttl=300.0,
            external_connector=True,
            jwks_transport=jwks_transport,
            clock=lambda: now[0],
            monotonic=lambda: now[0],
        )
        try:
            activation = await controller.start()
            pub_url = f"http://127.0.0.1:{port}/mcp"
            pub_headers = {
                "Host": HOST,
                "Accept": "application/json, text/event-stream",
                "Content-Type": "application/json",
            }
            async with httpx2.AsyncClient(
                follow_redirects=False, timeout=5.0, trust_env=False
            ) as client:
                # Wrong email is rejected (403)
                wrong_email = await client.post(
                    pub_url,
                    headers={
                        **pub_headers,
                        "Cf-Access-Jwt-Assertion": make_assertion(
                            email="other@example.test"
                        ),
                    },
                    json=_mcp_list_payload(),
                )
                assert wrong_email.status_code == 403

                # First approved human assertion auto-enrolls during bounded window
                good = await client.post(
                    pub_url,
                    headers={
                        **pub_headers,
                        "Cf-Access-Jwt-Assertion": make_assertion(),
                    },
                    json=_mcp_call_payload("hello"),
                )
                assert good.status_code == 200
                assert "result-hello" in good.text

                # Revoke enrollment via local control channel
                revoked = await asyncio.to_thread(
                    control_request, activation, "POST", "/_control/enrollment/revoke"
                )
                assert revoked["enrollment_status"]["phase"] == "revoked"

                # Subsequent request from previously enrolled subject is denied (403)
                denied = await client.post(
                    pub_url,
                    headers={
                        **pub_headers,
                        "Cf-Access-Jwt-Assertion": make_assertion(),
                    },
                    json=_mcp_list_payload(),
                )
                assert denied.status_code == 403

                # Re-open enrollment window bounded by lease expiry via control channel
                opened = await asyncio.to_thread(
                    control_request,
                    activation,
                    "POST",
                    "/_control/enrollment/open",
                    {"seconds": 120},
                )
                assert opened["enrollment_status"]["phase"] == "enrolling"
                assert opened["enrollment_status"]["expires"] <= now[0] + 120.0

                re_enrolled = await client.post(
                    pub_url,
                    headers={
                        **pub_headers,
                        "Cf-Access-Jwt-Assertion": make_assertion(sub="human-2"),
                    },
                    json=_mcp_list_payload(),
                )
                assert re_enrolled.status_code == 200
        finally:
            await controller.shutdown()

    asyncio.run(exercise())


def test_oauth_resource_server_mode_over_real_listener(
    tmp_path: Path, monkeypatch, rsa_key
):
    monkeypatch.setenv("ACTIONS_HOME", str(tmp_path / "home"))
    calls: list = []
    helper, _ = catalog(calls)
    port = _free_loopback_port()
    pins = [
        CapabilityPin.model_validate(p)
        for p in catalog_capability_pins(helper, "one", ["hello"])
    ]
    jwks_bytes = oauth_jwks(("rsa1", rsa_key, "RS256"))
    jwks_transport = httpx2.MockTransport(
        lambda req: httpx2.Response(
            200, content=jwks_bytes, headers={"Content-Type": "application/json"}
        )
    )
    now = [30_000.0]

    profile = ProfileRecord(
        profile="oauth-demo",
        connection="oauth-conn",
        provider="static",
        auth_mode="oauth-resource-server",
        hostname=HOST,
        endpoint=OAUTH_RESOURCE,
        listen_host="127.0.0.1",
        listen_port=port,
        package_name="one",
        capabilities=pins,
        policy_revision="rev1",
        binding=compute_profile_binding("oauth-demo", HOST, "one", "oauth-conn"),
        oauth_resource=OAuthResourceServerConfig(
            issuer=OAUTH_ISSUER,
            jwks_url=f"{OAUTH_ISSUER}/.well-known/jwks.json",
            audience=OAUTH_RESOURCE,
            resource=OAUTH_RESOURCE,
            authorization_servers=[OAUTH_ISSUER],
            required_scopes=["mcp:call"],
        ),
    )
    save_profile(profile)

    async def exercise():
        controller = ExposureRuntimeController(
            profile,
            helper,
            persistent=True,
            jwks_transport=jwks_transport,
            clock=lambda: now[0],
            monotonic=lambda: now[0],
        )
        try:
            activation = await controller.start()
            assert activation.persistent is True
            assert activation.expires_at is None
            assert activation.expires_epoch is None

            base = f"http://127.0.0.1:{port}"
            async with httpx2.AsyncClient(
                follow_redirects=False, timeout=5.0, trust_env=False
            ) as client:
                # RFC 9728 PRM served with Cache-Control: no-store
                prm = await client.get(
                    f"{base}/.well-known/oauth-protected-resource/mcp",
                    headers={"Host": HOST},
                )
                assert prm.status_code == 200
                assert prm.headers["cache-control"] == "no-store"
                assert prm.json()["resource"] == OAUTH_RESOURCE
                assert prm.json()["authorization_servers"] == [OAUTH_ISSUER]

                # Unauthenticated /mcp returns 401 + WWW-Authenticate resource_metadata
                unauth = await client.post(
                    f"{base}/mcp",
                    headers={
                        "Host": HOST,
                        "Accept": "application/json, text/event-stream",
                        "Content-Type": "application/json",
                    },
                    json=_mcp_list_payload(),
                )
                assert unauth.status_code == 401
                assert "resource_metadata=" in unauth.headers["www-authenticate"]

                # Missing required scope returns 403
                low_scope = oauth_token(
                    rsa_key,
                    iss=OAUTH_ISSUER,
                    aud=OAUTH_RESOURCE,
                    scope="mcp:read",
                    iat=int(now[0]) - 10,
                    exp=int(now[0]) + 600,
                )
                assert (
                    await client.post(
                        f"{base}/mcp",
                        headers={
                            "Host": HOST,
                            "Authorization": f"Bearer {low_scope}",
                            "Accept": "application/json, text/event-stream",
                            "Content-Type": "application/json",
                        },
                        json=_mcp_list_payload(),
                    )
                ).status_code == 403

                # Valid scoped token succeeds
                valid_tok = oauth_token(
                    rsa_key,
                    iss=OAUTH_ISSUER,
                    aud=OAUTH_RESOURCE,
                    scope="mcp:read mcp:call",
                    iat=int(now[0]) - 10,
                    exp=int(now[0]) + 600,
                )
                ok = await client.post(
                    f"{base}/mcp",
                    headers={
                        "Host": HOST,
                        "Authorization": f"Bearer {valid_tok}",
                        "Accept": "application/json, text/event-stream",
                        "Content-Type": "application/json",
                    },
                    json=_mcp_call_payload("hello"),
                )
                assert ok.status_code == 200
                assert "result-hello" in ok.text
        finally:
            await controller.shutdown()

    asyncio.run(exercise())


def test_prepare_profile_for_start_creation_refusals_and_cloudflare_provisioning(
    tmp_path: Path, monkeypatch
):
    monkeypatch.setenv("ACTIONS_HOME", str(tmp_path / "home"))
    calls: list = []
    helper, _ = catalog(calls)
    action_routes = SimpleNamespace(
        action_package_id_to_action_package={
            "pkg-1": SimpleNamespace(id="pkg-1", name="one")
        },
        mcp_server_setup_helper=helper,
    )

    def make_settings(**overrides) -> Settings:
        return Settings(
            datadir=tmp_path / "data",
            artifacts_dir=tmp_path / "data" / "artifacts",
            **overrides,
        )

    async def exercise():
        # 1. Missing profile without --create-profile fails with actionable command
        with pytest.raises(RuntimeError) as exc_info:
            await prepare_profile_for_start(
                make_settings(expose_profile="missing-prof"), action_routes
            )
        assert "--create-profile" in str(exc_info.value)
        assert "--expose-profile missing-prof" in str(exc_info.value)

        # 2. Conflicting --ttl and --persistent rejected
        with pytest.raises(ValueError, match="Cannot combine persistent"):
            await prepare_profile_for_start(
                make_settings(
                    expose_profile="bad-lease",
                    expose_ttl="30m",
                    expose_persistent=True,
                ),
                action_routes,
            )

        # 3. Create static-bearer profile explicitly
        save_connection(
            ConnectionRecord(
                name="local-conn",
                provider="static",
                hostname_base="example.test",
            )
        )
        created = await prepare_profile_for_start(
            make_settings(
                expose_profile="demo-static",
                expose_create_profile=True,
                expose_connection="local-conn",
                expose_capabilities=["hello"],
            ),
            action_routes,
        )
        assert created.profile == "demo-static"
        assert created.hostname == "demo-static.example.test"
        assert created.auth_mode == "static-bearer"
        assert created.bearer_secret_ref is not None
        assert Path(created.bearer_secret_ref).exists()
        assert [c.name for c in created.capabilities] == ["hello"]
        assert 1 <= created.listen_port <= 65535

        # 4. Existing profile refuses silent rebinding of hostname, connection, or auth_mode
        with pytest.raises(RuntimeError, match="silently rebind"):
            await prepare_profile_for_start(
                make_settings(
                    expose_profile="demo-static",
                    expose_hostname="other.example.test",
                ),
                action_routes,
            )
        with pytest.raises(RuntimeError, match="silently rebind"):
            await prepare_profile_for_start(
                make_settings(
                    expose_profile="demo-static",
                    expose_connection="different-conn",
                ),
                action_routes,
            )
        with pytest.raises(RuntimeError, match="silently rebind"):
            await prepare_profile_for_start(
                make_settings(
                    expose_profile="demo-static",
                    expose_auth_mode="cloudflare-access",
                ),
                action_routes,
            )

        # 5. Cloudflare profile provisioning drops management token & persists connector token
        cf_token_file = write_private_secret("cf-mgmt-test", API_TOKEN)
        save_connection(
            ConnectionRecord(
                name="cf-prod",
                provider="cloudflare",
                account_id=ACCOUNT_ID,
                zone_id=ZONE_ID,
                zone_name="example.test",
                hostname_base="mcp.example.test",
                team_domain="https://team.cloudflareaccess.com",
                approved_email="owner@example.test",
                credential_source=CredentialSource(
                    kind="file", path=str(cf_token_file)
                ),
            )
        )
        cf_state = FakeCloudflareState()
        cf_profile = await prepare_profile_for_start(
            make_settings(
                expose_profile="cf-live",
                expose_create_profile=True,
                expose_connection="cf-prod",
                expose_capabilities=["hello"],
            ),
            action_routes,
            cf_transport=httpx2.MockTransport(cf_state.handler),
        )
        assert cf_profile.provider == "cloudflare"
        assert cf_profile.auth_mode == "cloudflare-access"
        assert cf_profile.access is not None
        assert cf_profile.access.audience
        assert cf_profile.connector_secret_ref is not None
        assert Path(cf_profile.connector_secret_ref).exists()
        # Management API token must NEVER appear in persisted ProfileRecord!
        saved_profile_text = json.dumps(cf_profile.model_dump(mode="json"))
        assert API_TOKEN not in saved_profile_text
        assert set(cf_profile.resources.keys()) == {
            "tunnel",
            "policy",
            "application",
            "ingress",
            "dns",
        }
        assert load_profile("cf-live") is not None

    asyncio.run(exercise())


def test_settings_redacted_dict_and_repr_redact_all_secrets(tmp_path: Path):
    settings = Settings(
        datadir=tmp_path / "data",
        artifacts_dir=tmp_path / "data" / "artifacts",
        database_url="postgresql://admin:super-db-secret@db.internal:5432/actions?sslmode=require",
        redis_url="redis://:super-redis-url-secret@redis.internal:6379/0",
        redis_password="super-redis-password",
        smtp_password="super-smtp-password",
    )

    redacted = settings.redacted_dict()
    assert redacted["redis_password"] == "[REDACTED]"
    assert redacted["smtp_password"] == "[REDACTED]"
    assert redacted["database_url"] == "postgresql://db.internal:5432/actions"
    assert redacted["redis_url"] == "redis://redis.internal:6379/0"

    serialized = repr(settings)
    for leaked in (
        "super-db-secret",
        "super-redis-url-secret",
        "super-redis-password",
        "super-smtp-password",
    ):
        assert leaked not in serialized
        assert leaked not in json.dumps(redacted, default=str)


def test_server_debug_log_redacts_secrets_and_propagates_profile_startup_error(
    tmp_path: Path, monkeypatch, caplog
):
    """Verify _server.py redacts all secrets in DEBUG log and propagates profile startup errors."""
    monkeypatch.setenv("ACTIONS_HOME", str(tmp_path / "home"))
    from actions.server import _app, _models, _server, _settings

    settings = Settings(
        datadir=tmp_path / "data",
        artifacts_dir=tmp_path / "data" / "artifacts",
        port=_free_loopback_port(),
        database_url=None,
        redis_password="debug-log-redis-secret",
        smtp_password="debug-log-smtp-secret",
        enable_scheduler=False,
        expose_profile="nonexistent-profile",
        expose_create_profile=False,
    )
    settings.datadir.mkdir(parents=True, exist_ok=True)
    settings.artifacts_dir.mkdir(parents=True, exist_ok=True)

    # Clear cached FastAPI app between runs
    _app.get_app.cache_clear()
    monkeypatch.setattr(_settings, "_global_settings", settings)

    start_args = SimpleNamespace(
        expose=True,
        whitelist=None,
        auto_reload=False,
        dir=[str(tmp_path)],
    )

    legacy_called = []

    async def fail_if_legacy_called(*args, **kwargs):
        legacy_called.append((args, kwargs))
        raise AssertionError("Legacy community expose must not run with expose_profile")

    monkeypatch.setattr(_server, "_start_community_expose_impl", fail_if_legacy_called)

    with caplog.at_level(logging.DEBUG, logger="actions.server._server"):
        with _models.create_db(settings.datadir / "server.db"):
            with pytest.raises(RuntimeError, match="does not exist"):
                _server.start_server(
                    cast(ArgumentsNamespaceStart, start_args),
                    api_key=None,
                    before_start=(),
                )

    assert legacy_called == []
    full_logs = "\n".join(rec.getMessage() for rec in caplog.records)
    assert "Starting server. Settings:" in full_logs
    assert "debug-log-redis-secret" not in full_logs
    assert "debug-log-smtp-secret" not in full_logs
    _app.get_app.cache_clear()


def test_activation_live_owner_refusal_and_stale_dead_pid_recovery(
    tmp_path: Path, monkeypatch
):
    monkeypatch.setenv("ACTIONS_HOME", str(tmp_path / "home"))
    calls: list = []
    helper, _ = catalog(calls)
    profile, _ = _make_static_profile(helper, names=["hello"])

    import psutil

    from actions.server._exposure_store import save_activation

    live_pid = os.getpid()
    live_created = psutil.Process(live_pid).create_time()
    save_activation(
        ActivationRecord(
            activation_id="live-act",
            profile=profile.profile,
            generation=3,
            phase="active",
            pid=live_pid,
            process_created=live_created,
            listen_host="127.0.0.1",
            listen_port=profile.listen_port,
        )
    )

    async def exercise():
        ctrl1 = ExposureRuntimeController(profile, helper, ttl=120.0)
        with pytest.raises(RuntimeError, match="already owned by running process"):
            await ctrl1.start()

        # Now replace with a stale activation (mismatched process_created -> proven dead)
        stale_secret = write_private_secret(
            f"control-{profile.profile}", "stale-secret-value-12345678901234567890"
        )
        save_activation(
            ActivationRecord(
                activation_id="stale-act",
                profile=profile.profile,
                generation=3,
                phase="active",
                pid=live_pid,
                process_created=live_created - 100.0,
                listen_host="127.0.0.1",
                listen_port=profile.listen_port,
                control_port=55555,
                control_secret_ref=str(stale_secret),
            )
        )
        ctrl2 = ExposureRuntimeController(profile, helper, ttl=120.0)
        try:
            act = await ctrl2.start()
            assert act.generation == 4
            assert act.phase == "active"
            assert (
                act.control_secret_ref != str(stale_secret)
                or Path(act.control_secret_ref).read_text(encoding="utf-8")
                != "stale-secret-value-12345678901234567890"
            )
        finally:
            await ctrl2.shutdown()

    asyncio.run(exercise())


def test_managed_connector_disposable_stop_and_public_edge_probe(
    tmp_path: Path, monkeypatch, rsa_key
):
    if os.name == "nt":
        pytest.skip("POSIX shell fake cloudflared script")
    monkeypatch.setenv("ACTIONS_HOME", str(tmp_path / "home"))
    calls: list = []
    helper, _ = catalog(calls)

    fake_cf = tmp_path / "fake-cloudflared"
    fake_cf.write_text(
        "#!/bin/sh\n"
        'if [ "$1" = "--version" ]; then\n'
        '  echo "cloudflared version 2025.4.0 (built 2025-04-01)"\n'
        "  exit 0\n"
        "fi\n"
        'echo "INF Registered tunnel connection connIndex=0" >&2\n'
        "while true; do sleep 1; done\n",
        encoding="utf-8",
    )
    fake_cf.chmod(0o700)

    port = _free_loopback_port()
    token_file = write_private_secret("connector-cf-disp", "fake-connector-token-value")
    pins = [
        CapabilityPin.model_validate(p)
        for p in catalog_capability_pins(helper, "one", ["hello"])
    ]
    profile = ProfileRecord(
        profile="cf-disp",
        connection="cf-conn",
        provider="cloudflare",
        auth_mode="cloudflare-access",
        hostname=HOST,
        endpoint=f"https://{HOST}/mcp",
        listen_host="127.0.0.1",
        listen_port=port,
        package_name="one",
        capabilities=pins,
        policy_revision="rev1",
        binding=compute_profile_binding("cf-disp", HOST, "one", "cf-conn"),
        disposable=True,
        secret_ref=str(token_file),
        access=AccessConfigRecord(
            issuer=ACCESS_ISSUER,
            audience=ACCESS_AUD,
            certs_url=f"{ACCESS_ISSUER}/cdn-cgi/access/certs",
            approved_email="owner@example.test",
        ),
    )
    save_profile(profile)

    # 1. Broken public edge (unauthenticated 200) MUST fail fast and roll back
    broken_probe = httpx2.MockTransport(
        lambda req: httpx2.Response(200, json={"unexpected": True})
    )

    def managed_edge(request: httpx2.Request) -> httpx2.Response:
        if request.method == "POST":
            return httpx2.Response(
                401,
                headers={
                    "WWW-Authenticate": 'Bearer resource_metadata="https://'
                    + HOST
                    + '/.well-known/oauth-protected-resource/mcp"'
                },
            )
        if request.url.host == HOST:
            return httpx2.Response(
                200,
                json={
                    "resource": f"https://{HOST}/mcp",
                    "authorization_servers": [ACCESS_ISSUER],
                },
            )
        return httpx2.Response(
            200,
            json={
                "issuer": ACCESS_ISSUER,
                "authorization_endpoint": ACCESS_ISSUER + "/authorize",
                "token_endpoint": ACCESS_ISSUER + "/token",
            },
        )

    healthy_probe = httpx2.MockTransport(managed_edge)

    async def exercise():
        bad_ctrl = ExposureRuntimeController(
            profile,
            helper,
            ttl=120.0,
            cloudflared_binary=fake_cf,
            verify_public_edge=True,
            probe_transport=broken_probe,
        )
        with pytest.raises(RuntimeError, match="Unauthenticated POST"):
            await bad_ctrl.start()
        failed_act = load_activation(profile.profile)
        assert failed_act is not None
        assert failed_act.readiness.stage == "failed"
        assert bad_ctrl.control_port is None

        redirect = ExposureRuntimeController(
            profile,
            helper,
            ttl=120.0,
            cloudflared_binary=fake_cf,
            verify_public_edge=True,
            probe_transport=httpx2.MockTransport(
                lambda req: httpx2.Response(
                    302, headers={"Location": ACCESS_ISSUER + "/login"}
                )
            ),
        )
        with pytest.raises(RuntimeError, match="OAuth"):
            await redirect.start()

        good_ctrl = ExposureRuntimeController(
            profile,
            helper,
            ttl=120.0,
            cloudflared_binary=fake_cf,
            verify_public_edge=True,
            probe_transport=healthy_probe,
        )
        try:
            act = await good_ctrl.start()
            assert act.connector_pid is not None
            assert act.readiness.connector_connected_at is not None
            assert act.readiness.challenge_verified_at is not None
            assert act.readiness.stage == "connectable"
            status = await asyncio.to_thread(
                control_request, act, "GET", "/_control/status"
            )
            assert status["connector_running"] is True

            # Disposable Cloudflare stop marks cleanup_pending & retires connector
            receipt = await asyncio.to_thread(
                control_request, act, "POST", "/_control/stop"
            )
            assert receipt["phase"] == "cleanup_pending"
            assert receipt["cleanup_receipt"]["connector_retired_at"] is not None
            assert (
                "destroy-remote-resources"
                in receipt["cleanup_receipt"]["pending_steps"]
            )
            assert receipt["cleanup_receipt"]["remediation"] is not None
        finally:
            await good_ctrl.shutdown()

    asyncio.run(exercise())


def test_prepare_profile_for_start_with_adopted_tunnel(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("ACTIONS_HOME", str(tmp_path / "home"))
    calls: list = []
    helper, _ = catalog(calls)
    action_routes = SimpleNamespace(
        action_package_id_to_action_package={
            "pkg-1": SimpleNamespace(id="pkg-1", name="one")
        },
        mcp_server_setup_helper=helper,
    )
    dogfood_id = "550e8400-e29b-41d4-a716-446655440099"
    cf_state = FakeCloudflareState()
    cf_state.tunnels[dogfood_id] = {
        "id": dogfood_id,
        "name": "existing-dogfood",
        "config_src": "cloudflare",
        "status": "healthy",
        "connections": [{"id": "live-1"}],
        "metadata": {},
        "deleted_at": None,
    }
    cf_state.tunnel_configs[dogfood_id] = {
        "config": {
            "ingress": [
                {"hostname": "live.example.test", "service": "http://127.0.0.1:8080"},
                {"service": "http_status:404"},
            ]
        }
    }
    cf_state.tunnel_tokens[dogfood_id] = "borrowed-connector-token"

    monkeypatch.setenv("TEST_CF_API_TOKEN", API_TOKEN)
    save_connection(
        ConnectionRecord(
            name="cf-adopted",
            provider="cloudflare",
            account_id=ACCOUNT_ID,
            zone_id=ZONE_ID,
            zone_name="example.test",
            hostname_base="mcp.example.test",
            team_domain="https://team.cloudflareaccess.com",
            approved_email="owner@example.test",
            credential_source=CredentialSource(kind="env", env_var="TEST_CF_API_TOKEN"),
            adopted_tunnel_id=dogfood_id,
            adopted_tunnel_name="existing-dogfood",
        )
    )

    settings = Settings(
        datadir=tmp_path / "data",
        artifacts_dir=tmp_path / "data" / "artifacts",
        expose_profile="adopted-mcp",
        expose_create_profile=True,
        expose_connection="cf-adopted",
        expose_capabilities=["hello"],
    )

    async def exercise():
        prof = await prepare_profile_for_start(
            settings,
            action_routes,
            cf_transport=httpx2.MockTransport(cf_state.handler),
        )
        assert prof.resources["tunnel"].owned is False
        assert prof.resources["tunnel"].remote_id == dogfood_id
        assert prof.external_connector is True
        assert prof.connector_secret_ref is None
        # Existing live route on adopted tunnel was preserved!
        ingress = cf_state.tunnel_configs[dogfood_id]["config"]["ingress"]
        assert any(r.get("hostname") == "live.example.test" for r in ingress)
        assert any(
            r.get("hostname") == "adopted-mcp.mcp.example.test"
            and r.get("path") == "^/mcp$"
            for r in ingress
        )

    asyncio.run(exercise())
