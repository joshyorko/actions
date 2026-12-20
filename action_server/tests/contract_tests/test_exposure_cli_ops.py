"""Contract tests for native MCP exposure CLI operations, recipes, and receipts."""

from __future__ import annotations

import asyncio
import builtins
import io
import json
import os
import subprocess
import sys
import time
import uuid
import webbrowser
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from urllib.parse import parse_qs

import httpx2
import psutil
import pytest

from actions.server import _exposure_store as store
from actions.server._community_expose import (
    BaseTunnelProvider,
    TunnelInfo,
    TunnelManager,
    TunnelProvider,
)
from actions.server._exposure_assertion import AccessAssertionVerifier
from actions.server._exposure_cli import (
    ExposureCliError,
    cmd_connect,
    cmd_enrollment,
    cmd_reconcile,
    cmd_setup,
    cmd_status,
    cmd_stop,
    cmd_teardown,
    cmd_update,
    emit_diagnostic,
    format_receipt,
)
from actions.server._exposure_cloudflare import (
    CloudflareApiClient,
    CloudflareControlPlane,
)
from actions.server._exposure_connector import CloudflaredInfo
from actions.server._exposure_reconcile import ExposureSession
from actions.server.mcp._exposure import AccessEnrollment

ACCOUNT_ID = "acc1234567890abcdef1234567890abcd"
ZONE_ID = "zone1234567890abcdef1234567890abc"
HOSTNAME = "receipts.yorko.io"
APPROVED_EMAIL = "owner@yorko.io"
CF_CANARY_TOKEN = "cf_canary_secret_token_998877665544"
STATIC_CANARY_SECRET = "StaticCanarySecretValue_AABBCCDDEEFF001122334455"
CONTROL_CANARY_SECRET = "ControlCanarySecretValue_11223344556677889900AA"
CONNECTOR_CANARY_TOKEN = "ConnectorCanarySecretValue_ZZYYXXWWVVUUTTSSRRQQ"
ALL_CANARIES = (
    CF_CANARY_TOKEN,
    STATIC_CANARY_SECRET,
    CONTROL_CANARY_SECRET,
    CONNECTOR_CANARY_TOKEN,
)


def _assert_no_canaries(payload: Any, *, extra_canaries: tuple[str, ...] = ()) -> None:
    """Assert zero secret canary bytes appear in JSON or human-formatted output."""
    canaries = ALL_CANARIES + extra_canaries
    texts: list[str] = []
    if isinstance(payload, dict):
        texts.append(format_receipt(payload, as_json=True))
        texts.append(format_receipt(payload, as_json=False))
        texts.append(json.dumps(payload))
    else:
        texts.append(str(payload))
    for text in texts:
        for canary in canaries:
            assert canary not in text, f"Secret canary leaked in output: {canary!r}"


def _snapshot_tree(root: Path) -> dict[str, tuple[int, bytes]]:
    if not root.exists():
        return {}
    snap: dict[str, tuple[int, bytes]] = {}
    for path in sorted(root.rglob("*")):
        rel = str(path.relative_to(root))
        if path.is_file() and not path.is_symlink():
            st = path.stat()
            snap[rel] = (st.st_mtime_ns, path.read_bytes())
        else:
            snap[rel] = (0, b"<dir>")
    return snap


def _supported_cloudflared(_path: Path | None = None) -> CloudflaredInfo:
    return CloudflaredInfo(
        path=Path("test-bin") / "cloudflared",
        version="2026.2.0",
        version_tuple=(2026, 2, 0),
        supported=True,
        arch="x64",
        remediation=None,
    )


def _missing_cloudflared(_path: Path | None = None) -> CloudflaredInfo:
    return CloudflaredInfo(
        path=None,
        version=None,
        version_tuple=None,
        supported=False,
        arch="x64",
        remediation="Install cloudflared >= 2025.4.0 or pass --install-cloudflared with URL and SHA-256.",
    )


class _DummyConnectorProvider(BaseTunnelProvider):
    def __init__(self, public_url: str) -> None:
        self._public_url = public_url

    @property
    def name(self) -> TunnelProvider:
        return TunnelProvider.CLOUDFLARE

    def is_available(self) -> bool:
        return True

    async def start(self, port: int) -> TunnelInfo:
        return TunnelInfo(
            provider=TunnelProvider.CLOUDFLARE,
            public_url=self._public_url,
            local_port=port,
            process=SimpleNamespace(poll=lambda: None),  # type: ignore[arg-type]
        )

    async def stop(self, tunnel: TunnelInfo) -> None:
        return None


def _make_tunnel_manager(public_url: str = f"https://{HOSTNAME}") -> TunnelManager:
    manager = TunnelManager(preferred_provider=TunnelProvider.CLOUDFLARE)
    manager._providers = [_DummyConnectorProvider(public_url)]
    return manager


@dataclass
class FakeCloudflareBackend:
    """In-memory Cloudflare REST API v4 server driven via httpx2.MockTransport."""

    api_token: str = CF_CANARY_TOKEN
    accounts: list[dict[str, Any]] = field(
        default_factory=lambda: [{"id": ACCOUNT_ID, "name": "Yorko Account"}]
    )
    zones: list[dict[str, Any]] = field(
        default_factory=lambda: [
            {"id": ZONE_ID, "name": "yorko.io", "account": {"id": ACCOUNT_ID}}
        ]
    )
    access_org: dict[str, Any] | None = field(
        default_factory=lambda: {"auth_domain": "yorko-team.cloudflareaccess.com"}
    )
    tunnels: dict[str, dict[str, Any]] = field(default_factory=dict)
    tunnel_configs: dict[str, dict[str, Any]] = field(default_factory=dict)
    tunnel_tokens: dict[str, str] = field(default_factory=dict)
    policies: dict[str, dict[str, Any]] = field(default_factory=dict)
    apps: dict[str, dict[str, Any]] = field(default_factory=dict)
    dns_records: dict[str, dict[str, Any]] = field(default_factory=dict)
    calls: list[tuple[str, str]] = field(default_factory=list)
    events: list[str] = field(default_factory=list)
    revoked_apps: list[str] = field(default_factory=list)
    rotated_tunnels: list[str] = field(default_factory=list)
    disconnected_tunnels: list[str] = field(default_factory=list)
    deleted_tunnels: list[str] = field(default_factory=list)
    offline: bool = False
    fail_delete_dns: bool = False

    def __post_init__(self) -> None:
        self.tunnels["unrelated-tun-id"] = {
            "id": "unrelated-tun-id",
            "name": "unrelated-tunnel",
            "config_src": "cloudflare",
            "status": "healthy",
            "connections": [{"id": "conn-unrelated"}],
            "metadata": {},
            "deleted_at": None,
        }
        self.dns_records["unrelated-dns-id"] = {
            "id": "unrelated-dns-id",
            "type": "CNAME",
            "proxied": True,
            "name": "other.yorko.io",
            "content": "unrelated-tun-id.cfargotunnel.com",
            "comment": "external",
        }

    def _ok(self, result: Any, status_code: int = 200) -> httpx2.Response:
        return httpx2.Response(
            status_code,
            json={"success": True, "errors": [], "messages": [], "result": result},
        )

    def _err(self, status_code: int, code: int, message: str) -> httpx2.Response:
        return httpx2.Response(
            status_code,
            json={
                "success": False,
                "errors": [{"code": code, "message": message}],
                "messages": [],
                "result": None,
            },
        )

    def handler(self, request: httpx2.Request) -> httpx2.Response:
        if self.offline:
            raise httpx2.ConnectError("simulated offline Cloudflare API")
        auth = request.headers.get("authorization", "")
        if auth != f"Bearer {self.api_token}":
            return self._err(401, 10000, f"Invalid token {auth}")

        path = request.url.path.removeprefix("/client/v4")
        method = request.method.upper()
        query = {
            k: v[0] for k, v in parse_qs(request.url.query.decode("ascii")).items()
        }
        body: dict[str, Any] = (
            json.loads(request.content.decode("utf-8")) if request.content else {}
        )
        self.calls.append((method, path))
        self.events.append(f"cf:{method}:{path}")

        if method == "GET" and path == "/user/tokens/verify":
            return self._ok({"id": "tok-1", "status": "active"})
        if method == "GET" and path == "/user/tokens/permission_groups":
            return self._ok([{"id": "pg-1", "name": "Cloudflare Tunnel Write"}])
        if method == "GET" and path == "/accounts":
            return self._ok(self.accounts)
        if method == "GET" and path.startswith("/accounts/") and path.count("/") == 2:
            aid = path.split("/")[2]
            for a in self.accounts:
                if a["id"] == aid:
                    return self._ok(a)
            return self._err(404, 7003, "Account not found")
        if method == "GET" and path == "/zones":
            name_filter = query.get("name")
            matched = [
                z for z in self.zones if not name_filter or z["name"] == name_filter
            ]
            return self._ok(matched)
        if method == "GET" and path.startswith("/zones/") and path.count("/") == 2:
            zid = path.split("/")[2]
            for z in self.zones:
                if z["id"] == zid:
                    return self._ok(z)
            return self._err(404, 7003, "Zone not found")
        if method == "GET" and path == f"/accounts/{ACCOUNT_ID}/access/organizations":
            if self.access_org is None:
                return self._err(404, 11001, "Org not configured")
            return self._ok(self.access_org)

        # Tunnels
        tunnel_base = f"/accounts/{ACCOUNT_ID}/cfd_tunnel"
        if path == tunnel_base and method == "GET":
            name_filter = query.get("name")
            is_deleted = query.get("is_deleted")
            items = [
                t
                for t in self.tunnels.values()
                if not (is_deleted == "false" and t.get("deleted_at"))
                and (not name_filter or t.get("name") == name_filter)
            ]
            return self._ok(items)
        if path == tunnel_base and method == "POST":
            tid = str(uuid.uuid4())
            obj = {
                "id": tid,
                "name": body["name"],
                "config_src": body.get("config_src", "cloudflare"),
                "status": "healthy",
                "connections": [{"id": f"conn-{tid[:8]}"}],
                "metadata": body.get("metadata", {}),
                "token": CONNECTOR_CANARY_TOKEN,
                "deleted_at": None,
            }
            self.tunnels[tid] = obj
            self.tunnel_configs[tid] = {"config": {"ingress": []}}
            self.tunnel_tokens[tid] = CONNECTOR_CANARY_TOKEN
            return self._ok(obj)
        if path.startswith(tunnel_base + "/"):
            parts = path[len(tunnel_base) + 1 :].split("/")
            tid = parts[0]
            if len(parts) == 1:
                t = self.tunnels.get(tid)
                if method == "GET":
                    if not t or t.get("deleted_at"):
                        return self._err(404, 1003, "Tunnel not found")
                    return self._ok(t)
                if method == "PATCH":
                    if not t:
                        return self._err(404, 1003, "Tunnel not found")
                    self.rotated_tunnels.append(tid)
                    return self._ok(t)
                if method == "DELETE":
                    if not t:
                        return self._err(404, 1003, "Tunnel not found")
                    t["deleted_at"] = "2026-12-19T00:00:00Z"
                    self.deleted_tunnels.append(tid)
                    return self._ok({"id": tid})
            elif len(parts) == 2 and parts[1] == "configurations":
                if method == "GET":
                    if tid not in self.tunnel_configs:
                        return self._err(404, 1003, "Config not found")
                    return self._ok(self.tunnel_configs[tid])
                if method == "PUT":
                    self.tunnel_configs[tid] = {"config": body["config"]}
                    return self._ok(self.tunnel_configs[tid])
            elif len(parts) == 2 and parts[1] == "connections" and method == "DELETE":
                t = self.tunnels.get(tid)
                if t:
                    t["connections"] = []
                self.disconnected_tunnels.append(tid)
                return self._ok({})
            elif len(parts) == 2 and parts[1] == "token" and method == "GET":
                tok = self.tunnel_tokens.get(tid)
                if not tok:
                    return self._err(404, 1003, "Token not found")
                return self._ok(tok)

        # Policies
        pol_base = f"/accounts/{ACCOUNT_ID}/access/policies"
        if path == pol_base and method == "GET":
            return self._ok(list(self.policies.values()))
        if path == pol_base and method == "POST":
            pid = f"pol-{uuid.uuid4().hex[:12]}"
            obj = {"id": pid, **body}
            self.policies[pid] = obj
            return self._ok(obj)
        if path.startswith(pol_base + "/"):
            pid = path[len(pol_base) + 1 :]
            if method == "GET":
                found_pol = self.policies.get(pid)
                return (
                    self._ok(found_pol)
                    if found_pol
                    else self._err(404, 11000, "Not found")
                )
            if method == "DELETE":
                self.policies.pop(pid, None)
                return self._ok({"id": pid})

        # Applications
        app_base = f"/accounts/{ACCOUNT_ID}/access/apps"
        if path == app_base and method == "GET":
            return self._ok(list(self.apps.values()))
        if path == app_base and method == "POST":
            aid = f"app-{uuid.uuid4().hex[:12]}"
            obj = {"id": aid, "aud": f"aud-{aid}", **body}
            self.apps[aid] = obj
            return self._ok(obj)
        if path.startswith(app_base + "/"):
            parts = path[len(app_base) + 1 :].split("/")
            aid = parts[0]
            if len(parts) == 1:
                if method == "GET":
                    found_app = self.apps.get(aid)
                    return (
                        self._ok(found_app)
                        if found_app
                        else self._err(404, 11000, "Not found")
                    )
                if method == "DELETE":
                    self.apps.pop(aid, None)
                    return self._ok({"id": aid})
            elif len(parts) == 2 and parts[1] == "revoke_tokens" and method == "POST":
                self.revoked_apps.append(aid)
                return self._ok({"revoked": True})

        # DNS records
        dns_base = f"/zones/{ZONE_ID}/dns_records"
        if path == dns_base and method == "GET":
            name_filter = query.get("name")
            items = [
                r
                for r in self.dns_records.values()
                if not name_filter or r.get("name") == name_filter
            ]
            return self._ok(items)
        if path == dns_base and method == "POST":
            rid = f"dns-{uuid.uuid4().hex[:12]}"
            obj = {"id": rid, **body}
            self.dns_records[rid] = obj
            return self._ok(obj)
        if path.startswith(dns_base + "/"):
            rid = path[len(dns_base) + 1 :]
            if method == "GET":
                found_dns = self.dns_records.get(rid)
                return (
                    self._ok(found_dns)
                    if found_dns
                    else self._err(404, 81044, "Not found")
                )
            if method == "DELETE":
                if self.fail_delete_dns:
                    return self._err(503, 9999, "Temporary DNS API outage")
                self.dns_records.pop(rid, None)
                return self._ok({"id": rid})

        return self._err(404, 9999, f"Unhandled {method} {path}")

    def client_factory(self):
        transport = httpx2.MockTransport(self.handler)

        def _factory(token: str) -> CloudflareApiClient:
            return CloudflareApiClient(token, transport=transport)

        return _factory


@pytest.fixture
def actions_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    home = tmp_path / "actions-home"
    monkeypatch.setenv("ACTIONS_HOME", str(home))
    monkeypatch.delenv("CLOUDFLARE_API_TOKEN", raising=False)
    return home


def _pin(name: str, digest_char: str, kind: str = "tool") -> store.CapabilityPin:
    return store.CapabilityPin(
        name=name,
        kind=kind,  # type: ignore[arg-type]
        contract_sha256=digest_char * 64,
    )


def _create_profile(
    profile: str = "receipts",
    *,
    connection: str = "cf-main",
    provider: str = "cloudflare",
    auth_mode: str = "cloudflare-access",
    hostname: str = HOSTNAME,
    disposable: bool = False,
    secret_ref: str | None = None,
    allowed_callbacks: list[str] | None = None,
    capabilities: list[store.CapabilityPin] | None = None,
) -> store.ProfileRecord:
    binding = store.compute_profile_binding(
        profile=profile,
        hostname=hostname,
        package_name="receipts-pkg",
        connection=connection,
    )
    access_cfg = (
        store.AccessConfigRecord(
            issuer="https://yorko-team.cloudflareaccess.com",
            audience="aud-receipts-1234",
            certs_url="https://yorko-team.cloudflareaccess.com/cdn-cgi/access/certs",
            approved_email=APPROVED_EMAIL,
        )
        if auth_mode == "cloudflare-access"
        else None
    )
    oauth_res = (
        store.OAuthResourceServerConfig(
            issuer="https://auth.example.com",
            jwks_url="https://auth.example.com/.well-known/jwks.json",
            audience="https://receipts.yorko.io/mcp",
            resource="https://receipts.yorko.io/mcp",
            authorization_servers=["https://auth.example.com"],
            required_scopes=["mcp:tools"],
        )
        if auth_mode == "oauth-resource-server"
        else None
    )
    oauth_disc = (
        store.OAuthDiscoveryRecord(
            resource=f"https://{hostname}/mcp",
            authorization_server=(
                "https://yorko-team.cloudflareaccess.com"
                if auth_mode == "cloudflare-access"
                else "https://auth.example.com"
            ),
            allowed_callbacks=(
                allowed_callbacks
                if allowed_callbacks is not None
                else ["http://127.0.0.1:9191/callback"]
            ),
        )
        if auth_mode in ("cloudflare-access", "oauth-resource-server")
        else None
    )
    record = store.ProfileRecord(
        profile=profile,
        connection=connection,
        provider=provider,  # type: ignore[arg-type]
        auth_mode=auth_mode,  # type: ignore[arg-type]
        hostname=hostname,
        endpoint=f"https://{hostname}/mcp",
        listen_port=8090,
        package_name="receipts-pkg",
        capabilities=capabilities or [_pin("list_receipts", "a")],
        policy_revision="rev-initial-001",
        binding=binding,
        disposable=disposable,
        oauth_discovery=oauth_disc,
        access=access_cfg,
        oauth_resource=oauth_res,
        secret_ref=secret_ref,
    )
    store.save_profile(record)
    return record


def _provision_real_cf_session(
    backend: FakeCloudflareBackend,
    record: store.ProfileRecord,
    conn: store.ConnectionRecord,
    *,
    leave_crashed: bool = False,
) -> None:
    """Run real ExposureSession.activate(create=True) against FakeCloudflareBackend."""

    async def _go() -> None:
        client = backend.client_factory()(backend.api_token)
        async with client:
            allowed = (
                tuple(record.oauth_discovery.allowed_callbacks)
                if record.oauth_discovery
                else ()
            )
            control = CloudflareControlPlane(
                client,
                account_id=conn.account_id or ACCOUNT_ID,
                zone_id=conn.zone_id or ZONE_ID,
                profile=record.profile,
                hostname=record.hostname,
                listen_port=record.listen_port,
                approved_email=APPROVED_EMAIL,
                allowed_redirect_uris=allowed,
                adopted_tunnel_id=conn.adopted_tunnel_id,
                binding=record.binding,
            )
            session = ExposureSession(
                _make_tunnel_manager(f"https://{record.hostname}"),
                control,
                profile=record.profile,
                endpoint=record.endpoint,
                binding=record.binding,
                port=record.listen_port,
            )
            await session.activate(create=True, ttl=3600, disposable=record.disposable)
            if not leave_crashed:
                await session.stop()

    asyncio.run(_go())


# ---------------------------------------------------------------------------
# 1. cmd_setup tests
# ---------------------------------------------------------------------------


def test_cmd_setup_cloudflare_env_and_token_file_and_no_input(
    actions_home: Path, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    backend = FakeCloudflareBackend()
    monkeypatch.setenv("CLOUDFLARE_API_TOKEN", CF_CANARY_TOKEN)
    # Verify --no-input never prompts or opens a browser.
    monkeypatch.setattr(
        builtins,
        "input",
        lambda *_a, **_kw: pytest.fail("input() must never be called"),
    )
    monkeypatch.setattr(
        webbrowser,
        "open",
        lambda *_a, **_kw: pytest.fail("webbrowser.open must never be called"),
    )

    receipt = cmd_setup(
        "cf-main",
        provider="cloudflare",
        hostname_base="mcp.yorko.io",
        approved_email=APPROVED_EMAIL,
        no_input=True,
        api_client_factory=backend.client_factory(),
        detector=_supported_cloudflared,
    )

    assert receipt["schema_version"] == 1
    assert receipt["ok"] is True
    assert receipt["provider"] == "cloudflare"
    assert receipt["published"] is False
    assert receipt["account_id"] == ACCOUNT_ID
    assert receipt["zone_id"] == ZONE_ID
    assert receipt["team_domain"] == "https://yorko-team.cloudflareaccess.com"
    assert receipt["cloudflared"]["supported"] is True
    assert (
        receipt["next_action"]
        == "action-server start --expose --expose-profile <name> --create-profile --connection cf-main --ttl 2h"
    )
    _assert_no_canaries(receipt)

    saved = store.load_connection("cf-main")
    assert saved is not None
    assert saved.cloudflared_path == str((Path("test-bin") / "cloudflared").resolve())
    assert saved.credential_source == store.CredentialSource(
        kind="env", env_var="CLOUDFLARE_API_TOKEN"
    )
    raw_file = (actions_home / "exposure" / "connections" / "cf-main.json").read_text(
        encoding="utf-8"
    )
    assert CF_CANARY_TOKEN not in raw_file

    # Now verify --token-file with strict 0600 file.
    monkeypatch.delenv("CLOUDFLARE_API_TOKEN", raising=False)
    token_path = tmp_path / "cf.token"
    token_path.write_text(f"{CF_CANARY_TOKEN}\n", encoding="utf-8")
    if os.name != "nt":
        os.chmod(token_path, 0o600)

    receipt_file = cmd_setup(
        "cf-file",
        provider="cloudflare",
        hostname_base="mcp.yorko.io",
        token_file=token_path,
        no_input=True,
        api_client_factory=backend.client_factory(),
        detector=_missing_cloudflared,
    )
    assert receipt_file["ok"] is True
    assert receipt_file["cloudflared"]["supported"] is False
    assert receipt_file["cloudflared"]["remediation"]
    assert receipt_file["warnings"]
    _assert_no_canaries(receipt_file)
    saved_file_conn = store.load_connection("cf-file")
    assert saved_file_conn is not None
    assert saved_file_conn.credential_source == store.CredentialSource(
        kind="file", path=str(token_path.resolve())
    )


def test_cmd_setup_adopt_tunnel_records_borrowed_and_does_not_mutate(
    actions_home: Path, monkeypatch: pytest.MonkeyPatch
):
    backend = FakeCloudflareBackend()
    adopted_uuid = str(uuid.uuid4())
    backend.tunnels[adopted_uuid] = {
        "id": adopted_uuid,
        "name": "existing-shared-tunnel",
        "config_src": "cloudflare",
        "status": "healthy",
        "connections": [{"id": "conn-1"}],
        "metadata": {},
        "deleted_at": None,
    }
    backend.tunnel_configs[adopted_uuid] = {
        "config": {
            "ingress": [
                {"hostname": "app1.yorko.io", "service": "http://127.0.0.1:3000"},
                {"hostname": "app2.yorko.io", "service": "http://127.0.0.1:4000"},
                {"service": "http_status:404"},
            ]
        }
    }
    monkeypatch.setenv("CLOUDFLARE_API_TOKEN", CF_CANARY_TOKEN)

    receipt = cmd_setup(
        "cf-adopted",
        provider="cloudflare",
        hostname_base="mcp.yorko.io",
        adopt_tunnel="existing-shared-tunnel",
        api_client_factory=backend.client_factory(),
        detector=_supported_cloudflared,
    )
    assert receipt["ok"] is True
    assert receipt["adopted_tunnel"]["id"] == adopted_uuid
    assert receipt["adopted_tunnel"]["owned"] is False
    assert receipt["adopted_tunnel"]["borrowed"] is True
    assert receipt["adopted_tunnel"]["existing_ingress_hostnames"] == [
        "app1.yorko.io",
        "app2.yorko.io",
    ]
    # Strictly read-only Cloudflare API calls during setup!
    assert all(method == "GET" for method, _ in backend.calls)

    conn = store.load_connection("cf-adopted")
    assert conn is not None
    assert conn.adopted_tunnel_id == adopted_uuid
    assert conn.adopted_tunnel_name == "existing-shared-tunnel"
    assert conn.external_connector is True
    assert conn.allowed_redirect_uris == list(store.DEFAULT_OAUTH_CALLBACKS)
    _assert_no_canaries(receipt)

    without_binary = cmd_setup(
        "cf-adopted-no-binary",
        provider="cloudflare",
        hostname_base="mcp.yorko.io",
        adopt_tunnel=adopted_uuid,
        api_client_factory=backend.client_factory(),
        detector=_missing_cloudflared,
    )
    assert without_binary["external_connector"] is True
    assert without_binary["warnings"] == []

    # Local-managed tunnel (config_src='local') must be refused.
    local_uuid = str(uuid.uuid4())
    backend.tunnels[local_uuid] = {
        "id": local_uuid,
        "name": "local-tun",
        "config_src": "local",
        "status": "healthy",
        "deleted_at": None,
    }
    with pytest.raises(ExposureCliError) as exc_info:
        cmd_setup(
            "cf-bad-adopt",
            provider="cloudflare",
            hostname_base="mcp.yorko.io",
            adopt_tunnel="local-tun",
            api_client_factory=backend.client_factory(),
            detector=_supported_cloudflared,
        )
    assert exc_info.value.error_code == "local_managed_tunnel"
    assert store.load_connection("cf-bad-adopt") is None


@pytest.mark.parametrize(
    "uri",
    [
        "http://example.com/cb",
        "https://*.example.com/cb",
        " https://example.com/cb",
        "http://localhost/cb",
        "https://example.com/cb#fragment",
    ],
)
def test_setup_rejects_invalid_oauth_redirects(actions_home: Path, uri: str):
    with pytest.raises(ExposureCliError) as exc:
        cmd_setup(
            "bad-callback",
            provider="cloudflare",
            hostname_base="mcp.yorko.io",
            allowed_redirect_uris=[uri],
        )
    assert exc.value.error_code == "invalid_redirect_uri"
    assert store.load_connection("bad-callback") is None


def test_cmd_setup_static_missing_token_multi_account_and_opt_in_installer(
    actions_home: Path, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    # Static provider needs NO Cloudflare token.
    static_receipt = cmd_setup(
        "static-edge",
        provider="static",
        hostname_base="static.yorko.io",
        no_input=True,
    )
    assert static_receipt["ok"] is True
    assert static_receipt["provider"] == "static"
    assert static_receipt["published"] is False
    assert store.load_connection("static-edge") is not None
    _assert_no_canaries(static_receipt)

    # Cloudflare missing token refusal.
    with pytest.raises(ExposureCliError) as missing_exc:
        cmd_setup("cf-no-tok", provider="cloudflare", hostname_base="mcp.yorko.io")
    assert missing_exc.value.error_code == "missing_cloudflare_token"
    err_receipt = missing_exc.value.to_receipt()
    assert err_receipt["schema_version"] == 1
    assert err_receipt["ok"] is False
    assert err_receipt["next_action"]

    # Cloudflare multi-account refusal.
    backend = FakeCloudflareBackend(
        accounts=[
            {"id": ACCOUNT_ID, "name": "Acct A"},
            {"id": "acc-second-2222", "name": "Acct B"},
        ]
    )
    monkeypatch.setenv("CLOUDFLARE_API_TOKEN", CF_CANARY_TOKEN)
    with pytest.raises(ExposureCliError) as multi_exc:
        cmd_setup(
            "cf-multi",
            provider="cloudflare",
            hostname_base="mcp.yorko.io",
            api_client_factory=backend.client_factory(),
            detector=_supported_cloudflared,
        )
    assert multi_exc.value.error_code == "multiple_accounts"
    assert "Acct A" in (multi_exc.value.next_action or "")
    _assert_no_canaries(multi_exc.value.to_receipt())

    # Opt-in cloudflared installer is called ONLY when explicitly requested with URL + SHA256.
    single_backend = FakeCloudflareBackend()
    install_calls: list[tuple[Path, str, str]] = []

    def _fake_installer(
        dest_dir: Path, *, expected_sha256: str, download_url: str
    ) -> Path:
        install_calls.append((dest_dir, expected_sha256, download_url))
        dest_dir.mkdir(parents=True, exist_ok=True)
        out = dest_dir / "cloudflared"
        out.write_bytes(b"fake")
        return out

    receipt_inst = cmd_setup(
        "cf-inst",
        provider="cloudflare",
        hostname_base="mcp.yorko.io",
        install_cloudflared_opt_in=True,
        cloudflared_url="https://github.com/cloudflare/cloudflared/releases/download/2026.2.0/cloudflared",
        cloudflared_sha256="b" * 64,
        api_client_factory=single_backend.client_factory(),
        installer=_fake_installer,
        detector=_supported_cloudflared,
    )
    assert len(install_calls) == 1
    assert install_calls[0][0] == actions_home / "bin"
    assert receipt_inst["cloudflared_installed_path"] == str(
        actions_home / "bin" / "cloudflared"
    )
    _assert_no_canaries(receipt_inst)


# ---------------------------------------------------------------------------
# 2. cmd_connect tests
# ---------------------------------------------------------------------------


def test_cmd_connect_all_clients_and_auth_modes(actions_home: Path):
    secret_path = store.write_private_secret("static-prof-bearer", STATIC_CANARY_SECRET)
    expires_dt = datetime.now(timezone.utc) + timedelta(hours=2)

    # Profile A: cloudflare-access
    _create_profile("access-prof", auth_mode="cloudflare-access")
    store.save_activation(
        store.ActivationRecord(
            activation_id="act-1",
            profile="access-prof",
            generation=1,
            phase="active",
            listen_port=8090,
            expires_at=expires_dt.isoformat(),
            expires_epoch=expires_dt.timestamp(),
        )
    )

    # Profile B: static-bearer
    _create_profile(
        "static-prof",
        provider="static",
        auth_mode="static-bearer",
        secret_ref=str(secret_path),
    )

    # Profile C: oauth-resource-server
    _create_profile(
        "oauth-prof",
        provider="static",
        auth_mode="oauth-resource-server",
        allowed_callbacks=["http://127.0.0.1:9444/callback"],
    )

    # 1. ChatGPT + cloudflare-access (OAuth steps, RFC 9207 note, enrollment reminder, UTC JSON vs local human)
    cg_oauth = cmd_connect("access-prof", client="chatgpt")
    assert cg_oauth["recipe"]["supported"] is True
    assert cg_oauth["endpoint"] == f"https://{HOSTNAME}/mcp"
    assert cg_oauth["expires_at"] == expires_dt.isoformat()
    assert "RFC 9207" in cg_oauth["recipe"]["callback_and_rfc9207_note"]
    assert "enrollment" in cg_oauth["recipe"]["enrollment_reminder"].lower()
    human_cg = format_receipt(cg_oauth, as_json=False)
    assert "Expires (local):" in human_cg
    _assert_no_canaries(cg_oauth)

    # 2. ChatGPT + static-bearer -> explicit warning!
    cg_static = cmd_connect("static-prof", client="chatgpt")
    assert cg_static["recipe"]["supported"] is False
    assert any("OAuth 2.1" in w and "static-bearer" in w for w in cg_static["warnings"])
    _assert_no_canaries(cg_static)

    # 3. Codex + OAuth -> codex mcp login + mcp_oauth_callback_port matching DCR allowlist
    codex_oauth = cmd_connect("oauth-prof", client="codex")
    assert codex_oauth["recipe"]["mcp_oauth_callback_port"] == 9444
    assert "mcp_oauth_callback_port = 9444" in codex_oauth["recipe"]["config_toml"]
    assert any(
        "codex mcp login oauth-prof" in c for c in codex_oauth["recipe"]["commands"]
    )
    _assert_no_canaries(codex_oauth)

    # 4. Codex + static-bearer -> bearer_token_env_var, NEVER raw secret in config.toml
    codex_static = cmd_connect("static-prof", client="codex")
    assert "bearer_token_env_var =" in codex_static["recipe"]["config_toml"]
    assert STATIC_CANARY_SECRET not in codex_static["recipe"]["config_toml"]
    _assert_no_canaries(codex_static)

    # 5. Executor (OAuth and static-bearer)
    exec_oauth = cmd_connect("oauth-prof", client="executor")
    assert exec_oauth["recipe"]["mcp_url"] == f"https://{HOSTNAME}/mcp"
    assert exec_oauth["recipe"]["discovery_url"].endswith(
        "/.well-known/oauth-protected-resource/mcp"
    )
    exec_static = cmd_connect("static-prof", client="executor")
    assert exec_static["recipe"]["auth_type"] == "static-bearer"
    assert STATIC_CANARY_SECRET not in json.dumps(exec_static)
    _assert_no_canaries(exec_oauth)
    _assert_no_canaries(exec_static)

    # 6. Generic (oauth-resource-server and static-bearer)
    gen_oauth = cmd_connect("oauth-prof", client="generic")
    assert gen_oauth["recipe"]["transport"] == "streamable-http"
    assert gen_oauth["recipe"]["mcp_protocol_version"]
    assert gen_oauth["recipe"]["discovery_url"] == (
        f"https://{HOSTNAME}/.well-known/oauth-protected-resource/mcp"
    )
    gen_static = cmd_connect("static-prof", client="generic")
    assert gen_static["recipe"]["discovery_url"] is None
    _assert_no_canaries(gen_oauth)
    _assert_no_canaries(gen_static)


# ---------------------------------------------------------------------------
# 3. cmd_status tests
# ---------------------------------------------------------------------------


def test_cmd_status_live_stale_absent_and_strictly_readonly(actions_home: Path):
    # Absent profile does not create directories or files.
    snap_empty_before = _snapshot_tree(actions_home)
    absent = cmd_status("missing-prof")
    assert absent["state"] == "absent"
    assert absent["phase"] == "absent"
    assert absent["exists"] is False
    assert _snapshot_tree(actions_home) == snap_empty_before

    # Live profile (current PID + matching process_created).
    _create_profile("live-prof", auth_mode="cloudflare-access")
    me = psutil.Process(os.getpid())
    ctrl_secret = store.write_private_secret("live-prof-ctrl", CONTROL_CANARY_SECRET)
    store.save_activation(
        store.ActivationRecord(
            activation_id="act-live",
            profile="live-prof",
            generation=2,
            phase="active",
            pid=me.pid,
            process_created=me.create_time(),
            listen_port=8090,
            control_port=51234,
            control_secret_ref=str(ctrl_secret),
        )
    )

    # Stale profile (dead/mismatched PID while phase=='active').
    _create_profile("stale-prof", auth_mode="cloudflare-access")
    store.save_activation(
        store.ActivationRecord(
            activation_id="act-stale",
            profile="stale-prof",
            generation=1,
            phase="active",
            pid=9999999,
            process_created=1.0,
            listen_port=8091,
            control_port=51235,
        )
    )

    snap_before = _snapshot_tree(actions_home)
    control_calls: list[tuple[str, str]] = []

    def _mock_control(
        activation: store.ActivationRecord,
        method: str,
        path: str,
        payload: dict[str, Any] | None,
    ) -> dict[str, Any]:
        control_calls.append((method, path))
        return {"admitted": True, "inflight": 0, "token": CONTROL_CANARY_SECRET}

    live_res = cmd_status("live-prof", control_requester=_mock_control)
    assert control_calls == [("GET", "/_control/status")]
    assert live_res["phase"] == "active"
    assert live_res["owner_alive"] is True
    assert live_res["live_reachable"] is True
    assert live_res["live_status"]["admitted"] is True
    # Canary in mock response under 'token' key MUST be redacted!
    assert live_res["live_status"]["token"] == "[REDACTED]"
    _assert_no_canaries(live_res)

    stale_res = cmd_status("stale-prof", control_requester=_mock_control)
    assert stale_res["phase"] == "stale"
    assert stale_res["recorded_phase"] == "active"
    assert stale_res["cleanup_pending"] is True
    assert stale_res["owner_unverified"] is True
    assert stale_res["owner_alive"] is False
    _assert_no_canaries(stale_res)

    # All-profiles listing works and stays strictly read-only.
    all_res = cmd_status(control_requester=_mock_control)
    assert {p["profile"] for p in all_res["profiles"]} == {"live-prof", "stale-prof"}
    assert _snapshot_tree(actions_home) == snap_before


# ---------------------------------------------------------------------------
# 4. cmd_stop tests
# ---------------------------------------------------------------------------


def test_cmd_stop_live_crashed_and_absent_vs_inactive(actions_home: Path):
    # Absent profile
    absent = cmd_stop("nonexistent")
    assert absent["state"] == "absent"
    assert absent["stopped"] is False

    # Already inactive profile
    _create_profile("idle-prof", provider="static", auth_mode="static-bearer")
    store.save_activation(
        store.ActivationRecord(
            activation_id="act-idle",
            profile="idle-prof",
            generation=1,
            phase="inactive",
            listen_port=8090,
        )
    )
    idle = cmd_stop("idle-prof")
    assert idle["state"] == "already_inactive"
    assert idle["stopped"] is False

    # Live owner stop via authenticated control channel
    _create_profile("live-stop", provider="static", auth_mode="static-bearer")
    me = psutil.Process(os.getpid())
    store.save_activation(
        store.ActivationRecord(
            activation_id="act-live-stop",
            profile="live-stop",
            generation=1,
            phase="active",
            pid=me.pid,
            process_created=me.create_time(),
            listen_port=8090,
            control_port=52000,
        )
    )
    stop_calls: list[tuple[str, str]] = []

    def _mock_stop(
        activation: store.ActivationRecord,
        method: str,
        path: str,
        payload: dict[str, Any] | None,
    ) -> dict[str, Any]:
        stop_calls.append((method, path))
        return {"ok": True, "phase": "inactive"}

    live_stopped = cmd_stop("live-stop", control_requester=_mock_stop)
    assert stop_calls == [("POST", "/_control/stop")]
    assert live_stopped["state"] == "stopped"
    assert live_stopped["via"] == "control_channel"
    assert live_stopped["local_runtime_running"] is True
    _assert_no_canaries(live_stopped)

    # Crashed owner with a real owned connector child process + disposable profile
    _create_profile(
        "crashed-disp",
        provider="cloudflare",
        auth_mode="cloudflare-access",
        disposable=True,
    )
    ctrl_secret = store.write_private_secret("crashed-ctrl", CONTROL_CANARY_SECRET)
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    try:
        child_created = psutil.Process(child.pid).create_time()
        store.save_activation(
            store.ActivationRecord(
                activation_id="act-crash",
                profile="crashed-disp",
                generation=1,
                phase="active",
                pid=9999998,
                process_created=1.0,
                listen_port=8090,
                control_port=52001,
                control_secret_ref=str(ctrl_secret),
                connector_pid=child.pid,
                connector_created=child_created,
            )
        )
        crashed_res = cmd_stop("crashed-disp")
        assert crashed_res["state"] == "recovered_crashed_owner"
        assert crashed_res["owner_process_dead"] is True
        assert crashed_res["connector_stopped"] is True
        assert crashed_res["phase"] == "cleanup_pending"
        assert not ctrl_secret.exists()
        assert child.poll() is not None
        assert crashed_res["remediation"]
        _assert_no_canaries(crashed_res)
    finally:
        if child.poll() is None:
            child.kill()
            child.wait(timeout=5)

    # Safety invariant: NEVER kill an unrelated process when connector_created mismatches!
    _create_profile("crashed-wrong-ct", provider="static", auth_mode="static-bearer")
    unrelated = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    try:
        store.save_activation(
            store.ActivationRecord(
                activation_id="act-wrong-ct",
                profile="crashed-wrong-ct",
                generation=1,
                phase="active",
                pid=9999997,
                process_created=1.0,
                listen_port=8090,
                connector_pid=unrelated.pid,
                connector_created=1.0,  # Mismatched creation timestamp!
            )
        )
        safe_res = cmd_stop("crashed-wrong-ct")
        assert safe_res["connector_stopped"] is False
        assert safe_res["phase"] == "inactive"
        assert unrelated.poll() is None  # Unrelated process untouched!
    finally:
        unrelated.terminate()
        unrelated.wait(timeout=5)


# ---------------------------------------------------------------------------
# 5. cmd_update tests
# ---------------------------------------------------------------------------


def test_cmd_update_diff_requires_approval_and_bumps_revision(actions_home: Path):
    initial = _create_profile(
        "upd-prof",
        provider="static",
        auth_mode="static-bearer",
        capabilities=[
            _pin("keep_tool", "a"),
            _pin("change_tool", "b"),
            _pin("remove_tool", "c"),
        ],
    )
    new_pins = [
        _pin("keep_tool", "a"),
        _pin("change_tool", "d"),
        _pin("add_tool", "e"),
    ]

    # Without --approve-diff (and --no-input): mutates NOTHING!
    snap_before = _snapshot_tree(actions_home)
    preview = cmd_update(
        "upd-prof", current_pins=new_pins, approve_diff=False, no_input=True
    )
    assert preview["applied"] is False
    assert preview["has_diff"] is True
    assert preview["approval_required"] is True
    assert preview["client_refresh_required"] is False
    assert "--approve-diff" in preview["next_action"]
    assert [p["name"] for p in preview["diff"]["added"]] == ["add_tool"]
    assert [p["name"] for p in preview["diff"]["removed"]] == ["remove_tool"]
    assert [p["name"] for p in preview["diff"]["contract_changed"]] == ["change_tool"]
    assert [p["name"] for p in preview["diff"]["unchanged"]] == ["keep_tool"]
    assert _snapshot_tree(actions_home) == snap_before
    assert store.load_profile("upd-prof") == initial

    # With --approve-diff: updates pins, bumps policy_revision, emits client_refresh_required!
    applied = cmd_update(
        "upd-prof", current_pins=new_pins, approve_diff=True, no_input=True
    )
    assert applied["applied"] is True
    assert applied["previous_policy_revision"] == initial.policy_revision
    assert applied["policy_revision"] != initial.policy_revision
    assert applied["client_refresh_required"] is True
    saved = store.load_profile("upd-prof")
    assert saved is not None
    assert saved.policy_revision == applied["policy_revision"]
    assert [p.name for p in saved.capabilities] == [
        "add_tool",
        "change_tool",
        "keep_tool",
    ]
    _assert_no_canaries(preview)
    _assert_no_canaries(applied)


# ---------------------------------------------------------------------------
# 6. cmd_enrollment tests
# ---------------------------------------------------------------------------


def test_cmd_enrollment_full_lifecycle_and_live_notifications(actions_home: Path):
    # Static-bearer profile must be rejected.
    _create_profile("static-enr", provider="static", auth_mode="static-bearer")
    with pytest.raises(ExposureCliError) as exc_info:
        cmd_enrollment("static-enr", "status")
    assert exc_info.value.error_code == "unsupported_auth_mode"

    # Cloudflare Access profile with active owner process.
    record = _create_profile("access-enr", auth_mode="cloudflare-access")
    me = psutil.Process(os.getpid())
    lease_end = time.time() + 120.0
    store.save_activation(
        store.ActivationRecord(
            activation_id="act-enr",
            profile="access-enr",
            generation=1,
            phase="active",
            pid=me.pid,
            process_created=me.create_time(),
            listen_port=8090,
            control_port=52100,
            expires_epoch=lease_end,
            expires_at=datetime.fromtimestamp(lease_end, timezone.utc).isoformat(),
        )
    )
    notified: list[tuple[str, str]] = []

    def _mock_ctrl(
        activation: store.ActivationRecord,
        method: str,
        path: str,
        payload: dict[str, Any] | None,
    ) -> dict[str, Any]:
        notified.append((method, path))
        from actions.server._exposure_cli import _build_access_enrollment

        current = store.load_profile("access-enr")
        assert current is not None and current.access is not None
        owner_enrollment = _build_access_enrollment(current)
        if path.endswith("/open"):
            assert payload is not None
            owner_enrollment.open_window(
                seconds=payload["seconds"], lease_expires=lease_end
            )
        elif path.endswith("/revoke"):
            owner_enrollment.revoke()
            store.save_profile(
                current.model_copy(
                    update={
                        "access": current.access.model_copy(
                            update={"enrolled_subject": None}
                        )
                    }
                )
            )
        return {"ok": True}

    # status -> unconfigured
    st0 = cmd_enrollment("access-enr", "status", control_requester=_mock_ctrl)
    assert st0["enrollment"]["phase"] == "unconfigured"

    # open -> capped by active lease expiry & notifies live runtime!
    opened = cmd_enrollment(
        "access-enr", "open", ttl_seconds=600.0, control_requester=_mock_ctrl
    )
    assert opened["enrollment"]["phase"] == "enrolling"
    assert opened["enrollment"]["expires"] <= lease_end + 0.01
    assert opened["live_notified"] is True
    assert notified[-1] == ("POST", "/_control/enrollment/open")

    # Simulate pending identity recorded locally, then approve it.
    assert record.access is not None
    verifier = AccessAssertionVerifier(
        issuer=record.access.issuer,
        audience=record.access.audience,
        fetch_jwks=lambda _m, _t: b"",
    )
    enr = AccessEnrollment(
        verifier,
        profile=record.profile,
        approved_email=record.access.approved_email,
        record_pending=True,
    )
    enr._write(phase="pending", pending_subject="sub-human-001")

    approved = cmd_enrollment(
        "access-enr", "approve", subject="sub-human-001", control_requester=_mock_ctrl
    )
    assert approved["enrollment"]["phase"] == "bound"
    assert approved["enrollment"]["subject"] == "sub-human-001"
    loaded = store.load_profile("access-enr")
    assert loaded is not None and loaded.access is not None
    assert loaded.access.enrolled_subject == "sub-human-001"

    # revoke -> revokes locally, clears enrolled_subject, notifies live runtime!
    revoked = cmd_enrollment("access-enr", "revoke", control_requester=_mock_ctrl)
    assert revoked["enrollment"]["phase"] == "revoked"
    assert revoked["live_notified"] is True
    assert notified[-1] == ("POST", "/_control/enrollment/revoke")
    loaded = store.load_profile("access-enr")
    assert loaded is not None and loaded.access is not None
    assert loaded.access.enrolled_subject is None

    # reset -> clears enrollment state back to unconfigured!
    reset = cmd_enrollment("access-enr", "reset", control_requester=_mock_ctrl)
    assert reset["enrollment"]["phase"] == "unconfigured"
    assert reset["enrollment"]["subject"] is None
    _assert_no_canaries(opened)
    _assert_no_canaries(approved)
    _assert_no_canaries(revoked)
    _assert_no_canaries(reset)


def test_live_enrollment_failure_does_not_write_local_state(actions_home: Path):
    _create_profile("live-failure")
    me = psutil.Process(os.getpid())
    store.save_activation(
        store.ActivationRecord(
            activation_id="live",
            profile="live-failure",
            generation=1,
            phase="active",
            pid=me.pid,
            process_created=me.create_time(),
            listen_port=8090,
            control_port=52100,
            expires_epoch=time.time() + 60,
        )
    )
    before = _snapshot_tree(actions_home)

    def fail(*_args: Any) -> dict[str, Any]:
        raise ExposureCliError("control_failed", "owner unavailable")

    for action in ("open", "revoke", "reset"):
        with pytest.raises(ExposureCliError, match="owner unavailable"):
            cmd_enrollment("live-failure", action, control_requester=fail)
        assert _snapshot_tree(actions_home) == before


def test_separate_secret_refs_are_used_for_recipes_and_teardown(actions_home: Path):
    bearer = store.write_private_secret("bearer-token", STATIC_CANARY_SECRET)
    connector = store.write_private_secret("connector-token", CONNECTOR_CANARY_TOKEN)
    profile = _create_profile("separate", provider="static", auth_mode="static-bearer")
    store.save_profile(
        profile.model_copy(
            update={
                "bearer_secret_ref": str(bearer),
                "connector_secret_ref": str(connector),
            }
        )
    )
    recipe = cmd_connect("separate", client="codex")["recipe"]
    assert recipe["secret_ref"] == str(bearer)
    assert "--bearer-token-env-var" in recipe["commands"][1]
    plan = cmd_teardown("separate", plan_only=True)["plan"]
    assert set(plan["local_files_to_remove"]) == {str(bearer), str(connector)}
    cmd_teardown("separate")
    assert not bearer.exists() and not connector.exists()


def test_teardown_retries_failed_secret_removal(
    actions_home: Path, monkeypatch: pytest.MonkeyPatch
):
    from actions.server import _exposure_cli

    secret = store.write_private_secret("retry-bearer", STATIC_CANARY_SECRET)
    _create_profile(
        "retry-secret",
        provider="static",
        auth_mode="static-bearer",
        secret_ref=str(secret),
    )
    delete_secret = _exposure_cli.delete_private_secret

    def fail_delete(path: Path) -> bool:
        raise PermissionError("secret removal denied")

    monkeypatch.setattr(_exposure_cli, "delete_private_secret", fail_delete)
    with pytest.raises(ExposureCliError) as exc:
        cmd_teardown("retry-secret")
    assert exc.value.retryable
    assert secret.exists()
    assert store.load_profile("retry-secret") is not None
    activation = store.load_activation("retry-secret")
    assert activation is not None and activation.phase == "cleanup_pending"
    assert activation.cleanup_receipt is not None
    assert activation.cleanup_receipt.secrets_removed_at is None
    assert "local_secret_removal" in activation.cleanup_receipt.pending_steps
    monkeypatch.setattr(_exposure_cli, "delete_private_secret", delete_secret)
    assert cmd_teardown("retry-secret")["state"] == "destroyed"
    assert not secret.exists()


def test_missing_profile_with_partial_journal_fails_closed(actions_home: Path):
    actions_home.mkdir(mode=0o700, parents=True, exist_ok=True)
    journal = actions_home / "exposure-orphan.json"
    journal.write_text(
        json.dumps({"schema_version": 1, "phase": "preparing", "resources": {}})
    )
    if os.name != "nt":
        journal.chmod(0o600)
    before = _snapshot_tree(actions_home)
    for operation in (cmd_reconcile, cmd_teardown):
        with pytest.raises(ExposureCliError) as exc:
            operation("orphan")
        assert exc.value.error_code == "profile_record_missing"
        assert _snapshot_tree(actions_home) == before

    journal.write_text("invalid json")
    before = _snapshot_tree(actions_home)
    for operation in (cmd_reconcile, cmd_teardown):
        with pytest.raises(ExposureCliError) as exc:
            operation("orphan")
        assert exc.value.error_code == "journal_unreadable"
        assert _snapshot_tree(actions_home) == before


def test_reconcile_destroys_pending_provisioning_with_inactive_journal(
    actions_home: Path, monkeypatch: pytest.MonkeyPatch
):
    backend = FakeCloudflareBackend()
    monkeypatch.setenv("CLOUDFLARE_API_TOKEN", CF_CANARY_TOKEN)
    cmd_setup(
        "cf-pending",
        provider="cloudflare",
        hostname_base="yorko.io",
        approved_email=APPROVED_EMAIL,
        api_client_factory=backend.client_factory(),
        detector=_supported_cloudflared,
    )
    conn = store.load_connection("cf-pending")
    assert conn is not None
    record = _create_profile("pending", connection="cf-pending")
    record = record.model_copy(update={"provisioning_pending": True})
    store.save_profile(record)
    _provision_real_cf_session(backend, record, conn)
    plan = cmd_reconcile("pending", plan_only=True)
    assert plan["cleanup_pending"] is True
    result = cmd_reconcile("pending", api_client_factory=backend.client_factory())
    assert result["phase"] == "destroyed"


# ---------------------------------------------------------------------------
# 7. cmd_reconcile tests
# ---------------------------------------------------------------------------


def test_cmd_reconcile_plan_readonly_and_crashed_cleanup_retry(
    actions_home: Path, monkeypatch: pytest.MonkeyPatch
):
    backend = FakeCloudflareBackend()
    monkeypatch.setenv("CLOUDFLARE_API_TOKEN", CF_CANARY_TOKEN)
    cmd_setup(
        "cf-rec",
        provider="cloudflare",
        hostname_base="yorko.io",
        approved_email=APPROVED_EMAIL,
        api_client_factory=backend.client_factory(),
        detector=_supported_cloudflared,
    )
    conn = store.load_connection("cf-rec")
    assert conn is not None

    conn_secret = store.write_private_secret(
        "rec-prof-connector", CONNECTOR_CANARY_TOKEN
    )
    record = _create_profile(
        "rec-prof",
        connection="cf-rec",
        provider="cloudflare",
        auth_mode="cloudflare-access",
        disposable=True,
        secret_ref=str(conn_secret),
    )
    _provision_real_cf_session(backend, record, conn, leave_crashed=True)

    # Mark journal owner_pid as dead so reconcile recovers crashed owner cleanly.
    journal_path = actions_home / "exposure-rec-prof.json"
    jdata = json.loads(journal_path.read_text(encoding="utf-8"))
    jdata["owner_pid"] = 9999995
    jdata["owner_created"] = 1.0
    journal_path.write_text(json.dumps(jdata), encoding="utf-8")

    store.save_activation(
        store.ActivationRecord(
            activation_id="act-rec",
            profile="rec-prof",
            generation=1,
            phase="active",
            pid=9999995,
            process_created=1.0,
            listen_port=8090,
        )
    )

    # --plan is strictly read-only!
    snap_before = _snapshot_tree(actions_home)
    calls_before = len(backend.calls)
    plan = cmd_reconcile("rec-prof", plan_only=True)
    assert plan["plan_only"] is True
    assert plan["crashed_owner_detected"] is True
    assert plan["cleanup_pending"] is True
    assert "recover_crashed_owner" in plan["planned_actions"]
    assert len(backend.calls) == calls_before
    assert _snapshot_tree(actions_home) == snap_before
    _assert_no_canaries(plan)

    # Execute reconcile -> recovers crashed owner & destroys disposable owned resources!
    res = cmd_reconcile("rec-prof", api_client_factory=backend.client_factory())
    assert res["ok"] is True
    assert res["recovered_owner"] is True
    assert res["phase"] == "destroyed"
    assert res["remaining_steps"] == []
    assert not conn_secret.exists()
    # Unrelated resources untouched!
    assert "unrelated-tun-id" in backend.tunnels
    assert backend.tunnels["unrelated-tun-id"]["deleted_at"] is None
    assert "unrelated-dns-id" in backend.dns_records
    _assert_no_canaries(res)


# ---------------------------------------------------------------------------
# 8. cmd_teardown tests (dedicated, adopted, offline failure, repeated)
# ---------------------------------------------------------------------------


def test_cmd_teardown_dedicated_plan_execute_and_repeated(
    actions_home: Path, monkeypatch: pytest.MonkeyPatch
):
    backend = FakeCloudflareBackend()
    monkeypatch.setenv("CLOUDFLARE_API_TOKEN", CF_CANARY_TOKEN)
    cmd_setup(
        "cf-ded",
        provider="cloudflare",
        hostname_base="yorko.io",
        approved_email=APPROVED_EMAIL,
        api_client_factory=backend.client_factory(),
        detector=_supported_cloudflared,
    )
    conn = store.load_connection("cf-ded")
    assert conn is not None

    conn_secret = store.write_private_secret("ded-connector", CONNECTOR_CANARY_TOKEN)
    ctrl_secret = store.write_private_secret("ded-control", CONTROL_CANARY_SECRET)
    record = _create_profile(
        "ded-prof",
        connection="cf-ded",
        provider="cloudflare",
        auth_mode="cloudflare-access",
        secret_ref=str(conn_secret),
    )
    _provision_real_cf_session(backend, record, conn, leave_crashed=False)

    me = psutil.Process(os.getpid())
    expires_iso = (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat()
    store.save_activation(
        store.ActivationRecord(
            activation_id="act-ded",
            profile="ded-prof",
            generation=1,
            phase="active",
            pid=me.pid,
            process_created=me.create_time(),
            listen_port=8090,
            control_port=52200,
            control_secret_ref=str(ctrl_secret),
            expires_at=expires_iso,
        )
    )

    # 1. --plan is strictly read-only!
    snap_before = _snapshot_tree(actions_home)
    calls_before = len(backend.calls)
    plan = cmd_teardown("ded-prof", plan_only=True)
    assert plan["plan_only"] is True
    assert plan["plan"]["live_stop_required"] is True
    assert [r["role"] for r in plan["plan"]["owned_resources_to_remove"]] == [
        "dns",
        "ingress",
        "tunnel",
        "application",
        "policy",
    ]
    assert plan["plan"]["borrowed_resources_preserved"] == []
    assert str(conn_secret) in plan["plan"]["local_files_to_remove"]
    assert str(ctrl_secret) in plan["plan"]["local_files_to_remove"]
    assert len(backend.calls) == calls_before
    assert _snapshot_tree(actions_home) == snap_before
    _assert_no_canaries(plan)

    # 2. Execute teardown: verify live stop happens BEFORE any remote Cloudflare mutations!
    backend.events.clear()

    def _mock_stop(
        activation: store.ActivationRecord,
        method: str,
        path: str,
        payload: dict[str, Any] | None,
    ) -> dict[str, Any]:
        backend.events.append(f"ctrl:{method}:{path}")
        return {"ok": True, "phase": "inactive"}

    result = cmd_teardown(
        "ded-prof",
        control_requester=_mock_stop,
        api_client_factory=backend.client_factory(),
    )
    assert result["ok"] is True
    assert result["state"] == "destroyed"
    assert result["phase"] == "destroyed"
    assert backend.events[0] == "ctrl:POST:/_control/stop"
    assert backend.rotated_tunnels
    assert backend.disconnected_tunnels
    assert backend.deleted_tunnels
    assert backend.revoked_apps
    # Unrelated resources preserved!
    assert backend.tunnels["unrelated-tun-id"]["deleted_at"] is None
    assert "unrelated-dns-id" in backend.dns_records
    # Local secrets and ProfileRecord deleted!
    assert not conn_secret.exists()
    assert not ctrl_secret.exists()
    assert store.load_profile("ded-prof") is None
    # Final bounded nonsecret ActivationRecord + full N2.18 CleanupReceipt!
    final_act = store.load_activation("ded-prof")
    assert final_act is not None
    assert final_act.phase == "destroyed"
    assert final_act.cleanup_receipt is not None
    cr = final_act.cleanup_receipt
    assert cr.local_denied_at
    assert cr.streams_closed_at
    assert cr.assertion_expires_at == expires_iso
    assert cr.connector_retired_at
    assert cr.app_tokens_revoked_at
    assert cr.secrets_removed_at
    assert cr.pending_steps == []
    _assert_no_canaries(result)

    # 3. Repeated teardown distinguishes 'destroyed' vs 'absent'!
    repeated = cmd_teardown("ded-prof")
    assert repeated["state"] == "destroyed"
    assert repeated["already_destroyed"] is True
    absent = cmd_teardown("never-existed")
    assert absent["state"] == "absent"
    assert absent["already_destroyed"] is False
    _assert_no_canaries(repeated)
    _assert_no_canaries(absent)


def test_cmd_teardown_adopted_tunnel_preserves_borrowed_and_unrelated_ingress(
    actions_home: Path, monkeypatch: pytest.MonkeyPatch
):
    backend = FakeCloudflareBackend()
    adopted_uuid = str(uuid.uuid4())
    unrelated_rule = {
        "hostname": "existing-app.yorko.io",
        "service": "http://127.0.0.1:3000",
    }
    backend.tunnels[adopted_uuid] = {
        "id": adopted_uuid,
        "name": "shared-office-tunnel",
        "config_src": "cloudflare",
        "status": "healthy",
        "connections": [{"id": "conn-shared"}],
        "metadata": {},
        "deleted_at": None,
    }
    backend.tunnel_configs[adopted_uuid] = {
        "config": {"ingress": [unrelated_rule, {"service": "http_status:404"}]}
    }
    backend.tunnel_tokens[adopted_uuid] = CONNECTOR_CANARY_TOKEN

    monkeypatch.setenv("CLOUDFLARE_API_TOKEN", CF_CANARY_TOKEN)
    cmd_setup(
        "cf-share",
        provider="cloudflare",
        hostname_base="yorko.io",
        approved_email=APPROVED_EMAIL,
        adopt_tunnel=adopted_uuid,
        api_client_factory=backend.client_factory(),
        detector=_supported_cloudflared,
    )
    conn = store.load_connection("cf-share")
    assert conn is not None

    record = _create_profile(
        "share-prof",
        connection="cf-share",
        provider="cloudflare",
        auth_mode="cloudflare-access",
    )
    _provision_real_cf_session(backend, record, conn, leave_crashed=False)

    # --plan explicitly lists adopted tunnel as preserved untouched!
    plan = cmd_teardown("share-prof", plan_only=True)
    assert [r["role"] for r in plan["plan"]["owned_resources_to_remove"]] == [
        "dns",
        "ingress",
        "application",
        "policy",
    ]
    assert len(plan["plan"]["borrowed_resources_preserved"]) == 1
    assert plan["plan"]["borrowed_resources_preserved"][0]["role"] == "tunnel"
    assert plan["plan"]["borrowed_resources_preserved"][0]["remote_id"] == adopted_uuid
    assert plan["plan"]["borrowed_resources_preserved"][0]["owned"] is False
    _assert_no_canaries(plan)

    # Execute teardown: borrowed tunnel is NEVER rotated, disconnected, or deleted,
    # and unrelated ingress rule remains intact!
    res = cmd_teardown("share-prof", api_client_factory=backend.client_factory())
    assert res["state"] == "destroyed"
    assert adopted_uuid not in backend.rotated_tunnels
    assert adopted_uuid not in backend.disconnected_tunnels
    assert adopted_uuid not in backend.deleted_tunnels
    assert backend.tunnels[adopted_uuid]["deleted_at"] is None
    remaining_ingress = backend.tunnel_configs[adopted_uuid]["config"]["ingress"]
    assert unrelated_rule in remaining_ingress
    assert not any(r.get("hostname") == HOSTNAME for r in remaining_ingress)
    _assert_no_canaries(res)


def test_cmd_teardown_offline_preserves_local_denial_and_marks_cleanup_pending(
    actions_home: Path, monkeypatch: pytest.MonkeyPatch
):
    backend = FakeCloudflareBackend()
    monkeypatch.setenv("CLOUDFLARE_API_TOKEN", CF_CANARY_TOKEN)
    cmd_setup(
        "cf-off",
        provider="cloudflare",
        hostname_base="yorko.io",
        approved_email=APPROVED_EMAIL,
        api_client_factory=backend.client_factory(),
        detector=_supported_cloudflared,
    )
    conn = store.load_connection("cf-off")
    assert conn is not None

    record = _create_profile(
        "off-prof",
        connection="cf-off",
        provider="cloudflare",
        auth_mode="cloudflare-access",
    )
    _provision_real_cf_session(backend, record, conn, leave_crashed=False)

    # Simulate offline provider during teardown!
    backend.offline = True
    with pytest.raises(ExposureCliError) as exc_info:
        cmd_teardown("off-prof", api_client_factory=backend.client_factory())
    err = exc_info.value
    assert err.retryable is True
    assert "reconcile" in (err.next_action or "")
    assert "teardown" in (err.next_action or "")
    _assert_no_canaries(err.to_receipt())

    # ProfileRecord retained for retry; ActivationRecord marked cleanup_pending with local denial!
    assert store.load_profile("off-prof") is not None
    act = store.load_activation("off-prof")
    assert act is not None
    assert act.phase == "cleanup_pending"
    assert act.cleanup_receipt is not None
    assert act.cleanup_receipt.local_denied_at is not None
    assert act.cleanup_receipt.pending_steps
    assert act.cleanup_receipt.remediation

    # Once back online, retry succeeds cleanly!
    backend.offline = False
    retry_res = cmd_teardown("off-prof", api_client_factory=backend.client_factory())
    assert retry_res["state"] == "destroyed"
    assert store.load_profile("off-prof") is None
    _assert_no_canaries(retry_res)


# ---------------------------------------------------------------------------
# 9. Secret redaction & stderr diagnostic guarantees
# ---------------------------------------------------------------------------


def test_format_receipt_redacts_secrets_and_diagnostics_write_to_stderr():
    leaked_dict = {
        "schema_version": 1,
        "command": "expose status",
        "ok": True,
        "api_token": CF_CANARY_TOKEN,
        "secret": STATIC_CANARY_SECRET,
        "nested": {
            "bearer": CONTROL_CANARY_SECRET,
            "authorization": f"Bearer {CONNECTOR_CANARY_TOKEN}",
        },
        "message": f"Authorization: Bearer {CF_CANARY_TOKEN}",
    }
    json_out = format_receipt(leaked_dict, as_json=True)
    human_out = format_receipt(leaked_dict, as_json=False)
    for canary in ALL_CANARIES:
        assert canary not in json_out
        assert canary not in human_out
    parsed = json.loads(json_out)
    assert parsed["api_token"] == "[REDACTED]"
    assert parsed["secret"] == "[REDACTED]"
    assert parsed["nested"]["bearer"] == "[REDACTED]"
    assert parsed["nested"]["authorization"] == "[REDACTED]"

    buf = io.StringIO()
    emit_diagnostic(f"Authorization: Bearer {CF_CANARY_TOKEN}", stream=buf)
    assert CF_CANARY_TOKEN not in buf.getvalue()
    assert "[REDACTED]" in buf.getvalue()


def test_boundary_errors_token_file_security_update_loader_reconcile_live_and_static_teardown(
    actions_home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    # 1. Conflicting --token-file and --token-env refused.
    tok_file = tmp_path / "tok.secret"
    tok_file.write_text(CF_CANARY_TOKEN, encoding="utf-8")
    if os.name != "nt":
        os.chmod(tok_file, 0o600)
    with pytest.raises(ExposureCliError) as conflict_exc:
        cmd_setup(
            "cf-conflict",
            provider="cloudflare",
            hostname_base="mcp.yorko.io",
            token_file=tok_file,
            token_env="CLOUDFLARE_API_TOKEN",
            detector=_supported_cloudflared,
        )
    assert conflict_exc.value.error_code == "conflicting_token_sources"

    # 2. World-readable token file refused on POSIX.
    if os.name != "nt":
        bad_tok = tmp_path / "world.secret"
        bad_tok.write_text(CF_CANARY_TOKEN, encoding="utf-8")
        os.chmod(bad_tok, 0o644)
        with pytest.raises(ExposureCliError) as perms_exc:
            cmd_setup(
                "cf-perms",
                provider="cloudflare",
                hostname_base="mcp.yorko.io",
                token_file=bad_tok,
                detector=_supported_cloudflared,
            )
        assert perms_exc.value.error_code == "invalid_token_file"
        _assert_no_canaries(perms_exc.value.to_receipt())

    # 3. Opt-in installer without verification hash/URL refused.
    with pytest.raises(ExposureCliError) as inst_exc:
        cmd_setup(
            "cf-bad-inst",
            provider="cloudflare",
            hostname_base="mcp.yorko.io",
            install_cloudflared_opt_in=True,
            cloudflared_url="https://example.com/cloudflared",
        )
    assert inst_exc.value.error_code == "missing_install_verification"

    # 4. cmd_status(None) with no native profiles falls back read-only to legacy tunnel.
    snap = _snapshot_tree(actions_home)
    empty_status = cmd_status()
    assert empty_status["profiles"] == []
    assert "legacy_tunnel" in empty_status
    assert _snapshot_tree(actions_home) == snap

    # 5. cmd_update with catalog_loader and select_capabilities.
    _create_profile(
        "loader-prof",
        provider="static",
        auth_mode="static-bearer",
        capabilities=[_pin("a_tool", "a")],
    )
    loaded = cmd_update(
        "loader-prof",
        select_capabilities=["b_tool"],
        approve_diff=True,
        catalog_loader=lambda _rec, names: [_pin(name, "b") for name in (names or [])],
    )
    assert loaded["applied"] is True
    assert [p["name"] for p in loaded["capabilities"]] == ["b_tool"]

    # 6. cmd_reconcile refuses if owner process is alive.
    me = psutil.Process(os.getpid())
    store.save_activation(
        store.ActivationRecord(
            activation_id="act-alive-rec",
            profile="loader-prof",
            generation=1,
            phase="active",
            pid=me.pid,
            process_created=me.create_time(),
            listen_port=8090,
        )
    )
    with pytest.raises(ExposureCliError) as alive_exc:
        cmd_reconcile("loader-prof")
    assert alive_exc.value.error_code == "owner_process_alive"

    # 7. Static provider teardown removes secret_ref and profile cleanly without Cloudflare creds.
    static_secret = store.write_private_secret("static-td-bearer", STATIC_CANARY_SECRET)
    _create_profile(
        "static-td",
        provider="static",
        auth_mode="static-bearer",
        secret_ref=str(static_secret),
    )
    td = cmd_teardown("static-td")
    assert td["state"] == "destroyed"
    assert not static_secret.exists()
    assert store.load_profile("static-td") is None
    _assert_no_canaries(td)

    # 8. Cloudflare teardown with missing credentials marks cleanup_pending & preserves profile.
    backend = FakeCloudflareBackend()
    monkeypatch.setenv("CLOUDFLARE_API_TOKEN", CF_CANARY_TOKEN)
    cmd_setup(
        "cf-nocred",
        provider="cloudflare",
        hostname_base="yorko.io",
        approved_email=APPROVED_EMAIL,
        api_client_factory=backend.client_factory(),
        detector=_supported_cloudflared,
    )
    conn = store.load_connection("cf-nocred")
    assert conn is not None
    rec = _create_profile(
        "nocred-prof",
        connection="cf-nocred",
        provider="cloudflare",
        auth_mode="cloudflare-access",
    )
    _provision_real_cf_session(backend, rec, conn, leave_crashed=False)
    monkeypatch.delenv("CLOUDFLARE_API_TOKEN", raising=False)
    with pytest.raises(ExposureCliError) as nocred_exc:
        cmd_teardown("nocred-prof", api_client_factory=backend.client_factory())
    assert nocred_exc.value.error_code == "missing_cloudflare_token"
    assert nocred_exc.value.retryable is True
    assert store.load_profile("nocred-prof") is not None
    act = store.load_activation("nocred-prof")
    assert act is not None and act.phase == "cleanup_pending"
    _assert_no_canaries(nocred_exc.value.to_receipt())
