"""Process-local, single-use confirmation capabilities for risky MCP actions.

This mechanism does not claim to prove that a human clicked an approval UI.
It gives the MCP host a distinct prepare/execute boundary and lets the server
enforce that the confirmed principal, action and exact JSON arguments are the
ones executed.  The host remains responsible for keeping its approval step
outside autonomous model control.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import secrets
import threading
import time
from dataclasses import dataclass
from typing import Any

from core.errors import ValidationError

CONFIRMATION_TTL_SECONDS = 300
MAX_PENDING_CONFIRMATIONS = 128
# A 5 MiB media upload expands to about 6.7 MiB in base64.  Keep enough room
# for its envelope while bounding transcript-controlled canonicalization work.
MAX_CONFIRMATION_ARGUMENT_BYTES = 8 * 1024 * 1024


@dataclass(frozen=True)
class _PreparedAction:
    actor_email: str
    action: str
    argument_digest: str
    expires_at: float


def _argument_digest(arguments: Any) -> str:
    if isinstance(arguments, dict):
        # MCP omits optional None fields while Python wrappers receive their
        # defaults. Treat those representations as the same request.
        arguments = {key: value for key, value in arguments.items() if value is not None}
    try:
        encoded = json.dumps(
            arguments,
            ensure_ascii=False,
            allow_nan=False,
            separators=(",", ":"),
            sort_keys=True,
        ).encode("utf-8")
    except (TypeError, ValueError):
        raise ValidationError("확인할 인자는 유효한 JSON 값이어야 합니다.") from None
    if len(encoded) > MAX_CONFIRMATION_ARGUMENT_BYTES:
        raise ValidationError("확인할 인자 크기가 허용 범위를 초과했습니다.")
    return hashlib.sha256(encoded).hexdigest()


class ConfirmationStore:
    """Bounded in-memory store; capabilities die with the MCP process."""

    def __init__(
        self,
        allowed_actions: set[str],
        *,
        ttl_seconds: int = CONFIRMATION_TTL_SECONDS,
        max_pending: int = MAX_PENDING_CONFIRMATIONS,
    ) -> None:
        if not allowed_actions or ttl_seconds <= 0 or max_pending <= 0:
            raise ValueError("confirmation store configuration is invalid")
        self._allowed_actions = frozenset(allowed_actions)
        self._ttl_seconds = ttl_seconds
        self._max_pending = max_pending
        self._pending: dict[str, _PreparedAction] = {}
        self._lock = threading.Lock()

    @property
    def allowed_actions(self) -> tuple[str, ...]:
        return tuple(sorted(self._allowed_actions))

    def _prune_expired(self, now: float) -> None:
        expired = [token for token, item in self._pending.items() if item.expires_at <= now]
        for token in expired:
            self._pending.pop(token, None)

    def prepare(self, actor_email: str, action: str, arguments: dict[str, Any]) -> dict:
        if action not in self._allowed_actions:
            raise ValidationError("이 작업은 prepare/confirm 대상으로 등록되지 않았습니다.")
        if not isinstance(actor_email, str) or not actor_email.strip():
            raise ValidationError("확인 capability에 바인딩할 인증 주체가 없습니다.")
        if not isinstance(arguments, dict):
            raise ValidationError("확인할 arguments는 객체여야 합니다.")
        digest = _argument_digest(arguments)
        now = time.monotonic()
        with self._lock:
            self._prune_expired(now)
            if len(self._pending) >= self._max_pending:
                raise ValidationError("대기 중인 확인이 너무 많습니다. 만료 후 다시 시도하세요.")
            token = secrets.token_urlsafe(32)
            self._pending[token] = _PreparedAction(
                actor_email=actor_email,
                action=action,
                argument_digest=digest,
                expires_at=now + self._ttl_seconds,
            )
        return {
            "confirmation_token": token,
            "action": action,
            "argument_digest": digest,
            "expires_in_seconds": self._ttl_seconds,
            "single_use": True,
        }

    def consume(
        self,
        token: str,
        actor_email: str,
        action: str,
        arguments: dict[str, Any],
    ) -> None:
        """Consume before dispatch, including on mismatch, to prevent probing/replay."""
        if not isinstance(token, str) or not token:
            raise ValidationError("prepare_mutation에서 받은 confirmation_token이 필요합니다.")
        digest = _argument_digest(arguments)
        now = time.monotonic()
        with self._lock:
            item = self._pending.pop(token, None)
        if item is None or item.expires_at <= now:
            raise ValidationError("확인 capability가 없거나 만료·사용되었습니다. 다시 prepare 하세요.")
        matches = (
            hmac.compare_digest(item.actor_email, actor_email)
            and hmac.compare_digest(item.action, action)
            and hmac.compare_digest(item.argument_digest, digest)
        )
        if not matches:
            raise ValidationError("확인된 주체·작업·인자가 현재 요청과 일치하지 않습니다. 다시 prepare 하세요.")
