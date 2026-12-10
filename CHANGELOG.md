# Changelog

All notable changes to this project will be documented in this file.

## [0.5.0] - 2026-12-10

Upgrade notes: arguments under secret-looking keys are now redacted and results
are recorded as a SHA-256 digest by default (`redact=False`,
`log_results="full"` restore the old content). Calls to any session method,
including `send_request`, now produce records.

### Deprecated

- `FieldNotesSink`: Field Notes is not running. It warns on construction and will
  be removed in 0.6.0. Use `HTTPSink` or `LedgerSink`.

### Added

- **`LedgerSink`: tamper-evident local audit log** (`pip install "lokryn-mcp-log[ledger]"`).
  Hash-chained `ledger.jsonl` plus an Ed25519-signed C2SP checkpoint, on Lokryn
  ledger format 1 (lokryn-merkle-tree 0.2.1+, Python 3.10+; the same format as Pipe Audit's
  ledger). Optional write-once anchor directory catches rollback.
  `verify_ledger()` and `python -m lokryn_mcp_log.ledger verify|keygen`.
- `metadata.product_name` / `product_version` / `vendor_name` on every record.
- Exception text in `message` is capped at 4096 characters.
- Hypothesis property tests, adversarial tests, and end-to-end tests against a
  real in-process MCP server on mcp 1.x and 2.x.

### Changed (behavior)

- **Secret-looking arguments are redacted by default.** Values under keys such as
  `password`, `token`, `api_key`, `authorization`, `secret`, `ssn` (any depth,
  any case or separator) are logged as `[REDACTED]`. `redact=False` restores the
  old behavior; `redact=callable` lets you supply your own.
- **Results are digested by default.** Tool, resource and prompt results are
  recorded as `mcp.tool_result = {sha256, bytes}` plus `response_size_bytes`
  (canonical JSON). `log_results="none"` or `"full"` to change.
- **Every coroutine method on the session is logged.** `send_request`,
  `send_ping`, `complete`, `subscribe_resource`, `set_logging_level`,
  `list_resource_templates` and any future SDK method used to bypass the log.
  Raw `send_request` calls are logged by JSON-RPC method (a `tools/call` becomes
  `EVENT_TOOL_INVOCATION` with tool name and redacted arguments).
- Prompt arguments are logged (redacted) in `mcp.tool_arguments`.
- `request_size_bytes` records the size of the arguments as sent.
- `async with with_logging(...) as logged:` logs `EVENT_LOGOUT` on exit.

### Fixed

- **mcp 2.x support.** With mcp 2 every `call_tool` raised `AttributeError`
  (`isError` is now `is_error`) after the tool had already run, and no record was
  written. Outcome and server info are now read from either SDK's field names, and
  `InputRequiredResult` is logged as `OUTCOME_OTHER`. CI tests both majors.
- **Records now carry `time`.** The timestamp field was never set.
- **Cancelled calls are logged.** A call cancelled by a timeout or task group left
  no record. It is now logged as `OUTCOME_OTHER` ("cancelled"), with the sink
  call shielded so an async sink can finish, and the cancellation is re-raised.
- **Tool arguments can no longer break logging.** bytes, datetime, Decimal, sets,
  non-string keys, NaN/Infinity, lone surrogates or nesting over 100 levels made
  record building or JSON output raise after the tool ran. Integers beyond 2**53
  were silently rounded (the audit record disagreed with what was sent); they are
  now logged as exact decimal strings.
- Extra positional SDK arguments (e.g. `read_timeout_seconds`) are forwarded.
- `__version__` reported 0.3.0; it now comes from package metadata.
- `copy.copy(proxy)` no longer recurses forever.

## [0.4.0] - 2025-12-25

### Changed

- **Breaking: Schema Migration** - Updated to lokryn-compliance-log v0.2.0
  - `LogEntry` → `LogRequest` - All sinks now emit `LogRequest` messages
  - `payload` bytes field replaced with structured `MCPPayload` (tool name, arguments, resource URI are now proper fields)
  - Added `session_id`, `client_id`, `client_version`, `server_id`, `server_version` fields
  - Added `trace_id` and `span_id` for distributed tracing support
- **MCP-Specific Event Types** - Now uses dedicated event types from the schema:
  - `EVENT_MCP_INITIALIZE` for session initialization
  - `EVENT_TOOL_LIST`, `EVENT_TOOL_INVOCATION` for tool operations
  - `EVENT_RESOURCE_LIST`, `EVENT_RESOURCE_READ` for resource operations
  - `EVENT_PROMPT_LIST`, `EVENT_PROMPT_EXECUTION` for prompt operations
  - `EVENT_LOGOUT` for session close

### Removed

- Base64-encoded payload field - MCP data is now in the structured `mcp` field

## [0.3.0] - 2025-12-25

### Added

- **Protobuf Format** - `HTTPSink` now supports `format` parameter: `"json"` (default) or `"protobuf"`
- **HMAC Signing** - `HTTPSink` now supports optional HMAC-SHA256 request signing via the `hmac_key` parameter
- **FieldNotesSink** - Convenience sink for Field Notes integration
  - `FIELDNOTES_HMAC_KEY` env var for HMAC signing
  - `FIELDNOTES_FORMAT` env var to choose between `json` (default) or `protobuf`

## [0.1.0] - 2025-12-25

Initial release.

### Features

- **Session Proxy** - Wraps the MCP Python SDK's `ClientSession` to transparently log all operations
- **Compliance-Ready Logs** - Output conforms to the lokryn-compliance-log-schema, designed for SOC2, HIPAA, and PCI audit requirements
- **Built-in Sinks**
  - `StdoutSink` - JSON output to stdout (with optional pretty-printing)
  - `FileSink` - Append to JSONL files
  - `HTTPSink` - POST to any HTTP endpoint (e.g., Field Notes)
- **Custom Sinks** - Implement the `Sink` protocol for custom log destinations
- **Full Operation Coverage** - Logs `initialize`, `call_tool`, `list_tools`, `read_resource`, `list_resources`, `get_prompt`, `list_prompts`, and session close events

### Log Record Fields

Each log includes timestamp, actor ID, duration, correlation ID, input arguments, outcome, and error details.
