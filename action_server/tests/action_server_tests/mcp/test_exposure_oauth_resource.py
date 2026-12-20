"""Integration tests for OAuth resource-server mode, AccessEnrollment extensions,
ExposureView contract pinning/lifecycle, private_paths, and constant-time API key auth."""

from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace

import jwt
import pytest
from action_server_tests.mcp.test_alias_history import _action
from action_server_tests.mcp.test_exposure_profile import (
    catalog,
    client_for,
    profile,
    rpc,
)
from contract_tests.test_exposure_assertion import (
    jwks,
    oauth_jwks,
    oauth_token,
    token,
    verifier,
)
from cryptography.hazmat.primitives.asymmetric import ec, rsa
from starlette.applications import Starlette
from starlette.middleware.authentication import AuthenticationMiddleware
from starlette.responses import JSONResponse
from starlette.routing import Route
from starlette.testclient import TestClient

from actions.server._api_action_routes import APIKeyAuthBackend
from actions.server._exposure_assertion import OAuthBearerVerifier
from actions.server._exposure_store import CapabilityPin
from actions.server.mcp._exposure import (
    AccessEnrollment,
    ExposureView,
    OAuthResourceAuthenticator,
    StaticBearer,
    catalog_capability_pins,
)
from actions.server.mcp.setup_mcp_server_v2 import McpServerSetupHelper

HOST = "receipts.example.test"
RESOURCE = f"https://{HOST}/mcp"
ISSUER = "https://auth.example.test"
PRM_META = {
    "resource": RESOURCE,
    "authorization_servers": [ISSUER],
    "scopes_supported": ["mcp:read", "mcp:call"],
    "bearer_methods_supported": ["header"],
}


@pytest.fixture(scope="module")
def rsa_key():
    return rsa.generate_private_key(public_exponent=65537, key_size=2048)


@pytest.fixture(scope="module")
def ec_key():
    return ec.generate_private_key(ec.SECP256R1())


def _human_assertion(key, subject="sub-1", **claims):
    return token(key, type="app", identity_nonce="session-nonce", sub=subject, **claims)


def test_oauth_resource_server_mode_metadata_and_bearer_enforcement(rsa_key, ec_key):
    calls = []
    helper, _ = catalog(calls)
    now = [1000.0]
    oauth_verifier = OAuthBearerVerifier(
        issuer=ISSUER,
        audience=RESOURCE,
        resource=RESOURCE,
        required_scopes=["mcp:call"],
        fetch_jwks=lambda size, timeout: oauth_jwks(
            ("rsa1", rsa_key, "RS256"), ("ec1", ec_key, "ES256")
        ),
        clock=lambda: now[0],
        monotonic=lambda: now[0],
    )
    auth = OAuthResourceAuthenticator(
        oauth_verifier, profile="receipts", clock=lambda: now[0]
    )
    view = ExposureView(
        helper,
        source_id="one",
        profile="receipts",
        hostname=HOST,
        names=frozenset({"hello"}),
        auth=auth,
        ttl=120,
        clock=lambda: now[0],
        monotonic=lambda: now[0],
        protected_resource_metadata=PRM_META,
    )

    expected_meta_url = f"https://{HOST}/.well-known/oauth-protected-resource/mcp"
    with client_for(view) as client:
        # Both RFC 9728 well-known endpoints serve JSON with Cache-Control: no-store
        for path in (
            "/.well-known/oauth-protected-resource",
            "/.well-known/oauth-protected-resource/mcp",
        ):
            res = client.get(path)
            assert res.status_code == 200
            assert res.headers["content-type"].startswith("application/json")
            assert res.headers["cache-control"] == "no-store"
            assert res.json() == PRM_META

            # Non-GET returns 405 with Allow: GET
            post_res = client.post(path)
            assert post_res.status_code == 405
            assert post_res.headers["allow"] == "GET"

            # Query string or spoofed Host returns 404
            assert client.get(f"{path}?x=1").status_code == 404
            assert (
                client.get(path, headers={"Host": "evil.example.test"}).status_code
                == 404
            )

        # Unauthenticated /mcp returns 401 with WWW-Authenticate resource_metadata
        unauth = client.post(
            "/mcp",
            headers={"Accept": "application/json, text/event-stream"},
            json={"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}},
        )
        assert unauth.status_code == 401
        assert (
            unauth.headers["www-authenticate"]
            == f'Bearer resource_metadata="{expected_meta_url}"'
        )

        # Wrong audience and wrong issuer return 401 with WWW-Authenticate
        bad_aud = oauth_token(rsa_key, aud="https://other.example.test/mcp")
        bad_iss = oauth_token(rsa_key, iss="https://evil.example.test")
        for bad in (bad_aud, bad_iss):
            res = rpc(client, "tools/list", token=bad)
            assert res.status_code == 401
            assert expected_meta_url in res.headers["www-authenticate"]

        # Valid token with missing required scope returns 403
        low_scope = oauth_token(rsa_key, aud=RESOURCE, scope="mcp:read")
        assert rpc(client, "tools/list", token=low_scope).status_code == 403

        # Valid RS256 and ES256 tokens succeed
        good_rsa = oauth_token(rsa_key, aud=RESOURCE, scope="mcp:read mcp:call")
        res = rpc(client, "tools/call", name="hello", arguments={}, token=good_rsa)
        assert res.status_code == 200
        assert "result-hello" in res.text

        es_jwt = jwt.encode(
            {
                "iss": ISSUER,
                "aud": RESOURCE,
                "sub": "ec-subject",
                "exp": 1100,
                "iat": 900,
                "scp": ["mcp:call"],
            },
            ec_key,
            algorithm="ES256",
            headers={"kid": "ec1"},
        )
        res_ec = rpc(client, "tools/list", token=es_jwt)
        assert res_ec.status_code == 200
        assert "hello" in res_ec.text
        assert calls == [("one", "hello", {}, {})]

        # Once revoked, metadata endpoint also returns 403
        view.revoke()
        assert client.get("/.well-known/oauth-protected-resource").status_code == 403


def test_non_oauth_mode_never_serves_prm_or_www_authenticate():
    helper, _ = catalog([])
    view = profile(helper)
    with client_for(view) as client:
        for path in (
            "/.well-known/oauth-protected-resource",
            "/.well-known/oauth-protected-resource/mcp",
        ):
            assert client.get(path).status_code == 404
        unauth = rpc(client, "tools/list", token="wrong-secret")
        assert unauth.status_code == 401
        assert "www-authenticate" not in unauth.headers

        # 405 on /mcp emits Allow: POST
        method_not_allowed = client.get("/mcp")
        assert method_not_allowed.status_code == 405
        assert method_not_allowed.headers["allow"] == "POST"


def test_contract_pinned_view_survives_db_id_change_and_withholds_drift():
    calls = []

    def build_helper(package_id: str, action_id: str, description: str):
        helper = McpServerSetupHelper()

        async def invoke(**kwargs):
            calls.append((package_id, action_id))
            return f"ok-{action_id}"

        action = _action(package_id, "hello")
        action.id = action_id
        helper.register_action(
            invoke,
            SimpleNamespace(name="receipts-pkg"),
            action,
            "hello",
            description,
        )
        # Other package with same action name must never be admitted
        other = _action("other-id", "hello")
        other.id = "other-act-id"
        helper.register_action(
            invoke,
            SimpleNamespace(name="other-pkg"),
            other,
            "other_hello",
            description,
            tool_name="other_hello",
        )
        return helper

    helper = build_helper("pkg-id-1", "act-id-1", "original description")
    pins = catalog_capability_pins(helper, "receipts-pkg", {"hello"})
    assert len(pins) == 1
    parsed_pin = CapabilityPin(**pins[0])
    assert parsed_pin.name == "hello"
    assert parsed_pin.kind == "tool"
    assert parsed_pin.action_id == "act-id-1"

    with pytest.raises(ValueError):
        catalog_capability_pins(helper, "receipts-pkg", {"does-not-exist"})

    observed: list[float] = []
    now = [2000.0]
    view = ExposureView(
        helper,
        package_name="receipts-pkg",
        approved_contracts={
            (parsed_pin.kind, parsed_pin.name): parsed_pin.contract_sha256
        },
        profile="receipts",
        hostname=HOST,
        auth=StaticBearer("test-Bearer-token-isolated-412346782"),
        clock=lambda: now[0],
        monotonic=lambda: now[0],
        allow_default_https_port=True,
        extra_allowed_origins=frozenset({"https://claude.ai"}),
        on_observed=observed.append,
    )

    with client_for(view) as client:
        # Host: <host>:443 and extra allowed origin succeed when explicitly enabled
        res = rpc(
            client,
            "tools/call",
            name="hello",
            arguments={},
            headers={"Host": f"{HOST}:443", "Origin": "https://claude.ai"},
        )
        assert res.status_code == 200
        assert "ok-act-id-1" in res.text
        assert observed == [2000.0]

        # Second 200 does NOT refire on_observed
        now[0] = 2005.0
        assert rpc(client, "tools/list").status_code == 200
        assert observed == [2000.0]

        # Unconfigured origin is still rejected
        assert (
            rpc(
                client, "tools/list", headers={"Origin": "https://evil.test"}
            ).status_code
            == 404
        )

        # Simulate restart/reload with brand new DB package/action IDs but SAME contract
        rebuilt = build_helper("pkg-id-999", "act-id-999", "original description")
        helper.publish_validated_catalog(rebuilt)
        res2 = rpc(client, "tools/call", name="hello", arguments={})
        assert res2.status_code == 200
        assert "ok-act-id-999" in res2.text

        # Contract drift withholds tool automatically (fail-closed)
        drifted = build_helper("pkg-id-999", "act-id-999", "drifted description")
        helper.publish_validated_catalog(drifted)
        tools = rpc(client, "tools/list").json()["result"]["tools"]
        assert not any(t["name"] == "hello" for t in tools)
        assert not any(t["name"] == "other_hello" for t in tools)


def test_close_active_requests_cancels_inflight_public_stream():
    async def run():
        started = asyncio.Event()
        cancelled = asyncio.Event()
        helper = McpServerSetupHelper()

        async def slow_tool(**_kwargs):
            started.set()
            try:
                await asyncio.sleep(30)
            except asyncio.CancelledError:
                cancelled.set()
                raise
            return "done"

        helper.register_action(
            slow_tool,
            SimpleNamespace(name="one"),
            _action("one", "slow"),
            "slow",
            "slow tool",
        )
        view = ExposureView(
            helper,
            source_id="one",
            profile="receipts",
            hostname=HOST,
            names=frozenset({"slow"}),
            auth=StaticBearer("test-Bearer-token-isolated-412346782"),
        )
        # Start lifespan so MCP session manager is active
        startup_sent = False
        startup_done = asyncio.Event()
        shutdown_trigger = asyncio.Event()

        async def lifespan_receive():
            nonlocal startup_sent
            if not startup_sent:
                startup_sent = True
                return {"type": "lifespan.startup"}
            await shutdown_trigger.wait()
            return {"type": "lifespan.shutdown"}

        async def lifespan_send(msg):
            if msg["type"] == "lifespan.startup.complete":
                startup_done.set()

        lifespan_task = asyncio.create_task(
            view({"type": "lifespan"}, lifespan_receive, lifespan_send)
        )
        await asyncio.wait_for(startup_done.wait(), timeout=2.0)

        body = (
            '{"jsonrpc":"2.0","id":1,"method":"tools/call",'
            '"params":{"name":"slow","arguments":{},'
            '"_meta":{"io.modelcontextprotocol/protocolVersion":"2026-07-28",'
            '"io.modelcontextprotocol/clientCapabilities":{}}}}'
        ).encode("utf-8")
        body_sent = False

        async def req_receive():
            nonlocal body_sent
            if not body_sent:
                body_sent = True
                return {"type": "http.request", "body": body, "more_body": False}
            await asyncio.sleep(30)
            return {"type": "http.disconnect"}

        async def req_send(_msg):
            pass

        scope = {
            "type": "http",
            "asgi": {"version": "3.0"},
            "http_version": "1.1",
            "scheme": "http",
            "method": "POST",
            "path": "/mcp",
            "raw_path": b"/mcp",
            "query_string": b"",
            "root_path": "",
            "server": ("127.0.0.1", 80),
            "headers": [
                (b"host", HOST.encode("ascii")),
                (b"authorization", b"Bearer test-Bearer-token-isolated-412346782"),
                (b"accept", b"application/json, text/event-stream"),
                (b"content-type", b"application/json"),
                (b"mcp-protocol-version", b"2026-07-28"),
                (b"mcp-method", b"tools/call"),
                (b"mcp-name", b"slow"),
            ],
        }
        req_task = asyncio.create_task(view(scope, req_receive, req_send))
        await asyncio.wait_for(started.wait(), timeout=2.0)

        closed_count = await view.close_active_requests(timeout=2.0)
        assert closed_count == 1
        assert not view.active()
        await asyncio.wait_for(cancelled.wait(), timeout=2.0)
        with pytest.raises(asyncio.CancelledError):
            await req_task

        shutdown_trigger.set()
        await asyncio.wait_for(lifespan_task, timeout=2.0)

    asyncio.run(run())


def test_access_enrollment_seed_status_reset_and_pending_fallback(
    rsa_key, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setenv("ACTIONS_HOME", str(tmp_path / "home"))
    now = [1000.0]
    v = verifier(lambda *_: jwks(("key1", rsa_key)))
    enrollment = AccessEnrollment(
        v,
        profile="receipts",
        approved_email="person@example.test",
        clock=lambda: now[0],
        record_pending=True,
    )

    assert enrollment.status() == {
        "phase": "unconfigured",
        "approved_email": "person@example.test",
        "subject": None,
        "pending_subject": None,
        "expires": None,
    }

    # Wrong email is denied and never recorded as pending
    with pytest.raises(PermissionError):
        enrollment.authenticate(
            [
                (
                    b"cf-access-jwt-assertion",
                    _human_assertion(
                        rsa_key, "bad-sub", email="evil@example.test"
                    ).encode(),
                )
            ]
        )
    assert enrollment.status()["pending_subject"] is None

    # Verified human assertion outside open window records pending_subject but denies (403)
    human_hdr = [
        (b"cf-access-jwt-assertion", _human_assertion(rsa_key, "human-1").encode())
    ]
    with pytest.raises(PermissionError):
        enrollment.authenticate(human_hdr)
    st = enrollment.status()
    assert st["phase"] == "pending"
    assert st["pending_subject"] == "human-1"
    assert st["subject"] is None

    # Approving wrong subject fails; approving recorded pending subject binds and admits
    with pytest.raises(PermissionError):
        enrollment.approve_pending("other-subject")
    enrollment.approve_pending("human-1")
    assert enrollment.status()["phase"] == "bound"
    assert enrollment.status()["subject"] == "human-1"
    assert enrollment.authenticate(human_hdr)[2] == "human-1"

    # Reset clears binding back to revoked
    enrollment.reset()
    assert enrollment.status()["phase"] == "revoked"
    assert enrollment.status()["subject"] is None

    # Alternate claim shape (missing identity_nonce) recorded when record_pending=True,
    # denied until explicit approve_pending, then admitted
    alt_hdr = [
        (
            b"cf-access-jwt-assertion",
            token(rsa_key, type="app", sub="alt-sub").encode(),
        )
    ]
    with pytest.raises(PermissionError):
        enrollment.authenticate(alt_hdr)
    assert enrollment.status()["pending_subject"] == "alt-sub"
    enrollment.approve_pending("alt-sub")
    assert enrollment.authenticate(alt_hdr)[2] == "alt-sub"

    # seed_subject validates issuer and binds directly
    with pytest.raises(ValueError):
        enrollment.seed_subject("https://wrong.example.test", "seeded-sub")
    enrollment.seed_subject("https://team.example.test", "seeded-sub")
    assert enrollment.status()["phase"] == "bound"
    assert enrollment.status()["subject"] == "seeded-sub"
    seeded_hdr = [
        (b"cf-access-jwt-assertion", _human_assertion(rsa_key, "seeded-sub").encode())
    ]
    assert enrollment.authenticate(seeded_hdr)[2] == "seeded-sub"


@pytest.mark.parametrize(
    "env_var", ["ACTION_SERVER_EXPOSURE_TOKEN_FILE", "CLOUDFLARE_API_TOKEN_FILE"]
)
@pytest.mark.parametrize("snapshot", [False, True])
def test_private_paths_rejects_exposure_token_files_inside_package(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, env_var: str, snapshot: bool
):
    from actions.server._action_package_handler import ActionPackageHandler
    from actions.server._errors_action_server import ActionServerValidationError
    from actions.server.package._package_build import build_package

    package = tmp_path / "package"
    package.mkdir()
    (package / "package.yaml").write_text("name: Example\nspec-version: v2\n")
    secret_file = package / "cf_token.secret"
    secret_file.write_text("SYNTHETIC_CF_TOKEN_DO_NOT_LEAK\n")
    monkeypatch.setenv(env_var, str(secret_file))
    monkeypatch.setattr("actions.server._cli_impl._main_retcode", lambda *a, **k: 0)

    with pytest.raises(ActionServerValidationError) as exc_info:
        if snapshot:
            ActionPackageHandler(
                str(package), tmp_path / "data"
            ).prepare_runtime_source_snapshot()
        else:
            build_package(package, str(tmp_path), "", True)

    msg = str(exc_info.value)
    assert env_var in msg
    assert "cf_token.secret" in msg
    assert "SYNTHETIC_CF_TOKEN_DO_NOT_LEAK" not in msg


def test_private_paths_rejects_package_inside_actions_home_exposure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    from actions.server._errors_action_server import ActionServerValidationError
    from actions.server.package.private_paths import private_roots

    home = tmp_path / "home"
    exposure_pkg = home / "exposure" / "pkg"
    exposure_pkg.mkdir(parents=True)
    monkeypatch.setenv("ACTIONS_HOME", str(home))
    with pytest.raises(ActionServerValidationError, match="ACTIONS_HOME"):
        private_roots(exposure_pkg)


def test_api_key_auth_backend_constant_time_validation():
    async def endpoint(scope, receive, send):
        await JSONResponse({"ok": True})(scope, receive, send)

    protected = AuthenticationMiddleware(
        endpoint, backend=APIKeyAuthBackend(api_key="super-secret-key")
    )
    app = Starlette(routes=[Route("/check", protected)])
    client = TestClient(app)
    assert client.get("/check").status_code == 403
    assert (
        client.get("/check", headers={"Authorization": "Bearer wrong-key"}).status_code
        == 403
    )
    ok = client.get("/check", headers={"Authorization": "Bearer super-secret-key"})
    assert ok.status_code == 200
    assert ok.json() == {"ok": True}
