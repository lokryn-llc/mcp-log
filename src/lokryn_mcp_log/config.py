"""Configuration for logging proxy."""

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Literal
from uuid import uuid4

from lokryn_mcp_log.schema import SENSITIVITY_CONFIDENTIAL


@dataclass(frozen=True)
class LogConfig:
    """Configuration for the logging proxy.

    Attributes:
        actor_id: Identifier for the actor (session/agent/user). Auto-generated if not provided.
        environment: Deployment environment (e.g., "production", "staging", "development").
        component: Component name for logs. Defaults to "mcp-client".
        policy_tags: Compliance tags to attach to all logs (e.g., ["SOC2", "HIPAA"]).
        default_sensitivity: Default sensitivity level for logs.
        session_id: MCP session identifier. Auto-generated if not provided.
        client_id: Client identifier (optional).
        client_version: Client version (optional).
        redact: How tool and prompt arguments are redacted before logging.
            True (default) replaces values of secret-looking keys
            (``redact.DEFAULT_SECRET_KEYS``); False logs arguments as given; a
            callable ``(name, arguments) -> arguments`` does it your way.
        log_results: What to record about results. "digest" (default) logs the
            SHA-256 and size of the result as canonical JSON; "none" logs
            nothing; "full" logs the result itself (may contain sensitive data).
    """

    environment: str
    actor_id: str = field(default_factory=lambda: f"session_{uuid4().hex[:12]}")
    component: str = "mcp-client"
    policy_tags: Sequence[str] = field(default_factory=list)
    default_sensitivity: int = SENSITIVITY_CONFIDENTIAL
    session_id: str = field(default_factory=lambda: f"mcp_{uuid4().hex[:16]}")
    client_id: str = ""
    client_version: str = ""
    redact: bool | Callable[[str, Mapping[str, Any]], Mapping[str, Any]] = True
    log_results: Literal["none", "digest", "full"] = "digest"

    def __post_init__(self) -> None:
        if self.log_results not in ("none", "digest", "full"):
            raise ValueError(
                f"log_results must be 'none', 'digest' or 'full', not {self.log_results!r}"
            )
