"""lokryn-mcp-log: Compliance-grade audit logging for MCP clients."""

from lokryn_mcp_log.builder import PRODUCT_VERSION as __version__
from lokryn_mcp_log.config import LogConfig
from lokryn_mcp_log.proxy import LoggingProxy, with_logging
from lokryn_mcp_log.sinks import FieldNotesSink, FileSink, HTTPSink, Sink, StdoutSink

__all__ = [
    "FieldNotesSink",
    "FileSink",
    "HTTPSink",
    "LogConfig",
    "LoggingProxy",
    "Sink",
    "StdoutSink",
    "__version__",
    "with_logging",
]
