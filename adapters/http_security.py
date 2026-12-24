"""HTTP-only security helpers. The HTTP adapter must never hold the master key
or touch the DB: this module refuses to boot if operator env is present, and
maps core errors to safe HTTP statuses."""

from __future__ import annotations

import os

from core.errors import AuthzError, NotFoundError, PrincipalError, ValidationError

_OPERATOR_ENV = ["DCTY_BE_API_KEY", "DCTY_OPERATOR_EMAIL", "DCTY_PG_URL", "DCTY_MONGO_URI", "DCTY_MCP_TOKEN_SECRET"]


def assert_no_operator_env() -> None:
    """Fail-closed: never serve HTTP with master-key/DB env present."""
    present = [k for k in _OPERATOR_ENV if os.getenv(k)]
    if present:
        raise RuntimeError(
            "HTTP API refuses to start with operator env set "
            f"({', '.join(present)}). HTTP is user-token only; run operator mode via CLI/MCP locally."
        )


def status_for(exc: Exception) -> int:
    if isinstance(exc, PrincipalError):
        return 401
    if isinstance(exc, AuthzError):
        return 403
    if isinstance(exc, NotFoundError):
        return 404
    if isinstance(exc, (ValidationError, ValueError)):
        return 400
    return 500
