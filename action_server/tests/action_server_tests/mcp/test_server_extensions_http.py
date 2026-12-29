"""Wire tests with disposable Runtime workers and static loopback listeners."""

import json
import secrets
import shutil
from pathlib import Path

import httpx
import pytest
from action_server_tests.mcp.test_exposure_profile import rpc
from action_server_tests.mcp.test_server_extensions import (
    EXAMPLE,
    SEARCH,
    SETTINGS,
    _discover,
)
from mcp_types.methods import serialize_server_result

from actions.server._selftest import ActionServerProcess
from actions.server.mcp.server_extensions import MANIFEST


def _initialize(client):
    response = client.post(
        "/mcp",
        headers={"Accept": "application/json, text/event-stream"},
        json={
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {
                "protocolVersion": "2025-11-25",
                "capabilities": {},
                "clientInfo": {"name": "fixture", "version": "1"},
            },
        },
    )
    assert response.status_code == 200, response.text
    result = response.json()["result"]
    assert result["protocolVersion"] == "2025-11-25"
    # SDK 2.0.0 filters extensions from initialize. Newer wire schemas
    # preserve them alongside experimental, including on scoped listeners.
    capabilities = result["capabilities"]
    projected = serialize_server_result(
        "initialize",
        result["protocolVersion"],
        {
            **result,
            "capabilities": {"extensions": capabilities.get("experimental", {})},
        },
    )["capabilities"]
    for key in ("openai/mentions", "openai/settings"):
        assert capabilities.get("extensions", {}).get(key) == projected.get(
            "extensions", {}
        ).get(key)
    return result


@pytest.mark.integration_test
def test_package_advertises_search(
    action_server_process: ActionServerProcess, tmp_path
):
    from actions.server._common.wait_for import wait_for_condition

    package = shutil.copytree(EXAMPLE, tmp_path / "library")
    (package / MANIFEST).write_text(
        "openai/mentions:\n  searchTool: find_books\n  searchHint: books\n",
        encoding="utf-8",
    )
    action_server_process.start(
        cwd=package,
        db_file="server.db",
        actions_sync=True,
        max_processes=1,
        timeout=90,
        additional_args=["--auto-reload", "--no-input"],
    )
    with httpx.Client(
        base_url=f"http://127.0.0.1:{action_server_process.port}",
        trust_env=False,
        timeout=30,
    ) as client:
        modern = rpc(client, "server/discover").json()["result"]
        legacy = _initialize(client)
        expected = {"searchTool": "find_books", "searchHint": "books"}
        assert modern["capabilities"]["extensions"] == {"openai/mentions": expected}
        assert legacy["capabilities"]["experimental"] == {"openai/mentions": expected}

        # Publish each edit in a single filesystem event to the real watcher.
        original = client.get("/config").json()["mtime_uuid"]
        offset = len(action_server_process.get_stderr())
        draft = package / "next.tmp"
        draft.write_text("openai/mentions: {searchTool: missing}", encoding="utf-8")
        draft.replace(package / MANIFEST)
        wait_for_condition(
            lambda: "Unable to do auto-reload"
            in action_server_process.get_stderr()[offset:],
            timeout=30,
            sleep=0.1,
        )
        assert client.get("/config").json()["mtime_uuid"] == original
        assert _discover(client) == {"openai/mentions": expected}
        (package / MANIFEST).unlink()
        wait_for_condition(
            lambda: client.get("/config").json()["mtime_uuid"] != original,
            timeout=30,
            sleep=0.2,
        )
        assert _discover(client) == {}
        assert not _initialize(client)["capabilities"].get("experimental")
        assert "find_books" in rpc(client, "tools/list").text


@pytest.mark.integration_test
def test_ordinary_app_metadata_does_not_opt_in(action_server_process, tmp_path):
    package = tmp_path / "ordinary"
    package.mkdir()
    (package / "app_actions.py").write_text(
        """from actions import mcp

URI = "ui://shelf/view"

@mcp.resource(URI, mime_type="text/html;profile=mcp-app",
              meta={"openai/ui": {"availableDisplayModes": ["inline", "fullscreen"]}})
def shelf() -> str:
    return "<main>Shelf</main>"

@mcp.tool(meta={
    "ui": {"resourceUri": URI, "visibility": ["model", "app"]},
    "openai/ui": {"entrypoints": [{"type": "global"}, {"type": "thread"},
                                   {"type": "deepLink", "patterns": ["https://books.example.test/*"]}]},
    "openai/mentions": {"searchTool": "display_only"},
})
def launch() -> dict[str, str]:
    return {"title": "Shelf"}
""",
        encoding="utf-8",
    )
    action_server_process.start(
        cwd=package, db_file="server.db", actions_sync=True, max_processes=1, timeout=90
    )
    with httpx.Client(
        base_url=f"http://127.0.0.1:{action_server_process.port}",
        trust_env=False,
        timeout=20,
    ) as client:
        assert _discover(client) == {}
        assert not _initialize(client)["capabilities"].get("experimental")
        tools = rpc(client, "tools/list").json()["result"]["tools"]
        meta = next(t for t in tools if t["name"] == "launch")["_meta"]
        assert meta["openai/mentions"] == {"searchTool": "display_only"}
        assert [entry["type"] for entry in meta["openai/ui"]["entrypoints"]] == [
            "global",
            "thread",
            "deepLink",
        ]
        result = rpc(client, "tools/call", name="launch", arguments={}).json()["result"]
        assert result["structuredContent"] == {"title": "Shelf"}
        assert {key: result["_meta"][key] for key in meta} == meta
        content = rpc(client, "resources/read", uri=meta["ui"]["resourceUri"]).json()[
            "result"
        ]["contents"][0]
        assert content["text"] == "<main>Shelf</main>"
        assert content["_meta"]["openai/ui"]["availableDisplayModes"] == [
            "inline",
            "fullscreen",
        ]


def _call(client, name, arguments=None, *, denied=False, headers=None):
    response = rpc(
        client,
        "tools/call",
        name=name,
        arguments=arguments or {},
        headers=headers,
        token=client.headers["Authorization"].split()[1],
    )
    assert response.status_code == 200, response.text
    payload = response.json()
    if denied:
        assert "error" in payload or payload["result"].get("isError"), payload
        return None
    result = payload["result"]
    assert not result.get("isError"), result
    return result["structuredContent"]


@pytest.fixture
def library_listeners(tmp_path):
    from action_server_tests.test_exposure_e2e_acceptance import (
        _free_loopback_port,
        _isolated_env,
        _managed_runtime,
        _read_profile_file,
        _run_cli,
        _wait_for_runtime_and_exposure,
    )

    package = shutil.copytree(EXAMPLE, tmp_path / "library")
    env, home = _isolated_env(tmp_path)
    ada, lin = secrets.token_hex(24), secrets.token_hex(24)
    env.update(LIBRARY_ADA_KEY=ada, LIBRARY_LIN_KEY=lin)
    setup = _run_cli(
        [
            "expose",
            "setup",
            "fixture",
            "--provider",
            "static",
            "--hostname-base",
            "example.test",
            "--no-input",
            "--json",
        ],
        env=env,
    )
    assert setup.returncode == 0, setup.stderr
    hostname = "library.example.test"
    port, scoped_port = _free_loopback_port(), _free_loopback_port()
    log = tmp_path / "runtime.log"
    api_key = secrets.token_hex(24)
    datadir = tmp_path / "runtime"
    with _managed_runtime(
        [
            "start",
            "--dir",
            str(package),
            "--datadir",
            str(datadir),
            "--port",
            str(port),
            "--api-key",
            api_key,
            "--no-input",
            "--min-processes",
            "0",
            "--max-processes",
            "1",
            "--mcp-catalog-mode",
            "compact",
            "--expose",
            "--expose-profile",
            "books",
            "--create-profile",
            "--connection",
            "fixture",
            "--expose-hostname",
            hostname,
            "--expose-port",
            str(scoped_port),
            "--expose-capabilities",
            "find_books,library_settings",
            "--ttl",
            "10m",
        ],
        env=env,
        log_path=log,
    ) as (process, _):
        _wait_for_runtime_and_exposure(
            process,
            log,
            actions_home=home,
            profile="books",
            local_port=port,
            public_port=scoped_port,
            hostname=hostname,
        )
        profile = _read_profile_file(home, "books")
        assert profile and profile.bearer_secret_ref
        bearer = Path(profile.bearer_secret_ref).read_text(encoding="utf-8").strip()
        with (
            httpx.Client(
                base_url=f"http://127.0.0.1:{port}",
                trust_env=False,
                timeout=20,
                headers={"Authorization": f"Bearer {api_key}"},
            ) as local,
            httpx.Client(
                base_url=f"http://127.0.0.1:{scoped_port}",
                trust_env=False,
                timeout=20,
                headers={"Authorization": f"Bearer {bearer}", "Host": hostname},
            ) as scoped,
        ):
            yield local, scoped, datadir, ada, lin


@pytest.mark.integration_test
def test_library_on_normal_and_scoped_listeners(library_listeners):
    from actions.server._encryption import make_unencrypted_data_envelope

    local, scoped, datadir, ada, lin = library_listeners
    secret = make_unencrypted_data_envelope(
        {
            "secrets": {"library_key": ada},
            "scope": {"action-package": "library"},
        }
    )
    assert local.post("/api/secrets", json={"data": secret}).status_code == 200
    assert rpc(local, "server/discover", token="bad").status_code == 403
    assert rpc(scoped, "server/discover", token="bad").status_code in (401, 403)
    for client in (local, scoped):
        token = client.headers["Authorization"].split()[1]
        modern = rpc(client, "server/discover", token=token).json()["result"]
        legacy = _initialize(client)
        listing = rpc(client, "tools/list", token=token).json()["result"]
        tools = {tool["name"]: tool for tool in listing["tools"]}
        for fields in (
            modern["capabilities"]["extensions"],
            legacy["capabilities"]["experimental"],
        ):
            assert fields["openai/mentions"] == SEARCH
            if client is local:
                assert fields["openai/settings"] == SETTINGS
            else:
                assert fields == {"openai/mentions": SEARCH}
        assert tools["find_books"]["_meta"]["ui"] == {"visibility": ["app"]}
        assert tools["find_books"]["annotations"]["readOnlyHint"] is True
        assert not tools["library_settings"]["inputSchema"]["properties"]
        assert set(tools["library_settings"]["outputSchema"]["required"]) == {
            "schema",
            "values",
        }
        if client is local:
            assert tools["save_settings"]["annotations"]["readOnlyHint"] is False
            assert tools["save_settings"]["inputSchema"]["required"] == ["set"]
        if client is scoped:
            assert "save_settings" not in json.dumps([modern, legacy, listing])
            _call(scoped, "save_settings", {"set": {"compact": True}}, denied=True)
    assert _call(scoped, "find_books", {"query": "glass"}) == {
        "items": [
            {
                "type": "resource_link",
                "name": "Glass Gardens",
                "uri": "book://library/ada/1",
            }
        ]
    }
    defaults = _call(local, "library_settings")
    assert defaults["schema"]["properties"]["favorite"]["enum"] == [
        "Brass Birds",
        "Glass Gardens",
    ]
    assert defaults["values"] == {"favorite": "Brass Birds", "compact": False}
    assert not (datadir / "library.sqlite3").exists()
    assert (
        _call(local, "save_settings", {"set": {"compact": True}})["values"]["compact"]
        is True
    )
    changed = {"favorite": "Glass Gardens", "compact": True}
    assert _call(local, "save_settings", {"set": {"favorite": "Glass Gardens"}}) == {
        "values": changed
    }
    for invalid in (
        {},
        {"compact": 1},
        {"owner": "lin"},
        {"favorite": "x" * 41},
        {"favorite": "Tin Tides"},
    ):
        _call(local, "save_settings", {"set": invalid}, denied=True)
    other = {
        "X-Action-Context": make_unencrypted_data_envelope(
            {"secrets": {"library_key": lin}}
        )
    }
    assert _call(local, "library_settings", headers=other)["values"] == {
        "favorite": "Tin Tides",
        "compact": False,
    }
    assert _call(scoped, "library_settings", headers=other)["values"] == changed
    assert _call(local, "find_books", {"query": "Tin"}) == {"items": []}
    bad = {
        "X-Action-Context": make_unencrypted_data_envelope(
            {"secrets": {"library_key": "wrong"}}
        )
    }
    _call(local, "library_settings", headers=bad, denied=True)
    _call(local, "find_books", {"query": ""}, headers=bad, denied=True)
    _call(
        local,
        "save_settings",
        {"set": {"compact": False}},
        headers=bad,
        denied=True,
    )
    with httpx.Client(
        base_url=local.base_url,
        headers=local.headers,
        trust_env=False,
        timeout=20,
    ) as reconnect:
        assert _call(reconnect, "library_settings")["values"] == changed
