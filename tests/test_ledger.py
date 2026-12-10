"""LedgerSink: tamper-evident local log on Lokryn ledger format 1."""

import asyncio
import json
import os
from pathlib import Path

import pytest

mt = pytest.importorskip("merkle_tree")

from hypothesis import HealthCheck, given, settings  # noqa: E402
from hypothesis import strategies as st  # noqa: E402

from lokryn_mcp_log import LogConfig  # noqa: E402
from lokryn_mcp_log.builder import build_log_record  # noqa: E402
from lokryn_mcp_log.ledger import (  # noqa: E402
    CHECKPOINT_FILE,
    EMPTY_ROOT,
    LEDGER_FILE,
    LedgerError,
    LedgerSink,
    _Frontier,
    generate_key,
    main,
    record_hash,
    signer_from_skey,
    signer_key,
    verify_ledger,
)
from lokryn_mcp_log.schema import OUTCOME_SUCCESS  # noqa: E402

ORIGIN = "lokryn.com/mcp-log/test"
SKEY, VKEY = generate_key(ORIGIN)
CONFIG = LogConfig(environment="test", actor_id="a")


def rec(i: int):
    return build_log_record(CONFIG, 20, OUTCOME_SUCCESS, f"tools/t{i}", f"call {i}", f"t{i}",
                            {"i": i})


async def write(d: Path, n: int, **kw) -> LedgerSink:
    sink = LedgerSink(d, SKEY, **kw)
    for i in range(n):
        await sink.emit(rec(i))
    return sink


def lines(d: Path) -> list[str]:
    return (d / LEDGER_FILE).read_text().splitlines(keepends=True)


def put(d: Path, ls: list[str]) -> None:
    (d / LEDGER_FILE).write_text("".join(ls))


async def test_round_trip(tmp_path):
    await write(tmp_path, 5)
    v = verify_ledger(tmp_path, [VKEY])
    assert (v.size, v.checkpoint_size) == (5, 5)


async def test_matches_merkle_tree_reference(tmp_path):
    """Our chain, root and checkpoint are what lokryn-merkle-tree 0.2.0 computes."""
    await write(tmp_path, 7)
    hashes = [json.loads(line)["record_hash"] for line in lines(tmp_path)]
    note = (tmp_path / CHECKPOINT_FILE).read_text()
    cp = mt.open_checkpoint(note, [mt.Verifier(VKEY)])
    assert cp == mt.Checkpoint.from_hashes(ORIGIN, hashes)
    prev = mt.GENESIS
    for line in lines(tmp_path):
        entry = json.loads(line)
        assert entry["prev_hash"] == prev
        prev = entry["record_hash"]


@given(st.integers(0, 300))
@settings(max_examples=60)
def test_frontier_root_equals_reference(n):
    leaves = [record_hash(bytes(32), i.to_bytes(4, "big")) for i in range(n)]
    f = _Frontier()
    for leaf in leaves:
        f.append(leaf)
    expected = mt.Hasher.compute_merkle_root([x.hex() for x in leaves])
    assert f.root() == (bytes.fromhex(expected) if expected else EMPTY_ROOT)


async def test_restart_continues_the_chain(tmp_path):
    await write(tmp_path, 3)
    sink = LedgerSink(tmp_path, SKEY)
    await sink.emit(rec(99))
    assert verify_ledger(tmp_path, [VKEY]).size == 4


async def test_concurrent_emits_keep_one_chain(tmp_path):
    sink = LedgerSink(tmp_path, SKEY, fsync=False)
    await asyncio.gather(*(sink.emit(rec(i)) for i in range(200)))
    assert verify_ledger(tmp_path, [VKEY]).size == 200


def test_skey_round_trip_and_pipa_format():
    signer = signer_from_skey(SKEY)
    assert signer_key(signer) == SKEY
    assert SKEY.startswith(f"PRIVATE+KEY+{ORIGIN}+")
    with pytest.raises(LedgerError):
        signer_from_skey(SKEY.replace("+KEY+", "+KYE+"))


def test_key_required(tmp_path, monkeypatch):
    monkeypatch.delenv("MCP_LOG_LEDGER_KEY", raising=False)
    with pytest.raises(LedgerError, match="signing key"):
        LedgerSink(tmp_path)


async def test_key_from_env(tmp_path, monkeypatch):
    monkeypatch.setenv("MCP_LOG_LEDGER_KEY", SKEY)
    await LedgerSink(tmp_path).emit(rec(0))
    assert verify_ledger(tmp_path, [VKEY]).size == 1


# --- tampering -------------------------------------------------------------


def edit_record_field(ls):
    e = json.loads(ls[2])
    e["record"]["message"] = "nothing to see"
    ls[2] = json.dumps(e) + "\n"


def edit_proto(ls):
    e = json.loads(ls[2])
    e["record"]["message"] = "x"
    import base64

    from lokryn_mcp_log.schema import log_pb2

    r = log_pb2.LogRequest.FromString(base64.b64decode(e["proto"]))
    r.message = "x"
    e["proto"] = base64.b64encode(r.SerializeToString()).decode()
    ls[2] = json.dumps(e) + "\n"


TAMPERS = {
    "edit JSON view": edit_record_field,
    "edit proto + JSON": edit_proto,
    "delete middle": lambda ls: ls.pop(2),
    "swap": lambda ls: ls.__setitem__(slice(1, 3), [ls[2], ls[1]]),
    "delete last": lambda ls: ls.pop(),
    "duplicate": lambda ls: ls.insert(3, ls[2]),
    "truncate line": lambda ls: ls.__setitem__(-1, ls[-1][:-10]),
    "extra field": lambda ls: ls.__setitem__(0, ls[0][:-2] + ',"x":1}\n'),
}


@pytest.mark.parametrize("tamper", TAMPERS.values(), ids=TAMPERS.keys())
async def test_tampering_is_detected(tmp_path, tamper):
    await write(tmp_path, 6)
    ls = lines(tmp_path)
    tamper(ls)
    put(tmp_path, ls)
    with pytest.raises(LedgerError):
        verify_ledger(tmp_path, [VKEY])


async def test_rewrite_and_resign_with_another_key_is_rejected(tmp_path):
    await write(tmp_path, 4)
    attacker_skey, _ = generate_key(ORIGIN)
    (tmp_path / LEDGER_FILE).unlink()
    (tmp_path / CHECKPOINT_FILE).unlink()
    sink = LedgerSink(tmp_path, attacker_skey)
    await sink.emit(rec(0))
    with pytest.raises(LedgerError, match="trusted"):
        verify_ledger(tmp_path, [VKEY])


async def test_rollback_is_caught_only_with_an_anchor(tmp_path):
    """Drop the last records and restore an old checkpoint: the signature is
    genuine, so only the write-once anchor can tell."""
    d, anchor = tmp_path / "log", tmp_path / "anchor"
    await write(d, 3, anchor=anchor)
    old_lines, old_cp = lines(d), (d / CHECKPOINT_FILE).read_text()
    sink = LedgerSink(d, SKEY, anchor=anchor)
    await sink.emit(rec(3))
    await sink.emit(rec(4))
    put(d, old_lines)
    (d / CHECKPOINT_FILE).write_text(old_cp)
    assert verify_ledger(d, [VKEY]).size == 3  # undetectable without the anchor
    with pytest.raises(LedgerError, match="rolled back"):
        verify_ledger(d, [VKEY], anchor=anchor)
    assert sorted(p.name for p in anchor.iterdir()) == sorted(f"{n}.note" for n in range(0, 6))


async def test_sink_refuses_to_append_to_a_tampered_ledger(tmp_path):
    await write(tmp_path, 3)
    ls = lines(tmp_path)
    ls.pop(1)
    put(tmp_path, ls)
    with pytest.raises(LedgerError):
        await LedgerSink(tmp_path, SKEY).emit(rec(9))


async def test_outside_append_is_detected(tmp_path):
    sink = await write(tmp_path, 2)
    with open(tmp_path / LEDGER_FILE, "a") as f:
        f.write(lines(tmp_path)[0])
    with pytest.raises(LedgerError, match="changed outside"):
        await sink.emit(rec(2))


async def test_checkpoint_every_n_and_interrupted_write(tmp_path):
    sink = await write(tmp_path, 5, checkpoint_every=4)
    v = verify_ledger(tmp_path, [VKEY])
    assert (v.size, v.checkpoint_size) == (5, 4)
    # A restart signs the uncovered tail.
    await LedgerSink(tmp_path, SKEY).checkpoint()
    assert verify_ledger(tmp_path, [VKEY]).checkpoint_size == 5
    await sink.aclose()


def test_cli(tmp_path, capsys):
    asyncio.run(write(tmp_path, 2))
    assert main(["verify", str(tmp_path), "--vkey", VKEY]) == 0
    assert "OK: 2 records" in capsys.readouterr().out
    ls = lines(tmp_path)
    ls.pop(0)
    put(tmp_path, ls)
    assert main(["verify", str(tmp_path), "--vkey", VKEY]) == 1
    assert main(["keygen", "example.com/log"]) == 0
    assert "PRIVATE+KEY+example.com/log+" in capsys.readouterr().out


@given(st.integers(0, 10**9), st.integers(1, 255))
@settings(max_examples=150, deadline=None,
          suppress_health_check=[HealthCheck.function_scoped_fixture])
def test_any_single_byte_change_is_detected(tmp_path_factory, pos, delta):
    d = tmp_path_factory.mktemp("ledger")
    asyncio.run(write(d, 4, fsync=False))
    raw = bytearray((d / LEDGER_FILE).read_bytes())
    i = pos % len(raw)
    raw[i] = (raw[i] + delta) % 256
    (d / LEDGER_FILE).write_bytes(bytes(raw))
    with pytest.raises(LedgerError):
        verify_ledger(d, [VKEY])


def test_os_is_supported():
    assert os.name in ("posix", "nt")
