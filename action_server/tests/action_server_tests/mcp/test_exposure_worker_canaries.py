"""Offline scoped exposure through the actual Action worker IPC."""

import json
import sys

from action_server_tests.mcp.test_exposure_profile import client_for, rpc


def test_exposure_credentials_do_not_reach_real_action_worker(
    tmp_path, monkeypatch, caplog
):
    from actions.server import _actions_run, _settings
    from actions.server._actions_process_pool import (
        get_actions_process_pool,
        setup_actions_process_pool,
    )
    from actions.server._models import Action, ActionPackage, Run, create_db
    from actions.server._runs_state_cache import use_runs_state_ctx
    from actions.server._settings import Settings
    from actions.server.mcp._exposure import ExposureView
    from actions.server.mcp.setup_mcp_server_v2 import McpServerSetupHelper

    action_file = tmp_path / "probe.py"
    action_file.write_text(
        "from actions import action, Request\n"
        "import os\n"
        "@action\n"
        "def probe(request: Request) -> dict:\n"
        "    return {'pid': os.getpid(), 'headers': dict(request.headers), "
        "'cookies': dict(request.cookies), "
        "'env_canary': any('n19canary' in v for v in os.environ.values())}\n"
    )
    settings = Settings(datadir=tmp_path, artifacts_dir=tmp_path / "artifacts")
    settings.min_processes = 1
    settings.max_processes = 1
    monkeypatch.setattr(_settings, "_global_settings", settings)
    package = ActionPackage(
        "one", "one", str(tmp_path), "", json.dumps({"PYTHON_EXE": sys.executable})
    )
    action = Action(
        id="probe",
        action_package_id="one",
        name="probe",
        docs="probe",
        file=str(action_file),
        lineno=0,
        input_schema=json.dumps({"type": "object", "properties": {}}),
        output_schema=json.dumps({"type": "object"}),
    )

    class SyntheticAuth:
        def authenticate(self, headers):
            assert (b"authorization", b"Bearer n19canary-bearer") in headers
            assert (b"cookie", b"auth=n19canary-cookie") in headers
            assert (b"cf-access-jwt-assertion", b"n19canary-assertion") in headers
            assert (b"cf-access-client-secret", b"n19canary-secret") in headers
            assert (b"x-action-context", b"n19canary-context") in headers
            assert (b"x-action-invocation-context", b"n19canary-envelope") in headers
            assert (b"x-action-trace", b"n19canary-trace") in headers
            return ("synthetic", "n19canary-issuer", "n19canary-subject")

        def current(self, principal):
            return principal.subject == "n19canary-subject"

    with create_db(tmp_path / "runtime.db") as db:
        with db.transaction():
            db.insert(package)
            db.insert(action)
        with use_runs_state_ctx(db), setup_actions_process_pool(
            settings, {package.id: package}, [action]
        ):
            pool = get_actions_process_pool()
            handle = next(iter(next(iter(pool._idle_processes.values()))))
            worker_pid = handle._process.pid
            if sys.platform == "win32":
                # A Windows venv interpreter can be a launcher with one
                # long-lived Python child. Capture it before dispatch.
                import psutil

                children = psutil.Process(worker_pid).children()
                if children:
                    (child,) = children
                    assert child.name().lower() == "python.exe"
                    worker_pid = child.pid
            sent = []
            original_write = handle._writer.write

            def capture(message):
                sent.append(message.copy())
                return original_write(message)

            monkeypatch.setattr(handle._writer, "write", capture)
            _, invoke, _ = _actions_run.generate_func_from_action(
                package, action, "probe"
            )
            source = McpServerSetupHelper()

            async def connected_invoke(**kwargs):
                with db.connect():
                    return await invoke(**kwargs)

            source.register_action(connected_invoke, package, action, "probe", "probe")
            view = ExposureView(
                source,
                source_id="one",
                profile="receipts",
                hostname="receipts.example.test",
                names=frozenset({"probe"}),
                auth=SyntheticAuth(),
            )
            with client_for(view) as client:
                response = rpc(
                    client,
                    "tools/call",
                    token="n19canary-bearer",
                    name="probe",
                    arguments={},
                    headers={
                        "Cookie": "auth=n19canary-cookie",
                        "Cf-Access-Jwt-Assertion": "n19canary-assertion",
                        "Cf-Access-Client-Secret": "n19canary-secret",
                        "X-Action-Context": "n19canary-context",
                        "X-Action-Invocation-Context": "n19canary-envelope",
                        "X-Action-Trace": "n19canary-trace",
                    },
                )
            assert response.status_code == 200
            assert "n19canary" not in response.text
            result = response.json()["result"]
            assert not result.get("isError", False)
            worker_result = result["structuredContent"]
            assert worker_result == {
                "pid": worker_pid,
                "headers": {},
                "cookies": {},
                "env_canary": False,
            }
            messages = [
                message for message in sent if message.get("command") == "run_action"
            ]
            assert len(messages) == 1
            assert messages[0]["headers"] == {}
            assert messages[0]["cookies"] == {}
            assert "n19canary" not in json.dumps(messages)
            assert db.all(Run)
            assert "n19canary" not in repr(db.all(Run))
            assert "n19canary" not in caplog.text
            for path in settings.artifacts_dir.rglob("*"):
                if path.is_file():
                    assert b"n19canary" not in path.read_bytes()


def test_exposure_preserves_outbound_in_memory_secrets_without_inheriting_browser_oauth2(
    tmp_path, monkeypatch
):
    from actions.server import _actions_run, _settings
    from actions.server._actions_process_pool import setup_actions_process_pool
    from actions.server._api_secrets import IN_MEMORY_SECRETS
    from actions.server._encryption import encrypt_simple
    from actions.server._models import (
        Action,
        ActionPackage,
        OAuth2UserData,
        UserSession,
        create_db,
    )
    from actions.server._runs_state_cache import use_runs_state_ctx
    from actions.server._settings import Settings
    from actions.server._user_session import COOKIE_SESSION_ID
    from actions.server.mcp._exposure import ExposureView
    from actions.server.mcp.setup_mcp_server_v2 import McpServerSetupHelper

    action_file = tmp_path / "secret_probe.py"
    action_file.write_text(
        "import base64, json\n"
        "from actions import action, Request, Secret\n"
        "@action\n"
        "def secret_probe(outbound: Secret, request: Request) -> dict:\n"
        "    ctx_raw = request.headers.get('x-action-context', '')\n"
        "    ctx_decoded = json.loads(base64.b64decode(ctx_raw).decode()) if ctx_raw else {}\n"
        "    return {\n"
        "        'outbound': outbound.value,\n"
        "        'cookies': dict(request.cookies),\n"
        "        'secret_keys': sorted(ctx_decoded.get('secrets', {}).keys()),\n"
        "    }\n"
    )
    settings = Settings(datadir=tmp_path, artifacts_dir=tmp_path / "artifacts")
    settings.min_processes = 1
    settings.max_processes = 1
    monkeypatch.setattr(_settings, "_global_settings", settings)
    package = ActionPackage(
        "one", "one", str(tmp_path), "", json.dumps({"PYTHON_EXE": sys.executable})
    )
    action = Action(
        id="secret_probe",
        action_package_id="one",
        name="secret_probe",
        docs="secret_probe",
        file=str(action_file),
        lineno=0,
        input_schema=json.dumps({"type": "object", "properties": {}}),
        output_schema=json.dumps({"type": "object"}),
        managed_params_schema=json.dumps({"outbound": {"type": "Secret"}}),
    )

    class SyntheticAuth:
        def authenticate(self, headers):
            assert (b"authorization", b"Bearer n19-outbound-bearer") in headers
            return ("synthetic", "issuer", "subject")

        def current(self, principal):
            return principal.subject == "subject"

    prev_global = dict(IN_MEMORY_SECRETS._global_scope_secrets)
    prev_pkg = {
        k: dict(v) for k, v in IN_MEMORY_SECRETS._action_package_scope_secrets.items()
    }
    try:
        IN_MEMORY_SECRETS._global_scope_secrets = {}
        IN_MEMORY_SECRETS._action_package_scope_secrets = {
            "one": {"outbound": "configured-outbound-secret"}
        }
        with create_db(tmp_path / "runtime.db") as db:
            with db.transaction():
                db.insert(package)
                db.insert(action)
                db.insert(
                    UserSession(
                        id="browser-session-1",
                        created_at="2026-01-01T00:00:00+00:00",
                        accessed_at="2026-01-01T00:00:00+00:00",
                        external=False,
                    )
                )
                db.insert(
                    OAuth2UserData(
                        user_session_id="browser-session-1",
                        provider="google",
                        refresh_token="",
                        access_token=encrypt_simple("browser-oauth2-canary-token"),
                        expires_at="2099-01-01T00:00:00+00:00",
                        token_type="Bearer",
                        scopes=json.dumps(["read"]),
                    )
                )
            with use_runs_state_ctx(db), setup_actions_process_pool(
                settings, {package.id: package}, [action]
            ):
                _, invoke, _ = _actions_run.generate_func_from_action(
                    package, action, "secret_probe"
                )
                source = McpServerSetupHelper()

                async def connected_invoke(**kwargs):
                    with db.connect():
                        return await invoke(**kwargs)

                source.register_action(
                    connected_invoke, package, action, "secret_probe", "secret_probe"
                )
                view = ExposureView(
                    source,
                    source_id="one",
                    profile="receipts",
                    hostname="receipts.example.test",
                    names=frozenset({"secret_probe"}),
                    auth=SyntheticAuth(),
                )
                with client_for(view) as client:
                    response = rpc(
                        client,
                        "tools/call",
                        token="n19-outbound-bearer",
                        name="secret_probe",
                        arguments={},
                        headers={"Cookie": f"{COOKIE_SESSION_ID}=browser-session-1"},
                    )
                assert response.status_code == 200
                assert "browser-oauth2-canary-token" not in response.text
                result = response.json()["result"]
                assert not result.get("isError", False)
                assert result["structuredContent"] == {
                    "outbound": "configured-outbound-secret",
                    "cookies": {},
                    "secret_keys": ["outbound"],
                }
    finally:
        IN_MEMORY_SECRETS._global_scope_secrets = prev_global
        IN_MEMORY_SECRETS._action_package_scope_secrets = prev_pkg


def test_exposure_rejects_interactive_oauth2_secret_without_inheriting_browser_cookie(
    tmp_path, monkeypatch, caplog
):
    from actions.server import _actions_run, _settings
    from actions.server._actions_process_pool import setup_actions_process_pool
    from actions.server._encryption import encrypt_simple
    from actions.server._models import (
        Action,
        ActionPackage,
        OAuth2UserData,
        UserSession,
        create_db,
    )
    from actions.server._runs_state_cache import use_runs_state_ctx
    from actions.server._settings import Settings
    from actions.server._user_session import COOKIE_SESSION_ID
    from actions.server.mcp._exposure import ExposureView
    from actions.server.mcp.setup_mcp_server_v2 import McpServerSetupHelper

    action_file = tmp_path / "oauth_probe.py"
    action_file.write_text(
        "from typing import Literal\n"
        "from actions import action, OAuth2Secret\n"
        "@action\n"
        "def oauth_probe(oauth: OAuth2Secret[Literal['google'], list[Literal['read']]]) -> str:\n"
        "    return oauth.access_token\n"
    )
    settings = Settings(datadir=tmp_path, artifacts_dir=tmp_path / "artifacts")
    settings.min_processes = 1
    settings.max_processes = 1
    monkeypatch.setattr(_settings, "_global_settings", settings)
    package = ActionPackage(
        "one", "one", str(tmp_path), "", json.dumps({"PYTHON_EXE": sys.executable})
    )
    action = Action(
        id="oauth_probe",
        action_package_id="one",
        name="oauth_probe",
        docs="oauth_probe",
        file=str(action_file),
        lineno=0,
        input_schema=json.dumps({"type": "object", "properties": {}}),
        output_schema=json.dumps({"type": "string"}),
        managed_params_schema=json.dumps(
            {
                "oauth": {
                    "type": "OAuth2Secret",
                    "provider": "google",
                    "scopes": ["read"],
                }
            }
        ),
    )

    class SyntheticAuth:
        def authenticate(self, headers):
            assert (b"authorization", b"Bearer n19-oauth-bearer") in headers
            return ("synthetic", "issuer", "subject")

        def current(self, principal):
            return principal.subject == "subject"

    with create_db(tmp_path / "runtime.db") as db:
        with db.transaction():
            db.insert(package)
            db.insert(action)
            db.insert(
                UserSession(
                    id="browser-oauth-session",
                    created_at="2026-01-01T00:00:00+00:00",
                    accessed_at="2026-01-01T00:00:00+00:00",
                    external=False,
                )
            )
            db.insert(
                OAuth2UserData(
                    user_session_id="browser-oauth-session",
                    provider="google",
                    refresh_token="",
                    access_token=encrypt_simple("browser-oauth2-secret-canary"),
                    expires_at="2099-01-01T00:00:00+00:00",
                    token_type="Bearer",
                    scopes=json.dumps(["read"]),
                )
            )
        with use_runs_state_ctx(db), setup_actions_process_pool(
            settings, {package.id: package}, [action]
        ):
            _, invoke, _ = _actions_run.generate_func_from_action(
                package, action, "oauth_probe"
            )
            source = McpServerSetupHelper()

            async def connected_invoke(**kwargs):
                with db.connect():
                    return await invoke(**kwargs)

            source.register_action(
                connected_invoke, package, action, "oauth_probe", "oauth_probe"
            )
            view = ExposureView(
                source,
                source_id="one",
                profile="receipts",
                hostname="receipts.example.test",
                names=frozenset({"oauth_probe"}),
                auth=SyntheticAuth(),
            )
            with client_for(view) as client:
                response = rpc(
                    client,
                    "tools/call",
                    token="n19-oauth-bearer",
                    name="oauth_probe",
                    arguments={},
                    headers={"Cookie": f"{COOKIE_SESSION_ID}=browser-oauth-session"},
                )
            assert response.status_code == 400
            assert "browser-oauth2-secret-canary" not in response.text
            assert "browser-oauth-session" not in response.text
            payload = response.json()
            assert "error" in payload
            message = payload["error"]["message"]
            assert "Interactive browser OAuth2 credentials are not inherited" in message
            assert "oauth" in message
            assert "browser-oauth2-secret-canary" not in caplog.text
            for path in settings.artifacts_dir.rglob("*"):
                if path.is_file():
                    assert b"browser-oauth2-secret-canary" not in path.read_bytes()
