"""Contract tests for Cloudflare REST API v4 client, control plane, and discovery probes."""

from __future__ import annotations

import asyncio
import json
import subprocess
import sys
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from urllib.parse import parse_qs

import httpx2
import pytest
from action_server_tests.test_community_expose import _FakeProvider

from actions.server._community_expose import TunnelManager, TunnelProvider
from actions.server._exposure_cloudflare import (
    CloudflareApiClient,
    CloudflareApiError,
    CloudflareControlPlane,
    export_nonsecret_plan,
    import_nonsecret_plan,
    probe_public_endpoint,
)
from actions.server._exposure_connector import CloudflaredInfo
from actions.server._exposure_reconcile import ExposureSession

ACCOUNT_ID = "acc1234567890abcdef1234567890abcd"
ZONE_ID = "zone1234567890abcdef1234567890abc"
BINDING = "a" * 64
HOSTNAME = "mcp-test.yorko.io"
API_TOKEN = "cf_secret_canary_token_987654321"


def _make_connector(public_url: str = f"https://{HOSTNAME}") -> TunnelManager:
    class _LiveProvider(_FakeProvider):
        async def start(self, port: int):
            tunnel = await super().start(port)
            tunnel.public_url = public_url
            tunnel.process = SimpleNamespace(poll=lambda: None)
            return tunnel

    provider = _LiveProvider(TunnelProvider.CLOUDFLARE)
    manager = TunnelManager(preferred_provider=TunnelProvider.CLOUDFLARE)
    manager._providers = [provider]
    return manager


@dataclass
class FakeCloudflareState:
    """In-memory Cloudflare REST API v4 backend for deterministic MockTransport tests."""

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
    permission_groups: list[dict[str, Any]] = field(
        default_factory=lambda: [
            {"id": "pg-1", "name": "Cloudflare Tunnel Write"},
            {"id": "pg-2", "name": "Access: Apps and Policies Write"},
            {"id": "pg-3", "name": "DNS Write"},
        ]
    )
    tunnels: dict[str, dict[str, Any]] = field(default_factory=dict)
    tunnel_configs: dict[str, dict[str, Any]] = field(default_factory=dict)
    tunnel_tokens: dict[str, str] = field(default_factory=dict)
    policies: dict[str, dict[str, Any]] = field(default_factory=dict)
    apps: dict[str, dict[str, Any]] = field(default_factory=dict)
    dns_records: dict[str, dict[str, Any]] = field(default_factory=dict)
    revoked_apps: list[str] = field(default_factory=list)
    rotated_tunnels: list[str] = field(default_factory=list)
    disconnected_tunnels: list[str] = field(default_factory=list)
    calls: list[tuple[str, str]] = field(default_factory=list)
    deny_paths: set[str] = field(default_factory=set)
    fail_after_commit: tuple[str, str] | None = None
    token_status: str = "active"
    echo_token_on_error: bool = False

    def __post_init__(self) -> None:
        # Seed unrelated resources that must NEVER be modified or deleted.
        self.tunnels["unrelated-tunnel-id"] = {
            "id": "unrelated-tunnel-id",
            "name": "other-service-tunnel",
            "config_src": "cloudflare",
            "status": "healthy",
            "connections": [{"id": "conn-unrelated"}],
            "metadata": {},
            "deleted_at": None,
        }
        self.policies["unrelated-policy-id"] = {
            "id": "unrelated-policy-id",
            "name": "other-team-policy",
            "decision": "allow",
            "include": [{"email": {"email": "other@example.com"}}],
        }
        self.apps["unrelated-app-id"] = {
            "id": "unrelated-app-id",
            "name": "other-app",
            "type": "self_hosted",
            "domain": "other.yorko.io",
            "aud": "unrelated-aud",
            "policies": [{"id": "unrelated-policy-id"}],
        }
        self.dns_records["unrelated-dns-id"] = {
            "id": "unrelated-dns-id",
            "type": "CNAME",
            "proxied": True,
            "name": "other.yorko.io",
            "content": "unrelated-tunnel-id.cfargotunnel.com",
            "comment": "managed-elsewhere",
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

    def _maybe_inject_commit_loss(self, op_key: tuple[str, str]) -> None:
        if self.fail_after_commit == op_key:
            self.fail_after_commit = None
            raise httpx2.ReadTimeout("simulated timeout after server commit")

    def handler(self, request: httpx2.Request) -> httpx2.Response:
        auth = request.headers.get("authorization", "")
        if auth != f"Bearer {API_TOKEN}":
            msg = (
                f"Invalid token {auth}" if self.echo_token_on_error else "Invalid token"
            )
            return self._err(401, 10000, msg)

        path = request.url.path.removeprefix("/client/v4")
        method = request.method.upper()
        query = {
            k: v[0] for k, v in parse_qs(request.url.query.decode("ascii")).items()
        }
        body: Any = (
            json.loads(request.content.decode("utf-8")) if request.content else None
        )
        self.calls.append((method, path))

        if path in self.deny_paths:
            msg = (
                f"Forbidden for {API_TOKEN}"
                if self.echo_token_on_error
                else "Forbidden"
            )
            return self._err(403, 10000, msg)

        # ---- Token & Preflight endpoints ----
        if method == "GET" and path == "/user/tokens/verify":
            return self._ok({"id": "tok-1", "status": self.token_status})

        if method == "GET" and path == "/user/tokens/permission_groups":
            return self._ok(self.permission_groups)

        if method == "GET" and path == "/accounts":
            return self._ok(self.accounts)

        if method == "GET" and path.startswith("/accounts/") and path.count("/") == 2:
            acct_id = path.split("/")[2]
            for acct in self.accounts:
                if acct["id"] == acct_id:
                    return self._ok(acct)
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
                return self._err(404, 11001, "Organization not configured")
            return self._ok(self.access_org)

        # ---- Tunnels ----
        tunnel_base = f"/accounts/{ACCOUNT_ID}/cfd_tunnel"
        if path == tunnel_base and method == "GET":
            name_filter = query.get("name")
            is_deleted = query.get("is_deleted")
            items = []
            for tunnel in self.tunnels.values():
                if is_deleted == "false" and tunnel.get("deleted_at"):
                    continue
                if name_filter and tunnel.get("name") != name_filter:
                    continue
                items.append(tunnel)
            return self._ok(items)

        if path == tunnel_base and method == "POST":
            tid = str(uuid.uuid4())
            tok = f"eyJ0dW5uZWxfaWQiOiJ7dGlkfSJ9.{tid}"
            obj = {
                "id": tid,
                "name": body["name"],
                "config_src": body.get("config_src", "cloudflare"),
                "status": "healthy",
                "connections": [{"id": f"conn-{tid[:8]}"}],
                "metadata": body.get("metadata", {}),
                "token": tok,
                "deleted_at": None,
            }
            self.tunnels[tid] = obj
            self.tunnel_configs[tid] = {"config": {"ingress": []}}
            self.tunnel_tokens[tid] = tok
            self._maybe_inject_commit_loss(("POST", "tunnel"))
            return self._ok(obj)

        if path.startswith(tunnel_base + "/"):
            rest = path[len(tunnel_base) + 1 :]
            parts = rest.split("/")
            tid = parts[0]
            if len(parts) == 1:
                if method == "GET":
                    t = self.tunnels.get(tid)
                    if not t or t.get("deleted_at"):
                        return self._err(404, 1003, "Tunnel not found")
                    return self._ok(t)
                if method == "PATCH":
                    t = self.tunnels.get(tid)
                    if not t:
                        return self._err(404, 1003, "Tunnel not found")
                    self.rotated_tunnels.append(tid)
                    self._maybe_inject_commit_loss(("PATCH", "tunnel"))
                    return self._ok(t)
                if method == "DELETE":
                    t = self.tunnels.get(tid)
                    if not t:
                        return self._err(404, 1003, "Tunnel not found")
                    t["deleted_at"] = "2026-12-19T00:00:00Z"
                    self._maybe_inject_commit_loss(("DELETE", "tunnel"))
                    return self._ok(t)
            elif len(parts) == 2 and parts[1] == "token" and method == "GET":
                if tid not in self.tunnel_tokens:
                    return self._err(404, 1003, "Token not found")
                return self._ok(self.tunnel_tokens[tid])
            elif len(parts) == 2 and parts[1] == "connections" and method == "DELETE":
                t = self.tunnels.get(tid)
                if not t:
                    return self._err(404, 1003, "Tunnel not found")
                t["connections"] = []
                self.disconnected_tunnels.append(tid)
                self._maybe_inject_commit_loss(("DELETE", "connections"))
                return self._ok({})
            elif len(parts) == 2 and parts[1] == "configurations":
                if tid not in self.tunnels:
                    return self._err(404, 1003, "Tunnel not found")
                if method == "GET":
                    return self._ok(
                        self.tunnel_configs.get(tid, {"config": {"ingress": []}})
                    )
                if method == "PUT":
                    old_ingress = (
                        self.tunnel_configs.get(tid, {})
                        .get("config", {})
                        .get("ingress", [])
                    )
                    new_ingress = body.get("config", {}).get("ingress", [])
                    op = (
                        "ingress_create"
                        if len(new_ingress) >= len(old_ingress)
                        else "ingress_remove"
                    )
                    self.tunnel_configs[tid] = {"config": body["config"]}
                    self._maybe_inject_commit_loss(("PUT", op))
                    return self._ok(self.tunnel_configs[tid])

        # ---- Reusable Access Policies ----
        policy_base = f"/accounts/{ACCOUNT_ID}/access/policies"
        if path == policy_base and method == "GET":
            return self._ok(list(self.policies.values()))
        if path == policy_base and method == "POST":
            pid = str(uuid.uuid4())
            obj = {
                "id": pid,
                "name": body["name"],
                "decision": body["decision"],
                "include": body["include"],
            }
            self.policies[pid] = obj
            self._maybe_inject_commit_loss(("POST", "policy"))
            return self._ok(obj)
        if path.startswith(policy_base + "/"):
            pid = path[len(policy_base) + 1 :]
            if method == "GET":
                pol = self.policies.get(pid)
                return (
                    self._ok(pol) if pol else self._err(404, 11002, "Policy not found")
                )
            if method == "DELETE":
                if pid not in self.policies:
                    return self._err(404, 11002, "Policy not found")
                del self.policies[pid]
                self._maybe_inject_commit_loss(("DELETE", "policy"))
                return self._ok({"id": pid})

        # ---- Access Applications ----
        app_base = f"/accounts/{ACCOUNT_ID}/access/apps"
        if path == app_base and method == "GET":
            return self._ok(list(self.apps.values()))
        if path == app_base and method == "POST":
            aid = str(uuid.uuid4())
            obj = {
                "id": aid,
                "aud": f"aud-{aid.replace('-', '')}",
                "type": body["type"],
                "name": body["name"],
                "domain": body["domain"],
                "policies": body["policies"],
                "oauth_configuration": body["oauth_configuration"],
            }
            self.apps[aid] = obj
            self._maybe_inject_commit_loss(("POST", "application"))
            return self._ok(obj)
        if path.startswith(app_base + "/"):
            rest = path[len(app_base) + 1 :]
            parts = rest.split("/")
            aid = parts[0]
            if len(parts) == 1:
                if method == "GET":
                    app = self.apps.get(aid)
                    return (
                        self._ok(app) if app else self._err(404, 11003, "App not found")
                    )
                if method == "DELETE":
                    if aid not in self.apps:
                        return self._err(404, 11003, "App not found")
                    del self.apps[aid]
                    self._maybe_inject_commit_loss(("DELETE", "application"))
                    return self._ok({"id": aid})
            elif len(parts) == 2 and parts[1] == "revoke_tokens" and method == "POST":
                if aid not in self.apps:
                    return self._err(404, 11003, "App not found")
                self.revoked_apps.append(aid)
                self._maybe_inject_commit_loss(("POST", "revoke_tokens"))
                return self._ok({})

        # ---- DNS Records ----
        dns_base = f"/zones/{ZONE_ID}/dns_records"
        if path == dns_base and method == "GET":
            name_filter = query.get("name")
            items = [
                r
                for r in self.dns_records.values()
                if not name_filter or r["name"] == name_filter
            ]
            return self._ok(items)
        if path == dns_base and method == "POST":
            rid = uuid.uuid4().hex
            obj = {
                "id": rid,
                "type": body["type"],
                "proxied": body["proxied"],
                "name": body["name"],
                "content": body["content"],
                "comment": body.get("comment", ""),
            }
            self.dns_records[rid] = obj
            self._maybe_inject_commit_loss(("POST", "dns"))
            return self._ok(obj)
        if path.startswith(dns_base + "/"):
            rid = path[len(dns_base) + 1 :]
            if method == "GET":
                rec = self.dns_records.get(rid)
                return (
                    self._ok(rec)
                    if rec
                    else self._err(404, 81044, "DNS record not found")
                )
            if method == "DELETE":
                if rid not in self.dns_records:
                    return self._err(404, 81044, "DNS record not found")
                del self.dns_records[rid]
                self._maybe_inject_commit_loss(("DELETE", "dns"))
                return self._ok({"id": rid})

        return self._err(404, 9999, f"Unhandled mock route: {method} {path}")


def _make_client(state: FakeCloudflareState, **kwargs: Any) -> CloudflareApiClient:
    return CloudflareApiClient(
        API_TOKEN,
        transport=httpx2.MockTransport(state.handler),
        **kwargs,
    )


def _make_control(
    client: CloudflareApiClient,
    *,
    hostname: str = HOSTNAME,
    allow_any_on_loopback: bool = False,
    adopted_tunnel_id: str | None = None,
) -> CloudflareControlPlane:
    return CloudflareControlPlane(
        client,
        account_id=ACCOUNT_ID,
        zone_id=ZONE_ID,
        profile="mcp-prod",
        hostname=hostname,
        listen_port=8912,
        approved_email="josh@yorko.io",
        allowed_redirect_uris=("http://127.0.0.1:45678/callback",),
        allow_any_on_loopback=allow_any_on_loopback,
        adopted_tunnel_id=adopted_tunnel_id,
    )


# ---- Client safety & Preflight tests ----


def test_client_enforces_https_redacts_token_and_bounds_response():
    with pytest.raises(ValueError, match="HTTPS"):
        CloudflareApiClient(
            API_TOKEN, api_base_url="http://api.cloudflare.com/client/v4"
        )

    # Loopback HTTP allowed only with explicit opt-in
    c = CloudflareApiClient(
        API_TOKEN,
        api_base_url="http://127.0.0.1:9999/client/v4",
        allow_loopback_http=True,
    )
    assert API_TOKEN not in repr(c)

    # Error never echoes bearer token even if upstream reflects it
    state = FakeCloudflareState(
        deny_paths={"/user/tokens/verify"}, echo_token_on_error=True
    )

    async def exercise():
        async with _make_client(state) as client:
            with pytest.raises(CloudflareApiError) as exc_info:
                await client.preflight(hostname_base=HOSTNAME)
            assert API_TOKEN not in str(exc_info.value)
            assert "[REDACTED]" in str(exc_info.value)

        # Oversized response is refused
        big_transport = httpx2.MockTransport(
            lambda _req: httpx2.Response(200, content=b"{" + b"a" * 2048 + b"}")
        )
        async with CloudflareApiClient(
            API_TOKEN, max_response_bytes=512, transport=big_transport
        ) as bounded:
            with pytest.raises(CloudflareApiError) as exc_big:
                await bounded._request("GET", "/user/tokens/verify")
            assert exc_big.value.code == "response_too_large"

        # Redirect is refused (follow_redirects=False)
        redir_transport = httpx2.MockTransport(
            lambda _req: httpx2.Response(
                302, headers={"location": "https://evil.example/steal"}
            )
        )
        async with CloudflareApiClient(
            API_TOKEN, transport=redir_transport
        ) as redir_client:
            with pytest.raises(CloudflareApiError) as exc_redir:
                await redir_client._request("GET", "/user/tokens/verify")
            assert exc_redir.value.code == "unexpected_redirect"

    asyncio.run(exercise())


def test_preflight_happy_path_and_never_mutates(monkeypatch):
    state = FakeCloudflareState()
    monkeypatch.setattr(
        "actions.server._exposure_cloudflare.detect_cloudflared",
        lambda _path=None: CloudflaredInfo(
            path=Path("/usr/bin/cloudflared"),
            version="2025.4.0",
            version_tuple=(2025, 4, 0),
            supported=True,
            arch="x64",
            remediation=None,
        ),
    )

    async def exercise():
        async with _make_client(state) as client:
            res = await client.preflight(hostname_base=HOSTNAME)
            assert res.ok is True
            assert res.account_id == ACCOUNT_ID
            assert res.zone_id == ZONE_ID
            assert res.zone_name == "yorko.io"
            assert res.team_domain == "https://yorko-team.cloudflareaccess.com"
            assert res.entitlement_status == "ready"
            assert res.missing_permissions == ()
            assert all(method == "GET" for method, _ in state.calls)

    asyncio.run(exercise())


def test_preflight_refuses_multiple_accounts_without_selection():
    state = FakeCloudflareState(
        accounts=[
            {"id": ACCOUNT_ID, "name": "Primary"},
            {"id": "acc222222222222222222222222222222", "name": "Secondary"},
        ]
    )

    async def exercise():
        async with _make_client(state) as client:
            with pytest.raises(CloudflareApiError) as exc_info:
                await client.preflight(hostname_base=HOSTNAME)
            assert exc_info.value.code == "multiple_accounts"
            assert "Primary" in (exc_info.value.remediation or "")
            assert "Secondary" in (exc_info.value.remediation or "")

    asyncio.run(exercise())


def test_preflight_reports_missing_permissions_and_never_auto_enrolls_access(
    monkeypatch,
):
    state = FakeCloudflareState(
        access_org=None,
        deny_paths={
            f"/accounts/{ACCOUNT_ID}/access/apps",
            f"/zones/{ZONE_ID}/dns_records",
        },
    )
    monkeypatch.setattr(
        "actions.server._exposure_cloudflare.detect_cloudflared",
        lambda _path=None: CloudflaredInfo(
            path=Path("/usr/bin/cloudflared"),
            version="2025.4.0",
            version_tuple=(2025, 4, 0),
            supported=True,
            arch="x64",
        ),
    )

    async def exercise():
        async with _make_client(state) as client:
            res = await client.preflight(hostname_base=HOSTNAME)
            assert res.ok is False
            assert res.entitlement_status == "access_org_not_configured"
            assert res.team_domain is None
            assert "Account:Access: Apps and Policies:Edit" in res.missing_permissions
            assert "Zone:DNS:Edit" in res.missing_permissions
            assert any(
                "auto-enrolled" in r or "auto-enroll" in r for r in res.remediation
            )
            # Strictly read-only: NEVER calls POST/PUT/DELETE!
            assert all(method == "GET" for method, _ in state.calls)

    asyncio.run(exercise())


# ---- Dedicated Tunnel Lifecycle & Ordering ----


def test_dedicated_tunnel_full_publish_and_fail_closed_destroy_order(
    tmp_path: Path, monkeypatch
):
    monkeypatch.setenv("ACTIONS_HOME", str(tmp_path / "home"))
    state = FakeCloudflareState()
    forgotten = []

    async def exercise():
        async with _make_client(state) as client:
            control = CloudflareControlPlane(
                client,
                account_id=ACCOUNT_ID,
                zone_id=ZONE_ID,
                profile="mcp-prod",
                hostname=HOSTNAME,
                listen_port=8912,
                approved_email="josh@yorko.io",
                allowed_redirect_uris=("http://127.0.0.1:45678/callback",),
                on_forget_connector=lambda: forgotten.append(True),
            )
            session = ExposureSession(
                _make_connector(),
                control,
                profile="mcp-prod",
                endpoint=f"https://{HOSTNAME}/mcp",
                binding=BINDING,
                port=8912,
            )
            await session.activate(create=True)

            # Verify create write order: tunnel -> policy -> application -> ingress -> dns
            write_calls = [
                (m, p)
                for m, p in state.calls
                if m in ("POST", "PUT", "PATCH", "DELETE")
            ]
            assert [m for m, _ in write_calls] == [
                "POST",
                "POST",
                "POST",
                "PUT",
                "POST",
            ]
            assert write_calls[0][1].endswith("/cfd_tunnel")
            assert write_calls[1][1].endswith("/access/policies")
            assert write_calls[2][1].endswith("/access/apps")
            assert write_calls[3][1].endswith("/configurations")
            assert write_calls[4][1].endswith("/dns_records")

            # Verify application OAuth DCR defaults (N2.5: loopback disabled by default)
            assert control.application_id is not None
            assert control.application_aud is not None
            app = state.apps[control.application_id]
            dcr = app["oauth_configuration"]["dynamic_client_registration"]
            assert dcr["enabled"] is True
            assert dcr["allow_any_on_localhost"] is False
            assert dcr["allow_any_on_loopback"] is False
            assert dcr["allowed_uris"] == ["http://127.0.0.1:45678/callback"]

            # Verify ingress exact rule + catch-all
            assert control.tunnel_id is not None
            ingress = state.tunnel_configs[control.tunnel_id]["config"]["ingress"]
            assert ingress == [
                {
                    "hostname": HOSTNAME,
                    "path": "^/mcp$",
                    "service": "http://127.0.0.1:8912",
                },
                {"service": "http_status:404"},
            ]

            # Verify DNS CNAME comment tag
            assert control.dns_record_id is not None
            dns = state.dns_records[control.dns_record_id]
            assert dns["type"] == "CNAME" and dns["proxied"] is True
            assert dns["content"] == f"{control.tunnel_id}.cfargotunnel.com"
            assert dns["comment"].startswith("actions-runtime:")
            assert dns["comment"].endswith(f":{BINDING[:16]}")

            # Check cleanup receipt before destroy
            pre_receipt = session.cleanup_receipt()
            assert pre_receipt["local_denied"] is False
            assert pre_receipt["connector_retired"] is False
            assert pre_receipt["app_tokens_revoked"] is False

            # Destroy and verify exact fail-closed teardown order
            state.calls.clear()
            await session.destroy()

            destroy_writes = [
                (m, p)
                for m, p in state.calls
                if m in ("POST", "PUT", "PATCH", "DELETE")
            ]
            # Order: DELETE dns -> PUT ingress -> PATCH tunnel (invalidate) -> DELETE connections
            #        -> DELETE tunnel -> POST revoke_tokens -> DELETE app -> DELETE policy
            assert len(destroy_writes) == 8
            assert (
                destroy_writes[0][0] == "DELETE"
                and "/dns_records/" in destroy_writes[0][1]
            )
            assert destroy_writes[1][0] == "PUT" and destroy_writes[1][1].endswith(
                "/configurations"
            )
            assert (
                destroy_writes[2][0] == "PATCH"
                and "/cfd_tunnel/" in destroy_writes[2][1]
            )
            assert destroy_writes[3][0] == "DELETE" and destroy_writes[3][1].endswith(
                "/connections"
            )
            assert (
                destroy_writes[4][0] == "DELETE"
                and "/cfd_tunnel/" in destroy_writes[4][1]
            )
            assert destroy_writes[5][0] == "POST" and destroy_writes[5][1].endswith(
                "/revoke_tokens"
            )
            assert (
                destroy_writes[6][0] == "DELETE"
                and "/access/apps/" in destroy_writes[6][1]
            )
            assert (
                destroy_writes[7][0] == "DELETE"
                and "/access/policies/" in destroy_writes[7][1]
            )
            assert forgotten == [True]
            assert control.connector_token is None

            # Verify cleanup receipt after destroy
            post_receipt = session.cleanup_receipt()
            assert post_receipt["phase"] == "destroyed"
            assert post_receipt["local_denied"] is True
            assert post_receipt["connector_retired"] is True
            assert post_receipt["app_tokens_revoked"] is True
            assert post_receipt["remaining"] == []
            assert post_receipt["cleanup_pending"] is False

            # Unrelated objects are 100% untouched
            assert "unrelated-tunnel-id" in state.tunnels
            assert state.tunnels["unrelated-tunnel-id"]["deleted_at"] is None
            assert "unrelated-policy-id" in state.policies
            assert "unrelated-app-id" in state.apps
            assert "unrelated-dns-id" in state.dns_records

    asyncio.run(exercise())


# ---- A10 Fault Injection after EVERY Single Write Step ----


@pytest.mark.parametrize(
    "fault",
    [
        ("POST", "tunnel"),
        ("POST", "policy"),
        ("POST", "application"),
        ("PUT", "ingress_create"),
        ("POST", "dns"),
        ("DELETE", "dns"),
        ("PUT", "ingress_remove"),
        ("PATCH", "tunnel"),
        ("DELETE", "connections"),
        ("DELETE", "tunnel"),
        ("POST", "revoke_tokens"),
        ("DELETE", "application"),
        ("DELETE", "policy"),
    ],
)
def test_fault_injection_after_every_cloudflare_write_step(
    tmp_path: Path, monkeypatch, fault: tuple[str, str]
):
    monkeypatch.setenv("ACTIONS_HOME", str(tmp_path / "home"))
    state = FakeCloudflareState()
    is_create_fault = fault in (
        ("POST", "tunnel"),
        ("POST", "policy"),
        ("POST", "application"),
        ("PUT", "ingress_create"),
        ("POST", "dns"),
    )

    async def exercise():
        async with _make_client(state) as client:
            if is_create_fault:
                state.fail_after_commit = fault
                s1 = ExposureSession(
                    _make_connector(),
                    _make_control(client),
                    profile="mcp-prod",
                    endpoint=f"https://{HOSTNAME}/mcp",
                    binding=BINDING,
                    port=8912,
                )
                with pytest.raises(CloudflareApiError) as exc_info:
                    await s1.activate(create=True)
                assert exc_info.value.retryable is True
                assert not s1.manager.is_active

                # Fresh session & fresh control plane resume without duplicating resources!
                s2 = ExposureSession(
                    _make_connector(),
                    _make_control(client),
                    profile="mcp-prod",
                    endpoint=f"https://{HOSTNAME}/mcp",
                    binding=BINDING,
                    port=8912,
                )
                await s2.activate(create=False)
                assert s2.admitted()
                await s2.destroy()
            else:
                s1 = ExposureSession(
                    _make_connector(),
                    _make_control(client),
                    profile="mcp-prod",
                    endpoint=f"https://{HOSTNAME}/mcp",
                    binding=BINDING,
                    port=8912,
                )
                await s1.activate(create=True)
                state.fail_after_commit = fault
                with pytest.raises(CloudflareApiError) as exc_info:
                    await s1.destroy()
                assert exc_info.value.retryable is True
                assert not s1.manager.is_active
                assert s1.status()["cleanup_pending"] is True

                # Fresh session & fresh control plane finish destroy cleanly!
                s2 = ExposureSession(
                    _make_connector(),
                    _make_control(client),
                    profile="mcp-prod",
                    endpoint=f"https://{HOSTNAME}/mcp",
                    binding=BINDING,
                    port=8912,
                )
                await s2.destroy()
                assert s2.status()["phase"] == "destroyed"

            # Verify zero leaked managed objects and unrelated objects untouched
            assert list(state.dns_records.keys()) == ["unrelated-dns-id"]
            assert list(state.apps.keys()) == ["unrelated-app-id"]
            assert list(state.policies.keys()) == ["unrelated-policy-id"]
            active_tunnels = [
                tid for tid, t in state.tunnels.items() if not t.get("deleted_at")
            ]
            assert active_tunnels == ["unrelated-tunnel-id"]

    asyncio.run(exercise())


# ---- Drift, Conflict, and Policy-in-Use Refusals ----


def test_drift_refusal_preserves_access_protection(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("ACTIONS_HOME", str(tmp_path / "home"))
    state = FakeCloudflareState()

    async def exercise():
        async with _make_client(state) as client:
            control = _make_control(client)
            session = ExposureSession(
                _make_connector(),
                control,
                profile="mcp-prod",
                endpoint=f"https://{HOSTNAME}/mcp",
                binding=BINDING,
                port=8912,
            )
            await session.activate(create=True)
            assert control.dns_record_id is not None
            # Mutate DNS comment externally -> drift!
            original_comment = state.dns_records[control.dns_record_id]["comment"]
            state.dns_records[control.dns_record_id]["comment"] = "hijacked"
            with pytest.raises(RuntimeError, match="Unverified|disagree"):
                await session.destroy()
            # Access app & policy remain intact!
            assert control.application_id in state.apps
            assert control.policy_id in state.policies

            # Restore and verify clean teardown
            state.dns_records[control.dns_record_id]["comment"] = original_comment
            await session.destroy()
            assert session.status()["phase"] == "destroyed"

    asyncio.run(exercise())


def test_dns_conflict_and_policy_in_use_are_refused(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("ACTIONS_HOME", str(tmp_path / "home"))
    state = FakeCloudflareState()
    state.dns_records["existing-live"] = {
        "id": "existing-live",
        "type": "A",
        "proxied": True,
        "name": HOSTNAME,
        "content": "203.0.113.10",
        "comment": "live-production-app",
    }

    async def exercise():
        async with _make_client(state) as client:
            control = _make_control(client)
            session = ExposureSession(
                _make_connector(),
                control,
                profile="mcp-prod",
                endpoint=f"https://{HOSTNAME}/mcp",
                binding=BINDING,
                port=8912,
            )
            with pytest.raises(CloudflareApiError) as exc_info:
                await session.activate(create=True)
            assert exc_info.value.code == "dns_conflict"
            assert state.dns_records["existing-live"]["content"] == "203.0.113.10"

            # Also verify policy deletion refuses if another app references it
            assert control.policy_id is not None
            state.apps["unrelated-app-id"]["policies"].append({"id": control.policy_id})
            policy_resource = await control.read("policy", control.policy_id)
            assert policy_resource is not None
            with pytest.raises(CloudflareApiError) as pol_exc:
                await control.remove(policy_resource)
            assert pol_exc.value.code == "policy_in_use"
            assert control.policy_id in state.policies

    asyncio.run(exercise())


# ---- Persistent Mode & Crash Recovery ----


def test_persistent_mode_and_crashed_owner_recovery(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("ACTIONS_HOME", str(tmp_path / "home"))
    state = FakeCloudflareState()

    async def exercise():
        async with _make_client(state) as client:
            session = ExposureSession(
                _make_connector(),
                _make_control(client),
                profile="mcp-prod",
                endpoint=f"https://{HOSTNAME}/mcp",
                binding=BINDING,
                port=8912,
                operation_timeout=60.0,
            )
            # Conflict: persistent=True + finite ttl is rejected
            with pytest.raises(ValueError, match="Cannot combine persistent"):
                await session.activate(create=True, ttl=60, persistent=True)
            # Reject ttl=None when persistent=False
            with pytest.raises(ValueError, match="positive, finite"):
                await session.activate(create=True, ttl=None, persistent=False)

            # Valid persistent activation
            await session.activate(create=True, ttl=None, persistent=True)
            st = session.status()
            assert st["persistent"] is True
            assert st["expires"] is None
            assert st["cleanup_pending"] is False
            assert session.admitted() is True

            # Another session sees active live owner -> refuses crash recovery!
            contender = ExposureSession(
                _make_connector(),
                _make_control(client),
                profile="mcp-prod",
                endpoint=f"https://{HOSTNAME}/mcp",
                binding=BINDING,
                port=8912,
            )
            with pytest.raises(RuntimeError, match="still running"):
                contender.recover_crashed_owner()

            # Simulate owner process crash by spawning and reaping a short-lived PID
            dead = subprocess.Popen([sys.executable, "-c", "pass"])
            dead.wait(timeout=5)
            journal_path = tmp_path / "home" / "exposure-mcp-prod.json"
            raw = json.loads(journal_path.read_text(encoding="utf-8"))
            raw["owner_pid"] = dead.pid
            raw["owner_created"] = 1.0  # guaranteed mismatch / dead
            journal_path.write_text(json.dumps(raw), encoding="utf-8")

            # Cleanly stop original in-memory connector handle so test leaves no task
            await session._close_connector()

            receipt = await contender.reconcile_cleanup(destroy=True)
            assert receipt["phase"] == "destroyed"
            assert receipt["cleanup_pending"] is False
            assert receipt["local_denied"] is True

    asyncio.run(exercise())


# ---- Public Challenge & RFC 9728 / RFC 8414 Discovery Probe ----


def test_probe_public_endpoint_happy_fallback_and_failures():
    seen_paths: list[str] = []

    def happy_handler(request: httpx2.Request) -> httpx2.Response:
        seen_paths.append(request.url.path)
        assert request.url.path != "/config"
        if request.method == "POST" and request.url.path == "/mcp":
            return httpx2.Response(
                401,
                headers={
                    "WWW-Authenticate": f'Bearer resource_metadata="https://{HOSTNAME}/.well-known/oauth-protected-resource/mcp"'
                },
            )
        if request.url.path == "/.well-known/oauth-protected-resource/mcp":
            return httpx2.Response(
                200,
                json={
                    "resource": f"https://{HOSTNAME}/mcp",
                    "authorization_servers": [
                        "https://yorko-team.cloudflareaccess.com/cdn-cgi/access/sso/oidc/app123"
                    ],
                },
            )
        if (
            request.url.host == "yorko-team.cloudflareaccess.com"
            and request.url.path
            == "/.well-known/oauth-authorization-server/cdn-cgi/access/sso/oidc/app123"
        ):
            return httpx2.Response(
                200,
                json={
                    "issuer": "https://yorko-team.cloudflareaccess.com/cdn-cgi/access/sso/oidc/app123",
                    "authorization_endpoint": "https://yorko-team.cloudflareaccess.com/cdn-cgi/access/sso/oidc/app123/authorization",
                    "token_endpoint": "https://yorko-team.cloudflareaccess.com/cdn-cgi/access/sso/oidc/app123/token",
                    "registration_endpoint": "https://yorko-team.cloudflareaccess.com/cdn-cgi/access/sso/oidc/app123/register",
                },
            )
        return httpx2.Response(404)

    def fallback_and_unauth_ok_handler(request: httpx2.Request) -> httpx2.Response:
        if request.method == "POST" and request.url.path == "/mcp":
            return httpx2.Response(200, json={"result": "exposed-without-auth"})
        if request.url.path == "/.well-known/oauth-protected-resource/mcp":
            return httpx2.Response(404)
        if request.url.path == "/.well-known/oauth-protected-resource":
            return httpx2.Response(
                200,
                json={
                    "resource": f"https://{HOSTNAME}/mcp",
                    "authorization_servers": ["https://auth.yorko.io"],
                },
            )
        if request.url.path == "/.well-known/oauth-authorization-server":
            return httpx2.Response(
                200,
                json={
                    "issuer": f"https://{HOSTNAME}/mcp",  # collides with canonical endpoint!
                    "authorization_endpoint": "https://auth.yorko.io/same",
                    "token_endpoint": "https://auth.yorko.io/same",
                },
            )
        return httpx2.Response(404)

    async def exercise():
        res = await probe_public_endpoint(
            HOSTNAME, transport=httpx2.MockTransport(happy_handler)
        )
        assert res.ok is True
        assert res.challenge_status == 401
        assert res.unauthenticated_rejected is True
        assert res.www_authenticate is not None
        assert res.distinct_identities_ok is True
        assert res.prm_resource == f"https://{HOSTNAME}/mcp"
        assert res.authorization_endpoint != res.token_endpoint
        assert "/config" not in seen_paths

        bad = await probe_public_endpoint(
            HOSTNAME, transport=httpx2.MockTransport(fallback_and_unauth_ok_handler)
        )
        assert bad.ok is False
        assert bad.unauthenticated_rejected is False
        assert bad.distinct_identities_ok is False
        assert bad.prm_url is None
        assert len(bad.errors) >= 2

    asyncio.run(exercise())


# ---- Nonsecret Plan Import / Export ----


def test_nonsecret_plan_export_import_and_secret_rejection():
    exported = export_nonsecret_plan(
        profile="mcp-prod",
        account_id=ACCOUNT_ID,
        zone_id=ZONE_ID,
        team_domain="https://yorko-team.cloudflareaccess.com",
        hostname=HOSTNAME,
        tunnel_id="550e8400-e29b-41d4-a716-446655440000",
        app_id="app-12345",
        aud="aud-987654321",
        policy_id="pol-12345",
        dns_id="dns-12345",
    )
    imported = import_nonsecret_plan(exported)
    assert imported.owned is False
    assert imported.plan.hostname == HOSTNAME
    assert imported.plan.team_domain == "https://yorko-team.cloudflareaccess.com"
    assert all(owned is False for owned in imported.resource_ownership.values())
    assert set(imported.resource_ownership) == {
        "tunnel",
        "policy",
        "application",
        "ingress",
        "dns",
    }

    # Any secret field in imported JSON is rejected
    tampered = json.loads(exported)
    tampered["connector_token"] = "leak"
    with pytest.raises(ValueError, match="secret field"):
        import_nonsecret_plan(json.dumps(tampered))


def test_paginated_lookup_for_apps_policies_tunnels_and_policy_removal():
    intent = "0123456789abcdef0123456789abcdef"
    expected_name = f"actions-mcp-mcp-prod-{intent[:8]}"
    policy_id = "pol-page2-id"
    app_id = "app-page2-id"
    tunnel_id = "550e8400-e29b-41d4-a716-446655440099"
    pages_seen: dict[str, list[int]] = {}

    def _paginated_handler(request: httpx2.Request) -> httpx2.Response:
        path = request.url.path.removeprefix("/client/v4")
        query = {
            k: v[0] for k, v in parse_qs(request.url.query.decode("ascii")).items()
        }
        page = int(query.get("page", "1"))
        pages_seen.setdefault(path, []).append(page)

        if path == f"/accounts/{ACCOUNT_ID}/access/policies":
            items: list[dict[str, Any]]
            if page == 1:
                items = [
                    {
                        "id": "pol-p1",
                        "name": "other-pol",
                        "decision": "allow",
                        "include": [{"email": {"email": "other@yorko.io"}}],
                    }
                ]
            else:
                items = [
                    {
                        "id": policy_id,
                        "name": expected_name,
                        "decision": "allow",
                        "include": [{"email": {"email": "josh@yorko.io"}}],
                    }
                ]
            return httpx2.Response(
                200,
                json={
                    "success": True,
                    "errors": [],
                    "messages": [],
                    "result": items,
                    "result_info": {"page": page, "per_page": 1, "total_pages": 2},
                },
            )

        if path == f"/accounts/{ACCOUNT_ID}/access/apps":
            if page == 1:
                items = [
                    {
                        "id": "app-p1",
                        "name": "unrelated-app",
                        "type": "self_hosted",
                        "domain": "other.yorko.io",
                        "policies": ["unrelated-pol"],
                    }
                ]
            else:
                items = [
                    {
                        "id": app_id,
                        "aud": "aud-page2",
                        "name": expected_name,
                        "type": "self_hosted",
                        "domain": HOSTNAME,
                        "policies": [policy_id],
                        "oauth_configuration": {
                            "enabled": True,
                            "dynamic_client_registration": {
                                "enabled": True,
                                "allowed_uris": ["http://127.0.0.1:45678/callback"],
                            },
                        },
                    }
                ]
            return httpx2.Response(
                200,
                json={
                    "success": True,
                    "errors": [],
                    "messages": [],
                    "result": items,
                    "result_info": {"page": page, "per_page": 1, "total_pages": 2},
                },
            )

        if path == f"/accounts/{ACCOUNT_ID}/cfd_tunnel":
            if page == 1:
                items = [
                    {
                        "id": "tun-p1",
                        "name": "other-tunnel",
                        "config_src": "cloudflare",
                        "deleted_at": None,
                    }
                ]
            else:
                items = [
                    {
                        "id": tunnel_id,
                        "name": expected_name,
                        "config_src": "cloudflare",
                        "metadata": {"actions_runtime_binding": BINDING},
                        "deleted_at": None,
                    }
                ]
            # Test count/per_page fallback without total_pages
            return httpx2.Response(
                200,
                json={
                    "success": True,
                    "errors": [],
                    "messages": [],
                    "result": items if page <= 2 else [],
                    "result_info": {
                        "count": len(items) if page <= 2 else 0,
                        "per_page": 1,
                    },
                },
            )

        if path == "/accounts":
            return httpx2.Response(
                200,
                json={
                    "success": True,
                    "errors": [],
                    "messages": [],
                    "result": [{"id": f"acc-p{page}", "name": f"Acct {page}"}],
                    "result_info": {"page": page, "per_page": 1, "total_pages": 99},
                },
            )

        return httpx2.Response(404, json={"success": False, "errors": []})

    async def exercise():
        async with CloudflareApiClient(
            API_TOKEN, transport=httpx2.MockTransport(_paginated_handler)
        ) as client:
            control = _make_control(client)
            control.set_binding(BINDING)

            pol_hits = await control.find("policy", intent)
            assert len(pol_hits) == 1
            assert pol_hits[0].remote_id == policy_id
            assert pages_seen[f"/accounts/{ACCOUNT_ID}/access/policies"] == [1, 2]

            app_hits = await control.find("application", intent)
            assert len(app_hits) == 1
            assert app_hits[0].remote_id == app_id
            assert app_hits[0].binding == BINDING
            assert pages_seen[f"/accounts/{ACCOUNT_ID}/access/apps"] == [1, 2]

            resolved_tid = await control._resolve_tunnel_id_for_ingress()
            assert resolved_tid == tunnel_id
            assert pages_seen[f"/accounts/{ACCOUNT_ID}/cfd_tunnel"][:2] == [1, 2]

            # remove("policy") scans ALL pages and detects bare-string policy ref on page 2
            with pytest.raises(CloudflareApiError) as exc_info:
                await control.remove(pol_hits[0])
            assert exc_info.value.code == "policy_in_use"

            # max_pages strictly bounds runaway pagination
            bounded_accts = await client._request_paginated(
                "/accounts", max_pages=3, per_page=1
            )
            assert len(bounded_accts) == 3

    asyncio.run(exercise())


def test_application_precedence_and_dcr_omitted_false_boolean_readback():
    state = FakeCloudflareState()

    async def exercise():
        async with _make_client(state) as client:
            control = _make_control(client)
            control.set_binding(BINDING)
            intent = "abcdef0123456789abcdef0123456789"
            pol = await control.create("policy", intent, BINDING)
            app = await control.create("application", intent, BINDING)

            # _create_application sends {"id": ..., "precedence": 1}
            stored_app = state.apps[app.remote_id]
            assert stored_app["policies"] == [{"id": pol.remote_id, "precedence": 1}]

            # Omitted false booleans in DCR + bare string policy ID read back cleanly
            stored_app["policies"] = [pol.remote_id]
            stored_app["oauth_configuration"]["dynamic_client_registration"] = {
                "enabled": True,
                "allowed_uris": ["http://127.0.0.1:45678/callback"],
            }
            read_ok = await control.read("application", app.remote_id)
            assert read_ok is not None
            assert read_ok.binding == BINDING

            # Non-bool truthy values or True when False expected are rejected as drifted
            for bad_dcr in (
                {
                    "enabled": True,
                    "allow_any_on_localhost": True,
                    "allowed_uris": ["http://127.0.0.1:45678/callback"],
                },
                {
                    "enabled": True,
                    "allow_any_on_localhost": "false",
                    "allowed_uris": ["http://127.0.0.1:45678/callback"],
                },
                {
                    "enabled": True,
                    "allow_any_on_loopback": True,
                    "allowed_uris": ["http://127.0.0.1:45678/callback"],
                },
                {
                    "enabled": True,
                    "allow_any_on_loopback": 1,
                    "allowed_uris": ["http://127.0.0.1:45678/callback"],
                },
            ):
                stored_app["oauth_configuration"][
                    "dynamic_client_registration"
                ] = bad_dcr
                read_bad = await control.read("application", app.remote_id)
                assert read_bad is not None
                assert read_bad.binding == "drifted-application"

            # When allow_any_on_loopback=True is expected, omitted false is drifted
            loopback_control = _make_control(client, allow_any_on_loopback=True)
            loopback_control.set_binding(BINDING)
            loopback_control.policy_id = pol.remote_id
            stored_app["oauth_configuration"]["dynamic_client_registration"] = {
                "enabled": True,
                "allowed_uris": ["http://127.0.0.1:45678/callback"],
            }
            read_missing_true = await loopback_control.read(
                "application", app.remote_id
            )
            assert read_missing_true is not None
            assert read_missing_true.binding == "drifted-application"

    asyncio.run(exercise())


def test_preflight_ignores_response_too_large_on_permission_groups(monkeypatch):
    state = FakeCloudflareState(
        permission_groups=[{"id": f"pg-{i}", "name": "x" * 200} for i in range(50)]
    )
    monkeypatch.setattr(
        "actions.server._exposure_cloudflare.detect_cloudflared",
        lambda _path=None: CloudflaredInfo(
            path=Path("/usr/bin/cloudflared"),
            version="2025.4.0",
            version_tuple=(2025, 4, 0),
            supported=True,
            arch="x64",
        ),
    )

    async def exercise():
        async with _make_client(state, max_response_bytes=4096) as client:
            res = await client.preflight(hostname_base=HOSTNAME)
            assert res.ok is True
            assert res.permission_groups == ()

    asyncio.run(exercise())


def test_disconnect_retirement_polls_until_connections_clear_and_bounds_timeout():
    state = FakeCloudflareState()
    tid = "550e8400-e29b-41d4-a716-446655440077"
    remaining_polls = [2]

    def _delayed_disconnect_handler(request: httpx2.Request) -> httpx2.Response:
        path = request.url.path.removeprefix("/client/v4")
        method = request.method.upper()
        if (
            method == "DELETE"
            and path == f"/accounts/{ACCOUNT_ID}/cfd_tunnel/{tid}/connections"
        ):
            # Do NOT clear connections immediately; simulate edge propagation lag
            state.disconnected_tunnels.append(tid)
            return state._ok({})
        if method == "GET" and path == f"/accounts/{ACCOUNT_ID}/cfd_tunnel/{tid}":
            if remaining_polls[0] > 0:
                remaining_polls[0] -= 1
                conns = [{"id": "conn-lagging"}]
            else:
                conns = []
            return state._ok(
                {
                    "id": tid,
                    "name": "lagging-tunnel",
                    "config_src": "cloudflare",
                    "connections": conns,
                    "deleted_at": None,
                }
            )
        return state.handler(request)

    async def exercise():
        async with CloudflareApiClient(
            API_TOKEN, transport=httpx2.MockTransport(_delayed_disconnect_handler)
        ) as client:
            control = CloudflareControlPlane(
                client,
                account_id=ACCOUNT_ID,
                zone_id=ZONE_ID,
                profile="mcp-prod",
                hostname=HOSTNAME,
                listen_port=8912,
                approved_email="josh@yorko.io",
                disconnect_poll_timeout=2.0,
                disconnect_poll_interval=0.01,
            )
            tunnel_res = control._tunnel_to_resource(
                {"id": tid, "config_src": "cloudflare"}, expected_intent="a" * 32
            )
            assert tunnel_res is not None
            await control.retire(tunnel_res, "disconnect")
            assert remaining_polls[0] == 0
            assert await control.retirement_pending(tunnel_res, "disconnect") is False

            # When connections never clear, polling exits cleanly at timeout and remains pending
            remaining_polls[0] = 999
            short_control = CloudflareControlPlane(
                client,
                account_id=ACCOUNT_ID,
                zone_id=ZONE_ID,
                profile="mcp-prod",
                hostname=HOSTNAME,
                listen_port=8912,
                approved_email="josh@yorko.io",
                disconnect_poll_timeout=0.05,
                disconnect_poll_interval=0.01,
            )
            await short_control.retire(tunnel_res, "disconnect")
            assert (
                await short_control.retirement_pending(tunnel_res, "disconnect") is True
            )

    asyncio.run(exercise())


@pytest.mark.parametrize(
    "challenge",
    [
        "Bearer",
        'Bearer resource_metadata="https://other.example.test/prm"',
        'Bearer realm="oauth"',
    ],
)
def test_managed_discovery_requires_origin_bound_challenge(challenge):
    def handler(request: httpx2.Request) -> httpx2.Response:
        if request.method == "POST":
            return httpx2.Response(401, headers={"WWW-Authenticate": challenge})
        raise AssertionError("Do not follow missing or untrusted metadata references")

    result = asyncio.run(
        probe_public_endpoint(HOSTNAME, transport=httpx2.MockTransport(handler))
    )
    assert not result.ok
    assert result.prm_url is None
