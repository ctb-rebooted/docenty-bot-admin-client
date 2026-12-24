"""Shared exception types. Messages here are safe to expose to callers
(never embed secrets — keys/tokens must not appear in any message)."""

from __future__ import annotations


class AdminError(Exception):
    """Base for all bot-admin errors."""


class PrincipalError(AdminError):
    """Identity could not be established (bad/expired/missing token)."""


class AuthzError(AdminError):
    """Caller is authenticated but not authorized for this resource."""


class WriteNotAllowedError(AuthzError):
    """Caller's role cannot perform this write (needs Owner/Manager)."""


class NotFoundError(AdminError):
    """Requested bot/skill/item does not exist or is out of scope."""


class BackendError(AdminError):
    """Delegated backend (BE/FE) call failed. Never carries secrets."""


class ValidationError(AdminError):
    """Caller supplied a malformed argument (e.g. a bad date format).
    Message is safe to show and should tell the operator the expected form."""


class ScopeNotAppliedError(BackendError):
    """요청한 공개 범위가 저장되지 않았다(문서 자체는 저장됨)."""


class ScopeNotSupportedError(BackendError):
    """서버가 공개 범위를 지원하는지 확인되지 않아 직원용 업로드를 시작하지 않았다(아무것도 저장 안 됨)."""
