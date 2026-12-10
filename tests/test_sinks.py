"""Tests for log sinks."""

import io
import json
import tempfile
from pathlib import Path

import pytest

from lokryn_mcp_log import FileSink, StdoutSink
from lokryn_mcp_log.schema import log_pb2


def create_test_record() -> log_pb2.LogRequest:
    """Create a test log record."""
    return log_pb2.LogRequest(
        event_type=log_pb2.EVENT_TOOL_INVOCATION,
        outcome=log_pb2.OUTCOME_SUCCESS,
        severity=log_pb2.SEVERITY_INFO,
        actor_id="test-actor",
        component="test-component",
        environment="test",
        resource="tools/test",
        message="Test message",
        policy_tags=["SOC2"],
        sensitivity=log_pb2.SENSITIVITY_PUBLIC_INTERNAL,
    )


class TestStdoutSink:
    """Tests for StdoutSink."""

    async def test_emit_writes_json(self):
        """Test that emit writes JSON to stdout."""
        stream = io.StringIO()
        sink = StdoutSink(stream=stream)
        record = create_test_record()

        await sink.emit(record)

        output = stream.getvalue()
        assert output.endswith("\n")

        data = json.loads(output)
        assert data["event_type"] == "EVENT_TOOL_INVOCATION"
        assert data["outcome"] == "OUTCOME_SUCCESS"
        assert data["actor_id"] == "test-actor"

    async def test_emit_pretty_print(self):
        """Test that pretty=True adds indentation."""
        stream = io.StringIO()
        sink = StdoutSink(stream=stream, pretty=True)
        record = create_test_record()

        await sink.emit(record)

        output = stream.getvalue()
        # Pretty printed JSON has newlines
        assert "\n" in output.strip()


class TestFileSink:
    """Tests for FileSink."""

    async def test_emit_writes_to_file(self):
        """Test that emit writes JSON to file."""
        with tempfile.TemporaryDirectory() as tmpdir:
            path = Path(tmpdir) / "test.jsonl"
            sink = FileSink(path)
            record = create_test_record()

            await sink.emit(record)

            content = path.read_text()
            data = json.loads(content.strip())
            assert data["event_type"] == "EVENT_TOOL_INVOCATION"
            assert data["actor_id"] == "test-actor"

    async def test_emit_appends_to_file(self):
        """Test that emit appends to existing file."""
        with tempfile.TemporaryDirectory() as tmpdir:
            path = Path(tmpdir) / "test.jsonl"
            sink = FileSink(path)
            record = create_test_record()

            await sink.emit(record)
            await sink.emit(record)

            lines = path.read_text().strip().split("\n")
            assert len(lines) == 2

    async def test_emit_creates_file(self):
        """Test that emit creates file if it doesn't exist."""
        with tempfile.TemporaryDirectory() as tmpdir:
            path = Path(tmpdir) / "subdir" / "test.jsonl"
            path.parent.mkdir(parents=True)
            sink = FileSink(path)
            record = create_test_record()

            await sink.emit(record)

            assert path.exists()


class TestHTTPSink:
    """HTTPSink and FieldNotesSink, using an in-process httpx transport."""

    @pytest.fixture
    def captured(self, monkeypatch):
        import httpx

        requests: list[httpx.Request] = []
        status = {"code": 200}

        def handler(request: httpx.Request) -> httpx.Response:
            requests.append(request)
            return httpx.Response(status["code"])

        real_client = httpx.AsyncClient

        def client_factory(*args, **kwargs):
            kwargs["transport"] = httpx.MockTransport(handler)
            return real_client(*args, **kwargs)

        monkeypatch.setattr(httpx, "AsyncClient", client_factory)
        return requests, status

    async def test_json_post_with_hmac_signature(self, captured):
        import hashlib
        import hmac

        from lokryn_mcp_log.sinks.http import HTTPSink

        requests, _ = captured
        sink = HTTPSink("https://logs.example/v1", headers={"Authorization": "x"}, hmac_key="k")
        await sink.emit(create_test_record())

        (req,) = requests
        assert req.headers["Content-Type"] == "application/json"
        assert req.headers["Authorization"] == "x"
        body = req.content
        assert json.loads(body)["message"] == "Test message"
        expected = hmac.new(b"k", body, hashlib.sha256).hexdigest()
        assert req.headers["X-Signature"] == expected

    async def test_protobuf_body_round_trips(self, captured):
        from lokryn_mcp_log.sinks.http import HTTPSink

        requests, _ = captured
        await HTTPSink("https://logs.example/v1", format="protobuf").emit(create_test_record())

        (req,) = requests
        assert req.headers["Content-Type"] == "application/x-protobuf"
        assert "X-Signature" not in req.headers
        parsed = log_pb2.LogRequest()
        parsed.ParseFromString(req.content)
        assert parsed.message == "Test message"

    async def test_non_2xx_raises(self, captured):
        import httpx

        from lokryn_mcp_log.sinks.http import HTTPSink

        _, status = captured
        status["code"] = 503
        with pytest.raises(httpx.HTTPStatusError):
            await HTTPSink("https://logs.example/v1").emit(create_test_record())

    def test_invalid_format_rejected(self):
        from lokryn_mcp_log.sinks.http import HTTPSink

        with pytest.raises(ValueError, match="Invalid format"):
            HTTPSink("https://logs.example/v1", format="xml")  # type: ignore[arg-type]

    def test_fieldnotes_requires_key(self, monkeypatch):
        from lokryn_mcp_log.sinks.http import FieldNotesSink

        monkeypatch.delenv("FIELDNOTES_HMAC_KEY", raising=False)
        with pytest.raises(ValueError, match="HMAC key required"):
            with pytest.warns(DeprecationWarning):
                FieldNotesSink()

    async def test_fieldnotes_endpoint_and_env_config(self, captured, monkeypatch):
        from lokryn_mcp_log.sinks.http import FieldNotesSink

        requests, _ = captured
        monkeypatch.setenv("FIELDNOTES_HMAC_KEY", "secret")
        monkeypatch.setenv("FIELDNOTES_FORMAT", "protobuf")
        with pytest.warns(DeprecationWarning, match="0.6.0"):
            sink = FieldNotesSink()
        await sink.emit(create_test_record())

        (req,) = requests
        assert str(req.url) == "https://fieldnotes.lokryn.com/v1/log/protobuf"
        assert "X-Signature" in req.headers
