"""A/S 자료실(데이터레이크 문서 대장) 작업.

A/S 콘솔만 쓰는 고객사는 A/S 콘솔에서만 일한다. 그 고객사의 자료는 콘솔 「자료실」이 원본이고,
자료실 → A/S 챗봇 지식(봇 사본) · 기사 포털로 한 방향으로 흘러간다. 그래서 이 고객사의 자료는
`ingest_markdown`(봇 지식에 바로 쓰기)이 아니라 여기 도구로 자료실에 쓴다:
- 봇에 바로 올린 자료는 콘솔 자료실에 보이지 않는다.
- 자료실 사본을 봇 쪽에서 고치면 다음 동기화 때 자료실 내용으로 되돌아간다(FE 가 409 로 막는다).
- 「본사만」 범위 · 적용 제품 · 문제 종류는 자료실에만 있다.

FE 라우트(/api/v2/after-sales/{ws}/library*)가 콘솔 서버 액션을 그대로 불러 검증 · 감사 기록 · 학습 ·
봇 사본 동기화가 콘솔과 같다. 인가도 FE 가 콘솔과 같은 규칙으로 강제한다(읽기 = A/S · 고객 상담 역할,
쓰기 = A/S 관리자 · 고객 상담 관리자, 「본사만」은 관리자만 본다).
"""

from __future__ import annotations

from typing import Any

from core.context import AdminContext
from core.errors import ValidationError
from core.operations import _audit, _audit_value

SCOPES = ("customer", "internal", "hq")
KINDS = ("manual", "guide", "rule", "faq", "policy", "notice", "glossary", "etc")
# FE(MAX_LIBRARY_BODY_CHARS)와 같은 값. 넘으면 FE 가 413 으로 거절한다 — 보내기 전에 알려 준다
MAX_BODY_CHARS = 200_000


def _check_body(body: str) -> None:
    if not isinstance(body, str) or not body.strip():
        raise ValidationError("body(문서 내용)가 비어 있습니다.")
    if len(body.strip()) > MAX_BODY_CHARS:
        raise ValidationError(
            f"문서 내용이 {len(body.strip()):,}자입니다. A/S 자료실 문서 하나는 {MAX_BODY_CHARS:,}자까지입니다 — "
            "주제별로 나눠 여러 문서로 올려 주세요."
        )


def _check_fields(fields: dict[str, Any]) -> None:
    scope = fields.get("scope")
    if scope is not None and scope not in SCOPES:
        raise ValidationError('scope 는 "customer"(고객) · "internal"(내부) · "hq"(본사만) 가운데 하나여야 합니다.')
    kind = fields.get("kind")
    if kind is not None and kind not in KINDS:
        raise ValidationError(f"kind 는 {' · '.join(KINDS)} 가운데 하나여야 합니다.")


def _summary_fields(fields: dict[str, Any]) -> dict[str, Any]:
    """감사 기록용: 범위 · 종류는 그대로, 자유 텍스트 · 목록은 길이/개수만."""
    return {k: v if k in ("scope", "kind") else _audit_value(v) for k, v in fields.items()}


async def options(ctx: AdminContext, workspace_uid: str) -> dict:
    await ctx.resolve_actor()
    return await ctx.backend.as_library("options", workspace_uid)


async def list_documents(
    ctx: AdminContext,
    workspace_uid: str,
    *,
    query: str | None = None,
    scope: str | None = None,
    retired: bool = False,
    page: int = 1,
) -> dict:
    await ctx.resolve_actor()
    if scope is not None and scope not in SCOPES:
        raise ValidationError('scope 는 "customer" · "internal" · "hq" 가운데 하나여야 합니다.')
    if page < 1:
        raise ValidationError("page 는 1 이상이어야 합니다.")
    params = {"q": query, "scope": scope, "retired": "true" if retired else None, "page": str(page)}
    res = await ctx.backend.as_library("list", workspace_uid, params)
    _audit(ctx, "as_library_list", workspace_uid=workspace_uid, scope=scope, retired=retired, page=page,
           query=_audit_value(query) if query else None, count=len(res.get("items", [])) if isinstance(res, dict) else None)
    return res


async def get_document(ctx: AdminContext, workspace_uid: str, document_id: str) -> dict:
    await ctx.resolve_actor()
    res = await ctx.backend.as_library("get", workspace_uid, document_id)
    _audit(ctx, "as_library_get", workspace_uid=workspace_uid, document_id=document_id,
           chars=len(res.get("text", "")) if isinstance(res, dict) else None)
    return res


async def create_document(
    ctx: AdminContext,
    workspace_uid: str,
    *,
    title: str,
    scope: str,
    body: str,
    kind: str = "manual",
    product_ids: list[str] | None = None,
    problem_types: list[str] | None = None,
    description: str = "",
    owner_name: str = "",
) -> dict:
    await ctx.resolve_actor()
    fields = {
        "title": title,
        "kind": kind,
        "scope": scope,
        "product_ids": product_ids or [],
        "problem_types": problem_types or [],
        "description": description,
        "owner_name": owner_name,
    }
    _check_fields(fields)
    if not title or not title.strip():
        raise ValidationError("title(문서 이름)을 입력해 주세요.")
    _check_body(body)
    res = await ctx.backend.as_library("create", workspace_uid, {**fields, "body": body})
    _audit(ctx, "as_library_create", workspace_uid=workspace_uid, document_id=res.get("id") if isinstance(res, dict) else None,
           body=_audit_value(body), **_summary_fields(fields))
    return _with_notice(res, kind, scope)


async def update_document(ctx: AdminContext, workspace_uid: str, document_id: str, fields: dict[str, Any]) -> dict:
    await ctx.resolve_actor()
    allowed = {"title", "kind", "scope", "product_ids", "problem_types", "description", "owner_name"}
    unknown = set(fields) - allowed
    if unknown:
        raise ValidationError(
            f"바꿀 수 없는 칸입니다: {', '.join(sorted(unknown))}. 내용은 as_library_replace_text 로 바꿉니다."
        )
    if not fields:
        raise ValidationError("바꿀 칸을 하나 이상 주세요.")
    _check_fields(fields)
    res = await ctx.backend.as_library("update", workspace_uid, document_id, fields)
    _audit(ctx, "as_library_update", workspace_uid=workspace_uid, document_id=document_id, **_summary_fields(fields))
    if ("kind" in fields or "scope" in fields) and isinstance(res, dict):
        # 보내지 않은 칸은 지금 값으로 채워 저장되고, 수리 가이드 · 본사 규칙 + 고객 조합은 내부로 바뀐다(콘솔 규칙).
        # kind 나 scope 하나만 보내도 범위가 달라질 수 있어 저장된 실제 범위를 다시 읽어 돌려준다
        saved = await ctx.backend.as_library("get", workspace_uid, document_id)
        if isinstance(saved, dict):
            res = {**res, "kind": saved.get("kind"), "scope": saved.get("scope")}
            if fields.get("scope") and saved.get("scope") != fields["scope"]:
                res["scope_notice"] = _SCOPE_NOTICE
    return res


async def replace_text(ctx: AdminContext, workspace_uid: str, document_id: str, body: str) -> dict:
    await ctx.resolve_actor()
    _check_body(body)
    # 읽어 온 글이 원본 전체가 아니면(파일 문서 = 학습한 조각, 앞부분만 온 글) 고친 글로 교체하면 원본이 사라진다
    current = await ctx.backend.as_library("get", workspace_uid, document_id)
    if isinstance(current, dict) and (current.get("text_source") == "file" or current.get("truncated")):
        raise ValidationError(
            "이 문서는 파일(PDF·이미지 등)이거나 내용이 길어 전체 글을 읽을 수 없습니다. 글로 교체하면 원본 파일·뒷부분이 사라집니다 — "
            "A/S 콘솔 자료실에서 새 파일로 고치도록 안내하거나, 새 문서(as_library_create)로 올린 뒤 이 문서를 사용 중지하세요."
        )
    res = await ctx.backend.as_library("replace_text", workspace_uid, document_id, body)
    _audit(ctx, "as_library_replace_text", workspace_uid=workspace_uid, document_id=document_id, body=_audit_value(body))
    return res


async def set_retired(ctx: AdminContext, workspace_uid: str, document_id: str, retired: bool) -> dict:
    await ctx.resolve_actor()
    res = await ctx.backend.as_library("set_retired", workspace_uid, document_id, retired)
    _audit(ctx, "as_library_set_retired", workspace_uid=workspace_uid, document_id=document_id, retired=retired)
    return res


async def delete_document(ctx: AdminContext, workspace_uid: str, document_id: str) -> dict:
    await ctx.resolve_actor()
    res = await ctx.backend.as_library("delete", workspace_uid, document_id)
    _audit(ctx, "as_library_delete", workspace_uid=workspace_uid, document_id=document_id)
    return res


_SCOPE_NOTICE = "수리 가이드 · 본사 규칙은 고객 챗봇에 쓰지 않아 「고객」을 골라도 「내부」 범위로 저장됩니다."


def _with_notice(res: Any, kind: str | None, scope: str | None) -> Any:
    """수리 가이드 · 본사 규칙은 「고객」으로 골라도 「내부」로 저장된다(콘솔 규칙). 조용히 바뀌지 않게 알린다."""
    if isinstance(res, dict) and kind in ("guide", "rule") and scope == "customer":
        return {**res, "scope_notice": _SCOPE_NOTICE}
    return res
