"""FastAPI bearer-authentication dependency for ``/admin/v1/*`` (Issue #29)."""

from __future__ import annotations

import re
from typing import Any, cast

from fastapi import Request

from free_router.core.admin import (
    AdminAuthError,
    AdminService,
    AdminUnavailableError,
    AdminValidationError,
)
from free_router.core.admin_auth import AdminCredential
from free_router.core.logging import normalize_request_id

__all__ = ["require_admin_auth", "resolve_expected_revision"]

_REVISION_PATTERN = re.compile(r"^(?:W/)?\"?(\d+)\"?$")


def _admin_service(request: Request) -> AdminService:
    return cast("AdminService", request.app.state.admin_service)


def _correlation_id(request: Request) -> str:
    value: Any = getattr(request.state, "request_id", None)
    if isinstance(value, str) and value:
        return value
    value = getattr(request.app.state, "request_id", None)
    if isinstance(value, str) and value:
        return value
    return normalize_request_id(request.headers.get("X-Request-ID"))


async def require_admin_auth(request: Request) -> str:
    """Validate the bearer credential or fail closed with a safe ``401``/``503``."""
    if getattr(request.state, "admin_authenticated", False):
        return "operator"
    credential: AdminCredential | None = getattr(request.app.state, "admin_credential", None)
    if credential is None:
        raise AdminUnavailableError(
            "Administrative API is not configured.",
            code="admin_unconfigured",
        )

    service = _admin_service(request)
    correlation_id = _correlation_id(request)
    resource_id = request.url.path

    authorization = request.headers.get("authorization")
    if not authorization:
        await service.record_auth_failure(
            resource_id=resource_id,
            correlation_id=correlation_id,
            reason_code="missing_token",
        )
        raise AdminAuthError("Bearer authentication is required.")

    parts = authorization.split(" ", 1)
    if len(parts) != 2 or parts[0].lower() != "bearer" or not parts[1]:
        await service.record_auth_failure(
            resource_id=resource_id,
            correlation_id=correlation_id,
            reason_code="invalid_auth_scheme",
        )
        raise AdminAuthError("Authorization header must use the Bearer scheme.")

    if not credential.verify(parts[1]):
        await service.record_auth_failure(
            resource_id=resource_id,
            correlation_id=correlation_id,
            reason_code="invalid_token",
        )
        raise AdminAuthError("Invalid bearer credential.")

    request.state.admin_authenticated = True
    return "operator"


def resolve_expected_revision(if_match: str | None, body_revision: int | None) -> int:
    """Resolve the caller's expected deployment revision from header/body.

    ``If-Match`` accepts a quoted or unquoted non-negative integer and the weak
    form ``W/"N"``. Providing both header and body is accepted only when they
    agree.
    """
    header_revision: int | None = None
    if if_match is not None:
        raw = if_match.strip()
        match = _REVISION_PATTERN.match(raw)
        if match is None:
            raise AdminValidationError(
                "If-Match must be a non-negative deployment revision.", code="invalid_revision"
            )
        header_revision = int(match.group(1))

    if header_revision is None and body_revision is None:
        raise AdminValidationError(
            "An expected deployment revision is required via If-Match or expected_revision.",
            code="missing_revision",
        )
    if header_revision is not None and body_revision is not None:
        if header_revision != body_revision:
            raise AdminValidationError(
                "If-Match and expected_revision disagree.", code="revision_mismatch"
            )
    resolved = header_revision if header_revision is not None else body_revision
    if resolved is None or resolved < 0:
        raise AdminValidationError(
            "Expected revision must be a non-negative integer.", code="invalid_revision"
        )
    return resolved
