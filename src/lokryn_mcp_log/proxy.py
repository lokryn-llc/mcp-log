"""Logging proxy for MCP ClientSession."""

import functools
import inspect
import time
from collections.abc import Awaitable, Callable, Mapping
from typing import Any
from uuid import uuid4

import anyio
from mcp.client.session import ClientSession

from lokryn_mcp_log.builder import build_log_record
from lokryn_mcp_log.config import LogConfig
from lokryn_mcp_log.redact import REDACTED, digest, redact_keys
from lokryn_mcp_log.schema import (
    EVENT_CONFIG_CHANGE,
    EVENT_LOGOUT,
    EVENT_MCP_INITIALIZE,
    EVENT_MCP_PING,
    EVENT_PROMPT_EXECUTION,
    EVENT_PROMPT_LIST,
    EVENT_RESOURCE_ACCESS,
    EVENT_RESOURCE_LIST,
    EVENT_RESOURCE_READ,
    EVENT_TOOL_INVOCATION,
    EVENT_TOOL_LIST,
    EVENT_UNSPECIFIED,
    OUTCOME_FAILURE_ERROR,
    OUTCOME_OTHER,
    OUTCOME_SUCCESS,
    SENSITIVITY_CONFIDENTIAL,
)
from lokryn_mcp_log.sinks.base import Sink


def _bool_attr(obj: Any, *names: str) -> bool | None:
    """First attribute in ``names`` that is a real bool (mcp 2 uses snake_case)."""
    for name in names:
        value = getattr(obj, name, None)
        if isinstance(value, bool):
            return value
    return None


def _str_attr(obj: Any, *names: str) -> Any:
    for name in names:
        value = getattr(obj, name, None)
        if value is not None:
            return value
    return None


def _input_required(result: Any) -> bool:
    """mcp 2 can return InputRequiredResult instead of a final result."""
    return getattr(result, "result_type", None) == "input_required"


# Session methods without a dedicated wrapper: (event type, resource). Any other
# coroutine method reached through the proxy is logged as EVENT_UNSPECIFIED
# with resource "session/<name>", so no request path bypasses the log.
_GENERIC_EVENTS: dict[str, tuple[int, str]] = {
    "send_ping": (EVENT_MCP_PING, "ping"),
    "list_resource_templates": (EVENT_RESOURCE_LIST, "resources/templates/list"),
    "subscribe_resource": (EVENT_RESOURCE_ACCESS, "resources/subscribe"),
    "unsubscribe_resource": (EVENT_RESOURCE_ACCESS, "resources/unsubscribe"),
    "set_logging_level": (EVENT_CONFIG_CHANGE, "logging/setLevel"),
    "complete": (EVENT_PROMPT_EXECUTION, "completion/complete"),
}

# send_request(request, ...) by JSON-RPC method.
_REQUEST_EVENTS: dict[str, int] = {
    "initialize": EVENT_MCP_INITIALIZE,
    "ping": EVENT_MCP_PING,
    "tools/list": EVENT_TOOL_LIST,
    "tools/call": EVENT_TOOL_INVOCATION,
    "resources/list": EVENT_RESOURCE_LIST,
    "resources/templates/list": EVENT_RESOURCE_LIST,
    "resources/read": EVENT_RESOURCE_READ,
    "resources/subscribe": EVENT_RESOURCE_ACCESS,
    "resources/unsubscribe": EVENT_RESOURCE_ACCESS,
    "prompts/list": EVENT_PROMPT_LIST,
    "prompts/get": EVENT_PROMPT_EXECUTION,
    "completion/complete": EVENT_PROMPT_EXECUTION,
    "logging/setLevel": EVENT_CONFIG_CHANGE,
}


def _count(result: Any, field: str) -> str:
    items = getattr(result, field, None)
    try:
        return str(len(items))
    except TypeError:
        return "?"


def _as_tool_arguments(fields: dict[str, Any]) -> dict[str, Any]:
    if "arguments" in fields:
        fields["tool_arguments"] = fields.pop("arguments")
    return fields


class LoggingProxy:
    """Proxy that wraps a ClientSession and logs all operations.

    Uses composition - wraps the session and forwards calls.
    Methods we care about are intercepted and logged.
    All other attributes/methods are forwarded to the underlying session.

    Works with mcp 1.x and 2.x ClientSession objects.

    Every intercepted call produces exactly one record, including calls that
    raise or are cancelled. A cancelled call is logged with OUTCOME_OTHER:
    the request may or may not have reached the server.

    Example:
        async with ClientSession(read, write) as session:
            await session.initialize()

            logged = LoggingProxy(
                session=session,
                sink=StdoutSink(),
                config=LogConfig(environment="production"),
            )

            # Use logged exactly like session
            result = await logged.call_tool("add", {"a": 1, "b": 2})
    """

    def __init__(
        self,
        session: ClientSession,
        sink: Sink,
        config: LogConfig,
    ):
        """Initialize logging proxy.

        Args:
            session: The MCP ClientSession to wrap.
            sink: Where to emit logs.
            config: Logging configuration.
        """
        self._session = session
        self._sink = sink
        self._config = config
        self._server_id: str | None = None
        self._server_version: str | None = None
        if config.redact is True:
            self._redactor = redact_keys()
        elif callable(config.redact):
            self._redactor = config.redact
        else:
            self._redactor = None
        # mcp 2 sessions are often already connected when wrapped.
        self._capture_server_info(session)

    def __getattr__(self, name: str) -> Any:
        """Forward other attributes to the session; log calls to its coroutine methods."""
        if name.startswith("_"):
            raise AttributeError(name)
        attr = getattr(self._session, name)
        if not inspect.iscoroutinefunction(attr):
            return attr
        event_type, resource = _GENERIC_EVENTS.get(name, (EVENT_UNSPECIFIED, f"session/{name}"))

        @functools.wraps(attr)
        async def logged(*args: Any, **kwargs: Any) -> Any:
            res = resource
            if name in ("subscribe_resource", "unsubscribe_resource") and args:
                res = str(args[0])
            return await self._observe(
                lambda: attr(*args, **kwargs),
                event_type=event_type,
                resource=res,
                failure=f"{name} failed",
                describe=lambda r: (OUTCOME_SUCCESS, f"{name} completed"),
            )

        return logged

    async def __aenter__(self) -> "LoggingProxy":
        return self

    async def __aexit__(self, *exc: Any) -> None:
        """Log the session end. The wrapped session's own lifetime is not changed."""
        await self.close()

    def _arguments(self, name: str, arguments: Any) -> dict[str, Any]:
        """Record fields for call arguments: redacted values and the original size."""
        if not arguments:
            return {}
        fields: dict[str, Any] = {}
        try:
            fields["request_size_bytes"] = digest(arguments)[1]
        except Exception:
            pass
        logged: Any = arguments
        if self._redactor is not None:
            try:
                logged = self._redactor(name, arguments)
            except Exception:
                # Fail closed: a broken redactor must not leak what it guards.
                logged = {"_arguments": REDACTED}
        fields["arguments"] = logged
        return fields

    def _result(self, result: Any) -> dict[str, Any]:
        """Record fields describing a result, per config.log_results."""
        mode = self._config.log_results
        if mode == "none" or result is None:
            return {}
        try:
            sha, size = digest(result)
        except Exception:
            return {}
        if mode == "digest":
            return {"tool_result": {"sha256": sha, "bytes": size}, "response_size_bytes": size}
        dump = getattr(result, "model_dump", None)
        body = dump(mode="json", by_alias=True, exclude_none=True) if callable(dump) else result
        if not isinstance(body, Mapping):
            body = {"value": body}
        return {"tool_result": body, "response_size_bytes": size}

    def _capture_server_info(self, source: Any) -> None:
        """Read the server name/version from an InitializeResult or a session."""
        if self._server_id is not None:
            return
        for attr in ("server_info", "serverInfo"):
            try:
                info = getattr(source, attr, None)
            except Exception:
                continue
            name = getattr(info, "name", None)
            if isinstance(name, str) and name:
                version = getattr(info, "version", None)
                self._server_id = name
                self._server_version = version if isinstance(version, str) else None
                return

    async def _emit(self, **fields: Any) -> None:
        """Build and emit a log record."""
        self._capture_server_info(self._session)
        record = build_log_record(
            config=self._config,
            server_id=self._server_id,
            server_version=self._server_version,
            **fields,
        )
        await self._sink.emit(record)

    async def _observe(
        self,
        call: Callable[[], Awaitable[Any]],
        *,
        event_type: int,
        resource: str,
        failure: str,
        describe: Callable[[Any], tuple[int, str]],
        record_result: bool = False,
        **payload: Any,
    ) -> Any:
        """Run ``call`` and emit exactly one record for it.

        ``describe(result)`` returns (outcome, message) for a call that
        returned. ``failure`` prefixes the message for a call that raised.
        Sink errors propagate on the success path; on the failure path the
        original exception stays attached as ``__context__``. Cancellation is
        always re-raised, even if the sink fails.
        """
        trace_id = uuid4().hex
        started_ns = time.time_ns()
        start = time.perf_counter()

        def elapsed() -> int:
            return int((time.perf_counter() - start) * 1000)

        try:
            result = await call()
        except BaseException as e:
            duration_ms = elapsed()
            if isinstance(e, anyio.get_cancelled_exc_class()):
                outcome, message = OUTCOME_OTHER, f"{failure}: cancelled"
            elif isinstance(e, Exception):
                outcome, message = OUTCOME_FAILURE_ERROR, f"{failure}: {e}"
            else:  # KeyboardInterrupt, SystemExit, ...
                outcome, message = OUTCOME_OTHER, f"{failure}: {type(e).__name__}"
            fields = dict(
                event_type=event_type,
                outcome=outcome,
                resource=resource,
                message=message,
                duration_ms=duration_ms,
                trace_id=trace_id,
                time_ns=started_ns,
                **payload,
            )
            if isinstance(e, Exception):
                await self._emit(**fields)
            else:
                # The surrounding scope is being cancelled or torn down. Shield
                # the emit so an async sink can finish, and never let a sink
                # error replace the cancellation.
                try:
                    with anyio.CancelScope(shield=True):
                        await self._emit(**fields)
                except Exception:
                    pass
            raise

        outcome, message = describe(result)
        if record_result:
            payload.update(self._result(result))
        await self._emit(
            event_type=event_type,
            outcome=outcome,
            resource=resource,
            message=message,
            duration_ms=elapsed(),
            trace_id=trace_id,
            time_ns=started_ns,
            **payload,
        )
        return result

    # -------------------------------------------------------------------------
    # Intercepted methods
    # -------------------------------------------------------------------------

    async def initialize(self, *args: Any, **kwargs: Any) -> Any:
        """Initialize the session with logging."""

        def describe(result: Any) -> tuple[int, str]:
            self._capture_server_info(result)
            return OUTCOME_SUCCESS, "MCP session initialized"

        return await self._observe(
            lambda: self._session.initialize(*args, **kwargs),
            event_type=EVENT_MCP_INITIALIZE,
            resource="session/initialize",
            failure="Failed to initialize session",
            describe=describe,
        )

    async def close(self) -> None:
        """Log the end of the session, then close it if it can be closed.

        mcp ClientSession objects have no close(); they close when their
        ``async with`` block exits. The logout record is written either way.
        """
        try:
            await self._emit(
                event_type=EVENT_LOGOUT,
                outcome=OUTCOME_SUCCESS,
                resource="session/close",
                message="MCP session closed",
                duration_ms=0,
                trace_id=uuid4().hex,
            )
        except Exception:
            # Best effort: a sink failure must not stop the session closing.
            pass

        try:
            if hasattr(self._session, "close"):
                await self._session.close()
        except Exception:
            # Best effort - session may already be closed
            pass

    async def list_tools(self, *args: Any, **kwargs: Any) -> Any:
        """List available tools with logging."""
        return await self._observe(
            lambda: self._session.list_tools(*args, **kwargs),
            event_type=EVENT_TOOL_LIST,
            resource="tools/list",
            failure="Failed to list tools",
            describe=lambda r: (OUTCOME_SUCCESS, f"Listed {_count(r, 'tools')} tools"),
        )

    async def call_tool(
        self,
        name: str,
        arguments: dict[str, Any] | None = None,
        *args: Any,
        **kwargs: Any,
    ) -> Any:
        """Call a tool with logging."""

        def describe(result: Any) -> tuple[int, str]:
            if _input_required(result):
                return OUTCOME_OTHER, f"Tool '{name}' requires more input"
            if _bool_attr(result, "is_error", "isError"):
                return OUTCOME_FAILURE_ERROR, f"Tool '{name}' returned error"
            return OUTCOME_SUCCESS, f"Tool '{name}' executed successfully"

        return await self._observe(
            lambda: self._session.call_tool(name, arguments, *args, **kwargs),
            event_type=EVENT_TOOL_INVOCATION,
            resource=f"tools/{name}",
            failure=f"Tool '{name}' failed",
            describe=describe,
            record_result=True,
            tool_name=name,
            **_as_tool_arguments(self._arguments(name, arguments)),
        )

    async def list_resources(self, *args: Any, **kwargs: Any) -> Any:
        """List available resources with logging."""
        return await self._observe(
            lambda: self._session.list_resources(*args, **kwargs),
            event_type=EVENT_RESOURCE_LIST,
            resource="resources/list",
            failure="Failed to list resources",
            describe=lambda r: (OUTCOME_SUCCESS, f"Listed {_count(r, 'resources')} resources"),
        )

    async def read_resource(self, uri: Any, *args: Any, **kwargs: Any) -> Any:
        """Read a resource with logging. ``uri`` is a str (mcp 2) or AnyUrl (mcp 1)."""
        uri_str = str(uri)

        def describe(result: Any) -> tuple[int, str]:
            if _input_required(result):
                return OUTCOME_OTHER, f"Resource read requires more input: {uri_str}"
            return OUTCOME_SUCCESS, f"Read resource: {uri_str}"

        return await self._observe(
            lambda: self._session.read_resource(uri, *args, **kwargs),
            event_type=EVENT_RESOURCE_READ,
            resource=uri_str,
            failure="Failed to read resource",
            describe=describe,
            record_result=True,
            resource_uri=uri_str,
        )

    async def list_prompts(self, *args: Any, **kwargs: Any) -> Any:
        """List available prompts with logging."""
        return await self._observe(
            lambda: self._session.list_prompts(*args, **kwargs),
            event_type=EVENT_PROMPT_LIST,
            resource="prompts/list",
            failure="Failed to list prompts",
            describe=lambda r: (OUTCOME_SUCCESS, f"Listed {_count(r, 'prompts')} prompts"),
        )

    async def get_prompt(
        self,
        name: str,
        arguments: dict[str, str] | None = None,
        *args: Any,
        **kwargs: Any,
    ) -> Any:
        """Get a prompt with logging."""

        def describe(result: Any) -> tuple[int, str]:
            if _input_required(result):
                return OUTCOME_OTHER, f"Prompt '{name}' requires more input"
            return OUTCOME_SUCCESS, f"Got prompt: {name}"

        return await self._observe(
            lambda: self._session.get_prompt(name, arguments, *args, **kwargs),
            event_type=EVENT_PROMPT_EXECUTION,
            resource=f"prompts/{name}",
            failure=f"Failed to get prompt '{name}'",
            describe=describe,
            record_result=True,
            # The schema has no prompt-arguments field and LogRequest.data shares a
            # oneof with mcp, so prompt arguments go in mcp.tool_arguments.
            **_as_tool_arguments(self._arguments(name, arguments)),
        )

    async def send_request(self, request: Any, *args: Any, **kwargs: Any) -> Any:
        """Send a raw request with logging; the event type follows the JSON-RPC method."""
        inner = getattr(request, "root", request)
        method = getattr(inner, "method", None)
        method = method if isinstance(method, str) else "unknown"
        params = getattr(inner, "params", None)
        payload: dict[str, Any] = {}
        if method == "tools/call":
            tool = getattr(params, "name", None)
            if isinstance(tool, str):
                payload["tool_name"] = tool
            payload.update(
                _as_tool_arguments(self._arguments(tool or "", getattr(params, "arguments", None)))
            )
        elif method in ("resources/read", "resources/subscribe", "resources/unsubscribe"):
            uri = getattr(params, "uri", None)
            if uri is not None:
                payload["resource_uri"] = str(uri)
        return await self._observe(
            lambda: self._session.send_request(request, *args, **kwargs),
            event_type=_REQUEST_EVENTS.get(method, EVENT_UNSPECIFIED),
            resource=method,
            failure=f"Request {method} failed",
            describe=lambda r: (OUTCOME_SUCCESS, f"Request {method} completed"),
            record_result=True,
            **payload,
        )


def with_logging(
    session: ClientSession,
    sink: Sink,
    *,
    environment: str,
    actor_id: str | None = None,
    component: str = "mcp-client",
    policy_tags: list[str] | None = None,
    default_sensitivity: int = SENSITIVITY_CONFIDENTIAL,
    session_id: str | None = None,
    client_id: str = "",
    client_version: str = "",
    redact: Any = True,
    log_results: str = "digest",
) -> LoggingProxy:
    """Wrap a ClientSession with logging.

    Convenience function that creates LogConfig and LoggingProxy.

    Args:
        session: The MCP ClientSession to wrap.
        sink: Where to emit logs.
        environment: Deployment environment (required).
        actor_id: Optional actor ID. Generated if not provided.
        component: Component name. Defaults to "mcp-client".
        policy_tags: Optional compliance tags.
        default_sensitivity: Default sensitivity level.
        session_id: Optional MCP session ID. Generated if not provided.
        client_id: Optional client identifier.
        client_version: Optional client version.
        redact: True (default) redacts secret-looking argument keys, False logs
            arguments as given, or pass a callable ``(name, arguments) -> arguments``.
        log_results: "digest" (default), "none" or "full". See LogConfig.

    Returns:
        LoggingProxy wrapping the session.

    Example:
        logged = with_logging(
            session,
            sink=HTTPSink("https://logs.example.com/ingest"),
            environment="production",
            policy_tags=["SOC2", "PCI"],
        )
    """
    config = LogConfig(
        environment=environment,
        actor_id=actor_id or f"session_{uuid4().hex[:12]}",
        component=component,
        policy_tags=list(policy_tags or []),
        default_sensitivity=default_sensitivity,
        session_id=session_id or f"mcp_{uuid4().hex[:16]}",
        client_id=client_id,
        client_version=client_version,
        redact=redact,
        log_results=log_results,  # type: ignore[arg-type]
    )
    return LoggingProxy(session=session, sink=sink, config=config)
