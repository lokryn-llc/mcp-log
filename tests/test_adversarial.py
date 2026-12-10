"""Inputs and failure modes the original tests did not cover."""

import asyncio
import copy
import datetime
import decimal
import json
import uuid
from unittest.mock import AsyncMock, MagicMock

import anyio
import pytest
from google.protobuf.json_format import MessageToDict

from lokryn_mcp_log import LogConfig, LoggingProxy
from lokryn_mcp_log.builder import MAX_MESSAGE_CHARS, TRUNCATED, build_log_record
from lokryn_mcp_log.schema import OUTCOME_FAILURE_ERROR, OUTCOME_OTHER, OUTCOME_SUCCESS

CONFIG = LogConfig(environment="test", actor_id="a")


class Sink:
    def __init__(self):
        self.records = []

    async def emit(self, record):
        self.records.append(record)


def strict_json(record) -> dict:
    """What every JSON sink writes; allow_nan=False rejects NaN/Infinity tokens."""
    return json.loads(json.dumps(MessageToDict(record), allow_nan=False))


def deep(n):
    d = {}
    cur = d
    for _ in range(n):
        cur["k"] = {}
        cur = cur["k"]
    return d


@pytest.mark.parametrize(
    "args",
    [
        {"a": b"\x00\xff"},
        {"a": datetime.datetime(2026, 1, 1, tzinfo=datetime.timezone.utc)},
        {"a": decimal.Decimal("1.10")},
        {"a": uuid.UUID(int=1)},
        {1: "int key"},
        {"a": float("nan"), "b": float("inf"), "c": float("-inf")},
        {"a": {1, 2}},
        {"a": (1, 2)},
        {"a": object()},
        {"a": "\ud800 lone surrogate"},
        {"\udfff": "surrogate key"},
        {"a": 2**64},
        {"a": -(2**63)},
        deep(150),
    ],
    ids=lambda a: type(next(iter(a.values()))).__name__,
)
def test_build_never_raises_and_serializes(args):
    record = build_log_record(CONFIG, 1, OUTCOME_SUCCESS, "tools/t", "m", "t", args)
    record.SerializeToString()
    strict_json(record)


def test_deep_nesting_is_truncated_not_dropped():
    record = build_log_record(CONFIG, 1, OUTCOME_SUCCESS, "r", "m", "t", deep(150))
    text = json.dumps(strict_json(record))
    assert TRUNCATED in text


def test_surrogates_in_names_do_not_raise():
    record = build_log_record(CONFIG, 1, OUTCOME_SUCCESS, "tools/\ud800", "\ud800", "\ud800")
    assert "\\ud800" in record.mcp.tool_name


def test_huge_message_is_capped():
    record = build_log_record(CONFIG, 1, OUTCOME_FAILURE_ERROR, "r", "x" * 10**6)
    assert len(record.message) == MAX_MESSAGE_CHARS


def test_time_is_set():
    record = build_log_record(CONFIG, 1, OUTCOME_SUCCESS, "r", "m")
    assert record.time.seconds > 1_700_000_000


async def test_unloggable_args_do_not_turn_a_successful_call_into_an_error():
    """Before: ParseDict raised after the tool had run, the caller lost the result."""
    session = AsyncMock()
    session.call_tool.return_value = MagicMock(isError=False)
    sink = Sink()
    proxy = LoggingProxy(session, sink, CONFIG)
    await proxy.call_tool("t", {"when": datetime.date(2026, 1, 1), "blob": b"x"})
    assert sink.records[0].outcome == OUTCOME_SUCCESS


@pytest.mark.parametrize(
    ("result", "outcome"),
    [
        (MagicMock(spec=["is_error"], is_error=True), OUTCOME_FAILURE_ERROR),
        (MagicMock(spec=["is_error"], is_error=False), OUTCOME_SUCCESS),
        (MagicMock(spec=["isError"], isError=True), OUTCOME_FAILURE_ERROR),
        (MagicMock(spec=["result_type"], result_type="input_required"), OUTCOME_OTHER),
        (MagicMock(spec=[]), OUTCOME_SUCCESS),
    ],
    ids=["v2-error", "v2-ok", "v1-error", "input-required", "no-flag"],
)
async def test_tool_outcome_across_sdk_shapes(result, outcome):
    session = AsyncMock()
    session.call_tool.return_value = result
    sink = Sink()
    await LoggingProxy(session, sink, CONFIG).call_tool("t", {})
    assert sink.records[0].outcome == outcome


async def test_positional_sdk_arguments_are_forwarded():
    session = AsyncMock()
    session.call_tool.return_value = MagicMock(isError=False)
    proxy = LoggingProxy(session, Sink(), CONFIG)
    await proxy.call_tool("t", {"a": 1}, 5.0)
    session.call_tool.assert_awaited_once_with("t", {"a": 1}, 5.0)


async def test_cancellation_is_logged_and_reraised_on_asyncio():
    session = AsyncMock()

    async def hang(*a, **k):
        await asyncio.sleep(10)

    session.call_tool.side_effect = hang
    sink = Sink()
    proxy = LoggingProxy(session, sink, CONFIG)
    task = asyncio.create_task(proxy.call_tool("t", {}))
    await asyncio.sleep(0.01)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert [r.outcome for r in sink.records] == [OUTCOME_OTHER]


async def test_sink_failure_during_cancellation_does_not_swallow_cancel():
    session = AsyncMock()

    async def hang(*a, **k):
        await anyio.sleep(10)

    session.call_tool.side_effect = hang

    class Broken:
        async def emit(self, record):
            raise ConnectionError("down")

    proxy = LoggingProxy(session, Broken(), CONFIG)
    with anyio.move_on_after(0.05) as scope:
        await proxy.call_tool("t", {})
    assert scope.cancelled_caught


async def test_failure_path_sink_error_keeps_original_as_context():
    session = AsyncMock()
    session.call_tool.side_effect = RuntimeError("tool broke")

    class Broken:
        async def emit(self, record):
            raise ConnectionError("down")

    with pytest.raises(ConnectionError) as info:
        await LoggingProxy(session, Broken(), CONFIG).call_tool("t", {})
    assert isinstance(info.value.__context__, RuntimeError)


def test_copy_does_not_recurse_forever():
    """__getattr__ used to recurse when _session was missing (copy, pickle)."""
    proxy = LoggingProxy(AsyncMock(), Sink(), CONFIG)
    copy.copy(proxy)


async def test_server_info_from_mcp2_style_session():
    session = AsyncMock()
    info = MagicMock()
    info.name = "srv"
    info.version = "2.0"
    session.server_info = info
    session.list_tools.return_value = MagicMock(tools=[])
    sink = Sink()
    await LoggingProxy(session, sink, CONFIG).list_tools()
    assert sink.records[0].server_id == "srv"
    assert sink.records[0].server_version == "2.0"
