"""End-to-end qualification & regression suite for native secure MCP exposure (#383 A1-A12).

Exercises REAL spawned ``action-server`` Runtime subprocesses, real Action Package
worker execution, real dedicated loopback listeners, real ``mcp.ClientSession``
over Streamable HTTP, and real local loopback JWKS verification — with strict
``tmp_path`` isolation and guaranteed subprocess/socket cleanup.
"""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import signal
import socket
import sqlite3
import stat
import subprocess
import sys
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator

import httpx2
import jwt
import psutil
import pytest
import uvicorn
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi import FastAPI
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client
from mcp.types import TextContent

from actions.server._api_action_routes import _ActionRoutes
from actions.server._exposure_runtime import (
    ExposureRuntimeController,
    _ExposureUvicornServer,
    bind_loopback_socket,
    control_request,
)
from actions.server._exposure_store import (
    AccessConfigRecord,
    ActivationRecord,
    CapabilityPin,
    OAuthResourceServerConfig,
    ProfileRecord,
    compute_profile_binding,
    save_profile,
)
from actions.server._models import Action, ActionPackage
from actions.server.mcp._exposure import catalog_capability_pins

_SENSITIVE_ENV_SUBSTRINGS = (
    "AUTHORIZATION",
    "CF_ACCESS",
    "COOKIE",
    "API_KEY",
    "CLOUDFLARE",
    "TUNNEL_TOKEN",
    "ACTIONS_EXPOSE_",
)

_CATALOG_DISCOVERY_TOOLS = frozenset(
    {"catalog_search", "catalog_describe", "catalog_call"}
)

_NATIVE_FORBIDDEN_TOOL_PREFIXES = (
    "canvas",
    "work_item",
    "work-item",
    "decision",
    "task_",
    "task-",
    "foundry",
    "action_canvas",
)

_SYNTHETIC_ACTIONS_SOURCE = '''"""Synthetic no-conda Action Package for native exposure E2E qualification."""

import json
import os

from actions import action

_SENSITIVE_SUBSTRINGS = (
    "AUTHORIZATION",
    "CF_ACCESS",
    "COOKIE",
    "API_KEY",
    "CLOUDFLARE",
    "TUNNEL_TOKEN",
)


@action
def public_echo(message: str) -> str:
    """Echo message and report any sensitive environment variables present in the worker.

    Args:
        message: Text message to echo back.

    Returns:
        JSON string containing echoed text and any leaked env key names or canary values.
    """
    leaked_env_keys = sorted(
        key
        for key in os.environ
        if any(marker in key.upper() for marker in _SENSITIVE_SUBSTRINGS)
    )
    leaked_canary_values = sorted(
        key
        for key, value in os.environ.items()
        if "CANARY_" in value
    )
    return json.dumps(
        {
            "echo": message,
            "leaked_env_keys": leaked_env_keys,
            "leaked_canary_values": leaked_canary_values,
        }
    )


@action
def private_admin_secret(note: str) -> str:
    """Unselected admin action in the same package; must remain local-only.

    Args:
        note: Internal admin note.

    Returns:
        JSON string with local-only admin response.
    """
    return json.dumps({"admin_secret": f"local-only:{note}"})
'''


def _free_loopback_port() -> int:
    sock, port = bind_loopback_socket("127.0.0.1", 0)
    sock.close()
    return port


def _create_synthetic_package(tmp_path: Path, name: str = "e2e_pkg") -> Path:
    pkg_dir = tmp_path / name
    pkg_dir.mkdir(parents=True, exist_ok=True)
    (pkg_dir / "e2e_actions.py").write_text(_SYNTHETIC_ACTIONS_SOURCE, encoding="utf-8")
    return pkg_dir


def _isolated_env(tmp_path: Path) -> tuple[dict[str, str], Path]:
    """Build a strictly isolated subprocess environment rooted in ``tmp_path``."""
    actions_home = tmp_path / "actions_home"
    robots_home = tmp_path / "robots_home"
    sema4ai_home = tmp_path / "sema4ai_home"
    robocorp_home = tmp_path / "robocorp_home"
    for directory in (actions_home, robots_home, sema4ai_home, robocorp_home):
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        if os.name != "nt":
            os.chmod(directory, 0o700)

    env: dict[str, str] = {}
    for key, value in os.environ.items():
        upper = key.upper()
        if any(marker in upper for marker in _SENSITIVE_ENV_SUBSTRINGS):
            continue
        env[key] = value

    # Copy session rcc.yaml into tmp_path when available so RCC stays isolated too.
    rcc_cfg_dir = tmp_path / "rcc_config"
    rcc_cfg_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    rcc_cfg_dst = rcc_cfg_dir / "rcc.yaml"
    existing_rcc_cfg = os.environ.get("S4_ACTION_SERVER_RCC_CONFIG_LOCATION")
    if existing_rcc_cfg and Path(existing_rcc_cfg).is_file():
        shutil.copy2(existing_rcc_cfg, rcc_cfg_dst)
        env["S4_ACTION_SERVER_RCC_CONFIG_LOCATION"] = str(rcc_cfg_dst)

    env["ACTIONS_HOME"] = str(actions_home)
    env["ROBOTS_HOME"] = str(robots_home)
    env["SEMA4AI_HOME"] = str(sema4ai_home)
    env["ROBOCORP_HOME"] = str(robocorp_home)
    env["PYTHONUNBUFFERED"] = "1"
    return env, actions_home


def _run_cli(
    args: list[str],
    *,
    env: dict[str, str],
    cwd: Path | None = None,
    timeout: float = 30.0,
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-m", "actions.server", *args],
        env=env,
        cwd=str(cwd) if cwd is not None else None,
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )


def _parse_json_stdout(proc: subprocess.CompletedProcess[str]) -> dict[str, Any]:
    assert proc.stdout.strip(), (
        f"Expected JSON on stdout, got empty stdout. "
        f"returncode={proc.returncode}, stderr={proc.stderr!r}"
    )
    parsed = json.loads(proc.stdout)
    assert isinstance(parsed, dict), f"Expected JSON object, got {type(parsed)}"
    return parsed


def _collect_descendant_pids(pid: int) -> list[int]:
    try:
        parent = psutil.Process(pid)
        return [child.pid for child in parent.children(recursive=True)]
    except (psutil.NoSuchProcess, psutil.AccessDenied, OSError):
        return []


def _terminate_process_tree(
    proc: subprocess.Popen[Any],
    *,
    graceful_timeout: float = 10.0,
) -> int:
    """Gracefully stop a spawned Runtime process and reap its entire process tree."""
    tracked_pids: set[int] = {proc.pid}
    tracked_pids.update(_collect_descendant_pids(proc.pid))

    if proc.poll() is None:
        sig = signal.SIGINT if os.name != "nt" else signal.SIGTERM
        try:
            proc.send_signal(sig)
        except OSError:
            pass
        try:
            proc.wait(timeout=graceful_timeout)
        except subprocess.TimeoutExpired:
            try:
                proc.terminate()
            except OSError:
                pass
            try:
                proc.wait(timeout=5.0)
            except subprocess.TimeoutExpired:
                try:
                    proc.kill()
                except OSError:
                    pass
                proc.wait(timeout=5.0)

    # Reap any lingering descendant processes so zero orphans remain.
    tracked_pids.update(_collect_descendant_pids(proc.pid))
    live_children: list[psutil.Process] = []
    for pid in tracked_pids:
        if pid == proc.pid:
            continue
        try:
            child = psutil.Process(pid)
            if child.is_running() and child.status() != psutil.STATUS_ZOMBIE:
                live_children.append(child)
        except (psutil.NoSuchProcess, psutil.AccessDenied, OSError):
            continue

    for child in live_children:
        try:
            child.terminate()
        except (psutil.NoSuchProcess, psutil.AccessDenied, OSError):
            pass
    _, still_alive = psutil.wait_procs(live_children, timeout=3.0)
    for child in still_alive:
        try:
            child.kill()
        except (psutil.NoSuchProcess, psutil.AccessDenied, OSError):
            pass
    psutil.wait_procs(still_alive, timeout=2.0)

    # Assert zero tracked descendants remain alive.
    lingering: list[int] = []
    for pid in tracked_pids:
        try:
            p = psutil.Process(pid)
            if p.is_running() and p.status() != psutil.STATUS_ZOMBIE:
                lingering.append(pid)
        except (psutil.NoSuchProcess, psutil.AccessDenied, OSError):
            continue
    assert not lingering, f"Orphan processes remained after teardown: {lingering}"
    return proc.returncode if proc.returncode is not None else -1


@contextmanager
def _managed_runtime(
    args: list[str],
    *,
    env: dict[str, str],
    log_path: Path,
    cwd: Path | None = None,
) -> Iterator[tuple[subprocess.Popen[str], Path]]:
    """Spawn a real ``action-server`` Runtime subprocess with guaranteed cleanup."""
    log_file = log_path.open("w+", encoding="utf-8")
    proc = subprocess.Popen(
        [sys.executable, "-m", "actions.server", *args],
        env=env,
        cwd=str(cwd) if cwd is not None else None,
        stdout=log_file,
        stderr=subprocess.STDOUT,
        text=True,
    )
    try:
        yield proc, log_path
    finally:
        try:
            _terminate_process_tree(proc)
        finally:
            log_file.close()


def _read_activation_file(actions_home: Path, profile: str) -> ActivationRecord | None:
    path = actions_home / "exposure" / "activations" / f"{profile}.json"
    if not path.is_file():
        return None
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        return ActivationRecord.model_validate(raw)
    except Exception:
        return None


def _read_profile_file(actions_home: Path, profile: str) -> ProfileRecord | None:
    path = actions_home / "exposure" / "profiles" / f"{profile}.json"
    if not path.is_file():
        return None
    raw = json.loads(path.read_text(encoding="utf-8"))
    return ProfileRecord.model_validate(raw)


def _wait_for_runtime_and_exposure(
    proc: subprocess.Popen[str],
    log_path: Path,
    *,
    actions_home: Path,
    profile: str,
    local_port: int,
    public_port: int,
    hostname: str,
    timeout: float = 45.0,
    poll_interval: float = 0.05,
) -> ActivationRecord:
    """Wait until local Runtime, public listener, and persisted ActivationRecord are ready."""
    deadline = time.monotonic() + timeout
    with httpx2.Client(follow_redirects=False, timeout=1.5, trust_env=False) as client:
        while time.monotonic() < deadline:
            if proc.poll() is not None:
                logs = log_path.read_text(encoding="utf-8", errors="replace")
                raise AssertionError(
                    f"Runtime exited prematurely with code {proc.returncode}.\n"
                    f"--- Runtime logs ---\n{logs}"
                )
            local_ok = False
            public_ok = False
            try:
                resp = client.get(f"http://127.0.0.1:{local_port}/config")
                local_ok = resp.status_code == 200
            except httpx2.HTTPError:
                local_ok = False

            if local_ok:
                try:
                    pub_resp = client.post(
                        f"http://127.0.0.1:{public_port}/mcp",
                        headers={
                            "Host": hostname,
                            "Accept": "application/json, text/event-stream",
                            "Content-Type": "application/json",
                        },
                        json={
                            "jsonrpc": "2.0",
                            "id": 1,
                            "method": "tools/list",
                            "params": {},
                        },
                    )
                    public_ok = pub_resp.status_code in (200, 401, 403)
                except httpx2.HTTPError:
                    public_ok = False

            activation = _read_activation_file(actions_home, profile)
            if (
                local_ok
                and public_ok
                and activation is not None
                and activation.phase == "active"
                and activation.readiness.stage in ("connectable", "ready")
            ):
                return activation

            time.sleep(poll_interval)

    logs = log_path.read_text(encoding="utf-8", errors="replace")
    raise TimeoutError(
        f"Timed out waiting for Runtime (local:{local_port}) and exposure "
        f"(public:{public_port}) to become connectable.\n--- Runtime logs ---\n{logs}"
    )


def _assert_no_secret_in_text(text: str, secrets_list: list[str], context: str) -> None:
    for secret in secrets_list:
        assert secret not in text, f"Secret canary leaked in {context}!"


async def _mcp_list_and_call(
    url: str,
    *,
    headers: dict[str, str],
    call_name: str | None = None,
    call_args: dict[str, Any] | None = None,
) -> tuple[list[str], Any]:
    """Use the real MCP Streamable HTTP SDK client to initialize, list tools, and call a tool."""
    async with httpx2.AsyncClient(
        headers=headers, follow_redirects=False, timeout=15.0, trust_env=False
    ) as http_client:
        async with (
            streamable_http_client(
                url, http_client=http_client, terminate_on_close=False
            ) as streams,
            ClientSession(streams[0], streams[1]) as session,
        ):
            init_result = await session.initialize()
            assert init_result is not None
            tools_res = await session.list_tools()
            tool_names = [tool.name for tool in tools_res.tools]
            call_result = None
            if call_name is not None:
                call_result = await session.call_tool(call_name, call_args or {})
            return tool_names, call_result


def _extract_text_content(call_result: Any) -> str:
    assert call_result is not None
    assert call_result.content, f"Expected non-empty content, got {call_result!r}"
    first = call_result.content[0]
    assert isinstance(first, TextContent), f"Expected TextContent, got {type(first)}"
    return first.text


def _is_tool_error(call_result: Any) -> bool:
    return bool(
        getattr(call_result, "is_error", False)
        or getattr(call_result, "isError", False)
    )


def _assert_public_endpoint_closed(
    public_port: int, *, hostname: str, bearer: str
) -> None:
    with httpx2.Client(follow_redirects=False, timeout=2.0, trust_env=False) as client:
        try:
            res = client.post(
                f"http://127.0.0.1:{public_port}/mcp",
                headers={
                    "Host": hostname,
                    "Authorization": f"Bearer {bearer}",
                    "Accept": "application/json, text/event-stream",
                    "Content-Type": "application/json",
                },
                json={
                    "jsonrpc": "2.0",
                    "id": 99,
                    "method": "tools/list",
                    "params": {},
                },
            )
        except (httpx2.HTTPError, OSError):
            return
        assert res.status_code == 403, (
            f"Expected closed public listener (connection refused or 403), "
            f"got HTTP {res.status_code}"
        )


def test_e2e_real_runtime_cli_lifecycle_isolation_and_warm_restart(
    tmp_path: Path,
) -> None:
    """Full end-to-end qualification across A1, A4, A5, A7, A8, A9, and A11."""
    env, actions_home = _isolated_env(tmp_path)
    pkg_dir = _create_synthetic_package(tmp_path)
    datadir = tmp_path / "datadir"
    hostname = "demo.test.example"

    # Step 1 (Setup): Real CLI subprocess creates static connection.
    setup_proc = _run_cli(
        [
            "expose",
            "setup",
            "local-static",
            "--provider",
            "static",
            "--hostname-base",
            "test.example",
            "--no-input",
            "--json",
        ],
        env=env,
    )
    assert setup_proc.returncode == 0, (
        f"expose setup failed: rc={setup_proc.returncode}\n"
        f"stdout={setup_proc.stdout}\nstderr={setup_proc.stderr}"
    )
    setup_json = _parse_json_stdout(setup_proc)
    assert setup_json["schema_version"] == 1
    assert setup_json["ok"] is True
    assert setup_json["connection"] == "local-static"
    assert setup_json["provider"] == "static"
    assert "secret" not in json.dumps(setup_json).lower()

    # Step 2 (Missing profile refusal): Must fail closed without --create-profile.
    refuse_port = _free_loopback_port()
    refuse_proc = _run_cli(
        [
            "start",
            "--expose",
            "--expose-profile",
            "demo",
            "--dir",
            str(pkg_dir),
            "--datadir",
            str(datadir),
            "--port",
            str(refuse_port),
            "--skip-lint",
            "--no-input",
        ],
        env=env,
        timeout=30.0,
    )
    assert (
        refuse_proc.returncode != 0
    ), "Expected non-zero exit when starting with missing profile without --create-profile"
    combined_refusal = refuse_proc.stdout + "\n" + refuse_proc.stderr
    assert (
        "--create-profile" in combined_refusal
    ), f"Expected actionable --create-profile guidance in output:\n{combined_refusal}"
    # Confirm Runtime did NOT silently remain listening on local port.
    with httpx2.Client(timeout=1.0, trust_env=False) as probe_client:
        with pytest.raises(httpx2.HTTPError):
            probe_client.get(f"http://127.0.0.1:{refuse_port}/config")

    # Step 3 (Create & Start): Spawn real Runtime with dedicated public listener.
    local_port = _free_loopback_port()
    public_port = _free_loopback_port()
    log_path_1 = tmp_path / "runtime-1.log"

    canary_cookie = "CANARY_COOKIE_SECRET_987654"
    canary_assertion = "CANARY_ASSERTION_SECRET_123456"

    with _managed_runtime(
        [
            "start",
            "--expose",
            "--expose-profile",
            "demo",
            "--create-profile",
            "--connection",
            "local-static",
            "--expose-capabilities",
            "public_echo",
            "--expose-hostname",
            hostname,
            "--expose-port",
            str(public_port),
            "--ttl",
            "10m",
            "--dir",
            str(pkg_dir),
            "--datadir",
            str(datadir),
            "--port",
            str(local_port),
            "--min-processes",
            "1",
            "--max-processes",
            "2",
            "--skip-lint",
            "--no-input",
        ],
        env=env,
        log_path=log_path_1,
    ) as (proc1, _):
        activation = _wait_for_runtime_and_exposure(
            proc1,
            log_path_1,
            actions_home=actions_home,
            profile="demo",
            local_port=local_port,
            public_port=public_port,
            hostname=hostname,
        )
        assert activation.phase == "active"
        assert activation.readiness.stage == "connectable"
        assert activation.listen_port == public_port

        profile_rec = _read_profile_file(actions_home, "demo")
        assert profile_rec is not None
        assert profile_rec.bearer_secret_ref is not None
        secret_path = Path(profile_rec.bearer_secret_ref)
        assert secret_path.is_file()
        if os.name != "nt":
            assert stat.S_IMODE(secret_path.lstat().st_mode) == 0o600
        profile_secret = secret_path.read_text(encoding="utf-8").strip()
        assert len(profile_secret) >= 32

        all_canaries = [profile_secret, canary_cookie, canary_assertion]
        pub_base = f"http://127.0.0.1:{public_port}"

        # Step 4 (Negative Auth & Surface Isolation - A3/A4/A5).
        with httpx2.Client(
            follow_redirects=False, timeout=5.0, trust_env=False
        ) as client:
            mcp_req_headers = {
                "Host": hostname,
                "Accept": "application/json, text/event-stream",
                "Content-Type": "application/json",
            }
            list_body = {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/list",
                "params": {},
            }

            # Unauthenticated POST /mcp -> 401
            assert (
                client.post(
                    f"{pub_base}/mcp", headers=mcp_req_headers, json=list_body
                ).status_code
                == 401
            )

            # Wrong bearer token -> 401
            assert (
                client.post(
                    f"{pub_base}/mcp",
                    headers={
                        **mcp_req_headers,
                        "Authorization": "Bearer wrong-token-value-123456",
                    },
                    json=list_body,
                ).status_code
                == 401
            )

            # Spoofed Host header -> 404
            assert (
                client.post(
                    f"{pub_base}/mcp",
                    headers={
                        **mcp_req_headers,
                        "Host": f"127.0.0.1:{public_port}",
                        "Authorization": f"Bearer {profile_secret}",
                    },
                    json=list_body,
                ).status_code
                == 404
            )

            # Private / admin / Runtime routes on public port with VALID bearer -> ALL 404
            valid_public_get_headers = {
                "Host": hostname,
                "Authorization": f"Bearer {profile_secret}",
            }
            for forbidden_path in (
                "/config",
                "/api/runs",
                "/api/actions",
                "/api/actionPackages",
                "/openapi.json",
                "/docs",
                "/artifacts/",
                "/oauth2/login",
            ):
                resp = client.get(
                    f"{pub_base}{forbidden_path}", headers=valid_public_get_headers
                )
                assert resp.status_code == 404, (
                    f"Expected 404 for {forbidden_path} on public listener, "
                    f"got {resp.status_code}"
                )

            # GET /mcp -> 405 with Allow: POST
            get_mcp = client.get(f"{pub_base}/mcp", headers=valid_public_get_headers)
            assert get_mcp.status_code == 405
            assert get_mcp.headers.get("allow") == "POST"

        # Step 5 (Real MCP Client Discovery & Execution + Credential Canary - A5/A7).
        public_client_headers = {
            "Host": hostname,
            "Authorization": f"Bearer {profile_secret}",
            "Cookie": f"session={canary_cookie}",
            "Cf-Access-Jwt-Assertion": canary_assertion,
        }

        async def _exercise_public_mcp() -> None:
            tool_names, echo_res = await _mcp_list_and_call(
                f"{pub_base}/mcp",
                headers=public_client_headers,
                call_name="public_echo",
                call_args={"message": "hello-native-mcp"},
            )
            assert "public_echo" in tool_names
            assert "private_admin_secret" not in tool_names
            for tool_name in tool_names:
                lower = tool_name.lower()
                assert not any(
                    lower.startswith(prefix)
                    for prefix in _NATIVE_FORBIDDEN_TOOL_PREFIXES
                ), f"Unexpected native/internal tool exposed publicly: {tool_name}"
            assert set(tool_names) - _CATALOG_DISCOVERY_TOOLS == {"public_echo"}

            assert echo_res is not None
            assert not _is_tool_error(
                echo_res
            ), f"Expected successful public_echo call, got error: {echo_res}"
            raw_text = _extract_text_content(echo_res)
            _assert_no_secret_in_text(raw_text, all_canaries, "public_echo response")
            payload = json.loads(raw_text)
            assert payload["echo"] == "hello-native-mcp"
            assert payload["leaked_env_keys"] == []
            assert payload["leaked_canary_values"] == []

            # Direct guessed call to unselected action MUST be rejected.
            async with httpx2.AsyncClient(
                headers=public_client_headers,
                follow_redirects=False,
                timeout=15.0,
                trust_env=False,
            ) as http_client:
                async with (
                    streamable_http_client(
                        f"{pub_base}/mcp",
                        http_client=http_client,
                        terminate_on_close=False,
                    ) as streams,
                    ClientSession(streams[0], streams[1]) as session,
                ):
                    await session.initialize()
                    try:
                        guessed_res = await session.call_tool(
                            "private_admin_secret", {"note": "guessed"}
                        )
                    except Exception:
                        guessed_res = None
                    if guessed_res is not None:
                        assert _is_tool_error(guessed_res) is True, (
                            f"Unselected private_admin_secret unexpectedly succeeded: "
                            f"{guessed_res}"
                        )
                    # Scoped catalog_search must also exclude unselected tools.
                    search_res = await session.call_tool(
                        "catalog_search", {"query": ""}
                    )
                    assert not _is_tool_error(search_res)
                    search_payload = json.loads(_extract_text_content(search_res))
                    assert [entry["name"] for entry in search_payload["results"]] == [
                        "public_echo"
                    ]

        asyncio.run(_exercise_public_mcp())

        # Step 6 (Local Runtime Preserved + Canary Scrubbing in logs & DB).
        with httpx2.Client(
            follow_redirects=False, timeout=5.0, trust_env=False
        ) as client:
            cfg_res = client.get(f"http://127.0.0.1:{local_port}/config")
            assert cfg_res.status_code == 200

            runs_res = client.get(f"http://127.0.0.1:{local_port}/api/runs")
            assert runs_res.status_code == 200
            _assert_no_secret_in_text(
                runs_res.text, all_canaries, "GET /api/runs response"
            )
            runs = runs_res.json()
            assert isinstance(runs, list) and len(runs) >= 1
            pkgs_res = client.get(f"http://127.0.0.1:{local_port}/api/actionPackages")
            assert pkgs_res.status_code == 200
            action_id_to_name = {
                act["id"]: act["name"]
                for pkg in pkgs_res.json()
                for act in pkg.get("actions", [])
            }
            executed_names = [action_id_to_name.get(r["action_id"]) for r in runs]
            assert "public_echo" in executed_names
            assert "private_admin_secret" not in executed_names

        # Check SQLite DB rows and Runtime stdout/stderr logs for zero canary leaks.
        db_path = datadir / "server.db"
        assert db_path.is_file()
        with sqlite3.connect(str(db_path)) as conn:
            run_rows = conn.execute("SELECT * FROM run").fetchall()
            _assert_no_secret_in_text(repr(run_rows), all_canaries, "SQLite run table")

        runtime_logs_1 = log_path_1.read_text(encoding="utf-8", errors="replace")
        _assert_no_secret_in_text(
            runtime_logs_1, all_canaries, "Runtime stdout/stderr logs"
        )

        # Verify unselected private_admin_secret IS still reachable on local Runtime /mcp.
        local_tools, local_priv_res = asyncio.run(
            _mcp_list_and_call(
                f"http://127.0.0.1:{local_port}/mcp",
                headers={},
                call_name="private_admin_secret",
                call_args={"note": "local-check"},
            )
        )
        assert "public_echo" in local_tools
        assert "private_admin_secret" in local_tools
        assert not _is_tool_error(local_priv_res)
        assert json.loads(_extract_text_content(local_priv_res)) == {
            "admin_secret": "local-only:local-check"
        }

        # Step 7 (CLI status, connect, stop keeping local Runtime alive - N2.14 / A8).
        status_proc = _run_cli(
            ["expose", "status", "--profile", "demo", "--json"], env=env
        )
        assert status_proc.returncode == 0, status_proc.stderr
        _assert_no_secret_in_text(
            status_proc.stdout + status_proc.stderr,
            all_canaries,
            "expose status output",
        )
        status_json = _parse_json_stdout(status_proc)
        assert status_json["schema_version"] == 1
        assert status_json["phase"] == "active"
        assert status_json["readiness"]["stage"] == "ready"

        for client_name in ("codex", "chatgpt"):
            conn_proc = _run_cli(
                [
                    "expose",
                    "connect",
                    "--profile",
                    "demo",
                    "--client",
                    client_name,
                    "--json",
                ],
                env=env,
            )
            assert conn_proc.returncode == 0, conn_proc.stderr
            _assert_no_secret_in_text(
                conn_proc.stdout + conn_proc.stderr,
                all_canaries,
                f"expose connect --client {client_name} output",
            )
            conn_json = _parse_json_stdout(conn_proc)
            assert conn_json["schema_version"] == 1
            assert conn_json["ok"] is True
            assert conn_json["recipe"]["client"] == client_name
            assert conn_json["recipe"]["mcp_url"] == f"https://{hostname}/mcp"

        stop_proc = _run_cli(["expose", "stop", "--profile", "demo", "--json"], env=env)
        assert stop_proc.returncode == 0, stop_proc.stderr
        _assert_no_secret_in_text(
            stop_proc.stdout + stop_proc.stderr, all_canaries, "expose stop output"
        )
        stop_json = _parse_json_stdout(stop_proc)
        assert stop_json["schema_version"] == 1
        assert stop_json["ok"] is True
        assert stop_json["stopped"] is True
        cleanup_receipt = stop_json["cleanup_receipt"]
        assert cleanup_receipt["local_denied_at"]
        assert cleanup_receipt["streams_closed_at"]

        # Public port no longer accepts MCP requests...
        _assert_public_endpoint_closed(
            public_port, hostname=hostname, bearer=profile_secret
        )

        # ...while local Runtime STILL survives and serves /config == 200!
        with httpx2.Client(timeout=3.0, trust_env=False) as client:
            assert (
                client.get(f"http://127.0.0.1:{local_port}/config").status_code == 200
            )

    # Step 8 (Warm Restart - A1): Single command, NO --create-profile, NO --connection.
    local_port_2 = _free_loopback_port()
    log_path_2 = tmp_path / "runtime-2.log"

    with _managed_runtime(
        [
            "start",
            "--expose",
            "--expose-profile",
            "demo",
            "--ttl",
            "10m",
            "--dir",
            str(pkg_dir),
            "--datadir",
            str(datadir),
            "--port",
            str(local_port_2),
            "--min-processes",
            "1",
            "--max-processes",
            "2",
            "--skip-lint",
            "--no-input",
        ],
        env=env,
        log_path=log_path_2,
    ) as (proc2, _):
        activation_2 = _wait_for_runtime_and_exposure(
            proc2,
            log_path_2,
            actions_home=actions_home,
            profile="demo",
            local_port=local_port_2,
            public_port=public_port,
            hostname=hostname,
        )
        assert activation_2.listen_port == public_port
        assert activation_2.generation > activation.generation

        warm_tools, warm_res = asyncio.run(
            _mcp_list_and_call(
                f"http://127.0.0.1:{public_port}/mcp",
                headers={
                    "Host": hostname,
                    "Authorization": f"Bearer {profile_secret}",
                },
                call_name="public_echo",
                call_args={"message": "warm-restart-ok"},
            )
        )
        assert set(warm_tools) - _CATALOG_DISCOVERY_TOOLS == {"public_echo"}
        assert not _is_tool_error(warm_res)
        assert json.loads(_extract_text_content(warm_res))["echo"] == "warm-restart-ok"

    # Step 9 (Contract Update & Teardown - N1.7 / A11).
    profile_file = actions_home / "exposure" / "profiles" / "demo.json"
    assert profile_file.is_file()
    profile_snapshot_before_update = profile_file.read_text(encoding="utf-8")

    update_proc = _run_cli(
        [
            "expose",
            "update",
            "--profile",
            "demo",
            "--datadir",
            str(datadir),
            "--json",
        ],
        env=env,
    )
    assert update_proc.returncode == 0, (
        f"expose update failed: rc={update_proc.returncode}\n"
        f"stdout={update_proc.stdout}\nstderr={update_proc.stderr}"
    )
    update_json = _parse_json_stdout(update_proc)
    assert update_json["schema_version"] == 1
    assert update_json["ok"] is True
    assert update_json["applied"] is False
    assert profile_file.read_text(encoding="utf-8") == profile_snapshot_before_update

    # Teardown --plan is strictly read-only.
    plan_proc = _run_cli(
        ["expose", "teardown", "--profile", "demo", "--plan", "--json"], env=env
    )
    assert plan_proc.returncode == 0, plan_proc.stderr
    plan_json = _parse_json_stdout(plan_proc)
    assert plan_json["schema_version"] == 1
    assert plan_json["ok"] is True
    assert plan_json["plan_only"] is True
    assert profile_file.is_file()
    assert secret_path.is_file()

    # Real teardown deletes profile & secret file, retaining nonsecret destroyed receipt.
    td_proc = _run_cli(["expose", "teardown", "--profile", "demo", "--json"], env=env)
    assert td_proc.returncode == 0, td_proc.stderr
    _assert_no_secret_in_text(
        td_proc.stdout + td_proc.stderr, all_canaries, "expose teardown output"
    )
    td_json = _parse_json_stdout(td_proc)
    assert td_json["schema_version"] == 1
    assert td_json["ok"] is True
    assert td_json["phase"] == "destroyed"
    assert not profile_file.exists()
    assert not secret_path.exists()

    final_act = _read_activation_file(actions_home, "demo")
    assert final_act is not None
    assert final_act.phase == "destroyed"
    _assert_no_secret_in_text(
        final_act.model_dump_json(), all_canaries, "destroyed ActivationRecord"
    )

    # Repeated teardown is idempotent and returns destroyed cleanly.
    td_repeat_proc = _run_cli(
        ["expose", "teardown", "--profile", "demo", "--json"], env=env
    )
    assert td_repeat_proc.returncode == 0, td_repeat_proc.stderr
    td_repeat_json = _parse_json_stdout(td_repeat_proc)
    assert td_repeat_json["ok"] is True
    assert td_repeat_json["phase"] == "destroyed"
    assert td_repeat_json["already_destroyed"] is True


def test_e2e_real_runtime_lease_expiry_and_port_collision(tmp_path: Path) -> None:
    """Verify automatic finite TTL lease expiry (A8) and persisted port collision fail-fast (A9)."""
    env, actions_home = _isolated_env(tmp_path)
    pkg_dir = _create_synthetic_package(tmp_path, name="lease_pkg")
    datadir = tmp_path / "datadir"
    hostname = "lease.test.example"

    setup_proc = _run_cli(
        [
            "expose",
            "setup",
            "lease-static",
            "--provider",
            "static",
            "--hostname-base",
            "test.example",
            "--no-input",
            "--json",
        ],
        env=env,
    )
    assert setup_proc.returncode == 0, setup_proc.stderr

    # Pre-create the profile cleanly with a normal TTL so the 3s lease test has
    # a warm datadir and starts almost instantaneously.
    local_port_init = _free_loopback_port()
    public_port = _free_loopback_port()
    with _managed_runtime(
        [
            "start",
            "--expose",
            "--expose-profile",
            "shortlease",
            "--create-profile",
            "--connection",
            "lease-static",
            "--expose-capabilities",
            "public_echo",
            "--expose-hostname",
            hostname,
            "--expose-port",
            str(public_port),
            "--ttl",
            "2m",
            "--dir",
            str(pkg_dir),
            "--datadir",
            str(datadir),
            "--port",
            str(local_port_init),
            "--min-processes",
            "1",
            "--max-processes",
            "1",
            "--skip-lint",
            "--no-input",
        ],
        env=env,
        log_path=tmp_path / "lease-init.log",
    ) as (init_proc, _):
        _wait_for_runtime_and_exposure(
            init_proc,
            tmp_path / "lease-init.log",
            actions_home=actions_home,
            profile="shortlease",
            local_port=local_port_init,
            public_port=public_port,
            hostname=hostname,
        )

    profile_rec = _read_profile_file(actions_home, "shortlease")
    assert profile_rec is not None and profile_rec.bearer_secret_ref is not None
    profile_secret = (
        Path(profile_rec.bearer_secret_ref).read_text(encoding="utf-8").strip()
    )

    # Part A: Start real Runtime with --ttl 3s, prove MCP works before expiry,
    # then automatically closes/denies after expiry while local Runtime stays 200.
    local_port = _free_loopback_port()
    lease_log = tmp_path / "lease-run.log"
    with _managed_runtime(
        [
            "start",
            "--expose",
            "--expose-profile",
            "shortlease",
            "--ttl",
            "3s",
            "--dir",
            str(pkg_dir),
            "--datadir",
            str(datadir),
            "--port",
            str(local_port),
            "--min-processes",
            "1",
            "--max-processes",
            "1",
            "--skip-lint",
            "--no-input",
        ],
        env=env,
        log_path=lease_log,
    ) as (lease_proc, _):
        _wait_for_runtime_and_exposure(
            lease_proc,
            lease_log,
            actions_home=actions_home,
            profile="shortlease",
            local_port=local_port,
            public_port=public_port,
            hostname=hostname,
            poll_interval=0.05,
        )

        # Public MCP initialize + list_tools succeeds BEFORE lease expiry.
        tools_before, _ = asyncio.run(
            _mcp_list_and_call(
                f"http://127.0.0.1:{public_port}/mcp",
                headers={
                    "Host": hostname,
                    "Authorization": f"Bearer {profile_secret}",
                },
            )
        )
        assert set(tools_before) - _CATALOG_DISCOVERY_TOOLS == {"public_echo"}

        # Wait past 3s lease expiry and verify automatic closure with NO auto-reopen.
        expiry_deadline = time.monotonic() + 10.0
        closed = False
        while time.monotonic() < expiry_deadline:
            act = _read_activation_file(actions_home, "shortlease")
            if act is not None and act.phase == "inactive":
                closed = True
                break
            time.sleep(0.1)
        assert closed, (
            "Expected shortlease activation to expire automatically to inactive.\n"
            f"Logs:\n{lease_log.read_text(encoding='utf-8', errors='replace')}"
        )

        _assert_public_endpoint_closed(
            public_port, hostname=hostname, bearer=profile_secret
        )
        # Re-check after brief pause to ensure no auto-reopen occurs.
        time.sleep(0.5)
        _assert_public_endpoint_closed(
            public_port, hostname=hostname, bearer=profile_secret
        )

        # Local Runtime MUST still return 200 on /config!
        with httpx2.Client(timeout=3.0, trust_env=False) as client:
            assert (
                client.get(f"http://127.0.0.1:{local_port}/config").status_code == 200
            )

    # Part B: Persisted port collision must exit non-zero cleanly without rebinding or hanging.
    occupier = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        occupier.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        occupier.bind(("127.0.0.1", public_port))
        occupier.listen(1)

        collision_local_port = _free_loopback_port()
        collision_proc = _run_cli(
            [
                "start",
                "--expose",
                "--expose-profile",
                "shortlease",
                "--ttl",
                "1m",
                "--dir",
                str(pkg_dir),
                "--datadir",
                str(datadir),
                "--port",
                str(collision_local_port),
                "--min-processes",
                "1",
                "--max-processes",
                "1",
                "--skip-lint",
                "--no-input",
            ],
            env=env,
            timeout=30.0,
        )
        assert (
            collision_proc.returncode != 0
        ), "Expected non-zero exit on persisted listen_port collision"
        combined = (collision_proc.stdout + "\n" + collision_proc.stderr).lower()
        assert "bind" in combined or "port" in combined or str(public_port) in combined
        # Confirm profile listen_port was NOT silently rebound.
        reloaded = _read_profile_file(actions_home, "shortlease")
        assert reloaded is not None and reloaded.listen_port == public_port
    finally:
        occupier.close()


def _make_jwks_payload(entries: list[tuple[str, Any, str]]) -> bytes:
    keys: list[dict[str, Any]] = []
    for kid, private_key, alg in entries:
        jwk = json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(private_key.public_key()))
        jwk.update(kid=kid, alg=alg, use="sig")
        keys.append(jwk)
    return json.dumps({"keys": keys}).encode("utf-8")


async def _start_loopback_uvicorn(
    app: Any, *, name: str
) -> tuple[_ExposureUvicornServer, asyncio.Task[None], socket.socket, int]:
    sock, port = bind_loopback_socket("127.0.0.1", 0)
    config = uvicorn.Config(app, log_config=None, lifespan="off")
    server = _ExposureUvicornServer(config)
    task = asyncio.create_task(server.serve(sockets=[sock]), name=name)
    deadline = time.monotonic() + 5.0
    while not server.started:
        if task.done():
            exc = task.exception()
            if exc is not None:
                raise exc
            raise RuntimeError(f"{name} exited before starting")
        if time.monotonic() >= deadline:
            raise TimeoutError(f"Timed out starting {name}")
        await asyncio.sleep(0.01)
    return server, task, sock, port


async def _stop_loopback_uvicorn(
    server: _ExposureUvicornServer,
    task: asyncio.Task[None],
    sock: socket.socket,
) -> None:
    server.should_exit = True
    try:
        await asyncio.wait_for(task, timeout=5.0)
    except asyncio.TimeoutError:
        task.cancel()
        try:
            await asyncio.wait_for(task, timeout=2.0)
        except BaseException:
            pass
    finally:
        try:
            sock.close()
        except OSError:
            pass


def test_e2e_real_runtime_access_enrollment_revocation_and_oauth_discovery(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """E2E qualification for Cloudflare Access enrollment/revocation & OAuth 2.1 RS (#91 / A3 / A6 / E5)."""
    actions_home = tmp_path / "actions_home"
    actions_home.mkdir(mode=0o700, parents=True, exist_ok=True)
    if os.name != "nt":
        os.chmod(actions_home, 0o700)
    monkeypatch.setenv("ACTIONS_HOME", str(actions_home))

    rsa_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    forged_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)

    access_jwks_bytes = _make_jwks_payload([("access-k1", rsa_key, "RS256")])
    oauth_jwks_bytes = _make_jwks_payload([("oauth-k1", rsa_key, "RS256")])

    jwks_hits: list[str] = []
    jwks_app = FastAPI()

    @jwks_app.get("/cdn-cgi/access/certs")
    async def get_access_certs():
        jwks_hits.append("access")
        return json.loads(access_jwks_bytes.decode("utf-8"))

    @jwks_app.get("/.well-known/jwks.json")
    async def get_oauth_jwks():
        jwks_hits.append("oauth")
        return json.loads(oauth_jwks_bytes.decode("utf-8"))

    # Wire real Runtime _ActionRoutes + McpServerSetupHelper with public & private actions.
    received_calls: list[tuple[str, dict[str, Any]]] = []
    action_routes = _ActionRoutes(whitelist=None, endpoint_dependencies=[])
    pkg = ActionPackage(
        id="pkg-e2e-1",
        name="e2e-runtime-pkg",
        directory=str(tmp_path),
        conda_hash="",
        env_json="{}",
    )
    public_action = Action(
        id="act-public-echo",
        action_package_id=pkg.id,
        name="public_echo",
        docs="Echo text cleanly.",
        file=str(tmp_path / "e2e_actions.py"),
        lineno=1,
        input_schema=json.dumps(
            {
                "type": "object",
                "properties": {"message": {"type": "string"}},
                "required": ["message"],
            }
        ),
        output_schema=json.dumps({"type": "string"}),
    )
    private_action = Action(
        id="act-private-admin",
        action_package_id=pkg.id,
        name="private_admin_secret",
        docs="Local-only admin capability.",
        file=str(tmp_path / "e2e_actions.py"),
        lineno=20,
        input_schema=json.dumps(
            {
                "type": "object",
                "properties": {"note": {"type": "string"}},
                "required": ["note"],
            }
        ),
        output_schema=json.dumps({"type": "string"}),
    )
    action_routes.action_package_id_to_action_package[pkg.id] = pkg
    action_routes.actions = [public_action, private_action]

    async def _invoke_public_echo(
        *,
        inputs: dict[str, Any] | None = None,
        headers: dict[str, Any] | None = None,
        cookies: dict[str, Any] | None = None,
        **_extra: Any,
    ) -> str:
        message = str((inputs or {}).get("message", ""))
        received_calls.append(
            (
                "public_echo",
                {"message": message, "headers": headers, "cookies": cookies},
            )
        )
        return json.dumps(
            {"echo": message, "headers": headers or {}, "cookies": cookies or {}}
        )

    async def _invoke_private_admin(
        *,
        inputs: dict[str, Any] | None = None,
        headers: dict[str, Any] | None = None,
        cookies: dict[str, Any] | None = None,
        **_extra: Any,
    ) -> str:
        note = str((inputs or {}).get("note", ""))
        received_calls.append(
            (
                "private_admin_secret",
                {"note": note, "headers": headers, "cookies": cookies},
            )
        )
        return json.dumps({"admin_secret": note})

    helper = action_routes.mcp_server_setup_helper
    helper.register_action(
        _invoke_public_echo, pkg, public_action, "Public Echo", public_action.docs
    )
    helper.register_action(
        _invoke_private_admin,
        pkg,
        private_action,
        "Private Admin Secret",
        private_action.docs,
    )

    pins = [
        CapabilityPin.model_validate(pin)
        for pin in catalog_capability_pins(helper, pkg.name, ["public_echo"])
    ]

    access_host = "cf-e2e.test.example"
    access_issuer = "https://team.cloudflareaccess.com"
    access_aud = "cf-e2e-aud-001"
    approved_email = "operator@example.test"

    oauth_host = "oauth-e2e.test.example"
    oauth_issuer = "https://idp.test.example"
    oauth_resource = f"https://{oauth_host}/mcp"

    def _sign_access_jwt(
        signing_key: Any = rsa_key,
        *,
        kid: str = "access-k1",
        iss: str = access_issuer,
        aud: str | list[str] = access_aud,
        sub: str = "human-sub-1",
        email: str = approved_email,
        exp_offset: int = 300,
        extra_claims: dict[str, Any] | None = None,
    ) -> str:
        now = int(time.time())
        claims: dict[str, Any] = {
            "iss": iss,
            "aud": [aud] if isinstance(aud, str) else aud,
            "sub": sub,
            "email": email,
            "type": "app",
            "identity_nonce": "human-session-nonce-1",
            "iat": now - 10,
            "exp": now + exp_offset,
        }
        if extra_claims:
            claims.update(extra_claims)
        return jwt.encode(claims, signing_key, algorithm="RS256", headers={"kid": kid})

    def _sign_oauth_jwt(
        signing_key: Any = rsa_key,
        *,
        kid: str = "oauth-k1",
        iss: str = oauth_issuer,
        aud: str = oauth_resource,
        sub: str = "oauth-user-1",
        scope: str = "mcp:read mcp:call",
        exp_offset: int = 300,
    ) -> str:
        now = int(time.time())
        claims: dict[str, Any] = {
            "iss": iss,
            "aud": aud,
            "sub": sub,
            "scope": scope,
            "iat": now - 10,
            "exp": now + exp_offset,
        }
        return jwt.encode(claims, signing_key, algorithm="RS256", headers={"kid": kid})

    async def _exercise() -> None:
        jwks_srv, jwks_task, jwks_sock, jwks_port = await _start_loopback_uvicorn(
            jwks_app, name="e2e-loopback-jwks"
        )
        cf_controller: ExposureRuntimeController | None = None
        oauth_controller: ExposureRuntimeController | None = None
        try:
            # --- Subtest A: Cloudflare Access Mode ---
            cf_port = _free_loopback_port()
            cf_profile = ProfileRecord(
                profile="cf-e2e",
                connection="cf-conn",
                provider="cloudflare",
                auth_mode="cloudflare-access",
                hostname=access_host,
                endpoint=f"https://{access_host}/mcp",
                listen_host="127.0.0.1",
                listen_port=cf_port,
                package_name=pkg.name,
                capabilities=pins,
                policy_revision="rev-cf-1",
                binding=compute_profile_binding(
                    "cf-e2e", access_host, pkg.name, "cf-conn"
                ),
                access=AccessConfigRecord(
                    issuer=access_issuer,
                    audience=access_aud,
                    certs_url=f"http://127.0.0.1:{jwks_port}/cdn-cgi/access/certs",
                    approved_email=approved_email,
                ),
            )
            save_profile(cf_profile)

            cf_controller = ExposureRuntimeController(
                cf_profile,
                helper,
                ttl=300.0,
                external_connector=True,
                allow_loopback_jwks=True,
            )
            cf_activation = await cf_controller.start()
            cf_url = f"http://127.0.0.1:{cf_port}/mcp"

            # 1. Valid signed RS256 Cf-Access-Jwt-Assertion (human shape) + coexisting
            #    opaque Authorization Bearer token -> atomically enrolls (issuer, sub)
            #    and succeeds on real MCP ClientSession.initialize() + list_tools()!
            human_assertion = _sign_access_jwt(sub="human-sub-1")
            opaque_canary = "cf-opaque-canary-token"
            cf_tools, cf_call = await _mcp_list_and_call(
                cf_url,
                headers={
                    "Host": access_host,
                    "Cf-Access-Jwt-Assertion": human_assertion,
                    "Authorization": f"Bearer {opaque_canary}",
                },
                call_name="public_echo",
                call_args={"message": "access-ok"},
            )
            assert set(cf_tools) - _CATALOG_DISCOVERY_TOOLS == {"public_echo"}
            assert "private_admin_secret" not in cf_tools
            assert not _is_tool_error(cf_call)
            cf_body = json.loads(_extract_text_content(cf_call))
            assert cf_body == {"echo": "access-ok", "headers": {}, "cookies": {}}
            assert "access" in jwks_hits
            assert cf_controller.enrollment is not None
            assert cf_controller.enrollment.status()["phase"] == "bound"
            assert cf_controller.enrollment.status()["subject"] == "human-sub-1"
            assert opaque_canary not in json.dumps(received_calls)

            # 2. Negative assertions: forged, expired, wrong-aud, wrong-iss, service-token
            async with httpx2.AsyncClient(
                follow_redirects=False, timeout=5.0, trust_env=False
            ) as http_client:
                base_cf_headers = {
                    "Host": access_host,
                    "Accept": "application/json, text/event-stream",
                    "Content-Type": "application/json",
                }
                list_payload = {
                    "jsonrpc": "2.0",
                    "id": 2,
                    "method": "tools/list",
                    "params": {},
                }

                for label, bad_jwt, allowed_codes in (
                    (
                        "forged-signature",
                        _sign_access_jwt(signing_key=forged_key),
                        (401,),
                    ),
                    (
                        "expired",
                        _sign_access_jwt(exp_offset=-60),
                        (401,),
                    ),
                    (
                        "wrong-aud",
                        _sign_access_jwt(aud="wrong-aud-999"),
                        (401,),
                    ),
                    (
                        "wrong-iss",
                        _sign_access_jwt(iss="https://evil.cloudflareaccess.com"),
                        (401,),
                    ),
                    (
                        "service-token-common-name",
                        _sign_access_jwt(
                            sub="svc-sub-1",
                            extra_claims={"common_name": "svc-token.access"},
                        ),
                        (401, 403),
                    ),
                ):
                    res = await http_client.post(
                        cf_url,
                        headers={
                            **base_cf_headers,
                            "Cf-Access-Jwt-Assertion": bad_jwt,
                        },
                        json=list_payload,
                    )
                    assert (
                        res.status_code in allowed_codes
                    ), f"Case {label!r}: expected {allowed_codes}, got {res.status_code}"

                # 3. Second subject (sub-2 with SAME approved email) -> rejected 403!
                second_sub = await http_client.post(
                    cf_url,
                    headers={
                        **base_cf_headers,
                        "Cf-Access-Jwt-Assertion": _sign_access_jwt(
                            sub="human-sub-2", email=approved_email
                        ),
                    },
                    json=list_payload,
                )
                assert second_sub.status_code == 403

                # 4. POST /_control/enrollment/revoke -> immediately rejects enrolled subject (403)!
                revoked = await asyncio.to_thread(
                    control_request,
                    cf_activation,
                    "POST",
                    "/_control/enrollment/revoke",
                )
                assert revoked["enrollment_status"]["phase"] == "revoked"

                after_revoke = await http_client.post(
                    cf_url,
                    headers={
                        **base_cf_headers,
                        "Cf-Access-Jwt-Assertion": human_assertion,
                    },
                    json=list_payload,
                )
                assert after_revoke.status_code == 403

            # --- Subtest B: OAuth 2.1 Resource Server Mode (#91 / E5) ---
            oauth_port = _free_loopback_port()
            oauth_profile = ProfileRecord(
                profile="oauth-e2e",
                connection="oauth-conn",
                provider="static",
                auth_mode="oauth-resource-server",
                hostname=oauth_host,
                endpoint=oauth_resource,
                listen_host="127.0.0.1",
                listen_port=oauth_port,
                package_name=pkg.name,
                capabilities=pins,
                policy_revision="rev-oauth-1",
                binding=compute_profile_binding(
                    "oauth-e2e", oauth_host, pkg.name, "oauth-conn"
                ),
                oauth_resource=OAuthResourceServerConfig(
                    issuer=oauth_issuer,
                    jwks_url=f"http://127.0.0.1:{jwks_port}/.well-known/jwks.json",
                    audience=oauth_resource,
                    resource=oauth_resource,
                    authorization_servers=[oauth_issuer],
                    required_scopes=["mcp:call"],
                ),
            )
            save_profile(oauth_profile)

            oauth_controller = ExposureRuntimeController(
                oauth_profile,
                helper,
                persistent=True,
                allow_loopback_jwks=True,
            )
            await oauth_controller.start()
            oauth_base = f"http://127.0.0.1:{oauth_port}"
            expected_prm_url = (
                f"https://{oauth_host}/.well-known/oauth-protected-resource/mcp"
            )

            async with httpx2.AsyncClient(
                follow_redirects=False, timeout=5.0, trust_env=False
            ) as http_client:
                # 1. Unauthenticated POST /mcp -> 401 with RFC 9728 WWW-Authenticate
                unauth = await http_client.post(
                    f"{oauth_base}/mcp",
                    headers={
                        "Host": oauth_host,
                        "Accept": "application/json, text/event-stream",
                        "Content-Type": "application/json",
                    },
                    json={
                        "jsonrpc": "2.0",
                        "id": 10,
                        "method": "tools/list",
                        "params": {},
                    },
                )
                assert unauth.status_code == 401
                assert (
                    unauth.headers.get("www-authenticate")
                    == f'Bearer resource_metadata="{expected_prm_url}"'
                )

                # 2. GET /.well-known/oauth-protected-resource/mcp -> 200 RFC 9728 JSON
                prm_res = await http_client.get(
                    f"{oauth_base}/.well-known/oauth-protected-resource/mcp",
                    headers={"Host": oauth_host},
                )
                assert prm_res.status_code == 200
                assert prm_res.headers["content-type"].startswith("application/json")
                assert prm_res.headers.get("cache-control") == "no-store"
                prm_json = prm_res.json()
                assert prm_json["resource"] == oauth_resource
                assert prm_json["authorization_servers"] == [oauth_issuer]
                assert prm_json["scopes_supported"] == ["mcp:call"]

                # 3. Valid RS256 OAuth JWT with required scope & matching aud/resource ->
                #    real ClientSession.initialize() + list_tools() + call_tool() succeeds!
                valid_oauth = _sign_oauth_jwt(scope="mcp:read mcp:call")
                oauth_tools, oauth_call = await _mcp_list_and_call(
                    f"{oauth_base}/mcp",
                    headers={
                        "Host": oauth_host,
                        "Authorization": f"Bearer {valid_oauth}",
                    },
                    call_name="public_echo",
                    call_args={"message": "oauth-ok"},
                )
                assert set(oauth_tools) - _CATALOG_DISCOVERY_TOOLS == {"public_echo"}
                assert "private_admin_secret" not in oauth_tools
                assert not _is_tool_error(oauth_call)
                assert (
                    json.loads(_extract_text_content(oauth_call))["echo"] == "oauth-ok"
                )
                assert "oauth" in jwks_hits

                # 4. Valid JWT missing required scope -> 403!
                missing_scope_jwt = _sign_oauth_jwt(scope="mcp:read")
                scope_res = await http_client.post(
                    f"{oauth_base}/mcp",
                    headers={
                        "Host": oauth_host,
                        "Authorization": f"Bearer {missing_scope_jwt}",
                        "Accept": "application/json, text/event-stream",
                        "Content-Type": "application/json",
                    },
                    json={
                        "jsonrpc": "2.0",
                        "id": 11,
                        "method": "tools/list",
                        "params": {},
                    },
                )
                assert scope_res.status_code == 403

                # 5. Wrong aud -> 401; Expired -> 401!
                for label, bad_oauth in (
                    ("wrong-aud", _sign_oauth_jwt(aud="https://other.example/mcp")),
                    ("expired", _sign_oauth_jwt(exp_offset=-60)),
                ):
                    bad_res = await http_client.post(
                        f"{oauth_base}/mcp",
                        headers={
                            "Host": oauth_host,
                            "Authorization": f"Bearer {bad_oauth}",
                            "Accept": "application/json, text/event-stream",
                            "Content-Type": "application/json",
                        },
                        json={
                            "jsonrpc": "2.0",
                            "id": 12,
                            "method": "tools/list",
                            "params": {},
                        },
                    )
                    assert (
                        bad_res.status_code == 401
                    ), f"OAuth {label!r}: expected 401, got {bad_res.status_code}"
                    assert expected_prm_url in bad_res.headers.get(
                        "www-authenticate", ""
                    )
        finally:
            if oauth_controller is not None:
                await oauth_controller.shutdown()
            if cf_controller is not None:
                await cf_controller.shutdown()
            await _stop_loopback_uvicorn(jwks_srv, jwks_task, jwks_sock)

    asyncio.run(_exercise())


def test_oauth_profile_from_cli(tmp_path: Path) -> None:
    env, home = _isolated_env(tmp_path)
    package = _create_synthetic_package(tmp_path)
    host = "echo.example.test"
    resource = f"https://{host}/mcp"
    issuer = "https://id.example.test"
    config = tmp_path / "oauth.json"
    config.write_text(
        json.dumps(
            {
                "issuer": issuer,
                "jwks_url": issuer + "/keys",
                "resource": resource,
                "audience": resource,
                "authorization_servers": [issuer],
                "required_scopes": ["echo.read"],
            }
        ),
        encoding="utf-8",
    )
    setup = _run_cli(
        [
            "expose",
            "setup",
            "local",
            "--provider",
            "static",
            "--hostname-base",
            "example.test",
            "--no-input",
        ],
        env=env,
    )
    assert setup.returncode == 0
    local_port, public_port = _free_loopback_port(), _free_loopback_port()
    with _managed_runtime(
        [
            "start",
            "--expose",
            "--expose-profile",
            "echo",
            "--create-profile",
            "--connection",
            "local",
            "--expose-capabilities",
            "public_echo",
            "--expose-auth-mode",
            "oauth-resource-server",
            "--expose-oauth-config",
            str(config),
            "--port",
            str(local_port),
            "--expose-port",
            str(public_port),
            "--datadir",
            str(tmp_path / "data"),
            "--dir",
            str(package),
            "--skip-lint",
            "--no-input",
        ],
        env=env,
        log_path=tmp_path / "oauth.log",
    ) as (proc, log):
        _wait_for_runtime_and_exposure(
            proc,
            log,
            actions_home=home,
            profile="echo",
            local_port=local_port,
            public_port=public_port,
            hostname=host,
        )
        record = _read_profile_file(home, "echo")
        assert record is not None and record.oauth_resource is not None
        assert not record.all_secret_refs()
        with httpx2.Client(
            base_url=f"http://127.0.0.1:{public_port}", headers={"Host": host}
        ) as client:
            assert client.post("/mcp").status_code == 401
            metadata = client.get("/.well-known/oauth-protected-resource/mcp")
            assert metadata.status_code == 200
            assert metadata.json()["resource"] == resource
            assert metadata.json()["authorization_servers"] == [issuer]
