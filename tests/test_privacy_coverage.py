"""Redaction, result digests, and calls that used to bypass the log."""

import hashlib
import json
from unittest.mock import AsyncMock, MagicMock

import pytest
from google.protobuf.json_format import MessageToDict
from hypothesis import given
from hypothesis import strategies as st

from lokryn_mcp_log import LogConfig, LoggingProxy, with_logging
from lokryn_mcp_log.redact import REDACTED, digest, redact_keys
from lokryn_mcp_log.schema import (
    EVENT_CONFIG_CHANGE,
    EVENT_LOGOUT,
    EVENT_MCP_PING,
    EVENT_RESOURCE_ACCESS,
    EVENT_TOOL_INVOCATION,
    EVENT_UNSPECIFIED,
)


class Sink:
    def __init__(self):
        self.records = []

    async def emit(self, record):
        self.records.append(record)


def session():
    s = AsyncMock()
    s.call_tool.return_value = MagicMock(isError=False)
    return s


def args_of(record) -> dict:
    return MessageToDict(record.mcp.tool_arguments)


async def test_secrets_are_redacted_by_default():
    sink = Sink()
    proxy = LoggingProxy(session(), sink, LogConfig(environment="t"))
    await proxy.call_tool(
        "login",
        {"user": "d", "Password": "hunter2", "nested": {"API-Key": "k", "items": [{"token": 1}]}},
    )
    logged = args_of(sink.records[0])
    assert logged["user"] == "d"
    assert logged["Password"] == REDACTED
    assert logged["nested"]["API-Key"] == REDACTED
    assert logged["nested"]["items"][0]["token"] == REDACTED
    assert "hunter2" not in json.dumps(MessageToDict(sink.records[0]))


async def test_redaction_can_be_turned_off():
    sink = Sink()
    proxy = LoggingProxy(session(), sink, LogConfig(environment="t", redact=False))
    await proxy.call_tool("login", {"password": "hunter2"})
    assert args_of(sink.records[0])["password"] == "hunter2"


async def test_custom_redactor_sees_tool_name():
    seen = []

    def redactor(name, arguments):
        seen.append(name)
        return {"kept": arguments["keep"]}

    sink = Sink()
    proxy = LoggingProxy(session(), sink, LogConfig(environment="t", redact=redactor))
    await proxy.call_tool("t", {"keep": 1, "drop": 2})
    assert seen == ["t"]
    assert args_of(sink.records[0]) == {"kept": 1}


async def test_broken_redactor_fails_closed():
    def redactor(name, arguments):
        raise RuntimeError("bug")

    sink = Sink()
    proxy = LoggingProxy(session(), sink, LogConfig(environment="t", redact=redactor))
    await proxy.call_tool("t", {"password": "hunter2"})
    assert args_of(sink.records[0]) == {"_arguments": REDACTED}


async def test_request_size_counts_the_real_arguments():
    sink = Sink()
    proxy = LoggingProxy(session(), sink, LogConfig(environment="t"))
    await proxy.call_tool("t", {"password": "x" * 100})
    assert sink.records[0].request_size_bytes > 100


@given(st.recursive(
    st.text() | st.integers() | st.none(),
    lambda c: st.lists(c, max_size=3) | st.dictionaries(
        st.sampled_from(["password", "token", "name", "apiKey", "x"]), c, max_size=3),
    max_leaves=15,
))
def test_redacted_output_never_contains_a_secret_value(value):
    """No value under a secret key survives, at any depth."""
    out = redact_keys()("t", {"root": value})

    def check(v):
        if isinstance(v, dict):
            for k, x in v.items():
                if k in ("password", "token", "apiKey"):
                    assert x == REDACTED
                else:
                    check(x)
        elif isinstance(v, list):
            for x in v:
                check(x)

    check(out)


async def test_prompt_arguments_are_logged_and_redacted():
    s = session()
    s.get_prompt.return_value = MagicMock(messages=[])
    sink = Sink()
    proxy = LoggingProxy(s, sink, LogConfig(environment="t"))
    await proxy.get_prompt("p", {"topic": "x", "secret": "y"})
    assert args_of(sink.records[0]) == {"topic": "x", "secret": REDACTED}


class Result:
    def model_dump(self, **kwargs):
        return {"content": [{"type": "text", "text": "42"}], "isError": False}


async def test_result_digest_by_default():
    s = session()
    s.call_tool.return_value = Result()
    sink = Sink()
    await LoggingProxy(s, sink, LogConfig(environment="t")).call_tool("t", {})
    canonical = json.dumps(Result().model_dump(), sort_keys=True, separators=(",", ":")).encode()
    tr = MessageToDict(sink.records[0].mcp.tool_result)
    assert tr["sha256"] == hashlib.sha256(canonical).hexdigest()
    assert sink.records[0].response_size_bytes == len(canonical)


@pytest.mark.parametrize("mode", ["none", "full"])
async def test_result_modes(mode):
    s = session()
    s.call_tool.return_value = Result()
    sink = Sink()
    await LoggingProxy(s, sink, LogConfig(environment="t", log_results=mode)).call_tool("t", {})
    tr = MessageToDict(sink.records[0].mcp.tool_result)
    if mode == "none":
        assert tr == {}
    else:
        assert tr["content"][0]["text"] == "42"


def test_bad_log_results_rejected():
    with pytest.raises(ValueError):
        LogConfig(environment="t", log_results="everything")


def test_digest_is_order_independent():
    assert digest({"a": 1, "b": 2}) == digest({"b": 2, "a": 1})


@pytest.mark.parametrize(
    ("method", "args", "event", "resource"),
    [
        ("send_ping", (), EVENT_MCP_PING, "ping"),
        ("set_logging_level", ("debug",), EVENT_CONFIG_CHANGE, "logging/setLevel"),
        ("subscribe_resource", ("res://x",), EVENT_RESOURCE_ACCESS, "res://x"),
        ("some_future_method", (), EVENT_UNSPECIFIED, "session/some_future_method"),
    ],
)
async def test_other_session_methods_are_logged(method, args, event, resource):
    sink = Sink()
    proxy = LoggingProxy(session(), sink, LogConfig(environment="t"))
    await getattr(proxy, method)(*args)
    assert [(r.event_type, r.resource) for r in sink.records] == [(event, resource)]


async def test_non_coroutine_attributes_are_plain_forwards():
    s = session()
    s.protocol_version = "2026-07-28"
    sink = Sink()
    proxy = LoggingProxy(s, sink, LogConfig(environment="t"))
    assert proxy.protocol_version == "2026-07-28"
    assert sink.records == []


async def test_send_request_is_logged_by_method():
    """send_request was a way to call a tool with no record at all."""
    s = session()
    s.send_request.return_value = MagicMock()
    request = MagicMock()
    request.root.method = "tools/call"
    request.root.params.name = "rm"
    request.root.params.arguments = {"path": "/", "token": "t"}
    sink = Sink()
    proxy = LoggingProxy(s, sink, LogConfig(environment="t"))
    await proxy.send_request(request, MagicMock)
    r = sink.records[0]
    assert r.event_type == EVENT_TOOL_INVOCATION
    assert r.mcp.tool_name == "rm"
    assert args_of(r) == {"path": "/", "token": REDACTED}


async def test_async_with_logs_logout():
    sink = Sink()
    async with with_logging(session(), sink, environment="t") as logged:
        await logged.call_tool("t", {})
    assert [r.event_type for r in sink.records] == [EVENT_TOOL_INVOCATION, EVENT_LOGOUT]
