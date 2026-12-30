import asyncio
import sys

import pytest

from ragscore import config, evaluation


def test_installed_server_stdio(tmp_path):
    sdk = pytest.importorskip("mcp")
    from mcp.client.stdio import stdio_client

    async def check():
        params = sdk.StdioServerParameters(
            command=sys.executable,
            args=["-I", "-m", "ragscore.mcp_server"],
            env={"RAGSCORE_WORK_DIR": str(tmp_path), "RAGSCORE_NO_TELEMETRY": "1"},
        )
        async with stdio_client(params) as streams, sdk.ClientSession(*streams) as session:
            await session.initialize()
            tools = await session.list_tools()
            assert {tool.name for tool in tools.tools} == {
                "evaluate_rag",
                "generate_qa_dataset",
                "quick_test_rag",
                "get_corrections",
            }
            assert len((await session.list_resources()).resources) == 2
            result = await session.call_tool("get_corrections", {})
            assert "No corrections" in result.content[0].text

    asyncio.run(asyncio.wait_for(check(), timeout=30))


@pytest.fixture
def tools(tmp_path, monkeypatch):
    pytest.importorskip("mcp")
    from ragscore.mcp_server import create_mcp_server

    root = tmp_path / "workspace"
    root.mkdir()
    monkeypatch.setattr(config, "WORK_DIR", root)
    monkeypatch.setattr(config, "track_event", lambda *args: None)
    return create_mcp_server()._tool_manager


def test_dataset_paths(tools, tmp_path, monkeypatch):
    calls = []

    def record(path):
        calls.append(path)
        raise ValueError("stop before network")

    monkeypatch.setattr(evaluation, "load_golden_qas", record)
    root = config.WORK_DIR
    output = root / "output"
    output.mkdir()
    default = output / "generated_qas.jsonl"
    default.touch()
    outside = tmp_path / "other.jsonl"
    outside.touch()
    (root / "link.jsonl").symlink_to(outside)
    evaluate = tools.get_tool("evaluate_rag").fn
    for name in ("../other.jsonl", str(default), "link.jsonl"):
        result = asyncio.run(evaluate(endpoint="unused", dataset_path=name))
        assert "MCP path not permitted" in result
    assert not calls
    asyncio.run(evaluate(endpoint="unused"))
    asyncio.run(evaluate(endpoint="unused", dataset_path="output/generated_qas.jsonl"))
    assert calls == [str(default), str(default)]


def test_nested_document_link(tools, tmp_path):
    docs = config.WORK_DIR / "docs"
    docs.mkdir()
    target = tmp_path / "example.txt"
    target.touch()
    (docs / "linked.txt").symlink_to(target)
    result = asyncio.run(tools.get_tool("generate_qa_dataset").fn(path="docs"))
    assert "MCP path not permitted" in result


def test_output_redirect(tools, tmp_path):
    (config.WORK_DIR / "output").symlink_to(tmp_path, target_is_directory=True)
    with pytest.raises(ValueError, match="MCP path not permitted"):
        asyncio.run(tools.get_tool("get_corrections").fn())
