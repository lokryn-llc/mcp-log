"""Build LogRequest records from MCP operations."""

import base64
import math
import time
from collections.abc import Mapping
from typing import Any

from google.protobuf.json_format import ParseDict
from google.protobuf.struct_pb2 import Struct

from lokryn_mcp_log.config import LogConfig
from lokryn_mcp_log.schema import (
    OUTCOME_FAILURE_DENIED,
    OUTCOME_FAILURE_ERROR,
    OUTCOME_FAILURE_UNAUTHORIZED,
    OUTCOME_SUCCESS,
    SEVERITY_ERROR,
    SEVERITY_INFO,
    SEVERITY_WARNING,
    log_pb2,
)

# Doubles represent every integer in [-2**53, 2**53] exactly. A protobuf Struct
# stores numbers as doubles, so a larger integer would be logged as a different
# value from the one the tool received. Those are logged as decimal strings.
MAX_SAFE_INTEGER = 2**53

# protobuf's JSON parser refuses nesting deeper than 100. Stop well before that.
MAX_DEPTH = 32

# Exception text goes into the message field; cap it so one huge error cannot
# make an unbounded record.
MAX_MESSAGE_CHARS = 4096

TRUNCATED = "<truncated: nested too deep>"


def clean_str(value: str) -> str:
    """Return ``value`` as text that encodes to UTF-8.

    Lone surrogates (possible in Python strings, never valid UTF-8) are written
    as backslash escapes instead of making protobuf raise.
    """
    try:
        value.encode("utf-8")
        return value
    except UnicodeEncodeError:
        return value.encode("utf-8", "backslashreplace").decode("utf-8")


def json_safe(value: Any, depth: int = 0) -> Any:
    """Convert ``value`` to something a protobuf Struct holds without loss or error.

    Never raises. Rules:
      - bool, None, finite floats, and integers within +/-2**53 pass through.
      - Larger integers become decimal strings; NaN and infinities become
        "NaN", "Infinity", "-Infinity".
      - Strings are cleaned of lone surrogates; mapping keys become strings.
      - Lists, tuples, sets and other iterables pydantic knows become lists.
      - bytes become "base64:<data>".
      - Anything else goes through pydantic's JSON conversion (datetime, UUID,
        Decimal, models, ...) and, failing that, its repr.
      - Nesting deeper than MAX_DEPTH is replaced by a marker string.
    """
    if depth > MAX_DEPTH:
        return TRUNCATED
    if value is None or isinstance(value, bool):
        return value
    if isinstance(value, int):
        return value if -MAX_SAFE_INTEGER <= value <= MAX_SAFE_INTEGER else str(value)
    if isinstance(value, float):
        if math.isfinite(value):
            return value
        if math.isnan(value):
            return "NaN"
        return "Infinity" if value > 0 else "-Infinity"
    if isinstance(value, str):
        return clean_str(value)
    if isinstance(value, (bytes, bytearray, memoryview)):
        return "base64:" + base64.b64encode(bytes(value)).decode("ascii")
    if isinstance(value, Mapping):
        return {clean_str(str(k)): json_safe(v, depth + 1) for k, v in value.items()}
    if isinstance(value, (list, tuple, set, frozenset)):
        return [json_safe(v, depth + 1) for v in value]
    try:
        from pydantic_core import to_jsonable_python

        converted = to_jsonable_python(value)
    except Exception:
        return clean_str(repr(value))
    if converted is value:
        return clean_str(repr(value))
    return json_safe(converted, depth + 1)


def _to_struct(data: Any) -> Struct:
    """Convert tool arguments to a Struct. Never raises."""
    safe = json_safe(data)
    if not isinstance(safe, dict):
        safe = {"value": safe}
    struct = Struct()
    try:
        ParseDict(safe, struct)
    except Exception as e:  # pragma: no cover - json_safe output should always parse
        struct = Struct()
        struct.update({"_unloggable": clean_str(f"{type(e).__name__}: {e}")[:MAX_MESSAGE_CHARS]})
    return struct


def _package_version() -> str:
    try:
        from importlib.metadata import version

        return version("lokryn-mcp-log")
    except Exception:
        return ""


PRODUCT_NAME = "lokryn-mcp-log"
PRODUCT_VERSION = _package_version()


def build_log_record(
    config: LogConfig,
    event_type: int,
    outcome: int,
    resource: str,
    message: str,
    tool_name: str | None = None,
    tool_arguments: Mapping[str, Any] | None = None,
    resource_uri: str | None = None,
    severity: int | None = None,
    sensitivity: int | None = None,
    trace_id: str | None = None,
    span_id: str | None = None,
    duration_ms: int | None = None,
    server_id: str | None = None,
    server_version: str | None = None,
    time_ns: int | None = None,
    tool_result: Mapping[str, Any] | None = None,
    request_size_bytes: int | None = None,
    response_size_bytes: int | None = None,
) -> log_pb2.LogRequest:
    """Build a LogRequest from operation data.

    Building a record never raises for any tool argument values: values a
    protobuf Struct cannot hold exactly are converted (see ``json_safe``).

    Args:
        config: Logging configuration.
        event_type: Type of event.
        outcome: Outcome of the operation.
        resource: Resource identifier (tool name, URI, etc.).
        message: Human-readable message. Truncated to MAX_MESSAGE_CHARS.
        tool_name: Name of the tool being called (for tool invocations).
        tool_arguments: Arguments passed to the tool.
        resource_uri: URI of the resource being accessed.
        severity: Override default severity (derived from outcome if not provided).
        sensitivity: Override default sensitivity from config.
        trace_id: Trace ID for distributed tracing.
        span_id: Span ID for distributed tracing.
        duration_ms: Operation duration in milliseconds.
        server_id: MCP server identifier.
        server_version: MCP server version.
        time_ns: When the operation started, in Unix nanoseconds. Defaults to now.
        tool_result: What to record about the result, in ``mcp.tool_result``.
        request_size_bytes: Size of the request arguments as JSON.
        response_size_bytes: Size of the result as JSON.

    Returns:
        Populated LogRequest ready for emission.
    """
    if severity is None:
        if outcome == OUTCOME_SUCCESS:
            severity = SEVERITY_INFO
        elif outcome == OUTCOME_FAILURE_ERROR:
            severity = SEVERITY_ERROR
        elif outcome in (OUTCOME_FAILURE_UNAUTHORIZED, OUTCOME_FAILURE_DENIED):
            severity = SEVERITY_WARNING
        else:
            severity = SEVERITY_INFO

    if len(message) > MAX_MESSAGE_CHARS:
        message = message[: MAX_MESSAGE_CHARS - 15] + "... [truncated]"

    request = log_pb2.LogRequest(
        event_type=event_type,
        outcome=outcome,
        severity=severity,
        sensitivity=sensitivity if sensitivity is not None else config.default_sensitivity,
        actor_id=clean_str(config.actor_id),
        component=clean_str(config.component),
        environment=clean_str(config.environment),
        resource=clean_str(resource),
        message=clean_str(message),
        session_id=clean_str(config.session_id),
        policy_tags=[clean_str(t) for t in config.policy_tags],
    )
    request.time.FromNanoseconds(time.time_ns() if time_ns is None else time_ns)
    request.metadata.product_name = PRODUCT_NAME
    request.metadata.vendor_name = "Lokryn"
    if PRODUCT_VERSION:
        request.metadata.product_version = PRODUCT_VERSION

    if trace_id:
        request.trace_id = clean_str(trace_id)
    if span_id:
        request.span_id = clean_str(span_id)
    if duration_ms is not None:
        request.duration_ms = int(duration_ms)
    if config.client_id:
        request.client_id = clean_str(config.client_id)
    if config.client_version:
        request.client_version = clean_str(config.client_version)
    if server_id:
        request.server_id = clean_str(server_id)
    if server_version:
        request.server_version = clean_str(server_version)

    if request_size_bytes is not None:
        request.request_size_bytes = int(request_size_bytes)
    if response_size_bytes is not None:
        request.response_size_bytes = int(response_size_bytes)
    if tool_result:
        request.mcp.tool_result.CopyFrom(_to_struct(tool_result))

    if tool_name or tool_arguments or resource_uri:
        if tool_name:
            request.mcp.tool_name = clean_str(tool_name)
        if tool_arguments:
            request.mcp.tool_arguments.CopyFrom(_to_struct(tool_arguments))
        if resource_uri:
            request.mcp.resource_uri = clean_str(resource_uri)

    return request
