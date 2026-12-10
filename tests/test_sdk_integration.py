"""End-to-end tests against a real MCP server, in process, on mcp 1.x and 2.x.

The unit tests use mocks shaped like mcp 1.x results. These tests talk to the
installed SDK, so CI runs them once per major version.
"""

import io
import json
from contextlib import asynccontextmanager
from importlib.metadata import version

import anyio
import pytest

from lokryn_mcp_log import LogConfig, LoggingProxy, StdoutSink
from lokryn_mcp_log.schema import (
    EVENT_PROMPT_EXECUTION,
    EVENT_RESOURCE_LIST,
    EVENT_RESOURCE_READ,
    EVENT_TOOL_INVOCATION,
    OUTCOME_FAILURE_ERROR,
    OUTCOME_OTHER,
    OUTCOME_SUCCESS,
    log_pb2,
)

MCP_MAJOR = int(version("mcp").split(".")[0])

if MCP_MAJOR < 2:
    # FastMCP and the in-memory helpers arrived in mcp 1.2.
    pytest.importorskip("mcp.server.fastmcp")


class ListSink:
    def __init__(self):
        self.records: list[log_pb2.LogRequest] = []

    async def emit(self, record):
        # A real checkpoint: a sink that awaits must still record a cancelled call.
        await anyio.sleep(0)
        self.records.append(record)


def build_server():
    if MCP_MAJOR >= 2:
        from mcp.server.mcpserver import MCPServer as Server
    else:
        from mcp.server.fastmcp import FastMCP as Server

    srv = Server("probe-server")

    @srv.tool()
    def add(a: int, b: int) -> int:
        return a + b

    @srv.tool()
    def echo(value: dict) -> dict:
        return value

    @srv.tool()
    def boom() -> str:
        raise ValueError("kaboom")

    @srv.tool()
    async def slow() -> str:
        await anyio.sleep(10)
        return "done"

    @srv.resource("res://greeting")
    def greeting() -> str:
        return "hello"

    @srv.prompt()
    def greet(name: str) -> str:
        return f"hi {name}"

    return srv


@asynccontextmanager
async def connected(sink):
    srv = build_server()
    config = LogConfig(environment="test", actor_id="it")
    if MCP_MAJOR >= 2:
        from mcp import Client

        async with Client(srv) as client:
            yield LoggingProxy(client.session, sink, config)
    else:
        from mcp.shared.memory import create_connected_server_and_client_session

        async with create_connected_server_and_client_session(srv._mcp_server) as session:
            proxy = LoggingProxy(session, sink, config)
            # mcp 1 sessions do not keep serverInfo; re-initializing through the
            # proxy is how a v1 user gets server_id into the records.
            await proxy.initialize()
            yield proxy


@pytest.fixture
def sink():
    return ListSink()


async def test_every_operation_logs_exactly_once_with_time_and_server(sink):
    async with connected(sink) as s:
        sink.records.clear()
        await s.list_tools()
        await s.call_tool("add", {"a": 1, "b": 2})
        await s.list_resources()
        await s.read_resource("res://greeting")
        await s.list_prompts()
        await s.get_prompt("greet", {"name": "d"})

    assert len(sink.records) == 6
    for r in sink.records:
        assert r.outcome == OUTCOME_SUCCESS, r.message
        assert r.time.seconds > 0, "time must be set"
        assert r.server_id == "probe-server"
        assert r.metadata.product_name == "lokryn-mcp-log"
    tool = sink.records[1]
    assert tool.event_type == EVENT_TOOL_INVOCATION
    assert tool.mcp.tool_name == "add"
    assert sink.records[3].event_type == EVENT_RESOURCE_READ
    assert sink.records[3].mcp.resource_uri == "res://greeting"
    assert sink.records[5].event_type == EVENT_PROMPT_EXECUTION


async def test_successful_tool_call_returns_result(sink):
    """mcp 2 renamed isError to is_error; reading the old name raised."""
    async with connected(sink) as s:
        result = await s.call_tool("add", {"a": 2, "b": 3})
    assert result.content[0].text == "5"


async def test_tool_error_is_logged_as_failure(sink):
    async with connected(sink) as s:
        sink.records.clear()
        await s.call_tool("boom", {})
    assert [r.outcome for r in sink.records] == [OUTCOME_FAILURE_ERROR]


async def test_large_integers_are_logged_exactly(sink):
    big = 2**53 + 1
    async with connected(sink) as s:
        sink.records.clear()
        await s.call_tool("add", {"a": big, "b": 0})
    logged = sink.records[0].mcp.tool_arguments["a"]
    assert logged == str(big)


async def test_cancelled_tool_call_is_still_logged(sink):
    async with connected(sink) as s:
        sink.records.clear()
        with anyio.move_on_after(0.2):
            await s.call_tool("slow", {})
    assert len(sink.records) == 1
    assert sink.records[0].outcome == OUTCOME_OTHER
    assert "cancelled" in sink.records[0].message


async def test_records_are_valid_json_lines():
    buf = io.StringIO()
    async with connected(StdoutSink(stream=buf)) as s:
        await s.call_tool("echo", {"value": {"nested": [1, "x", None, True]}})
    for line in buf.getvalue().splitlines():
        json.loads(line)


async def test_result_digest_and_generic_method_against_real_server(sink):
    async with connected(sink) as s:
        sink.records.clear()
        await s.call_tool("echo", {"value": {"password": "hunter2", "n": 1}})
        await s.list_resource_templates()
    tool, templates = sink.records
    assert len(tool.mcp.tool_result["sha256"]) == 64
    assert tool.response_size_bytes > 0
    assert tool.mcp.tool_arguments["value"]["password"] == "[REDACTED]"
    assert templates.event_type == EVENT_RESOURCE_LIST
    assert templates.resource == "resources/templates/list"
