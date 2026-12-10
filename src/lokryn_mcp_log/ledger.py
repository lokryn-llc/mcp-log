"""Tamper-evident local audit log on Lokryn ledger format 1.

``LedgerSink`` appends each record to ``<directory>/ledger.jsonl`` as a
hash-chained entry and keeps a signed checkpoint of the whole log in
``<directory>/checkpoint``. The hashing, Merkle tree and checkpoint format are
the ones in lokryn-merkle-tree 0.2.0 (``SPEC.md`` there) and Pipe Audit's
ledger:

- ``record_hash = SHA-256(0x00 || prev_hash || content)``, GENESIS = 32 zero bytes.
- RFC 9162 Merkle tree over the record hashes.
- Checkpoints are C2SP tlog-checkpoints, signed as C2SP signed notes with
  Ed25519. Keys are Go ``sumdb/note`` skey/vkey strings, the same as ``pipa``.
- With ``anchor``, every checkpoint is also written once, never overwritten,
  as ``<anchor>/<size>.note``. Put the anchor where this host cannot rewrite
  it (an S3 Object Lock bucket, a WORM share); verification then catches
  rollback and rewritten history even by someone holding the signing key.

Each line of ``ledger.jsonl`` is::

    {"prev_hash": hex, "proto": base64(LogRequest bytes), "record": {...},
     "record_hash": hex}

``content`` is ``u32be(len(tag)) || tag || u32be(len(proto)) || proto`` with
tag ``mcp-log/record/1``. ``record`` is the same LogRequest as JSON for
people and tools; the verifier checks it decodes from ``proto`` unchanged,
so editing either one is detected.

One process may write a ledger directory at a time.

Requires the ``ledger`` extra: ``pip install "lokryn-mcp-log[ledger]"``.
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import struct
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

import anyio
from google.protobuf.json_format import MessageToDict

from lokryn_mcp_log.schema import log_pb2

if TYPE_CHECKING:  # pragma: no cover
    from merkle_tree import Signer, Verifier

CONTENT_TAG = b"mcp-log/record/1"
LEDGER_FILE = "ledger.jsonl"
CHECKPOINT_FILE = "checkpoint"
KEY_ENV = "MCP_LOG_LEDGER_KEY"
GENESIS = bytes(32)
EMPTY_ROOT = hashlib.sha256(b"").digest()


class LedgerError(Exception):
    """The ledger, its checkpoint or its anchor is damaged, untrusted or inconsistent."""


def _require_merkle_tree() -> Any:
    try:
        import merkle_tree
    except ImportError as e:  # pragma: no cover - exercised only without the extra
        raise ImportError(
            'LedgerSink needs the "ledger" extra: pip install "lokryn-mcp-log[ledger]"'
        ) from e
    return merkle_tree


# ---------------------------------------------------------------------------
# Format
# ---------------------------------------------------------------------------


def content(proto: bytes) -> bytes:
    """Unambiguous record content: each field u32 big-endian length-prefixed."""
    out = bytearray()
    for field in (CONTENT_TAG, proto):
        out += struct.pack(">I", len(field)) + field
    return bytes(out)


def record_hash(prev: bytes, proto: bytes) -> bytes:
    return hashlib.sha256(b"\x00" + prev + content(proto)).digest()


def _node(left: bytes, right: bytes) -> bytes:
    return hashlib.sha256(b"\x01" + left + right).digest()


class _Frontier:
    """Running RFC 9162 tree head in O(log n) memory.

    Holds the roots of the perfect subtrees that make up the tree, largest
    first, exactly like the 1 bits of the size.
    """

    def __init__(self) -> None:
        self.size = 0
        self._stack: list[bytes] = []

    def append(self, leaf: bytes) -> None:
        h = leaf
        n = self.size
        while n & 1:
            h = _node(self._stack.pop(), h)
            n >>= 1
        self._stack.append(h)
        self.size += 1

    def root(self) -> bytes:
        if not self._stack:
            return EMPTY_ROOT
        r = self._stack[-1]
        for h in reversed(self._stack[:-1]):
            r = _node(h, r)
        return r


def _line(record: log_pb2.LogRequest, proto: bytes, prev: bytes, rh: bytes) -> bytes:
    entry = {
        "prev_hash": prev.hex(),
        "proto": base64.b64encode(proto).decode("ascii"),
        "record": MessageToDict(record, preserving_proto_field_name=True),
        "record_hash": rh.hex(),
    }
    return (json.dumps(entry, sort_keys=True, separators=(",", ":")) + "\n").encode("utf-8")


# ---------------------------------------------------------------------------
# Keys
# ---------------------------------------------------------------------------


def signer_from_skey(skey: str) -> Signer:
    """Parse a Go sumdb/note signer key: ``PRIVATE+KEY+name+keyid+base64(0x01||seed)``."""
    mt = _require_merkle_tree()
    text = skey.strip()
    if not text.startswith("PRIVATE+KEY+"):
        raise LedgerError("signing key must start with PRIVATE+KEY+")
    parts = text[len("PRIVATE+KEY+") :].split("+", 2)
    if len(parts) != 3:
        raise LedgerError("signing key must be PRIVATE+KEY+<name>+<key id>+<key>")
    name, key_id, material = parts
    try:
        raw = base64.b64decode(material, validate=True)
    except ValueError as e:
        raise LedgerError("signing key is not valid base64") from e
    if len(raw) != 33 or raw[0] != 0x01:
        raise LedgerError("signing key is not an Ed25519 key")
    signer = mt.Signer(name, raw[1:])
    if signer.key_id.hex() != key_id:
        raise LedgerError("signing key id does not match the key")
    return signer


def signer_key(signer: Signer) -> str:
    """The skey string for ``signer``. Keep it secret."""
    material = base64.b64encode(b"\x01" + signer.private_key_bytes()).decode()
    return f"PRIVATE+KEY+{signer.name}+{signer.key_id.hex()}+{material}"


def generate_key(origin: str) -> tuple[str, str]:
    """A new (skey, vkey) pair whose key name is ``origin``."""
    mt = _require_merkle_tree()
    signer = mt.Signer.generate(origin)
    return signer_key(signer), signer.verifier_key()


def _verifiers(vkeys: Iterable[str | Verifier]) -> list[Verifier]:
    mt = _require_merkle_tree()
    out = [v if isinstance(v, mt.Verifier) else mt.Verifier(v) for v in vkeys]
    if not out:
        raise LedgerError("at least one trusted verifier key is required")
    return out


# ---------------------------------------------------------------------------
# Verification
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Verified:
    """A ledger whose chain, checkpoint and (if given) anchor all check out."""

    size: int
    """Records in ledger.jsonl."""
    checkpoint_size: int
    """Records covered by the signed checkpoint (equal to ``size`` unless a
    write was interrupted between appending and checkpointing)."""
    root: str
    """Hex Merkle root over all ``size`` records."""
    head: str
    """Hex record_hash of the last record (GENESIS for an empty ledger)."""
    anchored_size: int | None
    """Size of the newest anchored checkpoint, or None without an anchor."""


def _read_entries(path: Path) -> tuple[list[bytes], _Frontier, list[bytes]]:
    """Check every line; return record hashes, the frontier, and prefix roots."""
    leaves: list[bytes] = []
    frontier = _Frontier()
    prev = GENESIS
    try:
        data = path.read_bytes()
    except FileNotFoundError:
        return leaves, frontier, [EMPTY_ROOT]
    if data and not data.endswith(b"\n"):
        raise LedgerError(f"{path.name}: last line is incomplete (interrupted write?)")
    roots = [EMPTY_ROOT]
    for i, raw in enumerate(data.splitlines()):
        where = f"{path.name} line {i + 1}"
        try:
            entry = json.loads(raw)
            proto = base64.b64decode(entry["proto"], validate=True)
            stored_prev = bytes.fromhex(entry["prev_hash"])
            stored_hash = bytes.fromhex(entry["record_hash"])
            shown = entry["record"]
        except Exception as e:
            raise LedgerError(f"{where}: malformed entry ({type(e).__name__})") from None
        if set(entry) != {"prev_hash", "proto", "record", "record_hash"}:
            raise LedgerError(f"{where}: unexpected fields {sorted(entry)}")
        if stored_prev != prev:
            raise LedgerError(f"{where}: prev_hash does not link to the previous record")
        rh = record_hash(prev, proto)
        if rh != stored_hash:
            raise LedgerError(f"{where}: record_hash does not match the record")
        try:
            decoded = log_pb2.LogRequest.FromString(proto)
        except Exception:
            raise LedgerError(f"{where}: proto is not a LogRequest") from None
        if MessageToDict(decoded, preserving_proto_field_name=True) != shown:
            raise LedgerError(f"{where}: record JSON differs from the signed proto")
        leaves.append(rh)
        frontier.append(rh)
        roots.append(frontier.root())
        prev = rh
    return leaves, frontier, roots


def _open(note: str, verifiers: list[Verifier], what: str) -> Any:
    mt = _require_merkle_tree()
    try:
        return mt.open_checkpoint(note, verifiers)
    except mt.CheckpointError as e:
        raise LedgerError(f"{what}: {e}") from None


def _newest_anchored(anchor: Path, verifiers: list[Verifier], origin: str) -> Any | None:
    best = None
    if not anchor.is_dir():
        raise LedgerError(f"anchor {anchor} is not a directory")
    for p in anchor.iterdir():
        stem, dot, ext = p.name.partition(".")
        if ext != "note" or not stem.isdigit():
            continue
        cp = _open(p.read_text(encoding="utf-8"), verifiers, f"anchored checkpoint {p.name}")
        if cp.origin != origin:
            continue
        if cp.size != int(stem):
            raise LedgerError(f"anchored checkpoint {p.name} has size {cp.size}")
        if best is None or cp.size > best.size:
            best = cp
    return best


def verify_ledger(
    directory: str | os.PathLike[str],
    vkeys: Sequence[str | Verifier],
    *,
    anchor: str | os.PathLike[str] | None = None,
) -> Verified:
    """Verify a ledger directory. Raises LedgerError on any problem.

    Checks every record's hash chain and JSON/proto agreement, that the signed
    checkpoint is signed by a trusted key and matches a prefix of the log, and
    with ``anchor`` that the log still extends the newest anchored checkpoint.
    """
    directory = Path(directory)
    verifiers = _verifiers(vkeys)
    leaves, frontier, roots = _read_entries(directory / LEDGER_FILE)
    cp_path = directory / CHECKPOINT_FILE
    if not cp_path.exists():
        if leaves:
            raise LedgerError("records are present but the signed checkpoint is missing")
        return Verified(0, 0, EMPTY_ROOT.hex(), GENESIS.hex(), None)
    cp = _open(cp_path.read_text(encoding="utf-8"), verifiers, "checkpoint")
    if cp.size > len(leaves):
        raise LedgerError(
            f"the signed checkpoint covers {cp.size} records but the ledger has {len(leaves)}"
            " (records were deleted)"
        )
    if roots[cp.size].hex() != cp.root:
        raise LedgerError("the ledger does not match its signed checkpoint")
    anchored_size = None
    if anchor is not None:
        anchored = _newest_anchored(Path(anchor), verifiers, cp.origin)
        if anchored is not None:
            if anchored.size > len(leaves):
                raise LedgerError(
                    f"the anchor holds a checkpoint at size {anchored.size} but the ledger has"
                    f" {len(leaves)} records (rolled back)"
                )
            if roots[anchored.size].hex() != anchored.root:
                raise LedgerError(
                    f"the first {anchored.size} records differ from the anchored checkpoint"
                )
            anchored_size = anchored.size
    head = leaves[-1] if leaves else GENESIS
    return Verified(len(leaves), cp.size, frontier.root().hex(), head.hex(), anchored_size)


# ---------------------------------------------------------------------------
# Sink
# ---------------------------------------------------------------------------


class LedgerSink:
    """Append records to a signed, hash-chained local ledger.

    Args:
        directory: Ledger directory; created if missing.
        signing_key: Signer, or skey string. Defaults to ``$MCP_LOG_LEDGER_KEY``.
            Keep it off the log host in production (KMS signing is on the roadmap).
        anchor: Optional write-once directory for checkpoint copies.
        checkpoint_every: Sign a checkpoint every N records (default 1). Records
            after the last checkpoint can be truncated undetected until the
            next one; ``checkpoint()`` or ``aclose()`` signs immediately.
        fsync: fsync each append and checkpoint (default True).

    On start an existing ledger is verified with the signer's own key, and the
    sink refuses to append to a ledger that fails verification.
    """

    def __init__(
        self,
        directory: str | os.PathLike[str],
        signing_key: Signer | str | None = None,
        *,
        anchor: str | os.PathLike[str] | None = None,
        checkpoint_every: int = 1,
        fsync: bool = True,
    ) -> None:
        mt = _require_merkle_tree()
        if signing_key is None:
            signing_key = os.environ.get(KEY_ENV, "").strip() or None
        if signing_key is None:
            raise LedgerError(
                f"a signing key is required: pass signing_key or set {KEY_ENV}"
                " (create one with: python -m lokryn_mcp_log.ledger keygen <origin>)"
            )
        if isinstance(signing_key, str):
            signing_key = signer_from_skey(signing_key)
        if checkpoint_every < 1:
            raise ValueError("checkpoint_every must be at least 1")
        self._signer = signing_key
        self._verifier = mt.Verifier(signing_key.verifier_key())
        self._origin = signing_key.name
        self._dir = Path(directory)
        self._anchor = Path(anchor) if anchor is not None else None
        self._every = checkpoint_every
        self._fsync = fsync
        self._lock = anyio.Lock()
        self._loaded = False
        self._frontier = _Frontier()
        self._head = GENESIS
        self._offset = 0
        self._signed_size = 0

    @property
    def origin(self) -> str:
        return self._origin

    @property
    def vkey(self) -> str:
        """The verifier key to give auditors."""
        return self._signer.verifier_key()

    def _load(self) -> None:
        self._dir.mkdir(parents=True, exist_ok=True)
        if self._anchor is not None:
            self._anchor.mkdir(parents=True, exist_ok=True)
        verified = verify_ledger(self._dir, [self._verifier], anchor=self._anchor)
        leaves, frontier, _ = _read_entries(self._dir / LEDGER_FILE)
        self._frontier = frontier
        self._head = leaves[-1] if leaves else GENESIS
        path = self._dir / LEDGER_FILE
        self._offset = path.stat().st_size if path.exists() else 0
        self._signed_size = verified.checkpoint_size
        if verified.checkpoint_size < verified.size or not (self._dir / CHECKPOINT_FILE).exists():
            self._write_checkpoint()
        self._loaded = True

    def _append(self, line: bytes, rh: bytes) -> None:
        path = self._dir / LEDGER_FILE
        with open(path, "ab") as f:
            if f.tell() != self._offset:
                raise LedgerError(
                    f"{path} changed outside this sink (expected {self._offset} bytes,"
                    f" found {f.tell()})"
                )
            f.write(line)
            f.flush()
            if self._fsync:
                os.fsync(f.fileno())
        self._offset += len(line)
        self._frontier.append(rh)
        self._head = rh
        if self._frontier.size - self._signed_size >= self._every:
            self._write_checkpoint()

    def _write_checkpoint(self) -> None:
        mt = _require_merkle_tree()
        cp = mt.Checkpoint(self._origin, self._frontier.size, self._frontier.root().hex())
        note = self._signer.sign(cp)
        target = self._dir / CHECKPOINT_FILE
        tmp = target.with_suffix(".tmp")
        with open(tmp, "w", encoding="utf-8", newline="\n") as f:
            f.write(note)
            f.flush()
            if self._fsync:
                os.fsync(f.fileno())
        os.replace(tmp, target)
        if self._anchor is not None:
            anchored = self._anchor / f"{cp.size}.note"
            try:
                fd = os.open(anchored, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o444)
            except FileExistsError:
                if anchored.read_text(encoding="utf-8") != note:
                    raise LedgerError(
                        f"{anchored} already holds a different checkpoint at this size"
                    ) from None
            else:
                with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as f:
                    f.write(note)
                    f.flush()
                    if self._fsync:
                        os.fsync(f.fileno())
        self._signed_size = cp.size

    async def emit(self, record: log_pb2.LogRequest) -> None:
        """Append ``record`` and, per ``checkpoint_every``, sign a new checkpoint."""
        proto = record.SerializeToString(deterministic=True)
        async with self._lock:
            if not self._loaded:
                await anyio.to_thread.run_sync(self._load)
            rh = record_hash(self._head, proto)
            line = _line(record, proto, self._head, rh)
            await anyio.to_thread.run_sync(self._append, line, rh)

    async def checkpoint(self) -> None:
        """Sign a checkpoint now if any record is not yet covered."""
        async with self._lock:
            if not self._loaded:
                await anyio.to_thread.run_sync(self._load)
            if self._frontier.size > self._signed_size:
                await anyio.to_thread.run_sync(self._write_checkpoint)

    async def aclose(self) -> None:
        await self.checkpoint()


# ---------------------------------------------------------------------------
# CLI: python -m lokryn_mcp_log.ledger
# ---------------------------------------------------------------------------


def main(argv: Sequence[str] | None = None) -> int:
    import argparse
    import sys

    parser = argparse.ArgumentParser(prog="python -m lokryn_mcp_log.ledger")
    sub = parser.add_subparsers(dest="cmd", required=True)
    kg = sub.add_parser("keygen", help="print a new signing key (skey) and verifier key (vkey)")
    kg.add_argument("origin", help="log name, e.g. lokryn.com/mcp-log/<deployment>")
    vf = sub.add_parser("verify", help="verify a ledger directory")
    vf.add_argument("directory")
    vf.add_argument("--vkey", action="append", default=[], help="trusted verifier key")
    vf.add_argument("--anchor", help="write-once anchor directory")
    args = parser.parse_args(argv)

    if args.cmd == "keygen":
        skey, vkey = generate_key(args.origin)
        print(f"skey (secret, e.g. ${KEY_ENV}): {skey}")
        print(f"vkey (give to verifiers):       {vkey}")
        return 0

    vkeys = args.vkey or [
        v for v in os.environ.get("MCP_LOG_LEDGER_VKEY", "").split(",") if v.strip()
    ]
    try:
        v = verify_ledger(args.directory, vkeys, anchor=args.anchor)
    except LedgerError as e:
        print(f"FAIL: {e}", file=sys.stderr)
        return 1
    print(
        f"OK: {v.size} records, checkpoint covers {v.checkpoint_size}, root {v.root}"
        + (f", anchored at {v.anchored_size}" if v.anchored_size is not None else "")
    )
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
