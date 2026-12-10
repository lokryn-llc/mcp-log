"""Property-based tests (Hypothesis) for record building and the proxy."""

import io
import json
import math
from unittest.mock import AsyncMock, MagicMock

from google.protobuf.json_format import MessageToDict
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from lokryn_mcp_log import LogConfig, LoggingProxy, StdoutSink
from lokryn_mcp_log.builder import MAX_SAFE_INTEGER, build_log_record, json_safe
from lokryn_mcp_log.schema import OUTCOME_FAILURE_ERROR, OUTCOME_SUCCESS, log_pb2

CONFIG = LogConfig(environment="prop", actor_id="p")

# Values a caller might put in tool arguments, including ones JSON cannot carry.
anything = st.recursive(
    st.none()
    | st.booleans()
    | st.integers()
    | st.floats()
    | st.text()
    | st.binary(max_size=32)
    | st.characters(min_codepoint=0xD800, max_codepoint=0xDFFF),
    lambda children: st.lists(children, max_size=4)
    | st.tuples(children, children)
    | st.dictionaries(st.text() | st.integers(), children, max_size=4),
    max_leaves=30,
)

# Values that survive a protobuf Struct exactly.
exact = st.recursive(
    st.none()
    | st.booleans()
    | st.integers(-MAX_SAFE_INTEGER, MAX_SAFE_INTEGER)
    | st.floats(allow_nan=False, allow_infinity=False)
    | st.text(alphabet=st.characters(blacklist_categories=("Cs",))),
    lambda children: st.lists(children, max_size=4)
    | st.dictionaries(st.text(alphabet=st.characters(blacklist_categories=("Cs",))), children,
                      max_size=4),
    max_leaves=30,
)


def same(a, b) -> bool:
    """Struct numbers are doubles: 1 and 1.0 are equal, as are -0.0 and 0.0."""
    if isinstance(a, bool) or isinstance(b, bool):
        return a is b
    if isinstance(a, (int, float)) and isinstance(b, (int, float)):
        return float(a) == float(b)
    if isinstance(a, dict) and isinstance(b, dict):
        return a.keys() == b.keys() and all(same(a[k], b[k]) for k in a)
    if isinstance(a, list) and isinstance(b, list):
        return len(a) == len(b) and all(same(x, y) for x, y in zip(a, b, strict=True))
    return a == b


@given(st.dictionaries(st.text() | st.integers(), anything, max_size=5))
@settings(max_examples=300, suppress_health_check=[HealthCheck.too_slow])
def test_any_arguments_build_a_record_that_serializes(args):
    record = build_log_record(CONFIG, 1, OUTCOME_SUCCESS, "tools/t", "m", "t", args)
    blob = record.SerializeToString()
    assert log_pb2.LogRequest.FromString(blob) == record
    json.dumps(MessageToDict(record), allow_nan=False)


@given(st.dictionaries(st.text(alphabet=st.characters(blacklist_categories=("Cs",))), exact,
                       min_size=1, max_size=5))
@settings(max_examples=300)
def test_exact_values_round_trip_unchanged(args):
    record = build_log_record(CONFIG, 1, OUTCOME_SUCCESS, "tools/t", "m", "t", args)
    logged = MessageToDict(record.mcp.tool_arguments)
    assert same(logged, args)


@given(st.integers())
def test_integers_are_never_rounded(n):
    safe = json_safe(n)
    if isinstance(safe, str):
        assert int(safe) == n
    else:
        assert safe == n and float(safe) == n


@given(st.floats())
def test_floats_are_finite_or_named(x):
    safe = json_safe(x)
    if math.isfinite(x):
        assert safe == x
    else:
        assert safe in ("NaN", "Infinity", "-Infinity")


OPS = ["list_tools", "call_tool", "list_resources", "read_resource", "list_prompts", "get_prompt"]


@given(st.lists(st.tuples(st.sampled_from(OPS), st.booleans()), max_size=12))
@settings(max_examples=100)
async def test_one_record_per_call_with_matching_outcome(plan):
    """For any sequence of calls, some raising: one record each, in order."""
    session = AsyncMock()
    for op in OPS:
        getattr(session, op).return_value = MagicMock(isError=False, tools=[], resources=[],
                                                      prompts=[])
    buf = io.StringIO()
    proxy = LoggingProxy(session, StdoutSink(stream=buf), CONFIG)
    expected = []
    for op, fails in plan:
        getattr(session, op).side_effect = RuntimeError("x") if fails else None
        args = {"call_tool": ("t", {}), "read_resource": ("u://x",), "get_prompt": ("p",)}
        try:
            await getattr(proxy, op)(*args.get(op, ()))
        except RuntimeError:
            assert fails
        expected.append(OUTCOME_FAILURE_ERROR if fails else OUTCOME_SUCCESS)
    lines = [json.loads(line) for line in buf.getvalue().splitlines()]
    names = {OUTCOME_SUCCESS: "OUTCOME_SUCCESS", OUTCOME_FAILURE_ERROR: "OUTCOME_FAILURE_ERROR"}
    assert [r["outcome"] for r in lines] == [names[o] for o in expected]
    assert len({r["trace_id"] for r in lines}) == len(lines)
