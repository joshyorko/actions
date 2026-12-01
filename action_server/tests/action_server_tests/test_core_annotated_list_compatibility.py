"""Runtime consumes Core schemas for annotated collections of Pydantic models."""

import asyncio
import json
from pathlib import Path

import pytest


@pytest.mark.integration_test
def test_runtime_discovers_and_invokes_annotated_list_of_models(
    action_server_process, client, tmp_path: Path
) -> None:
    package = tmp_path / "evidence_bundle"
    package.mkdir()
    (package / "evidence_actions.py").write_text(
        "from typing import Annotated\n"
        "from pydantic import BaseModel, Field\n"
        "from actions import action\n"
        "\n"
        "class EvidenceSource(BaseModel):\n"
        "    reference: str = Field(alias='ref')\n"
        "    content: str\n"
        "\n"
        "@action\n"
        "def create_bundle(\n"
        "    sources: Annotated[list[EvidenceSource], Field(min_length=1, max_length=100)]\n"
        ") -> str:\n"
        "    return sources[0].reference\n",
        encoding="utf-8",
    )

    action_server_process.start(
        db_file="server.db",
        cwd=package,
        actions_sync=True,
        timeout=120,
    )

    from actions.server._models import Action, load_db

    with load_db(action_server_process.datadir / "server.db") as db:
        with db.connect():
            discovered = next(
                action for action in db.all(Action) if action.name == "create_bundle"
            )
            input_schema = json.loads(discovered.input_schema)

    sources_schema = input_schema["properties"]["sources"]
    assert sources_schema["minItems"] == 1
    assert sources_schema["maxItems"] == 100
    assert sources_schema["items"]["properties"] == {
        "reference": {"title": "Reference", "type": "string"},
        "content": {"title": "Content", "type": "string"},
    }
    assert "$ref" not in json.dumps(input_schema)

    async def invoke_through_mcp() -> str:
        from mcp.types import TextContent

        async with action_server_process.mcp_client() as session:
            tools = (await session.list_tools()).tools
            tool = next(tool for tool in tools if tool.name.endswith("create_bundle"))
            assert tool.input_schema["properties"]["sources"]["minItems"] == 1
            assert tool.input_schema["properties"]["sources"]["maxItems"] == 100
            result = await session.call_tool(
                tool.name,
                {"sources": [{"reference": "source-1", "content": "payload"}]},
            )
            content = result.content[0]
            assert isinstance(content, TextContent)
            return content.text

    assert asyncio.run(invoke_through_mcp()) == "source-1"
    client.post_error(
        "api/actions/evidence-bundle/create-bundle/run",
        422,
        {"sources": []},
    )
