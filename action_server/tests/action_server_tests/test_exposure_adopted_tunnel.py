"""End-to-end tests for safe existing Cloudflare Tunnel adoption (never disrupts live routes)."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import httpx2
import pytest
from contract_tests.test_exposure_cloudflare import (
    ACCOUNT_ID,
    API_TOKEN,
    BINDING,
    ZONE_ID,
    FakeCloudflareState,
    _make_connector,
)

from actions.server._exposure_cloudflare import (
    CloudflareApiClient,
    CloudflareApiError,
    CloudflareControlPlane,
)
from actions.server._exposure_reconcile import ExposureSession

DOGFOOD_TUNNEL_ID = "550e8400-e29b-41d4-a716-446655440001"
DOGFOOD_TUNNEL_NAME = "action-server-dogfood"
LOCAL_TUNNEL_ID = "550e8400-e29b-41d4-a716-446655440002"
LIVE_RULE = {"hostname": "jht.yorko.io", "service": "http://127.0.0.1:8080"}
CATCHALL_RULE = {"service": "http_status:404"}


def _seed_dogfood_state() -> FakeCloudflareState:
    state = FakeCloudflareState()
    state.tunnels[DOGFOOD_TUNNEL_ID] = {
        "id": DOGFOOD_TUNNEL_ID,
        "name": DOGFOOD_TUNNEL_NAME,
        "config_src": "cloudflare",
        "status": "healthy",
        "connections": [{"id": "conn-dogfood-live-1"}],
        "metadata": {},
        "deleted_at": None,
    }
    state.tunnel_configs[DOGFOOD_TUNNEL_ID] = {
        "config": {
            "warp-routing": {"enabled": False},
            "ingress": [dict(LIVE_RULE), dict(CATCHALL_RULE)],
        }
    }
    state.tunnel_tokens[DOGFOOD_TUNNEL_ID] = "dogfood-borrowed-connector-token"
    state.dns_records["jht-live-dns"] = {
        "id": "jht-live-dns",
        "type": "CNAME",
        "proxied": True,
        "name": "jht.yorko.io",
        "content": f"{DOGFOOD_TUNNEL_ID}.cfargotunnel.com",
        "comment": "live-jht-service",
    }

    # Also seed a local-managed tunnel that MUST be refused for adoption
    state.tunnels[LOCAL_TUNNEL_ID] = {
        "id": LOCAL_TUNNEL_ID,
        "name": "legacy-local-tunnel",
        "config_src": "local",
        "status": "healthy",
        "connections": [],
        "metadata": {},
        "deleted_at": None,
    }
    return state


def test_inspect_tunnel_lookup_conflict_detection_and_local_refusal():
    state = _seed_dogfood_state()

    async def exercise():
        async with CloudflareApiClient(
            API_TOKEN, transport=httpx2.MockTransport(state.handler)
        ) as client:
            # Lookup by exact name, non-conflicting hostname
            insp = await client.inspect_tunnel(
                ACCOUNT_ID,
                DOGFOOD_TUNNEL_NAME,
                hostname="test-mcp.yorko.io",
                fetch_token=False,
            )
            assert insp.tunnel_id == DOGFOOD_TUNNEL_ID
            assert insp.name == DOGFOOD_TUNNEL_NAME
            assert insp.config_src == "cloudflare"
            assert insp.hostname_conflict is False
            assert insp.conflicting_rule is None
            assert insp.connector_token is None
            assert list(insp.ingress) == [LIVE_RULE, CATCHALL_RULE]

            # Lookup by UUID with conflicting live hostname (jht.yorko.io)
            conflict = await client.inspect_tunnel(
                ACCOUNT_ID,
                DOGFOOD_TUNNEL_ID,
                hostname="jht.yorko.io",
                fetch_token=True,
            )
            assert conflict.hostname_conflict is True
            assert conflict.conflicting_rule == LIVE_RULE
            assert conflict.connector_token == "dogfood-borrowed-connector-token"
            # Connector token is excluded from repr()!
            assert "dogfood-borrowed-connector-token" not in repr(conflict)

            # Local-managed tunnel (config_src='local') is refused with actionable error
            with pytest.raises(CloudflareApiError) as exc_info:
                await client.inspect_tunnel(ACCOUNT_ID, "legacy-local-tunnel")
            assert exc_info.value.code == "local_managed_tunnel"
            assert "config_src='cloudflare'" in (exc_info.value.remediation or "")

    asyncio.run(exercise())


def test_adopted_tunnel_preserves_live_route_and_never_deletes_borrowed_tunnel(
    tmp_path: Path, monkeypatch
):
    monkeypatch.setenv("ACTIONS_HOME", str(tmp_path / "home"))
    state = _seed_dogfood_state()
    target_host = "test-mcp.yorko.io"

    async def exercise():
        async with CloudflareApiClient(
            API_TOKEN, transport=httpx2.MockTransport(state.handler)
        ) as client:
            control = CloudflareControlPlane(
                client,
                account_id=ACCOUNT_ID,
                zone_id=ZONE_ID,
                profile="dogfood-mcp",
                hostname=target_host,
                listen_port=8912,
                approved_email="josh@yorko.io",
                allowed_redirect_uris=("http://127.0.0.1:45678/callback",),
                adopted_tunnel_id=DOGFOOD_TUNNEL_ID,
            )
            assert control.borrowed_roles == frozenset({"tunnel"})

            session = ExposureSession(
                _make_connector(public_url=f"https://{target_host}"),
                control,
                profile="dogfood-mcp",
                endpoint=f"https://{target_host}/mcp",
                binding=BINDING,
                port=8912,
            )

            await session.activate(create=True)

            # Verify journal recorded tunnel as owned=False (borrowed)
            journal = json.loads(
                (tmp_path / "home" / "exposure-dogfood-mcp.json").read_text(
                    encoding="utf-8"
                )
            )
            assert journal["resources"]["tunnel"]["owned"] is False
            assert journal["resources"]["tunnel"]["remote_id"] == DOGFOOD_TUNNEL_ID
            assert journal["resources"]["ingress"]["owned"] is True
            assert journal["resources"]["dns"]["owned"] is True
            assert journal["resources"]["application"]["owned"] is True
            assert journal["resources"]["policy"]["owned"] is True

            # Verify ingress preserves jht.yorko.io verbatim in exact order before catch-all!
            config = state.tunnel_configs[DOGFOOD_TUNNEL_ID]["config"]
            assert config["warp-routing"] == {"enabled": False}
            assert config["ingress"] == [
                LIVE_RULE,
                {
                    "hostname": target_host,
                    "path": "^/mcp$",
                    "service": "http://127.0.0.1:8912",
                },
                CATCHALL_RULE,
            ]

            # Verify NO new tunnel was created!
            assert not any(
                m == "POST" and p.endswith("/cfd_tunnel") for m, p in state.calls
            )

            # Destroy session: removes ONLY test-mcp.yorko.io DNS, ingress, app, and policy!
            state.calls.clear()
            await session.destroy()

            # Verify jht.yorko.io ingress rule and catch-all remain 100% verbatim!
            after_config = state.tunnel_configs[DOGFOOD_TUNNEL_ID]["config"]
            assert after_config["warp-routing"] == {"enabled": False}
            assert after_config["ingress"] == [LIVE_RULE, CATCHALL_RULE]

            # Verify jht.yorko.io DNS record remains 100% untouched!
            assert "jht-live-dns" in state.dns_records
            assert state.dns_records["jht-live-dns"]["name"] == "jht.yorko.io"
            assert not any(r["name"] == target_host for r in state.dns_records.values())

            # Verify adopted tunnel was NEVER deleted, disconnected, or secret-rotated!
            assert state.tunnels[DOGFOOD_TUNNEL_ID]["deleted_at"] is None
            assert state.tunnels[DOGFOOD_TUNNEL_ID]["connections"] == [
                {"id": "conn-dogfood-live-1"}
            ]
            assert DOGFOOD_TUNNEL_ID not in state.rotated_tunnels
            assert DOGFOOD_TUNNEL_ID not in state.disconnected_tunnels
            assert not any(
                m in ("DELETE", "PATCH") and DOGFOOD_TUNNEL_ID in p
                for m, p in state.calls
            )

            # Verify managed Access app & policy WERE revoked and removed, unrelated untouched
            assert list(state.apps.keys()) == ["unrelated-app-id"]
            assert list(state.policies.keys()) == ["unrelated-policy-id"]
            assert len(state.revoked_apps) == 1

            receipt = session.cleanup_receipt()
            assert receipt["phase"] == "destroyed"
            assert receipt["local_denied"] is True
            assert receipt["app_tokens_revoked"] is True
            assert receipt["remaining"] == []
            assert receipt["cleanup_pending"] is False

    asyncio.run(exercise())


def test_adopted_tunnel_refuses_to_hijack_existing_live_hostname(
    tmp_path: Path, monkeypatch
):
    monkeypatch.setenv("ACTIONS_HOME", str(tmp_path / "home"))
    state = _seed_dogfood_state()

    async def exercise():
        async with CloudflareApiClient(
            API_TOKEN, transport=httpx2.MockTransport(state.handler)
        ) as client:
            control = CloudflareControlPlane(
                client,
                account_id=ACCOUNT_ID,
                zone_id=ZONE_ID,
                profile="hijack-attempt",
                hostname="jht.yorko.io",
                listen_port=8912,
                approved_email="josh@yorko.io",
                adopted_tunnel_id=DOGFOOD_TUNNEL_ID,
            )
            session = ExposureSession(
                _make_connector(public_url="https://jht.yorko.io"),
                control,
                profile="hijack-attempt",
                endpoint="https://jht.yorko.io/mcp",
                binding=BINDING,
                port=8912,
            )
            with pytest.raises(CloudflareApiError) as exc_info:
                await session.activate(create=True)
            assert exc_info.value.code == "ingress_hostname_conflict"

            # Verify jht.yorko.io ingress & DNS are 100% untouched!
            assert state.tunnel_configs[DOGFOOD_TUNNEL_ID]["config"]["ingress"] == [
                LIVE_RULE,
                CATCHALL_RULE,
            ]
            assert state.dns_records["jht-live-dns"]["content"] == (
                f"{DOGFOOD_TUNNEL_ID}.cfargotunnel.com"
            )
            assert not any(
                m in ("POST", "PUT", "PATCH", "DELETE") for m, _ in state.calls
            )

    asyncio.run(exercise())


def test_adopted_tunnel_fetch_token_false_never_fetches_or_exposes_connector_token(
    tmp_path: Path, monkeypatch
):
    monkeypatch.setenv("ACTIONS_HOME", str(tmp_path / "home"))
    state = _seed_dogfood_state()
    target_host = "external-conn.yorko.io"

    async def exercise():
        async with CloudflareApiClient(
            API_TOKEN, transport=httpx2.MockTransport(state.handler)
        ) as client:
            control = CloudflareControlPlane(
                client,
                account_id=ACCOUNT_ID,
                zone_id=ZONE_ID,
                profile="dogfood-ext",
                hostname=target_host,
                listen_port=8912,
                approved_email="josh@yorko.io",
                adopted_tunnel_id=DOGFOOD_TUNNEL_ID,
                fetch_token=False,
            )
            intent = "11112222333344445555666677778888"
            tunnel = await control.create("tunnel", intent, BINDING)
            assert tunnel.remote_id == DOGFOOD_TUNNEL_ID
            assert tunnel.owned is False
            assert control.connector_token is None
            assert not any(p.endswith("/token") for _, p in state.calls)

    asyncio.run(exercise())


def test_adopted_tunnel_ingress_mutex_and_post_put_readback_preservation(
    tmp_path: Path, monkeypatch
):
    monkeypatch.setenv("ACTIONS_HOME", str(tmp_path / "home"))
    state = _seed_dogfood_state()
    acquired_locks: list[str] = []

    from actions.server import _exposure_cloudflare as cf_mod

    real_mutex = cf_mod.timed_acquire_mutex

    def _spy_mutex(mutex_name, *args, **kwargs):
        acquired_locks.append(mutex_name)
        return real_mutex(mutex_name, *args, **kwargs)

    monkeypatch.setattr(cf_mod, "timed_acquire_mutex", _spy_mutex)

    async def exercise():
        async with CloudflareApiClient(
            API_TOKEN, transport=httpx2.MockTransport(state.handler)
        ) as client:
            control_a = CloudflareControlPlane(
                client,
                account_id=ACCOUNT_ID,
                zone_id=ZONE_ID,
                profile="dogfood-a",
                hostname="mcp-a.yorko.io",
                listen_port=8912,
                approved_email="josh@yorko.io",
                adopted_tunnel_id=DOGFOOD_TUNNEL_ID,
                fetch_token=False,
            )
            control_b = CloudflareControlPlane(
                client,
                account_id=ACCOUNT_ID,
                zone_id=ZONE_ID,
                profile="dogfood-b",
                hostname="mcp-b.yorko.io",
                listen_port=8913,
                approved_email="josh@yorko.io",
                adopted_tunnel_id=DOGFOOD_TUNNEL_ID,
                fetch_token=False,
            )

            # Concurrent create on the same adopted tunnel serializes cleanly
            ing_a, ing_b = await asyncio.gather(
                control_a.create(
                    "ingress", "aaaa1111bbbb2222cccc3333dddd4444", BINDING
                ),
                control_b.create(
                    "ingress", "eeee5555ffff66660000777711118888", BINDING
                ),
            )
            assert acquired_locks == [
                f"exposure-tunnel-{DOGFOOD_TUNNEL_ID}",
                f"exposure-tunnel-{DOGFOOD_TUNNEL_ID}",
            ]
            ingress = state.tunnel_configs[DOGFOOD_TUNNEL_ID]["config"]["ingress"]
            assert LIVE_RULE in ingress
            assert {
                "hostname": "mcp-a.yorko.io",
                "path": "^/mcp$",
                "service": "http://127.0.0.1:8912",
            } in ingress
            assert {
                "hostname": "mcp-b.yorko.io",
                "path": "^/mcp$",
                "service": "http://127.0.0.1:8913",
            } in ingress
            assert ingress[-1] == CATCHALL_RULE

            # Removal also acquires per-tunnel mutex and preserves all unrelated rules
            await control_a.remove(ing_a)
            assert len(acquired_locks) == 3
            assert acquired_locks[-1] == f"exposure-tunnel-{DOGFOOD_TUNNEL_ID}"
            after_remove = state.tunnel_configs[DOGFOOD_TUNNEL_ID]["config"]["ingress"]
            assert LIVE_RULE in after_remove
            assert {
                "hostname": "mcp-b.yorko.io",
                "path": "^/mcp$",
                "service": "http://127.0.0.1:8913",
            } in after_remove
            assert after_remove[-1] == CATCHALL_RULE

        # Verify post-PUT readback failure if server drops a pre-existing unrelated rule!
        corrupt_state = _seed_dogfood_state()

        def _clobbering_handler(request: httpx2.Request) -> httpx2.Response:
            response = corrupt_state.handler(request)
            path = request.url.path.removeprefix("/client/v4")
            if (
                request.method.upper() == "PUT"
                and path
                == f"/accounts/{ACCOUNT_ID}/cfd_tunnel/{DOGFOOD_TUNNEL_ID}/configurations"
            ):
                # Simulate external race clobbering LIVE_RULE right after PUT
                corrupt_state.tunnel_configs[DOGFOOD_TUNNEL_ID]["config"]["ingress"] = [
                    r
                    for r in corrupt_state.tunnel_configs[DOGFOOD_TUNNEL_ID]["config"][
                        "ingress"
                    ]
                    if r != LIVE_RULE
                ]
            return response

        async with CloudflareApiClient(
            API_TOKEN, transport=httpx2.MockTransport(_clobbering_handler)
        ) as corrupt_client:
            control_c = CloudflareControlPlane(
                corrupt_client,
                account_id=ACCOUNT_ID,
                zone_id=ZONE_ID,
                profile="dogfood-c",
                hostname="mcp-c.yorko.io",
                listen_port=8914,
                approved_email="josh@yorko.io",
                adopted_tunnel_id=DOGFOOD_TUNNEL_ID,
                fetch_token=False,
            )
            with pytest.raises(CloudflareApiError) as exc_info:
                await control_c.create(
                    "ingress", "1234567890abcdef1234567890abcdef", BINDING
                )
            assert exc_info.value.code == "ingress_readback_mismatch"

            # Restore LIVE_RULE + managed rule and verify remove("ingress") also catches readback clobber
            corrupt_state.tunnel_configs[DOGFOOD_TUNNEL_ID]["config"]["ingress"] = [
                dict(LIVE_RULE),
                {
                    "hostname": "mcp-c.yorko.io",
                    "path": "^/mcp$",
                    "service": "http://127.0.0.1:8914",
                },
                dict(CATCHALL_RULE),
            ]
            ing_c = (
                await control_c.find("ingress", "1234567890abcdef1234567890abcdef")
            )[0]
            with pytest.raises(CloudflareApiError) as remove_exc:
                await control_c.remove(ing_c)
            assert remove_exc.value.code == "ingress_readback_mismatch"

    asyncio.run(exercise())
