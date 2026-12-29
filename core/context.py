"""Execution context: resolves the actor's identity (email) and picks the
delegation backend. Adapters build one context per request/invocation and hand
it to operations. Operations trust only the context."""

from __future__ import annotations

import os
from dataclasses import dataclass
from typing import Any, Callable, Literal

Backend = Literal["be", "fe"]

_OPERATOR_ENVS = ["DCTY_BE_API_KEY", "DCTY_OPERATOR_EMAIL", "DCTY_PG_URL", "DCTY_MONGO_URI"]


def resolve_subject(token: str | None) -> str:
    """운영자(BE) 경로에서만 쓰는 신원 확인. 늦게 불러와서 FE 토큰만 쓰는 배포본(디렉터리 플러그인)에는
    core/principal.py(운영자용 Google 토큰 검증)를 싣지 않아도 되게 한다."""
    from core.principal import resolve_subject as _resolve

    return _resolve(token)


def operator_env_present() -> bool:
    """Return True when at least one operator env var is set. Used by adapters
    to decide whether to default to the 'be' backend."""
    return any(os.getenv(k) for k in _OPERATOR_ENVS)


@dataclass
class AdminContext:
    actor_email: str
    backend: Any  # BeBackend | FeBackend (duck-typed)
    audit_sink: Callable[..., None]

    async def resolve_actor(self) -> str:
        """Resolve consumer identity lazily from the authenticated FE response."""
        from core.backends.fe import FeBackend

        if isinstance(self.backend, FeBackend):
            self.actor_email = (await self.backend.identity())["email"]
        return self.actor_email


def build_context(
    *,
    user_token: str | None,
    backend: Backend,
    audit_sink: Callable[..., None],
    resolve: Callable[[str | None], str] | None = None,
) -> AdminContext:
    """`backend='be'` → operator (master key + DB authz); requires identity via
    token or DCTY_OPERATOR_EMAIL. `backend='fe'` → end-user (user token → FE)."""
    resolver = resolve or resolve_subject
    if backend == "fe":
        from core.backends.fe import FeBackend

        email = "(fe-token)"  # FE tokens are not operator/Google identity tokens.
        return AdminContext(actor_email=email, backend=FeBackend(token=user_token), audit_sink=audit_sink)
    # operator
    from core.backends.be import BeBackend

    email = resolver(user_token)
    return AdminContext(actor_email=email, backend=BeBackend(), audit_sink=audit_sink)
