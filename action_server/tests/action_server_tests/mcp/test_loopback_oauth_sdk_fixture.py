"""Synthetic loopback-origin SDK OAuth probe; no external network or Runtime issuer.

Scenario identity: modelcontextprotocol/conformance tree
 ec2a7a0ba981fdb590426a8a3ae2250d89a9efad,
 src/scenarios/client/auth/discovery-metadata.ts blob
 c5623a92eb08bbff94df181643d94d0238b41872. This is not an upstream suite run.
"""
import asyncio
import base64
import hashlib
import json
from importlib.metadata import version
from urllib.parse import parse_qs, urlsplit

import httpx2
import pytest
from mcp.client.auth import OAuthClientProvider
from mcp.client.auth.exceptions import OAuthFlowError, OAuthTokenError
from mcp.shared.auth import AuthorizationCodeResult, OAuthClientMetadata

ORIGIN = "http://127.0.0.1:18765"
RESOURCE = ORIGIN + "/mcp"


class MemoryStorage:
    def __init__(self):
        self.tokens = None
        self.client = None

    async def get_tokens(self):
        return self.tokens

    async def set_tokens(self, value):
        self.tokens = value

    async def get_client_info(self):
        return self.client

    async def set_client_info(self, value):
        self.client = value


def test_sdk_discovery_refresh_revocation_and_independent_clients():
    assert version("mcp") == "2.0.0"

    async def exercise():
        recorded = []
        callback = {}
        revoked = False
        token_serial = 0
        valid = set()
        resource_tokens = []

        async def redirect(url):
            params = parse_qs(urlsplit(url).query)
            assert params["code_challenge_method"] == ["S256"]
            assert params["resource"] == [RESOURCE]
            callback.update(
                state=params["state"][0], challenge=params["code_challenge"][0]
            )

        async def finish():
            return AuthorizationCodeResult(
                code="synthetic-code", state=callback["state"]
            )

        async def server(request):
            nonlocal token_serial
            assert str(request.url).startswith(ORIGIN + "/")
            path = request.url.path
            recorded.append((request.method, path))
            if path != "/mcp":
                assert "authorization" not in request.headers
            if path == "/.well-known/oauth-protected-resource/mcp":
                return httpx2.Response(
                    200, json={"resource": RESOURCE, "authorization_servers": [ORIGIN]}
                )
            if path == "/.well-known/oauth-authorization-server":
                return httpx2.Response(
                    200,
                    json={
                        "issuer": ORIGIN,
                        "authorization_endpoint": ORIGIN + "/authorize",
                        "token_endpoint": ORIGIN + "/token",
                        "registration_endpoint": ORIGIN + "/register",
                        "response_types_supported": ["code"],
                        "grant_types_supported": [
                            "authorization_code",
                            "refresh_token",
                        ],
                        "code_challenge_methods_supported": ["S256"],
                    },
                )
            if path == "/register":
                return httpx2.Response(
                    201,
                    json={
                        "client_id": "synthetic-client",
                        "redirect_uris": ["http://127.0.0.1:9876/callback"],
                        "token_endpoint_auth_method": "none",
                    },
                )
            if path == "/token":
                form = parse_qs(request.content.decode())
                assert form["resource"] == [RESOURCE]
                if revoked:
                    return httpx2.Response(400, json={"error": "invalid_grant"})
                if form["grant_type"] == ["authorization_code"]:
                    verifier = form["code_verifier"][0]
                    digest = (
                        base64.urlsafe_b64encode(
                            hashlib.sha256(verifier.encode()).digest()
                        )
                        .decode()
                        .rstrip("=")
                    )
                    assert digest == callback["challenge"]
                else:
                    assert form["grant_type"] == ["refresh_token"]
                    assert form["refresh_token"] == ["synthetic-refresh"]
                token_serial += 1
                token = "synthetic-access-" + str(token_serial)
                valid.add(token)
                return httpx2.Response(
                    200,
                    json={
                        "access_token": token,
                        "token_type": "Bearer",
                        "expires_in": 3600,
                        "refresh_token": "synthetic-refresh",
                    },
                )
            if path == "/mcp":
                token = request.headers.get("authorization", "").removeprefix("Bearer ")
                resource_tokens.append(token)
                if token not in valid or revoked:
                    return httpx2.Response(
                        401,
                        headers={
                            "WWW-Authenticate": f'Bearer resource_metadata="{ORIGIN}/.well-known/oauth-protected-resource/mcp"'
                        },
                    )
                payload = json.loads(request.content)
                if (
                    payload.get("method") == "tools/call"
                    and payload.get("params", {}).get("name") == "denied"
                ):
                    return httpx2.Response(403, json={"error": "forbidden"})
                return httpx2.Response(
                    200,
                    json={
                        "jsonrpc": "2.0",
                        "id": payload["id"],
                        "result": {"value": "synthetic-ok"},
                    },
                )
            return httpx2.Response(404)

        def provider(storage):
            return OAuthClientProvider(
                server_url=RESOURCE,
                client_metadata=OAuthClientMetadata(
                    redirect_uris=["http://127.0.0.1:9876/callback"],
                    token_endpoint_auth_method="none",
                ),
                storage=storage,
                redirect_handler=redirect,
                callback_handler=finish,
            )

        storage = MemoryStorage()
        auth = provider(storage)
        async with httpx2.AsyncClient(
            transport=httpx2.MockTransport(server), auth=auth
        ) as client:
            first = await client.post(
                RESOURCE,
                json={
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "tools/call",
                    "params": {"name": "hello"},
                },
            )
            assert (
                first.status_code == 200
                and first.json()["result"]["value"] == "synthetic-ok"
            )
            assert ("GET", "/.well-known/oauth-protected-resource/mcp") in recorded
            assert ("GET", "/.well-known/oauth-authorization-server") in recorded
            initial_token = storage.tokens.access_token
            auth.context.token_expiry_time = 0.1
            refreshed = await client.post(
                RESOURCE,
                json={
                    "jsonrpc": "2.0",
                    "id": 2,
                    "method": "tools/call",
                    "params": {"name": "hello"},
                },
            )
            assert (
                refreshed.status_code == 200
                and storage.tokens.access_token != initial_token
            )
            denied = await client.post(
                RESOURCE,
                json={
                    "jsonrpc": "2.0",
                    "id": 3,
                    "method": "tools/call",
                    "params": {"name": "denied"},
                },
            )
            assert denied.status_code == 403
            second_storage = MemoryStorage()
            async with httpx2.AsyncClient(
                transport=httpx2.MockTransport(server), auth=provider(second_storage)
            ) as second:
                assert (
                    await second.post(
                        RESOURCE,
                        json={
                            "jsonrpc": "2.0",
                            "id": 4,
                            "method": "tools/call",
                            "params": {"name": "hello"},
                        },
                    )
                ).status_code == 200
                assert second_storage.tokens.access_token != storage.tokens.access_token
                assert resource_tokens[-1] == second_storage.tokens.access_token
            assert (
                await client.post(
                    RESOURCE,
                    json={
                        "jsonrpc": "2.0",
                        "id": 6,
                        "method": "tools/call",
                        "params": {"name": "hello"},
                    },
                )
            ).status_code == 200
            assert resource_tokens[-1] == storage.tokens.access_token
            revoked = True
            auth.context.token_expiry_time = 0.1
            with pytest.raises(OAuthTokenError):
                await client.post(
                    RESOURCE,
                    json={
                        "jsonrpc": "2.0",
                        "id": 5,
                        "method": "tools/call",
                        "params": {"name": "hello"},
                    },
                )

    asyncio.run(exercise())


def test_sdk_rejects_mismatched_protected_resource_without_token_request():
    async def exercise():
        calls = []

        async def server(request):
            calls.append(request.url.path)
            if request.url.path == "/mcp":
                return httpx2.Response(
                    401,
                    headers={
                        "WWW-Authenticate": f'Bearer resource_metadata="{ORIGIN}/.well-known/oauth-protected-resource/mcp"'
                    },
                )
            if request.url.path == "/.well-known/oauth-protected-resource/mcp":
                return httpx2.Response(
                    200,
                    json={
                        "resource": ORIGIN + "/another",
                        "authorization_servers": [ORIGIN],
                    },
                )
            raise AssertionError(
                "issuer discovery or token request after resource mismatch"
            )

        auth = OAuthClientProvider(
            server_url=RESOURCE,
            client_metadata=OAuthClientMetadata(
                redirect_uris=["http://127.0.0.1:9876/callback"]
            ),
            storage=MemoryStorage(),
        )
        async with httpx2.AsyncClient(
            transport=httpx2.MockTransport(server), auth=auth
        ) as client:
            with pytest.raises(OAuthFlowError):
                await client.post(
                    RESOURCE, json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"}
                )
        assert calls == ["/mcp", "/.well-known/oauth-protected-resource/mcp"]

    asyncio.run(exercise())
