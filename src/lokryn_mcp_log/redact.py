"""Redaction of secrets in logged arguments, and digests of results."""

import hashlib
import json
import re
from collections.abc import Callable, Iterable, Mapping
from typing import Any

from lokryn_mcp_log.builder import MAX_DEPTH, json_safe

REDACTED = "[REDACTED]"

#: Argument names whose values are replaced by default. Names are compared
#: after lower-casing and removing "-", "_" and spaces, so "API-Key",
#: "api_key" and "apiKey" all match "apikey".
DEFAULT_SECRET_KEYS: frozenset[str] = frozenset(
    {
        "password",
        "passwd",
        "passphrase",
        "secret",
        "clientsecret",
        "token",
        "accesstoken",
        "refreshtoken",
        "idtoken",
        "apikey",
        "authorization",
        "auth",
        "cookie",
        "setcookie",
        "privatekey",
        "sessionid",
        "ssn",
        "creditcard",
        "cardnumber",
        "cvv",
        "cvc",
        "pin",
    }
)

Redactor = Callable[[str, Mapping[str, Any]], Mapping[str, Any]]
"""``redactor(name, arguments) -> arguments to log``; ``name`` is the tool or prompt."""

_SEP = re.compile(r"[-_\s]")


def _norm(key: Any) -> str:
    return _SEP.sub("", str(key)).lower()


def redact_keys(keys: Iterable[str] = DEFAULT_SECRET_KEYS) -> Redactor:
    """A redactor that replaces the value of any matching key, at any depth.

    Matching is on the normalised key name (see DEFAULT_SECRET_KEYS). The
    replaced value is logged as "[REDACTED]", so the record still shows the
    argument was present.
    """
    wanted = frozenset(_norm(k) for k in keys)

    def walk(value: Any, depth: int) -> Any:
        if depth > MAX_DEPTH:
            return value
        if isinstance(value, Mapping):
            return {
                k: REDACTED if _norm(k) in wanted else walk(v, depth + 1)
                for k, v in value.items()
            }
        if isinstance(value, (list, tuple)):
            return [walk(v, depth + 1) for v in value]
        return value

    def redactor(name: str, arguments: Mapping[str, Any]) -> Mapping[str, Any]:
        return walk(arguments, 0)

    return redactor


def digest(value: Any) -> tuple[str, int]:
    """SHA-256 and byte length of ``value`` as canonical JSON.

    Pydantic models (MCP results) are dumped in JSON mode by alias, so the
    bytes match what went over the wire as closely as the SDK allows. Keys are
    sorted and separators fixed, so equal results give equal digests.
    """
    dump = getattr(value, "model_dump", None)
    if callable(dump):
        try:
            value = dump(mode="json", by_alias=True, exclude_none=True)
        except Exception:
            pass
    data = json.dumps(
        json_safe(value), sort_keys=True, separators=(",", ":"), ensure_ascii=False
    ).encode("utf-8")
    return hashlib.sha256(data).hexdigest(), len(data)
