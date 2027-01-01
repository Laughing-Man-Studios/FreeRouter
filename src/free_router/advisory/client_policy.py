"""Trusted-plane per-client disable policy (M8, spec §6, ADR-0017).

``X-Router-Client-Id`` is an operator-supplied policy label, not authentication
or an adversarial isolation boundary. Absent, empty, or malformed values map to
``"unidentified"``, which can also be listed in ``advisory.disabled_clients``.
"""

from __future__ import annotations

from collections.abc import Collection

from pydantic import BaseModel, ConfigDict

from free_router.advisory.types import AdvisorySkipReason
from free_router.core.config import CLIENT_ID_PATTERN, is_valid_client_id

__all__ = [
    "CLIENT_ID_HEADER",
    "CLIENT_ID_PATTERN",
    "UNIDENTIFIED_CLIENT_ID",
    "ClientPolicyResult",
    "check_client_policy",
    "is_valid_client_id",
    "resolve_client_id",
]

CLIENT_ID_HEADER = "X-Router-Client-Id"
UNIDENTIFIED_CLIENT_ID = "unidentified"


class ClientPolicyResult(BaseModel):
    """Content-free outcome of evaluating ``X-Router-Client-Id``."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    client_id: str
    disabled: bool
    skip_reason: AdvisorySkipReason | None = None


def resolve_client_id(raw_value: str | None) -> str:
    """Validate ``raw_value`` without stripping; return ``"unidentified"`` if invalid."""
    if raw_value is None or not is_valid_client_id(raw_value):
        return UNIDENTIFIED_CLIENT_ID
    return raw_value


def check_client_policy(
    raw_header: str | None,
    disabled_clients: Collection[str],
) -> ClientPolicyResult:
    """Match the validated client id exactly and case-sensitively against ``disabled_clients``."""
    client_id = resolve_client_id(raw_header)
    disabled = client_id in disabled_clients
    return ClientPolicyResult(
        client_id=client_id,
        disabled=disabled,
        skip_reason=AdvisorySkipReason.CLIENT_DISABLED if disabled else None,
    )
