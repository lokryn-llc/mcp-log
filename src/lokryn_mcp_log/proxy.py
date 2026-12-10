"""Logging proxy for MCP ClientSession."""

import time
from collections.abc import Awaitable, Callable
from typing import Any
from uuid import uuid4

import anyio
from mcp.client.session import ClientSession

from lokryn_mcp_log.builder import build_log_record
from lokryn_mcp_log.config import LogConfig
from lokryn_mcp_log.schema import (
    EVENT_LOGOUT,
    EVENT_MCP_INITIALIZE,
    EVENT_PROMPT_EXECUTION,
    EVENT_PROMPT_LIST,
    EVENT_RESOURCE_LIST,
    EVENT_RESOURCE_READ,
    EVENT_TOOL_INVOCATION,
    EVENT_TOOL_LIST,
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


def _count(result: Any, field: str) -> str:
    items = getattr(result, field, None)
    try:
        return str(len(items))
    except TypeError:
        return "?"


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
        # mcp 2 sessions are often already connected when wrapped.
        self._capture_server_info(session)

    def __getattr__(self, name: str) -> Any:
        """Forward unknown attributes to underlying session."""
        if name.startswith("__") or name in ("_session", "_sink", "_config"):
            raise AttributeError(name)
        return getattr(self._session, name)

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
            tool_name=name,
            tool_arguments=arguments,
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
    )
    return LoggingProxy(session=session, sink=sink, config=config)
