import asyncio
import socket

import httpx2
import pytest
import uvicorn
from action_server_tests.mcp.test_exposure_profile import catalog, profile
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client

HOST = "receipts.example.test"
TOKEN = "test-Bearer-token-isolated-412346782"
HEADERS = {
    "Host": HOST,
    "Authorization": "Bearer " + TOKEN,
    "Accept": "application/json, text/event-stream",
    "Mcp-Protocol-Version": "2026-07-28",
    "Mcp-Method": "tools/list",
}
BODY = {
    "jsonrpc": "2.0",
    "id": 1,
    "method": "tools/list",
    "params": {
        "_meta": {
            "io.modelcontextprotocol/protocolVersion": "2026-07-28",
            "io.modelcontextprotocol/clientCapabilities": {},
        }
    },
}


@pytest.mark.parametrize(
    "family,address", [(socket.AF_INET, "127.0.0.1"), (socket.AF_INET6, "::1")]
)
def test_listener_boundary(family, address):
    async def run():
        calls = []
        source, _ = catalog(calls)
        view = profile(source)
        listener = socket.socket(family, socket.SOCK_STREAM)
        if family == socket.AF_INET6:
            listener.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 1)
        listener.bind((address, 0))
        listener.listen(128)
        port = listener.getsockname()[1]
        occupied = socket.socket(family, socket.SOCK_STREAM)
        try:
            with pytest.raises(OSError):
                occupied.bind((address, port))
        finally:
            occupied.close()
        # Do not rewrite process-wide logger levels and handlers in this fixture.
        server = uvicorn.Server(uvicorn.Config(view, log_config=None, lifespan="on"))
        task = asyncio.create_task(server.serve(sockets=[listener]))
        url = (
            f"http://[{address}]:{port}"
            if family == socket.AF_INET6
            else f"http://{address}:{port}"
        )
        try:
            for _ in range(500):
                if server.started:
                    break
                if task.done():
                    await task
                    raise AssertionError("server stopped during startup")
                await asyncio.sleep(0.01)
            assert server.started
            async with httpx2.AsyncClient(trust_env=False, timeout=5) as client:
                for origin in (None, "https://" + HOST):
                    headers = {**HEADERS, **({"Origin": origin} if origin else {})}
                    reply = await client.post(url + "/mcp", headers=headers, json=BODY)
                    assert reply.status_code == 200, reply.text
                    assert "hello" in reply.text and "excluded" not in reply.text
                for path, changes in [
                    ("/mcp", {"Host": "spoof.example.test", "X-Forwarded-Host": HOST}),
                    ("/mcp", {"Host": HOST + ":443"}),
                    ("/mcp", {"Origin": "https://spoof.example.test"}),
                    ("/mcp", {"Origin": "https://" + HOST + ".evil.test"}),
                    ("/m%63p", {}),
                    ("/%6dcp", {}),
                    ("/mcp/", {}),
                    ("/mcp?x=1", {}),
                    ("/api/runs", {}),
                    ("/api/actions", {}),
                    ("/docs", {}),
                    ("/openapi.json", {}),
                    ("/", {}),
                ]:
                    reply = await client.post(
                        url + path, headers={**HEADERS, **changes}, json=BODY
                    )
                    assert reply.status_code == 404, (
                        path,
                        changes,
                        reply.status_code,
                        reply.text,
                    )
                for path in (
                    "/",
                    "/api/runs",
                    "/api/actions",
                    "/docs",
                    "/openapi.json",
                ):
                    assert (
                        await client.get(url + path, headers=HEADERS)
                    ).status_code == 404
                assert (
                    await client.get(url + "/mcp", headers=HEADERS)
                ).status_code == 405
                assert (
                    await client.post(
                        url + "/mcp",
                        headers={**HEADERS, "Authorization": "Bearer wrong"},
                        json=BODY,
                    )
                ).status_code == 401
            async with httpx2.AsyncClient(
                headers={"Host": HOST, "Authorization": "Bearer " + TOKEN},
                trust_env=False,
                timeout=5,
            ) as client:
                async with streamable_http_client(url + "/mcp", http_client=client) as (
                    read,
                    write,
                ):
                    async with ClientSession(read, write) as session:
                        await session.initialize()
                        result = await session.list_tools()
                        assert "hello" in {tool.name for tool in result.tools}
                        outcome = await session.call_tool("hello", {})
                        assert "result-hello" in str(outcome)
            assert calls == [("one", "hello", {}, {})]
        finally:
            server.should_exit = True
            await asyncio.wait_for(task, 10)
            listener.close()
        probe = socket.socket(family, socket.SOCK_STREAM)
        probe.settimeout(1)
        try:
            assert probe.connect_ex((address, port)) != 0
        finally:
            probe.close()

    asyncio.run(run())
