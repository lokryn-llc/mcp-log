# lokryn-mcp-log

Compliance-grade audit logging for MCP (Model Context Protocol) client operations.

## What It Does

Wraps the official MCP Python SDK's `ClientSession` and logs every operation—tool calls, resource access, prompt executions—in a format that satisfies SOC2, HIPAA, and PCI audit requirements.

Logs conform to the lokryn-compliance-log-schema, an open standard for audit logging (schema vendored in this package, will be extracted to separate PyPI package).

## Installation

```bash
pip install lokryn-mcp-log
```

Or with uv:

```bash
uv add lokryn-mcp-log
```

## Quick Start

```python
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from lokryn_mcp_log import with_logging, StdoutSink

server_params = StdioServerParameters(command="python", args=["server.py"])

async def main():
    async with stdio_client(server_params) as (read, write):
        async with ClientSession(read, write) as session:
            await session.initialize()

            # Wrap with logging
            logged = with_logging(
                session,
                sink=StdoutSink(),
                environment="development",
            )

            # Use exactly like normal
            await logged.call_tool("add", {"a": 1, "b": 2})
```

### mcp 2.x

With mcp 2, `Client` connects and negotiates on entry, so wrap its session and skip `initialize()`:

```python
from mcp import Client

async with Client("http://localhost:8000/mcp") as client:
    logged = with_logging(client.session, sink=StdoutSink(), environment="development")
    await logged.call_tool("add", {"a": 1, "b": 2})
```

Server name and version are read from the session. On mcp 1.x the session does not keep them, so wrap before calling `initialize()` if you want `server_id` in the records.

## Sinks

### StdoutSink

```python
from lokryn_mcp_log import StdoutSink

sink = StdoutSink()           # JSON to stdout
sink = StdoutSink(pretty=True) # Pretty-printed
```

### FileSink

```python
from lokryn_mcp_log import FileSink

sink = FileSink("/var/log/mcp-audit.jsonl")
```

### HTTPSink

```python
import os
from lokryn_mcp_log import HTTPSink

# JSON format (default)
sink = HTTPSink(
    endpoint="https://your-log-collector.com/ingest",
    headers={"Authorization": "Bearer <token>"},
)

# Protobuf format
sink = HTTPSink(
    endpoint="https://your-log-collector.com/ingest/proto",
    format="protobuf",
)

# With HMAC signing
sink = HTTPSink(
    endpoint="https://your-log-collector.com/ingest",
    hmac_key="your-secret-key",
)

# Using environment variables
sink = HTTPSink(
    endpoint=os.environ["LOG_ENDPOINT"],
    hmac_key=os.environ.get("LOG_HMAC_KEY"),
    format=os.environ.get("LOG_FORMAT", "json"),
)
```

### LedgerSink (tamper-evident)

```bash
pip install "lokryn-mcp-log[ledger]"   # Python 3.12+
python -m lokryn_mcp_log.ledger keygen lokryn.com/mcp-log/prod   # prints skey + vkey
```

```python
from lokryn_mcp_log.ledger import LedgerSink

sink = LedgerSink(
    "/var/log/mcp-ledger",            # ledger.jsonl + checkpoint
    signing_key=os.environ["MCP_LOG_LEDGER_KEY"],
    anchor="/mnt/worm/mcp-ledger",    # optional: write-once copies of every checkpoint
)
```

Each record is appended to `ledger.jsonl` with its exact protobuf bytes, hash-chained (`SHA-256(0x00 || prev || content)`), and an Ed25519-signed [C2SP checkpoint](https://c2sp.org/tlog-checkpoint) of the RFC 9162 Merkle root is rewritten after every record (`checkpoint_every=N` to batch). This is Lokryn ledger format 1, the same format as [lokryn-merkle-tree](https://github.com/lokryn-llc/merkle-tree) 0.2.0 and Pipe Audit; keys are Go `sumdb/note` skey/vkey strings.

```bash
python -m lokryn_mcp_log.ledger verify /var/log/mcp-ledger --vkey "$VKEY" --anchor /mnt/worm/mcp-ledger
```

Verification detects any edited, deleted, reordered or inserted record and any checkpoint not signed by a trusted key. Someone holding the signing key can still roll the log back and re-sign; the anchor (put it on S3 Object Lock or other storage the log host cannot rewrite) catches that. One process writes a ledger directory at a time.

### Custom Sink

Implement the `Sink` protocol:

```python
from lokryn_mcp_log.schema import log_pb2

class MySink:
    async def emit(self, record: log_pb2.LogRequest) -> None:
        # Your logic here
        pass
```

## Configuration

```python
from lokryn_mcp_log import with_logging
from lokryn_mcp_log.schema import log_pb2

logged = with_logging(
    session,
    sink=my_sink,
    environment="production",           # Required
    actor_id="agent-001",                # Optional, auto-generated if omitted
    component="my-agent",                # Defaults to "mcp-client"
    policy_tags=["SOC2", "HIPAA"],       # Optional compliance tags
    default_sensitivity=log_pb2.SENSITIVITY_CONFIDENTIAL,
)
```

## Privacy: redaction and result digests

Arguments are logged after redaction. By default the values of secret-looking keys (`password`, `token`, `api_key`, `authorization`, `secret`, `cookie`, `ssn`, `card_number`, ... at any depth; see `lokryn_mcp_log.redact.DEFAULT_SECRET_KEYS`) are replaced with `[REDACTED]`.

```python
from lokryn_mcp_log.redact import DEFAULT_SECRET_KEYS, redact_keys

with_logging(session, sink, environment="prod")                       # default redaction
with_logging(session, sink, environment="prod", redact=redact_keys(DEFAULT_SECRET_KEYS | {"mrn"}))
with_logging(session, sink, environment="prod", redact=lambda name, args: {})  # log no arguments
with_logging(session, sink, environment="dev", redact=False)          # log arguments as given
```

A redactor that raises logs `{"_arguments": "[REDACTED]"}` rather than the raw arguments.

Results are not stored by default. Each tool call, resource read and prompt records `mcp.tool_result = {"sha256": ..., "bytes": ...}`, the SHA-256 of the result as canonical JSON, so you can later prove which result an agent received without keeping the data in the log. `log_results="full"` stores the result; `"none"` stores nothing.

## What Gets Logged

| Operation | Event Type | Resource |
|-----------|------------|----------|
| `initialize()` | `EVENT_MCP_INITIALIZE` | `session/initialize` |
| `list_tools()` | `EVENT_TOOL_LIST` | `tools/list` |
| `call_tool(name, args)` | `EVENT_TOOL_INVOCATION` | `tools/{name}` |
| `list_resources()` | `EVENT_RESOURCE_LIST` | `resources/list` |
| `read_resource(uri)` | `EVENT_RESOURCE_READ` | `{uri}` |
| `list_prompts()` | `EVENT_PROMPT_LIST` | `prompts/list` |
| `get_prompt(name)` | `EVENT_PROMPT_EXECUTION` | `prompts/{name}` |
| `send_ping()` | `EVENT_MCP_PING` | `ping` |
| `list_resource_templates()` | `EVENT_RESOURCE_LIST` | `resources/templates/list` |
| `subscribe_resource(uri)` / `unsubscribe_resource(uri)` | `EVENT_RESOURCE_ACCESS` | `{uri}` |
| `set_logging_level(level)` | `EVENT_CONFIG_CHANGE` | `logging/setLevel` |
| `complete(...)` | `EVENT_PROMPT_EXECUTION` | `completion/complete` |
| `send_request(request)` | by JSON-RPC method | `{method}` |
| any other session coroutine | `EVENT_UNSPECIFIED` | `session/{name}` |
| `close()` or end of `async with` | `EVENT_LOGOUT` | `session/close` |

Each log includes:
- Timestamp
- Actor ID (session/agent identifier)
- Session ID
- Duration (milliseconds)
- Trace ID (for distributed tracing)
- MCP payload (tool name, arguments, resource URI)
- Outcome (success, failure, or `OUTCOME_OTHER` for cancelled calls and calls that need more input)
- Error details (on failure)

A call that raises or is cancelled is still logged, once. Tool arguments are logged as a protobuf `Struct`: integers beyond ±2^53 are written as exact decimal strings, NaN/Infinity as strings, bytes as `base64:...`, and other types through pydantic's JSON conversion, so no argument value can make logging fail.

## Error Handling

This is a library, not a service. If the sink fails, the exception propagates to your code. Handle it as appropriate for your use case.

## Field Notes Integration

Send logs directly to [Field Notes](https://lokryn.com/field-notes) for tamper-evident storage and querying:

```python
from lokryn_mcp_log import FieldNotesSink

# Configure via environment variables:
# FIELDNOTES_HMAC_KEY=your-secret-key
# FIELDNOTES_FORMAT=json  (or "protobuf")

sink = FieldNotesSink()

# Or pass explicitly
sink = FieldNotesSink(hmac_key="your-secret-key", format="protobuf")
```

## License

MIT - See [LICENSE](LICENSE) for details.

## Links

- [lokryn-compliance-log-schema](https://github.com/lokryn-llc/compliance-log-schema)
- [Field Notes](https://lokryn.com/field-notes)
- [MCP Python SDK](https://github.com/modelcontextprotocol/python-sdk)
