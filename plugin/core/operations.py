"""Transport-agnostic bot-admin operations. Each takes an AdminContext and
delegates through ctx.backend. Reads require membership; writes require an admin
role and emit an audit record. Adapters (MCP/CLI/HTTP) call these."""

from __future__ import annotations

import asyncio
import collections
import hashlib
import os
import re
from datetime import datetime, timezone
from typing import Any

import httpx

from core import metrics
from core.context import AdminContext
from core.md_split import PART_MAX_BYTES, split_markdown
from core.errors import (
    AdminError,
    AuthzError,
    BackendError,
    NotFoundError,
    PrincipalError,
    ScopeNotAppliedError,
    ScopeNotSupportedError,
    ValidationError,
)
from core.preview_public import (
    public_preview_response as _public_preview_response,
    validate_preview_question,
)
from core.skill_workflow import (
    project_public_skill,
    project_public_steps,
    project_public_tools,
    redact_tool_secrets,
    restore_projected_tool_secrets,
    validate_workflow,
)

# `core.knowledge.list_sources` 가 sourceUid 없는 항목을 묶는 표시(core/knowledge.py:135).
# 그 모듈은 operator 전용(배포 클라에 없음)이라 import 하지 않고 값만 맞춰 둔다.
NO_SOURCE_SENTINEL = "(no-source)"

# 삭제 **절대 상한**. `max_delete` 는 호출자(=모델)가 올릴 수 있으므로 그것만으로는
# 사고 반경이 안 묶인다. 이 값은 인자로 못 올리고 운영자의 환경변수로만 바꾼다 -
# 이 레포가 다른 폭발 반경에 쓰는 방식과 같다(`EXPORT_TRANSCRIPT_CAP`, `SOURCE_SCAN_CAP`).
# 단점: 이 값보다 큰 이관을 되돌릴 때는 환경변수를 손대야 한다. 그게 바로 사람이
# 개입해야 하는 지점이라고 보고 그대로 둔다.
_CEILING_ENV = "DCTY_KNOWLEDGE_DELETE_CEILING"
DELETE_CEILING_DEFAULT = 200


def _delete_ceiling() -> int:
    raw = os.getenv(_CEILING_ENV, "")
    try:
        v = int(raw)
    except ValueError:
        return DELETE_CEILING_DEFAULT
    return v if v > 0 else DELETE_CEILING_DEFAULT


def _audit_value(value: Any) -> Any:
    """감사 기록용 값 요약. 자유 텍스트(프롬프트·지침·설명)는 **길이만** 남긴다.

    감사 파일·서버 로그는 로컬 디스크와 로그 수집기에 오래 남는다. 고객 프롬프트 원문이
    거기 쌓이면 안 된다. 문자열은 ``{"chars": n}``, 목록·맵은 ``{"items": n}`` 로 바꾸고
    bool·숫자·None 은 그대로 둔다. 키는 버리지 않는다 — 무엇이 바뀌었는지는 남아야 한다.
    """
    if isinstance(value, str):
        return {"chars": len(value)}
    if isinstance(value, (list, tuple, dict)):
        return {"items": len(value)}
    return value


# 원문 그대로 남기는 필드 — 식별자·구조 정보라 감사 추적에 필요하고 고객 문구가 아니다.
_AUDIT_KEEP_SKILL_FIELDS = frozenset({"name"})
_AUDIT_KEEP_STEP_FIELDS = frozenset({"id", "action", "tool", "required_fields", "max_failures", "retry_safe"})
_AUDIT_KEEP_TOOL_FIELDS = frozenset({"type", "api_name", "api_method", "api_required_fields"})


def _audit_fields(values: dict[str, Any], keep: frozenset[str] = _AUDIT_KEEP_SKILL_FIELDS) -> dict[str, Any]:
    """키는 전부 남기고, ``keep`` 밖의 값은 `_audit_value` 로 요약한다(필드를 버리지 않는다)."""
    return {k: v if k in keep else _audit_value(v) for k, v in values.items()}


def _audit_workflow_view(steps: Any, tools: Any) -> dict[str, list[dict]]:
    """워크플로 감사용 뷰. 공개 투영(비밀 마스킹 포함)을 거친 뒤, 구조 필드(id·action·tool·
    required_fields 등)는 그대로 두고 prompt·failure_prompt·field_mapping·설명·엔드포인트·
    헤더·본문 템플릿은 길이/개수로만 남긴다(고객 문구·자격 증명 자리).
    """
    return {
        "steps": [_audit_fields(st, _AUDIT_KEEP_STEP_FIELDS) for st in project_public_steps(steps)],
        "tools": [_audit_fields(t, _AUDIT_KEEP_TOOL_FIELDS) for t in project_public_tools(tools)],
    }


def _audit(ctx: AdminContext, action: str, **detail: Any) -> None:
    ctx.audit_sink(
        ts=datetime.now(timezone.utc).isoformat(),
        action=action,
        actor_email=ctx.actor_email,
        **detail,
    )


# ── identity / discovery ──
async def whoami(ctx: AdminContext) -> dict:
    await ctx.resolve_actor()
    return {"email": ctx.actor_email, "workspaces": await ctx.backend.workspaces_for_actor(ctx.actor_email)}


async def list_my_bots(ctx: AdminContext) -> list[dict]:
    return await ctx.backend.bots_for_actor(ctx.actor_email)


# ── reads ──
async def list_skills(ctx: AdminContext, bot_uid: str) -> list[dict]:
    await ctx.backend.assert_read(ctx.actor_email, bot_uid)
    skills = await ctx.backend.list_skills(bot_uid)
    return [
        {
            "uid": s.get("uid"),
            "name": s.get("name"),
            "active": s.get("active"),
            "priority": s.get("priority"),
            "tools": [t.get("type") for t in (s.get("tools") or [])],
            "steps": len(s.get("steps") or []),
            "description": s.get("description"),
        }
        for s in skills
    ]


async def get_skill(ctx: AdminContext, bot_uid: str, skill_uid: str) -> dict:
    await ctx.backend.assert_read(ctx.actor_email, bot_uid)
    s = await ctx.backend.get_skill(bot_uid, skill_uid)
    # Backend skill DTOs include credentials in tool fields.  This operation is
    # used directly by MCP, so return only the explicit public projection.
    return project_public_skill(s)


async def list_knowledge_sources(ctx: AdminContext, bot_uid: str) -> list[dict]:
    await ctx.backend.assert_read(ctx.actor_email, bot_uid)
    return await ctx.backend.list_knowledge_sources(bot_uid)


async def search_knowledge(ctx: AdminContext, bot_uid: str, query: str, limit: int = 10) -> list[dict]:
    await ctx.backend.assert_read(ctx.actor_email, bot_uid)
    return await ctx.backend.search_knowledge(bot_uid, query, limit)


EXPORT_CONCURRENCY = 5          # 전사 동시 호출 상한. 직렬이면 100건에 분 단위가 걸린다.
EXPORT_TRANSCRIPT_CAP = 200     # 대화 1건당 가져올 메시지 수
EXPORT_MAX_CHATS = 500          # 한 번에 내보낼 대화 수 상한(BE history 상한과 같다)


async def export_chats(ctx: AdminContext, bot_uid: str, limit: int = 50,
                       with_transcript: bool = False) -> dict:
    """대화 목록(recent_chats 행: 상태·주제·메시지수 등)을 내보내고, 요청 시에만
    본문(전사)까지 모은다. 주제(topic)는 고객 발화에서 나온 문구일 수 있다.

    이 레포에서 개인정보가 가장 많이 나가는 경로다. 그래서 건수를 감사에 남기고,
    기본값을 낮게 잡고(전사는 ``with_transcript=True`` 로 명시해야만 가져온다),
    잘린 경우를 결과에 표시한다.
    전사는 한 건이 실패해도 나머지를 살리되, 실패를 '메시지 0건'과 구분할 수 있게
    ``transcript_error`` 를 남긴다(요약 집계에서 제외하라는 뜻).
    """
    # 상한이 없으면 FE 모드에서 limit 그대로 FE 로 가 대화 N건×본문이 한 번에 쏟아진다
    # (BE 모드는 history 가 500 에서 자른다). 두 모드의 상한을 맞춘다.
    if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= EXPORT_MAX_CHATS:
        raise ValidationError(f"limit 은 1~{EXPORT_MAX_CHATS} 사이 정수여야 합니다.")
    # FE 모드의 actor_email 은 신원 확인 전엔 "(fe-token)" 자리표시다. 감사 기록에
    # 실제 호출자가 남도록 인가·조회 전에 신원을 확정한다.
    await ctx.resolve_actor()
    await ctx.backend.assert_read(ctx.actor_email, bot_uid)
    chats = await ctx.backend.recent_chats(ctx.actor_email, bot_uid, limit)
    rows = [dict(c) for c in (chats or [])]

    failed = 0
    if with_transcript and rows:
        sem = asyncio.Semaphore(EXPORT_CONCURRENCY)

        async def fill(row: dict) -> None:
            nonlocal failed
            cid = (row.get("chat_id") or row.get("chatId")
                   or row.get("id") or row.get("uid"))
            if not cid:
                row["messages"] = []
                row["transcript_error"] = "대화 식별자를 찾지 못했습니다."
                failed += 1
                return
            async with sem:
                try:
                    row["messages"] = await ctx.backend.chat_transcript(
                        ctx.actor_email, bot_uid, cid, EXPORT_TRANSCRIPT_CAP)
                except Exception as e:
                    row["messages"] = []
                    # 예외 문구에는 업스트림 응답 본문·URL 이 섞일 수 있다 — 종류(+상태 코드)만 싣는다.
                    status = getattr(getattr(e, "response", None), "status_code", None)
                    row["transcript_error"] = (
                        f"{type(e).__name__}({status})" if isinstance(status, int) else type(e).__name__
                    )
                    failed += 1

        await asyncio.gather(*(fill(r) for r in rows))

    _audit(ctx, "export_chats", bot_uid=bot_uid,
           chats=len(rows), with_transcript=with_transcript, failed=failed)
    return {
        "chats": rows,
        "count": len(rows),
        "failed_transcripts": failed,
        # 요청한 만큼 꽉 찼으면 뒤에 더 있을 수 있다. 호출자가 잘림을 알아야 한다.
        "truncated": len(rows) >= limit,
        "transcript_cap": EXPORT_TRANSCRIPT_CAP if with_transcript else 0,
    }


async def voc_metric(ctx: AdminContext, bot_uid: str, metric: str,
                     body: dict | None = None) -> dict:
    """VoC·수요분석 지표 조회. 범위(워크스페이스)는 백엔드가 봇에서 유도한다."""
    if metric not in metrics.NAMES:
        raise ValidationError(
            f"voc_metric: 지원하지 않는 지표 {metric!r} — 가능: {', '.join(metrics.NAMES)}")
    # 백엔드가 인가와 범위 유도를 함께 처리한다(BE 모드는 재조회하지 않음).
    out = await ctx.backend.voc_metric(ctx.actor_email, bot_uid, metric, body or {})
    _audit(ctx, "voc_metric", bot_uid=bot_uid, metric=metric)
    return out


async def list_knowledge_items(ctx: AdminContext, bot_uid: str,
                               source_uid: str | None = None, limit: int = 200) -> list[dict]:
    await ctx.backend.assert_read(ctx.actor_email, bot_uid)
    return await ctx.backend.list_knowledge_items(bot_uid, source_uid, limit)


async def get_knowledge_item(ctx: AdminContext, bot_uid: str, item_uid: str) -> dict:
    await ctx.backend.assert_read(ctx.actor_email, bot_uid)
    return await ctx.backend.get_knowledge_item(bot_uid, item_uid)


_MAX_TEST_QUESTION_CHARS = 4_000
_MAX_TEST_ANSWER_CHARS = 8_000
_MAX_TEST_EVIDENCE_ITEMS = 10
_MAX_EVIDENCE_IDENTIFIER_CHARS = 200
_MAX_EVIDENCE_TITLE_CHARS = 500
_MAX_EVIDENCE_PAGE_CHARS = 100
_MAX_EVIDENCE_TYPE_CHARS = 100
_MAX_EVIDENCE_EXCERPT_CHARS = 2_000
_PUBLIC_EVIDENCE_FIELDS = {
    "id": _MAX_EVIDENCE_IDENTIFIER_CHARS,
    "uid": _MAX_EVIDENCE_IDENTIFIER_CHARS,
    "item_uid": _MAX_EVIDENCE_IDENTIFIER_CHARS,
    "source_uid": _MAX_EVIDENCE_IDENTIFIER_CHARS,
    "document_uid": _MAX_EVIDENCE_IDENTIFIER_CHARS,
    "chunk_uid": _MAX_EVIDENCE_IDENTIFIER_CHARS,
    "title": _MAX_EVIDENCE_TITLE_CHARS,
    "page": _MAX_EVIDENCE_PAGE_CHARS,
    "type": _MAX_EVIDENCE_TYPE_CHARS,
    "excerpt": _MAX_EVIDENCE_EXCERPT_CHARS,
}


def _bounded_text(value: Any, maximum: int) -> str | None:
    """Return a transcript-sized scalar string, never a backend object."""
    return value[:maximum] if isinstance(value, str) else None


def _project_test_evidence(value: Any) -> list[dict[str, str]]:
    """Positive-project answer evidence before it reaches an MCP transcript.

    Test-answer backends may attach raw source documents, signed URLs, request
    metadata, and quality diagnostics.  Evidence is useful to a model only as
    a compact citation, so copy just a small scalar allowlist and discard every
    nested or newly introduced backend field by default.
    """
    if not isinstance(value, list):
        return []
    projected: list[dict[str, str]] = []
    for source in value[:_MAX_TEST_EVIDENCE_ITEMS]:
        if not isinstance(source, dict):
            continue
        public = {
            key: text
            for key, maximum in _PUBLIC_EVIDENCE_FIELDS.items()
            if (text := _bounded_text(source.get(key), maximum)) is not None
        }
        if public:
            projected.append(public)
    return projected


async def test_answer(ctx: AdminContext, bot_uid: str, question: str) -> dict:
    if not isinstance(question, str) or not question.strip() or len(question) > _MAX_TEST_QUESTION_CHARS:
        raise ValueError("질문은 비어 있지 않은 최대 4000자 문자열이어야 합니다.")
    await ctx.backend.assert_read(ctx.actor_email, bot_uid)
    bc = await ctx.backend.bot_context(bot_uid)
    res = await ctx.backend.test_answer(bot_uid, question, bc.get("ws_uid"), bc.get("acnt_uid"))
    res = res if isinstance(res, dict) else {}
    answer = _bounded_text(res.get("answer"), _MAX_TEST_ANSWER_CHARS) or ""
    result: dict[str, Any] = {
        "question": question,
        "answer": answer,
        "sources": _project_test_evidence(res.get("sources")),
    }
    citation_sources = _project_test_evidence(res.get("citation_sources"))
    if citation_sources:
        result["citation_sources"] = citation_sources
    matched_skill = _bounded_text(res.get("matched_skill"), _MAX_EVIDENCE_IDENTIFIER_CHARS)
    if matched_skill is not None:
        result["matched_skill"] = matched_skill
    response_time_ms = res.get("response_time_ms")
    if isinstance(response_time_ms, (int, float)) and not isinstance(response_time_ms, bool):
        result["response_time_ms"] = response_time_ms
    return result


# ── 이력/통계(진단) — 읽기 전용. authz+조회는 백엔드가 Postgres 안에서 완결(operator 전용) ──
# 고객이 쓴 대화 원문을 돌려주는 조회(recent_chats·chat_transcript·unresolved_*)는
# export_chats 처럼 누가 몇 건을 봤는지 감사에 남긴다. 건수만 — 본문은 절대 남기지 않는다.
def _row_count(rows: Any) -> int:
    return len(rows) if isinstance(rows, list) else 0


async def recent_chats(ctx: AdminContext, bot_uid: str, limit: int = 20) -> list[dict]:
    await ctx.resolve_actor()
    rows = await ctx.backend.recent_chats(ctx.actor_email, bot_uid, limit)
    _audit(ctx, "recent_chats", bot_uid=bot_uid, count=_row_count(rows))
    return rows


async def chat_transcript(ctx: AdminContext, bot_uid: str, chat_id: str, limit: int = 200) -> list[dict]:
    await ctx.resolve_actor()
    rows = await ctx.backend.chat_transcript(ctx.actor_email, bot_uid, chat_id, limit)
    _audit(ctx, "chat_transcript", bot_uid=bot_uid, chat_id=chat_id, count=_row_count(rows))
    return rows


async def bot_stats(
    ctx: AdminContext, bot_uid: str, since: str | None = None, until: str | None = None, include_inflow: bool = True
) -> dict:
    return await ctx.backend.bot_stats(ctx.actor_email, bot_uid, since, until, include_inflow)


async def unresolved_questions(
    ctx: AdminContext, bot_uid: str, limit: int = 50, since: str | None = None
) -> list[dict]:
    await ctx.resolve_actor()
    rows = await ctx.backend.unresolved_questions(ctx.actor_email, bot_uid, limit, since)
    _audit(ctx, "unresolved_questions", bot_uid=bot_uid, since=since, count=_row_count(rows))
    return rows


async def unresolved_summary(
    ctx: AdminContext, bot_uid: str, limit: int = 20, since: str | None = None
) -> list[dict]:
    await ctx.resolve_actor()
    rows = await ctx.backend.unresolved_summary(ctx.actor_email, bot_uid, limit, since)
    _audit(ctx, "unresolved_summary", bot_uid=bot_uid, since=since, count=_row_count(rows))
    return rows


# ── writes (Owner/Manager) ──
async def update_skill_instructions(ctx: AdminContext, bot_uid: str, skill_uid: str, instructions: str) -> dict:
    await ctx.resolve_actor()
    c = await ctx.backend.assert_admin(ctx.actor_email, bot_uid)
    before = await ctx.backend.get_skill(bot_uid, skill_uid)
    old = before.get("instructions", "")
    await ctx.backend.update_skill(bot_uid, skill_uid, {"instructions": instructions})
    _audit(
        ctx,
        "update_skill_instructions",
        bot_uid=bot_uid,
        skill_uid=skill_uid,
        role=c.get("role"),
        # 지침 원문은 고객 프롬프트다 — 길이만 남긴다(반환값은 그대로).
        old_chars=len(old or ""),
        chars=len(instructions),
    )
    return {"ok": True, "skill_uid": skill_uid, "before": old, "after": instructions}


async def update_skill(ctx: AdminContext, bot_uid: str, skill_uid: str, **fields: Any) -> dict:
    await ctx.resolve_actor()
    c = await ctx.backend.assert_admin(ctx.actor_email, bot_uid)
    body = {k: v for k, v in fields.items() if v is not None}
    if not body:
        raise ValueError("변경할 필드가 없습니다.")
    before = await ctx.backend.get_skill(bot_uid, skill_uid)
    await ctx.backend.update_skill(bot_uid, skill_uid, body)
    _audit(
        ctx,
        "update_skill",
        bot_uid=bot_uid,
        skill_uid=skill_uid,
        role=c.get("role"),
        changed=list(body),
        before=_audit_fields({k: before.get(k) for k in body}),
        after=_audit_fields(body),
    )
    return {"ok": True, "skill_uid": skill_uid, "changed": body, "before": {k: before.get(k) for k in body}}


async def set_skill_workflow(
    ctx: AdminContext, bot_uid: str, skill_uid: str, steps: list[dict], tools: list[dict]
) -> dict:
    """스킬의 워크플로우(steps + tools)를 **통째로** 교체한다.

    부분 수정을 두지 않는 이유: steps 는 서로를 `$step_id.field` 로 참조한다. 한쪽만 바꾸면
    사라진 스텝을 가리키는 field_mapping 이 남고, 그 상태는 저장은 되지만 런타임에 조용히
    빈 인자로 API 를 때린다. 그래서 항상 원자적 교체 + 저장 전 전체 검증이다.
    """
    await ctx.resolve_actor()
    c = await ctx.backend.assert_admin(ctx.actor_email, bot_uid)
    before = await ctx.backend.get_skill(bot_uid, skill_uid)
    # A get_skill result is deliberately projected with ``***`` placeholders.
    # Resolve those placeholders only against the one matching raw previous
    # tool, before validation/write; raw newly supplied credentials still pass
    # through unchanged.  Ambiguous or missing matches fail closed.
    resolved_tools = restore_projected_tool_secrets(tools, before.get("tools") or [])
    # write 이전에 중단 — 통과 못 하면 백엔드에 아무것도 보내지 않는다.
    validate_workflow(steps, resolved_tools)
    # Use positive projections for returns.  Redaction alone is not enough
    # because future backend-only fields could carry credentials.  The audit
    # record keeps only a skeleton (ids/names) — see _audit_workflow_view.
    before_view = {
        "steps": project_public_steps(before.get("steps")),
        "tools": project_public_tools(before.get("tools")),
    }
    await ctx.backend.update_skill(bot_uid, skill_uid, {"tools": resolved_tools, "steps": steps})
    _audit(
        ctx,
        "set_skill_workflow",
        bot_uid=bot_uid,
        skill_uid=skill_uid,
        role=c.get("role"),
        steps=len(steps),
        tools=len(tools),
        # 통째로 갈아끼우는 연산이라 '무엇이 지워졌나'(before)와 '지금 무엇이 살아있나'(after)를
        # 둘 다 남겨야 사후 추적이 된다. 단 프롬프트·매핑 원문은 빼고 골격만.
        before=_audit_workflow_view(before.get("steps"), before.get("tools")),
        after=_audit_workflow_view(steps, resolved_tools),
    )
    return {
        "ok": True,
        "skill_uid": skill_uid,
        "steps": len(steps),
        "tools": len(tools),
        # The projected before is safe to send back: its placeholders are
        # resolved against the same stable tool identity above, never written
        # literally as credentials.
        "before": before_view,
    }


async def create_skill(
    ctx: AdminContext,
    bot_uid: str,
    name: str,
    trigger_condition: str,
    instructions: str,
    description: str = "",
    priority: int = 0,
    knowledge_search: bool = True,
) -> dict:
    await ctx.resolve_actor()
    c = await ctx.backend.assert_admin(ctx.actor_email, bot_uid)
    if name in {s.get("name") for s in await ctx.backend.list_skills(bot_uid)}:
        return {"ok": False, "skipped": True, "reason": f"이미 동일 name 스킬 존재: {name}"}
    body = {
        "acnt_uid": c.get("acnt_uid"),
        "ws_uid": c.get("ws_uid"),
        "name": name,
        "description": description,
        "trigger_condition": trigger_condition,
        "instructions": instructions,
        "priority": priority,
        "tools": [{"type": "knowledge_search"}] if knowledge_search else [],
    }
    res = await ctx.backend.create_skill(bot_uid, body)
    new_uid = res.get("uid") if isinstance(res, dict) else None
    _audit(ctx, "create_skill", bot_uid=bot_uid, role=c.get("role"), name=name, new_uid=new_uid)
    return {"ok": True, "new_uid": new_uid, "name": name}


async def toggle_skill(ctx: AdminContext, bot_uid: str, skill_uid: str) -> dict:
    await ctx.resolve_actor()
    c = await ctx.backend.assert_admin(ctx.actor_email, bot_uid)
    res = await ctx.backend.toggle_skill(bot_uid, skill_uid)
    _audit(ctx, "toggle_skill", bot_uid=bot_uid, skill_uid=skill_uid, role=c.get("role"), active=res.get("active"))
    return {"ok": True, "skill_uid": skill_uid, "active": res.get("active")}


async def patch_knowledge_item(
    ctx: AdminContext, bot_uid: str, item_uid: str, modified_page_content: str, title: str | None = None
) -> dict:
    await ctx.resolve_actor()
    c = await ctx.backend.assert_admin(ctx.actor_email, bot_uid)
    body: dict[str, Any] = {
        "uid": item_uid,
        "acntUid": c.get("acnt_uid"),
        "wsUid": c.get("ws_uid"),
        "document": {"modified_pageContent": modified_page_content, "status": "USED"},
    }
    if title:
        body["document"]["title"] = title
    await ctx.backend.patch_knowledge_item(bot_uid, body)
    _audit(
        ctx,
        "patch_knowledge_item",
        bot_uid=bot_uid,
        item_uid=item_uid,
        role=c.get("role"),
        chars=len(modified_page_content),
    )
    return {"ok": True, "item_uid": item_uid, "chars": len(modified_page_content), "revectorized": True}


async def ingest_markdown(
    ctx: AdminContext,
    bot_uid: str,
    source_title: str,
    markdown: str,
    file_refs: list[dict] | None = None,
    source_uid: str | None = None,
    upload_receipt: str | None = None,
    scope: str | None = None,
    start_part: int | None = None,
    resume_token: str | None = None,
) -> dict:
    """Markdown 을 봇 지식에 올린다. PART_MAX_BYTES 를 넘는 새 문서는 제목 경계로 나눠 차례로 올린다.

    나눠 올린 문서는 "제목 (1/N)" … "제목 (N/N)" 문서 N개가 된다. 첨부 이미지는 1번 조각 문서에 붙는다.
    중간 조각이 실패하면 거기서 멈추고 올라간 조각·실패한 조각 번호·resume_token 을 알려 준다 —
    같은 원문으로 start_part 와 resume_token 을 주면 그 조각부터 이어 올린다.
    resume_token 은 원문 지문과 조각 수라서, 원문이 한 글자라도 바뀌면 이어 올리기를 거절한다
    (나누는 자리가 달라져 내용이 겹치거나 빠지는 것을 막는다).
    """
    if scope is not None:
        _check_scope(scope)
    parts = split_markdown(markdown)
    total = len(parts)
    token = _resume_token(markdown, total)
    if start_part is not None and (isinstance(start_part, bool) or not isinstance(start_part, int)
                                   or not 1 <= start_part <= total):
        raise ValidationError(f"start_part 는 1~{total} 사이 정수여야 합니다(이 원문은 {total}조각).")
    if (start_part or 1) > 1 and resume_token != token:
        raise ValidationError(
            "start_part 로 이어 올리려면 처음 업로드가 알려 준 resume_token 을 그대로 함께 주세요. "
            "토큰이 다르면 원문이 바뀐 것이라 같은 자리에서 나뉘지 않습니다 — 이미 올라간 조각을 확인하고 원문을 그대로 다시 주세요."
        )
    if total > 1 and source_uid is not None:
        # 교체는 문서 하나의 새 버전을 만든다 — 여러 문서로 나뉘면 옛 문서 하나와 새 조각 N개가 어긋난다
        raise ValidationError(
            f"{PART_MAX_BYTES // 1000}KB 를 넘는 문서는 source_uid 교체로 올릴 수 없습니다"
            f"(이 원문은 {total}조각으로 나뉩니다). 옛 문서는 콘솔에서 지우고 새 문서로 올려 주세요."
        )
    await ctx.resolve_actor()
    c = await ctx.backend.assert_admin(ctx.actor_email, bot_uid)
    if scope == "internal" and getattr(ctx.backend, "SCOPED_INGEST", True):
        # BE 모드(SCOPED_INGEST=False)는 백엔드가 scope 업로드를 거절하므로 확인하지 않는다 — 엉뚱한 '서버 미지원' 안내를 피한다.
        # 범위를 모르는 서버는 scope 를 버리고 고객용으로 저장·벡터화까지 끝낸다 — 사후 확인으로는 노출을 못 막으므로 올리기 전에 막는다
        await _require_scope_support(ctx, bot_uid)
    if total == 1:
        return await _ingest_one(ctx, c, bot_uid, source_title, markdown, file_refs, source_uid, upload_receipt, scope)

    done: list[dict] = []
    for i in range(start_part or 1, total + 1):
        title = f"{source_title} ({i}/{total})"
        # 첨부 이미지는 첫 조각에만 붙인다 — 업로드 확인 정보(receipt)가 파일 목록 전체와 정확히 맞아야 한다
        refs, receipt = (file_refs, upload_receipt) if i == 1 else (None, None)
        try:
            res = await _ingest_one(ctx, c, bot_uid, title, parts[i - 1], refs, None, receipt, scope)
        except ScopeNotAppliedError as e:
            raise ScopeNotAppliedError(_split_progress(done, i, total, token, f"{e}", stored=True)) from e
        except (PrincipalError, AuthzError, NotFoundError, ValidationError) as e:
            # 서버가 거절한 요청(권한·검증·없는 봇): 이 조각은 저장되지 않았다
            raise type(e)(_split_progress(done, i, total, token, f"{e}", stored=False)) from e
        except asyncio.CancelledError:
            # 호출이 취소됐다(호스트 시간 제한 등) — 응답으로 알릴 수 없으니 진행 상황을 감사 기록에 남기고 그대로 취소한다
            _audit(ctx, "ingest_markdown_split_cancelled", bot_uid=bot_uid, role=c.get("role"),
                   source_title=source_title, parts=total, uploaded=[d["part"] for d in done], in_flight=i,
                   resume_token=token)
            raise
        except Exception as e:
            status = getattr(getattr(e, "response", None), "status_code", None)
            # 4xx 와 연결 자체가 안 된 경우는 서버가 받지 않았다. 시간 초과·5xx 는 저장됐을 수 있다
            refused = (isinstance(status, int) and 400 <= status < 500) or isinstance(
                e, (httpx.ConnectError, httpx.ConnectTimeout)
            )
            raise BackendError(
                _split_progress(done, i, total, token, f"{e}", stored=False if refused else None)
            ) from e
        done.append({"part": i, "title": title, "source_uid": _source_uid_of(res), "scope": _stored_scope(res)})
    return {
        "ok": True,
        "split": True,
        "parts": total,
        "uploaded": done,
        "bytes": len(markdown.encode("utf-8")),
        "part_max_bytes": PART_MAX_BYTES,
        "resume_token": token,
    }


def _resume_token(markdown: str, total: int) -> str:
    return f"{hashlib.sha256(markdown.encode('utf-8')).hexdigest()[:12]}-{total}"


def _source_uid_of(res: object) -> str | None:
    if not isinstance(res, dict):
        return None
    return res.get("sourceUid") or res.get("source_uid")


def _split_progress(done: list[dict], failed: int, total: int, token: str, reason: str, *, stored: bool | None) -> str:
    if not done:
        ok = "이번 호출에서 올라간 조각은 없습니다"
    elif len(done) == 1:
        ok = f"{done[0]['part']}번 조각은 올라갔습니다"
    else:
        ok = f"{done[0]['part']}~{done[-1]['part']}번 조각은 올라갔습니다"
    resume = f'같은 원문으로 resume_token="{token}" 과 함께'
    last = failed == total
    if stored is False:
        state = "저장되지 않았습니다"
        tail = f"원인을 고친 뒤 {resume} start_part={failed} 를 주면 이어 올립니다."
    elif stored is True:
        state = "저장됐지만 공개 범위가 요청과 다릅니다"
        fix = "set_source_scope 로 이 조각의 범위를 고쳐 주세요"
        tail = f"{fix}. 남은 조각은 없습니다." if last else f"{fix}. 남은 조각은 {resume} start_part={failed + 1} 를 주면 이어 올립니다."
    else:
        state = "저장됐는지 확인되지 않았습니다"
        found = "있으면 남은 조각은 없습니다" if last else f"있으면 start_part={failed + 1}"
        tail = (f"list_knowledge_sources 에서 '({failed}/{total})' 문서가 있는지 먼저 확인하고, {found}, "
                f"없으면 start_part={failed} 로 {resume} 다시 올려 주세요. "
                "확인 없이 처음부터 다시 올리면 같은 조각이 두 번 생깁니다.")
    return f"{total}조각 중 {failed}번 조각에서 멈췄습니다({reason}). {ok}. {failed}번 조각은 {state}. {tail}"


async def _ingest_one(
    ctx: AdminContext,
    c: dict,
    bot_uid: str,
    source_title: str,
    markdown: str,
    file_refs: list[dict] | None,
    source_uid: str | None,
    upload_receipt: str | None,
    scope: str | None,
) -> dict:
    body = {
        "source_title": source_title,
        "markdown": markdown,
        "file_names": file_refs,
        "source_uid": source_uid,
    }
    if upload_receipt is not None:
        body["upload_receipt"] = upload_receipt
    if scope is not None:
        body["scope"] = scope
    try:
        res = await ctx.backend.ingest_markdown(bot_uid, body)
    except (PrincipalError, AuthzError, NotFoundError, ValidationError, httpx.ConnectError, httpx.ConnectTimeout):
        raise  # 서버가 거절했거나 연결조차 안 된 요청 — 저장되지 않았다
    except Exception as e:
        status = getattr(getattr(e, "response", None), "status_code", None)
        if scope is None or (isinstance(status, int) and 400 <= status < 500):
            raise  # 4xx(예: A/S 자료실 관리 문서 409)는 서버가 거절한 것 — 저장되지 않았다
        # 벡터화 실패(500)·시간 초과 등은 청크가 이미 저장된 뒤일 수 있다 — 다시 올리면 문서가 하나 더 생긴다
        _audit(ctx, "ingest_markdown", bot_uid=bot_uid, role=c.get("role"), source_title=source_title,
               chars=len(markdown), files=len(file_refs or []), scope=scope, stored_scope=None, outcome="unknown")
        raise BackendError(
            f"올리는 중 오류가 났습니다({e}). 문서가 이미 저장됐을 수 있고, 공개 범위는 확인되지 않았습니다. "
            "다시 올리기 전에 list_knowledge_sources 에서 이 제목의 문서와 docMeta.scope 를 확인해 주세요."
        ) from e
    stored = _stored_scope(res)
    _audit(
        ctx,
        "ingest_markdown",
        bot_uid=bot_uid,
        role=c.get("role"),
        source_title=source_title,
        chars=len(markdown),
        files=len(file_refs or []),
        scope=scope,
        stored_scope=stored,
    )
    # 업로드 응답에 담긴 저장 항목의 범위로 확인한다(이중 안전장치 — 종류 규칙으로 바뀐 경우 등).
    # 범위 기능이 없는 서버는 docMeta 를 주지 않는다 — 그 서버에서 저장된 실효 범위는 고객용이다
    if scope is not None and (stored or "customer") != scope:
        raise ScopeNotAppliedError(
            f'문서는 저장됐지만 공개 범위가 "{scope}" 로 적용되지 않았습니다(저장된 범위: {stored or "알 수 없음"}). '
            "종류 규칙으로 바뀌었거나 서버가 공개 범위를 지원하지 않을 수 있습니다. "
            "list_knowledge_sources 로 확인하고, 다른 범위여야 하면 set_source_scope 로 바꾸거나 콘솔에서 문서를 지워 주세요."
        )
    return res


async def _require_scope_support(ctx: AdminContext, bot_uid: str) -> None:
    """서버가 공개 범위를 지원하는지 소스 목록으로 확인한다. 지원하는 서버는 범위가 없는 예전 자료에도 docMeta 를 채워 준다
    (FE scope.ts findSourceScope 와 같은 기준). 확인할 수 없으면 올리지 않는다."""
    try:
        rows = await ctx.backend.list_knowledge_sources(bot_uid)
    except AdminError:
        raise
    except Exception as e:
        raise ScopeNotSupportedError(f"공개 범위 지원 여부를 확인하지 못해 직원용 문서를 올리지 않았습니다({e}).") from e
    rows = [r for r in (rows or []) if isinstance(r, dict)]
    if not rows:
        raise ScopeNotSupportedError(
            "이 봇에 자료가 아직 없어 서버가 직원용(internal) 범위를 지원하는지 확인할 수 없습니다. 아무것도 올리지 않았습니다. "
            "고객에게 보여도 되는 자료를 먼저 하나 올린 뒤 다시 시도해 주세요."
        )
    if not any(isinstance(r.get("docMeta"), dict) for r in rows):
        raise ScopeNotSupportedError(
            "이 서버는 아직 공개 범위(고객용·직원용)를 지원하지 않습니다. 올리면 고객용으로 저장돼 고객 답변에 쓰이므로 "
            "아무것도 올리지 않았습니다. 도슨티 서버 업데이트 후 다시 시도해 주세요."
        )


# 공개 범위: 고객용(고객 답변에 쓴다) · 직원용(쓰지 않는다). 「본사만」은 A/S 자료실 전용이라 MCP 에서 고르지 않는다.
SOURCE_SCOPES = ("customer", "internal")


def _stored_scope(res: object) -> str | None:
    """BE 가 돌려준 저장 항목의 실제 범위. 범위 기능이 없는 서버는 docMeta 가 없다."""
    if not isinstance(res, dict):
        return None
    meta = res.get("docMeta")
    return meta.get("scope") if isinstance(meta, dict) else None


def _check_scope(scope: str) -> None:
    if scope not in SOURCE_SCOPES:
        raise ValidationError('scope 는 "customer"(고객용) 또는 "internal"(직원용)이어야 합니다.')


async def set_source_scope(ctx: AdminContext, bot_uid: str, source_uid: str, scope: str) -> dict:
    _check_scope(scope)
    await ctx.resolve_actor()
    c = await ctx.backend.assert_admin(ctx.actor_email, bot_uid)
    res = await ctx.backend.set_source_scope(bot_uid, source_uid, scope)
    stored = res.get("scope") if isinstance(res, dict) else None
    _audit(ctx, "set_source_scope", bot_uid=bot_uid, source_uid=source_uid, scope=scope, role=c.get("role"),
           stored_scope=stored)
    if stored != scope:
        raise ScopeNotAppliedError(
            f'공개 범위가 "{scope}" 로 바뀌었는지 확인되지 않았습니다(서버 응답 범위: {stored or "없음"}). '
            "종류 규칙으로 바뀌었을 수 있습니다. list_knowledge_sources 로 지금 범위를 확인해 주세요."
        )
    return res


async def upload_media(ctx: AdminContext, bot_uid: str, file_names: list[str]) -> dict:
    await ctx.resolve_actor()
    c = await ctx.backend.assert_admin(ctx.actor_email, bot_uid)
    res = await ctx.backend.upload_media(bot_uid, {"file_names": file_names})
    _audit(ctx, "upload_media", bot_uid=bot_uid, role=c.get("role"), files=len(file_names))
    return res


async def delete_knowledge_sources(
    ctx: AdminContext,
    bot_uid: str,
    source_uids: list[str],
    *,
    dry_run: bool = True,
    max_delete: int = 20,
) -> dict:
    """지식 소스(문서)와 그에 매달린 항목을 삭제한다. ⚠️ **되돌릴 수 없다.**

    ## 왜 기본이 dry_run 인가

    이 레포의 다른 쓰기는 전부 되돌릴 수 있다 — 지식은 버전·롤백이 있고 스킬·퀵버튼은
    다시 만들면 된다. **삭제만 되돌릴 수 없다.** 그래서 호출자가 `dry_run=False` 를
    명시해야 지운다. 같은 이유로 채널톡 이관(`channeltalk_import`)도 `dry_run=True` 가 기본이다.

    ## 왜 건수 상한이 있나

    대량 이관(`channeltalk_import`)을 되돌리려면 여러 건을 지워야 하는데, 같은 도구가
    "실수로 봇의 지식 전부"를 지울 수 있으면 사고 반경이 너무 크다. 상한을 넘기면
    거부하고, 정말 많이 지울 호출자가 `max_delete` 를 올려 **의도를 밝히게** 한다.

    ## operator 전용

    FE 프록시(`/api/v2/bots/{uid}/knowledge/sources`)에 GET 만 있어서(2026-10-14 실측)
    사용자 토큰 경로로는 삭제할 수 없다. 배포 클라이언트에도 이 도구가 노출되지 않는다 —
    고객에게 준 클라이언트가 지식을 대량 삭제할 수 있으면 안 된다.
    """
    await ctx.resolve_actor()
    c = await ctx.backend.assert_admin(ctx.actor_email, bot_uid)

    def _refuse(reason: str, exc: Exception) -> Exception:
        """거부도 남긴다. 되돌릴 수 없는 도구에서 "인가는 통과했는데 요청이 거부됐다" 는
        그 자체로 신호다(예: 300건을 지우려 했다). 기록이 없으면 사후에 안 보인다."""
        _audit(
            ctx,
            "delete_knowledge_sources_refused",
            bot_uid=bot_uid,
            role=c.get("role"),
            reason=reason,
            count=len(source_uids or []),
            source_uids=[str(u).strip() for u in (source_uids or [])][:50],
        )
        return exc

    wanted = [str(u).strip() for u in (source_uids or []) if str(u).strip()]
    if not wanted:
        raise _refuse("empty", ValidationError("지울 source_uid 를 하나 이상 주세요."))
    if len(wanted) != len(set(wanted)):
        raise _refuse(
            "duplicate",
            ValidationError("source_uid 에 중복이 있습니다. 같은 소스를 두 번 지우려는 건지 확인하세요."),
        )
    # `list_knowledge_sources` 는 sourceUid 가 없는 항목을 `"(no-source)"` 묶음으로 묶어 **목록에
    # 같이 돌려준다**(core/knowledge.py:135). 그건 실제 소스 uid 가 아니라 "소스 미지정" 표시라
    # BE 로 넘기면 아무것도 안 지워지고 성공으로 돌아온다. 목록에 있으니 실재 확인은 통과한다 —
    # 그래서 여기서 따로 막는다(사후 확인이 뒤늦게 잡지만, 지울 수 없는 걸 시도할 이유가 없다).
    if NO_SOURCE_SENTINEL in wanted:
        raise _refuse("sentinel", ValidationError(
            f"{NO_SOURCE_SENTINEL!r} 는 실제 소스가 아니라 '소스 미지정' 항목 묶음 표시입니다. "
            "지울 수 없습니다. 그 항목들을 치우려면 콘솔에서 항목 단위로 다루세요."
        ))

    # 실재·소속 확인. 봇에 없는 uid 를 그냥 넘기면 백엔드가 조용히 무시할 수 있고,
    # 그러면 호출자는 "지웠다" 고 믿는다.
    # 상한을 **조회 앞**에서 본다. operator 의 `list_knowledge_sources` 는 봇의 전 항목을
    # 훑으며 글자수를 센다(`core/knowledge.py:146`). uid 1만 개를 넘겨도 그 스캔을 먼저 다
    # 하고 상한에 걸리면 낭비다. 404(이 봇 소스 아님)보다도 앞이라 "건수가 문제" 라는 게
    # 먼저 드러난다.
    ceiling = _delete_ceiling()
    if len(wanted) > ceiling:
        raise _refuse("ceiling", ValidationError(
            f"한 번에 {ceiling}건을 넘겨 지울 수 없습니다(요청 {len(wanted)}건). "
            f"이 상한은 인자로 못 올린다 - 운영자가 {_CEILING_ENV} 로만 바꿀 수 있습니다."
        ))
    if len(wanted) > max_delete:
        raise _refuse("max_delete", ValidationError(
            f"한 번에 {max_delete}건까지만 지웁니다(요청 {len(wanted)}건). "
            "정말 그만큼 지우려면 max_delete 를 올려 의도를 밝히세요."
        ))

    rows = await ctx.backend.list_knowledge_sources(bot_uid)
    known: dict[str, str] = {}
    for row in rows:
        if not isinstance(row, dict):
            continue
        # 이 경로를 통과하는 백엔드는 operator 뿐이고(사용자 토큰 백엔드는 거부한다)
        # 그 목록은 `source_uid`/`title`/`chunks`/`chars`/`version` 을 준다. 다른 키 모양에
        # 대비한 폴백은 **도달 불가**라서 두지 않는다 - 안 걸리는 분기는 읽는 사람을 속인다.
        uid = row.get("source_uid")
        # 센티넬은 소스가 아니므로 집계(`total_sources`·`remaining_sources`)에서도 뺀다.
        # 위에서 이미 거부했으니 여기서 빼도 "지울 수 없다" 는 메시지는 그대로 나간다.
        if uid and uid != NO_SOURCE_SENTINEL:
            # 제목만 아니라 **지워지기 전 모습**을 담는다. `docs/security.md` 의 감사 계약이
            # before/after 를 요구하고, 되돌릴 수 없는 작업에서 "무엇이 사라졌나" 가 사후에
            # 남아야 한다. operator `list_sources` 가 chunks/chars/version 을 이미 준다.
            known[str(uid)] = {
                "title": str(row.get("title") or "").strip(),
                "chunks": row.get("chunks"),
                "chars": row.get("chars"),
                "version": row.get("version"),
            }
    missing = [u for u in wanted if u not in known]
    if missing:
        raise _refuse("not_in_list", NotFoundError(
            f"이 봇의 활성 지식 소스 목록에 없습니다: {missing[:5]}"
            + (f" (외 {len(missing) - 5}건)" if len(missing) > 5 else "")
            + ". 이 봇의 소스가 아니거나 **이미 삭제된 소스**입니다 - 목록은 비활성"
            "(UNUSED·DELETE) 항목을 거르므로 둘을 여기서 가릴 수 없습니다. "
            "타임아웃 뒤 재시도라면 이미 지워졌을 수 있으니 콘솔에서 확인하세요."
        ))
    # 미리보기도 **실행과 같은 판정**을 받아야 한다. 이게 뒤에 있으면 사용자에게 보여주고
    # 승인받은 목록이 실행 단계에서 404 로 뒤집힌다. FE 모드도 여기서 바로 거부된다
    # (비싼 목록 조회를 이미 했지만, 그건 미리보기에도 필요한 읽기다).
    await ctx.backend.assert_sources_deletable(bot_uid, wanted)

    targets = [
        {
            "source_uid": u,
            "title": known[u]["title"],
            "chunks": known[u]["chunks"],
            "chars": known[u]["chars"],
            "version": known[u]["version"],
        }
        for u in wanted
    ]
    if dry_run:
        _audit(
            ctx,
            "delete_knowledge_sources_dryrun",
            bot_uid=bot_uid,
            role=c.get("role"),
            count=len(targets),
            source_uids=wanted,
            before=targets,
        )
        return {
            "bot_uid": bot_uid,
            "dry_run": True,
            "targets": targets,
            "total_sources": len(known),
            "note": (
                "실제 삭제는 dry_run=False 로 다시 호출한다. ⚠️ 되돌릴 수 없다 — "
                "그 전에 위 목록을 사용자에게 보여주고 승인받아라."
            ),
        }

    # 되돌릴 수 없는 작업이다. **시도부터** 남긴다 - 백엔드의 삭제는 소스마다 도는
    # 비원자적 루프라, 중간에 터지면 결과 기록이 아예 안 남는다(근거는 `core/backends/be.py`).
    _audit(
        ctx,
        "delete_knowledge_sources_attempt",
        bot_uid=bot_uid,
        role=c.get("role"),
        count=len(targets),
        source_uids=wanted,
        before=targets,
    )
    res = await ctx.backend.delete_knowledge_sources(bot_uid, wanted)

    # 백엔드는 실패를 **성공(200)으로 삼킨다.** 상태 코드로는 못 가르지만 **응답 모양이
    # 다르다** - 성공은 단건 키(`item`), 실패는 목록 키(`items`)다. 공짜 신호라 쓴다.
    # (서버 쪽 근거와 줄번호는 `core/backends/be.py` 에 적어 뒀다 - 이 파일은 고객 배포
    # 클라이언트에 들어가므로 서버 내부 식별자를 싣지 않는다.)
    #
    # 왜 중요한가: 그 실패 지점 하나가 **소스·항목 삭제가 끝난 뒤**에 있다. 그러면 소스는
    # 사라져 사후 확인이 통과하는데 **벡터 색인은 남아** 봇이 계속 그 지식으로 답한다.
    # 모양으로만 잡을 수 있다.
    be_failed = isinstance(res, dict) and "items" in res and "item" not in res

    # 사후 확인. 전체 목록 재조회 대신 소스별 상태를 인덱스로 직접 읽는다 - 더 싸고,
    # "아무 일도 안 일어났다" 와 "소스는 지워졌는데 항목이 남았다" 를 구별할 수 있다
    # (뒤쪽은 백엔드의 비원자적 삭제가 중간에 끊겼을 때 생기는 상태다).
    still: list[str] = []
    orphan: list[str] = []
    try:
        states = await ctx.backend.knowledge_source_states(bot_uid, wanted)
        for u in wanted:
            st = states.get(u)
            if st is None:
                continue                                   # 문서가 사라졌다 = 지워졌다
            if str(st.get("status") or "").upper() != "DELETE":
                still.append(u)
            elif st.get("active_items"):
                orphan.append(u)
    except Exception as exc:  # 확인 실패가 삭제 결과를 뒤집지는 않는다
        still, orphan = [], []
        verify_error: str | None = str(exc)[:200]
    else:
        verify_error = None

    _audit(
        ctx,
        "delete_knowledge_sources",
        bot_uid=bot_uid,
        role=c.get("role"),
        count=len(targets),
        source_uids=wanted,
        before=targets,
        still_present=len(still),
    )
    out = {
        "bot_uid": bot_uid,
        "dry_run": False,
        "deleted": [t for t in targets if t["source_uid"] not in still],
        # targets ⊆ known 이고 still ⊆ targets 이라 음수가 될 수 없다(max 는 안 걸린다).
        "remaining_sources": len(known) - (len(targets) - len(still)),
        "backend": res,
    }
    if orphan:
        out["items_left_behind"] = orphan
        out["warning"] = (
            f"소스 {len(orphan)}건은 삭제 표시됐지만 **항목이 남아 있습니다**: {orphan[:5]}. "
            "삭제가 중간에 끊긴 상태입니다(소스 단위로 도는 비원자적 삭제). 남은 항목이 "
            "검색에 걸릴 수 있으니 콘솔에서 확인하세요."
        )
    if still:
        out["not_deleted"] = still
        out["warning"] = ((out.get("warning", "") + " ") if out.get("warning") else "") + (
            f"백엔드가 성공을 반환했지만 소스 {len(still)}건이 아직 목록에 있습니다: {still[:5]}. "
            "소속·상태 불일치는 호출 전에 걸러지므로, 남은 원인은 BE 쪽 부분 실패"
            "(비원자적 삭제 루프 중단·타임아웃)나 그 사이 다른 적재입니다. "
            "콘솔에서 확인하고 BE 로그를 보세요."
        )
    if verify_error:
        out["verify_error"] = f"삭제 후 확인 조회에 실패했습니다: {verify_error}"
    if be_failed:
        out["backend_failed"] = True
        out["warning"] = (
            (out.get("warning", "") + " ") if out.get("warning") else ""
        ) + (
            "백엔드가 실패를 성공(200)으로 돌려줬습니다(응답 모양이 실패형입니다). "
            "소스·항목 삭제까지는 끝났어도 **벡터 색인 정리가 안 됐을 수 있고**, "
            "그러면 봇이 계속 그 지식으로 답합니다. 콘솔에서 확인하고 서버 로그를 보세요."
        )
    return out


async def list_knowledge_versions(ctx: AdminContext, bot_uid: str, source_uid: str) -> list[dict]:
    await ctx.backend.assert_read(ctx.actor_email, bot_uid)
    return await ctx.backend.list_knowledge_versions(bot_uid, source_uid)


async def rollback_knowledge_version(
    ctx: AdminContext, bot_uid: str, source_uid: str, version: int
) -> dict:
    await ctx.resolve_actor()
    c = await ctx.backend.assert_admin(ctx.actor_email, bot_uid)
    res = await ctx.backend.rollback_knowledge_version(bot_uid, source_uid, version)
    _audit(
        ctx,
        "rollback_knowledge_version",
        bot_uid=bot_uid,
        source_uid=source_uid,
        version=version,
        role=c.get("role"),
    )
    return res


# ── 퀵버튼 ──
async def list_quick_buttons(ctx: AdminContext, bot_uid: str) -> dict:
    await ctx.backend.assert_read(ctx.actor_email, bot_uid)
    return await ctx.backend.list_quick_buttons(ctx.actor_email, bot_uid)


async def create_quick_button(ctx: AdminContext, bot_uid: str, title: str,
                              actions: list[dict] | None = None, order_no: int = 0, is_active: bool = True) -> dict:
    await ctx.resolve_actor()
    c = await ctx.backend.assert_admin(ctx.actor_email, bot_uid)
    body = {"title": title, "actions": actions or [], "orderNo": order_no, "isActive": is_active}
    res = await ctx.backend.create_quick_button(bot_uid, body)
    new_id = res.get("id") if isinstance(res, dict) else None
    _audit(ctx, "create_quick_button", bot_uid=bot_uid, role=c.get("role"), title=title, new_id=new_id)
    return {"ok": True, "id": new_id, "title": title}


async def update_quick_button(ctx: AdminContext, bot_uid: str, button_id: str, **fields: Any) -> dict:
    await ctx.resolve_actor()
    c = await ctx.backend.assert_admin(ctx.actor_email, bot_uid)
    _MAP = {"title": "title", "order_no": "orderNo", "is_active": "isActive", "actions": "actions"}
    body = {_MAP[k]: v for k, v in fields.items() if v is not None and k in _MAP}
    if not body:
        raise ValueError("변경할 필드가 없습니다.")
    await ctx.backend.update_quick_button(bot_uid, button_id, body)
    _audit(ctx, "update_quick_button", bot_uid=bot_uid, button_id=button_id, role=c.get("role"), changed=list(body))
    return {"ok": True, "button_id": button_id, "changed": body}


async def toggle_quick_button(ctx: AdminContext, bot_uid: str, button_id: str) -> dict:
    await ctx.resolve_actor()
    c = await ctx.backend.assert_admin(ctx.actor_email, bot_uid)
    res = await ctx.backend.toggle_quick_button(bot_uid, button_id)
    active = res.get("isActive") if isinstance(res, dict) else None
    _audit(ctx, "toggle_quick_button", bot_uid=bot_uid, button_id=button_id, role=c.get("role"), active=active)
    return {"ok": True, "button_id": button_id, "active": active}


async def delete_quick_button(ctx: AdminContext, bot_uid: str, button_id: str) -> dict:
    await ctx.resolve_actor()
    c = await ctx.backend.assert_admin(ctx.actor_email, bot_uid)
    await ctx.backend.delete_quick_button(bot_uid, button_id)
    _audit(ctx, "delete_quick_button", bot_uid=bot_uid, button_id=button_id, role=c.get("role"))
    return {"ok": True, "button_id": button_id, "deleted": True}


# ── 봇 설정 ──
_SETTINGS_MAP = {
    "system_prompt": "systemPrompt",
    "fallback_message": "fallbackMessage",
    "welcome_message": "welcomeMessage",
    "closing_message": "closingMessage",
}


async def get_bot_settings(ctx: AdminContext, bot_uid: str) -> dict:
    await ctx.backend.assert_read(ctx.actor_email, bot_uid)
    return await ctx.backend.get_bot_settings(ctx.actor_email, bot_uid)


async def update_bot_settings(ctx: AdminContext, bot_uid: str, **fields: Any) -> dict:
    await ctx.resolve_actor()
    c = await ctx.backend.assert_admin(ctx.actor_email, bot_uid)
    body = {_SETTINGS_MAP[k]: v for k, v in fields.items() if v is not None and k in _SETTINGS_MAP}
    if not body:
        raise ValueError("변경할 설정이 없습니다.")
    before = await ctx.backend.get_bot_settings(ctx.actor_email, bot_uid)
    after = await ctx.backend.update_bot_settings(bot_uid, body)
    _audit(ctx, "update_bot_settings", bot_uid=bot_uid, role=c.get("role"), changed=list(body))
    return {"ok": True, "changed": list(body), "before": before, "after": after}


# ── bot lifecycle (workspace-scoped; no bot yet, so authz is delegated to FE) ──
async def create_bot(ctx: AdminContext, workspace_uid: str, name: str, prompt: str | None = None) -> dict:
    await ctx.resolve_actor()
    res = await ctx.backend.create_bot(workspace_uid, name, prompt)
    bot_uid = res.get("bot_uid") if isinstance(res, dict) else None
    _audit(ctx, "create_bot", workspace_uid=workspace_uid, name=name, bot_uid=bot_uid)
    return {"ok": True, "bot_uid": bot_uid, "name": name, "workspace_uid": workspace_uid}


# ── 세션 시작 현황 브리핑(consumer) ──────────────────────────────────────────
# MCP 연결 직후 1회 자동 호출용. bot_stats 집계를 조합해 "지금 이 봇 어떤 상황"을
# 한 번에 전달한다(관리자가 도구를 하나씩 안 부르게).
# 고객이 쓴 질문 원문은 담지 않는다: 이 도구는 관리자가 묻지 않아도 세션마다 자동으로
# 불리므로, 원문을 넣으면 개인정보와 프롬프트 주입 표면이 매번 모델 문맥에 들어간다.
# 원문이 필요하면 관리자가 `unresolved_summary` 를 직접 요청한다.

_BRIEFING_MAX_BOTS = 10       # 자동 브리핑이 너무 커지지 않게 상한(초과 시 truncated 명시)


def _pct(v: float | None) -> str:
    return f"{round(v * 100, 1)}%" if isinstance(v, (int, float)) else "-"


def _bot_suggestions(ur: dict, fb: dict) -> list[str]:
    """건강 라벨(집계값)만으로 규칙 기반 개선 제안을 만든다(휴리스틱, 고객 원문 없음)."""
    out: list[str] = []
    ur_label = ur.get("label")
    if ur_label in ("위험", "주의"):
        out.append(
            f"미해결율 {_pct(ur.get('value'))} ({ur_label}) — 지식 보강 필요. "
            "원하면 `unresolved_summary` 로 자주 실패한 질문을 확인하세요"
        )
    elif ur_label == "좋음":
        out.append("미해결율 양호 — 지식 커버리지 안정적")
    if fb.get("label") == "위험":
        out.append(f"부정 피드백 비율 높음(긍정 {_pct(fb.get('value'))}) — 답변 품질·톤 점검 권장")
    if not out:
        out.append("특이 신호 없음")
    return out


def _compose_bot_brief(bot: dict, stats: dict) -> dict:
    health = stats.get("health") or {}
    ur = health.get("unresolved_rate") or {}
    fb = health.get("feedback_positive_rate") or {}
    return {
        "bot_uid": bot.get("bot_uid"),
        "bot_name": bot.get("name"),
        "volume": {
            "chatbot_responses": stats.get("chatbot_responses"),
            "agent_responses": stats.get("agent_responses"),
            "chatbot_response_ratio": stats.get("chatbot_response_ratio"),
            "typed_user_questions": stats.get("typed_user_questions"),
        },
        "health": {
            "unresolved_rate": {"value": ur.get("value"), "label": ur.get("label")},
            "feedback_positive_rate": {
                "value": fb.get("value"),
                "label": fb.get("label"),
                "sample": fb.get("sample"),
            },
        },
        "suggestions": _bot_suggestions(ur, fb),
    }


async def status_briefing(
    ctx: AdminContext, bot_uid: str | None = None, since: str | None = None
) -> dict:
    """접근 가능한 봇(또는 지정 봇)의 현황을 1회 요약해 전달한다.

    담는 것: 대화량·응답률, 건강 라벨(미해결율·피드백), 개선 제안 — 집계값뿐이다.
    고객 질문 원문은 담지 않는다(자동 호출 경로라서). 원문은 `unresolved_summary` 로 따로 본다.
    bot_uid 를 주면 그 봇만, 없으면 내 봇 전체(상한 _BRIEFING_MAX_BOTS)를 브리핑한다.
    """
    if bot_uid:
        targets = [{"bot_uid": bot_uid, "name": None}]
        truncated = False
    else:
        bots = await list_my_bots(ctx)
        targets = bots[:_BRIEFING_MAX_BOTS]
        truncated = len(bots) > _BRIEFING_MAX_BOTS

    briefs: list[dict] = []
    for b in targets:
        bid = b.get("bot_uid")
        if not bid:
            continue
        # 브리핑은 채널별 인입을 안 쓴다 — 큰 봇에서 1초 이상 걸리는 집계를 건너뛴다
        stats = await bot_stats(ctx, bid, since, include_inflow=False)
        # 봇 이름이 목록에 없으면 stats 의 bot_name 으로 보완.
        if not b.get("name"):
            b = {**b, "name": stats.get("bot_name")}
        briefs.append(_compose_bot_brief(b, stats))

    result = {"scope": "consumer", "since": since, "bot_count": len(briefs), "bots": briefs}
    if truncated:
        result["note"] = f"봇이 많아 상위 {_BRIEFING_MAX_BOTS}개만 브리핑했습니다(전체는 list_my_bots)."
    return result


# ── 고객(가입/구독) 조회 — operator 전용(마스터 DB 직결·PII) ────────────────────
# customers 는 ctx.backend(FE/BE) 추상화 밖: core.customers 가 Postgres 를 직결한다.
# 여기서 operator 게이트(DCTY_PG_URL 필요, user-token 거부) + PII 접근 감사를 건다.
# core.customers 는 배포 클라 빌드에서 제외되므로 지연 import 한다(클라에선 도달 불가).

def _require_operator_db(ctx: AdminContext) -> None:
    from core.backends.fe import FeBackend

    if isinstance(ctx.backend, FeBackend) or os.getenv("DCTY_USER_TOKEN") or not os.getenv("DCTY_PG_URL"):
        raise PrincipalError(
            "customers 는 operator 전용입니다(로컬 DB 접근 필요). "
            "DCTY_PG_URL 등 operator 환경변수를 설정하고 user-token 없이 실행하세요."
        )


async def customers_list(
    ctx: AdminContext, status: str | None = None, since: str | None = None, limit: int = 100
) -> list[dict]:
    """가입 고객 목록(이메일·가입일·상태·워크스페이스·대표봇·직전결제일 등). status=paid|trial|free,
    since=가입일 ISO 필터. ⚠️ 계정 PII 포함 — 접근이 감사된다."""
    _require_operator_db(ctx)
    from core import customers  # operator 전용(asyncpg) — 클라 빌드엔 없음
    rows = await customers.list_customers(status=status, since=since, limit=limit)
    _audit(ctx, "customers_list", status=status, since=since, count=len(rows))
    return rows


async def customers_funnel(ctx: AdminContext, since: str | None = None) -> dict:
    """가입 → 트라이얼 → 유료 전환 퍼널 집계(PII 없음). since=가입일 ISO 필터."""
    _require_operator_db(ctx)
    from core import customers  # operator 전용(asyncpg)
    res = await customers.funnel(since)
    _audit(ctx, "customers_funnel", since=since)
    return res


# Preview records belong to the calling member, not production visitor chats.
async def _preview_call(ctx: AdminContext, action: str, bot_uid: str, *args, write: bool = False) -> dict:
    method = getattr(ctx.backend, action, None)
    if not callable(method):
        raise ValidationError("격리 시험은 소비자 FE 연결에서 지원됩니다.")
    if write:
        await ctx.resolve_actor()
    await ctx.backend.assert_read(ctx.actor_email, bot_uid)
    result = await method(bot_uid, *args)
    if write:
        _audit(ctx, action, bot_uid=bot_uid, session_uid=args[0] if args else None)
    return _public_preview_response(result, action)


async def list_preview_sessions(ctx: AdminContext, bot_uid: str) -> dict:
    return await _preview_call(ctx, "list_preview_sessions", bot_uid)


async def create_preview_session(ctx: AdminContext, bot_uid: str) -> dict:
    return await _preview_call(ctx, "create_preview_session", bot_uid, write=True)


async def get_preview_session(ctx: AdminContext, bot_uid: str, session_uid: str) -> dict:
    return await _preview_call(ctx, "get_preview_session", bot_uid, session_uid, write=True)


async def delete_preview_session(ctx: AdminContext, bot_uid: str, session_uid: str) -> dict:
    return await _preview_call(ctx, "delete_preview_session", bot_uid, session_uid, write=True)


async def list_preview_messages(ctx: AdminContext, bot_uid: str, session_uid: str, cursor: str | None = None) -> dict:
    return await _preview_call(ctx, "list_preview_messages", bot_uid, session_uid, cursor)


async def send_preview_message(ctx: AdminContext, bot_uid: str, session_uid: str, question: str) -> dict:
    # Validate before `_preview_call` resolves identity, authorizes, or invokes
    # the FE write so rejected model input has no observable backend effect.
    question = validate_preview_question(question)
    return await _preview_call(ctx, "send_preview_message", bot_uid, session_uid, question, write=True)


# ── 채널톡 → 도슨티 지식 이관 ──
#
# 설계 결정 두 개를 여기 남긴다.
#
# 1) **키를 저장하지 않는다.** Documents API 키는 호출 인자로만 받고, 감사 로그에는
#    스페이스 id 와 건수만 남긴다(_audit 에 키를 넘기지 않는다). 고객 입장에서
#    "비밀번호 아님 / 쓰기 불가(이 클라이언트에 쓰기 메서드가 없음) / 언제든 삭제 가능"
#    이 성립해야 이관 설득이 된다.
# 2) **import 의 기본은 dry_run=True.** 아티클 수백 건을 라이브 봇에 한 번에 밀어넣는
#    동작인데 지식 소스 삭제는 **operator 전용**이다(`delete_knowledge_sources`). 고객이
#    자기 클라이언트로는 치울 수 없다. 그래서 첫 호출은
#    항상 계획만 돌려주고, 실제 적재는 호출자가 dry_run=False 를 명시해야 한다.


async def channeltalk_preview(
    ctx: AdminContext,
    *,
    access_key: str,
    access_secret: str,
    language: str | None = None,
    faq_file: str | None = None,
    include_drafts: bool = False,
) -> dict:
    """채널톡에서 **무엇을 가져올 수 있는지** 읽기 전용으로 진단한다(우리 쪽에 쓰지 않는다).

    봇이 없어도 호출할 수 있다 — 아직 우리 제품에 가입하지 않은 프로스펙트도 진단만
    받아볼 수 있게 의도한 것이다. 그래서 여기서는 도슨티 신원 조회(resolve_actor)를
    하지 않는다.
    """
    from core import channeltalk as ct

    client = ct.DocumentsClient(access_key, access_secret)
    space = await client.space()
    # language 는 스펙상 required 다. space 를 넘겨 재조회를 막는다.
    articles, warnings = await client.all_articles(
        language=language, space=space, include_drafts=include_drafts
    )

    by_state = collections.Counter(str(a.get("state") or "unknown") for a in articles)
    # import 가 실제로 고르는 공개 범위로도 센다 — 비공개분이 기본으로 빠진다는 걸 미리 알린다.
    by_scope = collections.Counter(_article_scope_class(a) for a in articles)
    by_lang = collections.Counter(str(a.get("language") or "?") for a in articles)
    # 적재 가치는 **본문**으로 판정한다. article_to_markdown 은 제목을 머리에 붙이므로
    # 그걸로 재면 제목만 있는 껍데기도 늘 '내용 있음' 이 된다(실측 버그).
    graded = [(a, ct.article_content_markdown(a)) for a in articles]
    empty = [a for a, md in graded if not md]
    media_only = [a for a, md in graded if md and not _has_prose(md)]

    # 블록 어휘는 스펙에 정의가 없어 공개 도움말 실측으로 맞췄다. 실제 응답이 그 어휘와
    # 다르면 모르는 잎이 폴백으로 흘러 **텍스트가 조용히 사라진다.** `bodyHtml`(스펙에
    # type: string 이 박혀 있다)과 비교해 그 상황을 **가정이 아니라 탐지로** 바꾼다.
    low = _low_coverage(articles)
    if low:
        warnings = list(warnings) + [_coverage_warning(low, len(articles))]

    faq: dict[str, Any] = {"file": faq_file, "count": 0, "problems": []}
    if faq_file:
        rows, problems = ct.parse_faq_export(faq_file)
        usable = [r for r in rows if r.get("questions") and r.get("answer")]
        published = [r for r in usable if ct.faq_is_published(r)]
        docs = ct.faq_to_documents(published, title="FAQ")
        faq = {
            "file": faq_file,
            "count": len(rows),
            "usable": len(usable),
            "dropped": len(rows) - len(usable),
            "extra_question_count": sum(max(len(r["questions"]) - 1, 0) for r in usable),
            # 고객용으로 들어가는 건 publishState=published 행뿐이다. 나머지는 include_private 때만 직원용.
            "customer_rows": len(published),
            "private_rows": len(usable) - len(published),
            # publishState 열 자체가 없으면 전부 비공개로 분류된다 — scope_notice 에서 따로 알린다.
            "publish_state_missing": ct.faq_publish_state_missing(usable),
            "documents": len(docs),
            "problems": problems[:20],
        }

    _audit(
        ctx,
        "channeltalk_preview",
        space_id=space.get("id"),
        articles=len(articles),
        faq=faq.get("count", 0),
    )
    return {
        "space": {
            "id": space.get("id"),
            # `name` 은 언어별 맵일 수 있다(스펙 예시). systemDomain 은 dto.Space 에 없다 —
            # 발행 웹사이트 정보는 `website` 아래 있다.
            "name": ct.space_display_name(space),
            "website": space.get("website"),
            "defaultLanguage": space.get("defaultLanguage"),
            "supportedLanguages": space.get("supportedLanguages"),
        },
        "articles": {
            "total": len(articles),
            "by_state": dict(by_state),
            "by_language": dict(by_lang),
            # customer=발행분(기본 적재·고객용) / private=비공개·상태 미확인(include_private 때만 직원용)
            # / draft=초안(include_drafts 때 직원용)
            "by_scope": {k: by_scope.get(k, 0) for k in ("customer", "private", "draft")},
            "empty_body": len(empty),
            "media_only": len(media_only),
            "sample_titles": [str(a.get("title") or a.get("name") or "")[:60] for a in articles[:10]],
            # bodyHtml 과 교차 검증한 결과. 비어 있으면 어휘가 맞는다는 **실측 근거**다.
            "low_body_coverage": [
                {"id": a.get("id"), "title": str(a.get("title") or "")[:60], "coverage": round(c, 3)}
                for a, c in low[:10]
            ],
        },
        "faq": faq,
        "warnings": warnings,
        "scope_notice": _private_notice(by_scope.get("private", 0), faq.get("private_rows", 0),
                                        faq_state_missing=bool(faq.get("publish_state_missing"))),
        "migratable": list(ct.MIGRATABLE),
        "not_migratable": list(ct.NOT_MIGRATABLE),
        "next_step": (
            "channeltalk_import 를 dry_run=True(기본)로 호출해 적재 계획을 확인한 뒤, "
            "dry_run=False 로 실제 적재한다."
        ),
    }


# 이미지·영상만 있는 문서를 가려내는 문턱. 한국어는 한 글자가 정보량이 커서 Latin 기준
# 문턱을 그대로 쓰면 평범한 짧은 안내문("영업시간은 평일 10시~19시입니다.")이 전부
# '글 없음' 으로 분류된다(실측). 링크는 **URL 만** 지우고 링크 텍스트는 글로 센다.
_PROSE_MIN_CHARS = 8
_IMAGE_MD = re.compile(r"!\[[^\]]*\]\([^)]*\)")
_LINK_MD = re.compile(r"\[([^\]]*)\]\([^)]*\)")
_BARE_URL = re.compile(r"https?://\S+")


def _low_coverage(articles: list[dict]) -> list[tuple[dict, float]]:
    """블록 본문이 `bodyHtml` 의 글을 충분히 담지 못한 아티클. 비어 있는 게 정상이다."""
    from core import channeltalk as ct

    out = []
    for a in articles:
        c = ct.body_text_coverage(a)
        if c is not None and c < ct.BODY_COVERAGE_FLOOR:
            out.append((a, c))
    return sorted(out, key=lambda x: x[1])


def _coverage_warning(low: list[tuple[dict, float]], total: int) -> str:
    worst = low[0][1] if low else 1.0
    return (
        f"아티클 {len(low)}/{total}건에서 블록 본문이 bodyHtml 의 글을 충분히 담지 못했습니다"
        f"(최저 {worst:.0%}). 채널톡 블록 어휘가 우리가 맞춰 둔 것과 다를 수 있습니다 — "
        "적재 전에 해당 아티클의 본문을 확인하세요. 이 경고가 뜨면 core/channeltalk.py 의 "
        "블록 타입 처리를 보강해야 합니다."
    )


def _has_prose(markdown: str) -> bool:
    """이미지·영상 링크만 있고 글이 없는 문서를 가려낸다.

    이런 아티클은 적재해도 검색에 걸릴 텍스트가 없어 지식으로서 값이 0 이다.
    고객에게 '수동 확인 필요' 로 분류해 알려주는 게 맞다(조용히 넣으면 품질만 떨어진다).
    """
    s = _IMAGE_MD.sub("", markdown)          # 이미지는 통째로 제거
    s = _LINK_MD.sub(r"\1", s)                # 링크는 텍스트만 남긴다
    s = _BARE_URL.sub("", s)
    s = re.sub(r"[#>\-_*`|\s]", "", s)
    return len(s) >= _PROSE_MIN_CHARS


_PRIVATE_SKIP_REASON = "비공개 또는 상태 미확인 — include_private=True 로 직원용 이관 가능"
_SCOPE_CONFLICT_REASON = (
    "같은 제목의 기존 소스와 공개 범위가 다름 — 범위를 확인하세요(필요하면 set_source_scope 로 기존 소스 범위를 바꾼 뒤 다시 실행)"
)


def _article_scope_class(article: dict) -> str:
    """아티클을 공개 범위 갈래로 나눈다. 발행분만 고객용이고, 상태가 없거나 모르는 값이면 비공개로 본다
    (fail closed — 고객이 채널톡에서 숨긴 글이 고객 답변에 쓰이면 안 된다)."""
    state = str(article.get("state") or "")
    if state == "published":
        return "customer"
    if state == "draft":
        return "draft"
    return "private"


_FAQ_STATE_MISSING = (
    "FAQ 파일에 publishState(발행 상태) 열이 없어 모든 FAQ 행을 비공개로 분류했습니다 — 이대로면 고객용 FAQ 는 "
    "0건입니다. 채널톡에서 발행 상태를 포함해 다시 내려받거나, 직원용으로만 넣으려면 include_private=True 를 주세요."
)


def _private_notice(articles: int, faq_rows: int, *, faq_state_missing: bool = False) -> str | None:
    if not articles and not faq_rows:
        return None
    if faq_state_missing:
        return f"{_FAQ_STATE_MISSING} 비공개·상태 미확인 아티클 {articles}건도 기본으로 가져오지 않습니다."
    return (
        f"비공개·상태 미확인 아티클 {articles}건, 발행 상태가 아닌 FAQ {faq_rows}건은 기본으로 가져오지 않습니다. "
        "include_private=True 를 주면 직원용(고객 답변에 쓰지 않음)으로만 가져옵니다. "
        "FAQ 파일에 publishState 열이 없거나 값이 published 가 아니면 그 행은 비공개로 봅니다."
    )


async def channeltalk_import(
    ctx: AdminContext,
    bot_uid: str,
    *,
    access_key: str,
    access_secret: str,
    language: str | None = None,
    faq_file: str | None = None,
    include_drafts: bool = False,
    dry_run: bool = True,
    source_prefix: str = "[채널톡] ",
    limit: int | None = None,
    include_private: bool = False,
) -> dict:
    """채널톡 아티클(+FAQ 파일)을 이 봇의 지식으로 적재한다.

    공개 범위: 발행분(published) 아티클·FAQ 행만 **고객용**으로 올린다. 비공개분(unpublished)·상태
    미확인은 기본으로 건너뛰고, include_private=True 면 **직원용(internal)**으로 제목에 " (직원용)" 을
    붙여 올린다. 초안(include_drafts=True)은 늘 직원용이다. 직원용을 하나라도 올리기 전에 서버가
    범위를 지원하는지 확인하고(안 되면 아무것도 안 올린다), 올린 뒤 저장된 범위가 직원용이 아니면
    ScopeNotAppliedError 로 거기서 멈춘다.

    ⚠️ **dry_run=True 가 기본이다.** 먼저 계획을 받아 사용자에게 보여주고 승인받은 뒤
    dry_run=False 로 다시 호출한다. 지식 소스 삭제는 operator 전용이라 고객 클라이언트로는
    치울 수 없다.

    같은 제목의 소스가 이미 있으면 **그 소스의 새 버전**으로 올린다(중복 생성 안 함).
    그래서 재실행이 안전하고, 틀어지면 rollback_knowledge_version 으로 되돌린다. 단, 그 기존 소스의
    공개 범위가 이번 계획과 다르면 덮어쓰지 않고 건너뛴다(고객용↔직원용이 조용히 뒤바뀌지 않게).
    """
    from core import channeltalk as ct

    # 다른 모든 쓰기 operation 과 같은 순서로 신원을 먼저 확정한다. 이게 없으면 감사 기록의
    # actor_email 이 "(fe-token)" 으로 남고(고객 클라이언트가 스스로 치울 수 없는 유일한 대량 쓰기다),
    # FeClient 의 pin_token 이 안 걸려 토큰이 중간에 갱신될 수 있다.
    await ctx.resolve_actor()
    c = await ctx.backend.assert_admin(ctx.actor_email, bot_uid)
    client = ct.DocumentsClient(access_key, access_secret)
    space = await client.space()
    articles, warnings = await client.all_articles(
        language=language, space=space, include_drafts=include_drafts
    )
    low = _low_coverage(articles)

    plan: list[dict] = []
    seen_titles: collections.Counter = collections.Counter()

    def _unique_title(base: str, marker: str) -> str:
        """같은 제목이 둘 이상이면 우리 쪽 소스가 서로를 덮어쓴다. 두 번째부터 가른다."""
        seen_titles[base] += 1
        return base if seen_titles[base] == 1 else f"{base} (#{marker})"

    private_skipped = {"articles": 0, "faq_rows": 0}
    for i, a in enumerate(articles):
        md = ct.article_to_markdown(a)
        has_content = bool(ct.article_content_markdown(a))
        raw_title = str(a.get("title") or a.get("name") or "").strip() or f"article-{a.get('id') or i}"
        klass = _article_scope_class(a)
        scope = "customer" if klass == "customer" else "internal"
        # 예전 버전은 비공개분을 이 제목 그대로 **고객용**으로 올렸다. 그 흔적을 찾아 알리려고 남긴다.
        legacy_title = f"{source_prefix}{raw_title}".strip() if klass == "private" else None
        if klass == "private" and not include_private:
            # 제목 유일화 카운터를 쓰지 않는다 — 건너뛴 글 때문에 발행분 제목이 (#id) 로 바뀌면 재실행 매칭이 깨진다.
            private_skipped["articles"] += 1
            plan.append(
                {
                    "kind": "article",
                    "channeltalk_id": str(a.get("id") or ""),
                    "revision_id": str(a.get("revision_id") or ""),
                    "language": str(a.get("language") or ""),
                    "state": str(a.get("state") or ""),
                    "scope": None,
                    "source_title": f"{source_prefix}{raw_title}".strip(),
                    "chars": len(md),
                    "skipped": _PRIVATE_SKIP_REASON,
                    "_markdown": md,
                    "_legacy_title": legacy_title,
                }
            )
            continue
        # 초안은 **제목에 표시한다.** 발행분과 섞이면 어느 게 현재 글인지 알 수 없고,
        # 같은 아티클의 발행분·초안이 같은 제목이라 서로를 덮어쓴다. 초안은 공개 전 글이라 직원용이다.
        if klass == "draft":
            raw_title = f"{raw_title} (초안)"
        elif klass == "private":
            raw_title = f"{raw_title} (직원용)"
        # id 가 없을 수 있으므로(실측 가드) 순번으로 떨어진다. (#None) 로 또 충돌하면 안 된다.
        title = _unique_title(raw_title, str(a.get("revision_id") or a.get("id") or f"seq{i}"))
        plan.append(
            {
                "kind": "article",
                "channeltalk_id": str(a.get("id") or ""),
                "revision_id": str(a.get("revision_id") or ""),
                "language": str(a.get("language") or ""),
                "state": str(a.get("state") or ""),
                "scope": scope,
                "source_title": f"{source_prefix}{title}".strip(),
                "chars": len(md),
                "skipped": None if has_content else "본문이 비어 있음(제목뿐)",
                "_markdown": md,
                "_legacy_title": legacy_title,
            }
        )

    if faq_file:
        rows, problems = ct.parse_faq_export(faq_file)
        usable = [r for r in rows if r.get("questions") and r.get("answer")]
        published = [r for r in usable if ct.faq_is_published(r)]
        private = [r for r in usable if not ct.faq_is_published(r)]
        if ct.faq_publish_state_missing(usable):
            warnings = list(warnings) + [_FAQ_STATE_MISSING]

        def _faq_item(title: str, md: str, scope: str | None, n_rows: int, skipped: str | None) -> dict:
            return {
                "kind": "faq",
                "channeltalk_id": "",
                "language": "",
                "state": "",
                "scope": scope,
                "source_title": f"{source_prefix}{title}".strip(),
                "chars": len(md),
                "faq_rows": n_rows,
                "faq_dropped": len(rows) - len(usable),
                "faq_problems": problems[:20],
                "skipped": skipped,
                "_markdown": md,
            }

        # 1만건을 한 소스로 묶으면 3.5MB 마크다운 한 덩이가 된다(실측). 상한에서 나눈다.
        # 고객용(발행 행)과 직원용(그 밖의 행)은 **다른 소스 묶음**이다 — 한 소스에 섞으면 범위를 하나로 못 정한다.
        groups = [("FAQ", published, "customer")]
        if private and include_private:
            groups.append(("FAQ (직원용)", private, "internal"))
        elif private:
            private_skipped["faq_rows"] = len(private)
            plan.append(_faq_item("FAQ (직원용)", "", None, len(private),
                                  f"발행 상태가 아닌 FAQ {len(private)}건 — {_PRIVATE_SKIP_REASON}"))
        for group_title, group_rows, scope in groups:
            docs = ct.faq_to_documents(group_rows, title=group_title)
            for doc_title, md in docs:
                # FAQ 제목이 'FAQ' 라는 아티클과 부딪힐 수 있다. 아티클과 **같은** 유일화를 태운다.
                title = _unique_title(doc_title, "faq")
                plan.append(_faq_item(title, md, scope, len(group_rows), None))
        if not usable:
            plan.append(_faq_item("FAQ", "", None, 0, "쓸 수 있는 FAQ 행이 없음"))

    # 제목 → 기존 소스(uid, 공개 범위). 같은 제목이면 새 소스를 만들지 않고 그 소스의 새 버전으로 올린다.
    # 필드명이 경로별로 갈린다. **실측(2026-10-14, FE 경로)**:
    #   {"sourceUid","sourceName","sourcePath","status","deletedAt","version","folderUid",...}
    # operator 경로(core/knowledge.py)는 {"source_uid","title",...} 다.
    # 제목 키가 FE 는 `sourceName` 이라 `title`/`name` 만 보던 코드는 **항상 0건 매칭**이었다
    # → 재실행마다 중복이 쌓이고, 고객 클라이언트엔 삭제가 없어 치울 수 없다. 실측으로 잡은 결함이다.
    # 삭제·미사용 소스는 건너뛴다(거기에 새 버전을 올리면 지워진 소스가 되살아난다).
    # 범위는 row.docMeta.scope 다. 없으면 고객용으로 본다(범위 기능 이전 자료·미지원 서버의 실효 범위).
    existing: dict[str, tuple[str, str]] = {}
    source_rows = await ctx.backend.list_knowledge_sources(bot_uid)
    for row in source_rows or []:
        if not isinstance(row, dict):
            continue
        if row.get("deletedAt") or str(row.get("status") or "").upper() in ("UNUSED", "DELETE"):
            continue
        t = str(row.get("sourceName") or row.get("title") or row.get("name") or "").strip()
        uid = row.get("sourceUid") or row.get("source_uid") or row.get("uid")
        if t and uid and t not in existing:
            meta = row.get("docMeta")
            row_scope = (meta.get("scope") if isinstance(meta, dict) else None) or "customer"
            existing[t] = (str(uid), str(row_scope))

    # 같은 제목의 기존 소스가 다른 범위면 새 버전으로 덮지 않는다 — 고객용 문서가 직원용으로(또는 반대로)
    # 조용히 뒤바뀌면 안 된다. limit 보다 **먼저** 걸러야 충돌 항목이 limit 자리를 먹지 않는다.
    for p in plan:
        match = existing.get(p["source_title"])
        if not p["skipped"] and match and match[1] != p["scope"]:
            p["skipped"] = f"{_SCOPE_CONFLICT_REASON}(기존: {match[1]}, 이번: {p['scope']})"

    # 예전 버전이 비공개분을 고객용으로 올려 둔 흔적. 이번 실행은 그 소스를 건드리지 않으니 알려서 고치게 한다.
    # 같은 제목의 발행분이 이번에 고객용으로 올라가는 경우는 정상이므로 뺀다.
    customer_titles = {p["source_title"] for p in plan if not p["skipped"] and p["scope"] == "customer"}
    legacy_private = sorted({
        p["_legacy_title"] for p in plan
        if p.get("_legacy_title") and p["_legacy_title"] not in customer_titles
        and existing.get(p["_legacy_title"], ("", ""))[1] == "customer"
    })

    candidates = [p for p in plan if not p["skipped"]]
    live = candidates
    deferred = 0
    if limit is not None:
        live = candidates[: max(int(limit), 0)]
        deferred = len(candidates) - len(live)

    summary = {
        "bot_uid": bot_uid,
        "space_id": space.get("id"),
        "dry_run": dry_run,
        "planned": len(live),
        # limit 을 쓰면 남은 후보가 계획에서 사라져 '이게 전부' 로 읽힌다(실측). 수를 남긴다.
        "total_candidates": len(candidates),
        "deferred": deferred,
        "skipped": [
            {"source_title": p["source_title"], "reason": p["skipped"]} for p in plan if p["skipped"]
        ],
        "include_private": include_private,
        # 비공개라 건너뛴 수. 0 이 아니면 사용자에게 알린다(조용히 빠지면 '전부 옮겼다' 로 읽힌다).
        "private_skipped": private_skipped,
        "not_migratable": list(ct.NOT_MIGRATABLE),
        "warnings": list(warnings) + ([_coverage_warning(low, len(articles))] if low else []),
    }
    if legacy_private:
        summary["previously_imported_private"] = legacy_private
        summary["warnings"].append(
            f"예전 이관에서 비공개·상태 미확인 아티클이 고객용으로 올라간 것으로 보이는 소스 {len(legacy_private)}건이 "
            "있습니다(previously_imported_private). 이번 실행은 이 소스를 고치지 않습니다 — "
            "set_source_scope 로 직원용으로 바꾸거나 콘솔에서 지워 주세요."
        )

    needs_internal = any(p["scope"] == "internal" for p in live)
    scoped_ingest = getattr(ctx.backend, "SCOPED_INGEST", True)
    be_refusal = (
        "직원용(비공개·초안) 이관은 FE 모드(DCTY_MCP_BACKEND=fe)에서만 지원합니다 — BE 모드는 공개 범위를 지정한 "
        "업로드를 받지 않습니다. 아무것도 올리지 않았습니다. include_private·include_drafts 를 끄고 발행분만 올리거나 "
        "FE 모드로 다시 실행해 주세요."
    )

    def _audit_import(**extra: Any) -> None:
        _audit(ctx, "channeltalk_import", bot_uid=bot_uid, space_id=space.get("id"), role=c.get("role"),
               include_private=include_private, include_drafts=include_drafts,
               private_skipped=dict(private_skipped), **extra)

    if dry_run:
        if needs_internal and not scoped_ingest:
            summary["warnings"].append(be_refusal)
        elif needs_internal:
            try:
                await _require_scope_support(ctx, bot_uid)
            except ScopeNotSupportedError as e:
                summary["warnings"].append(f"직원용 항목을 올릴 수 없습니다: {e}")
        _audit(ctx, "channeltalk_import_dryrun", bot_uid=bot_uid, space_id=space.get("id"), planned=len(live))
        summary["plan"] = [{k: v for k, v in p.items() if not k.startswith("_")} for p in live]
        summary["note"] = "실제 적재는 dry_run=False 로 다시 호출한다. 그 전에 사용자 승인을 받아라."
        return summary

    # 직원용이 하나라도 있으면 **아무것도 올리기 전에** 범위를 저장할 수 있는지 확인한다(고객용 항목도 올리지
    # 않는다 — 절반만 옮겨진 상태를 피한다). 범위를 모르는 서버는 scope 를 버리고 고객용으로 저장·벡터화까지
    # 끝내므로 사후 확인으로는 노출을 못 막는다. BE 모드는 백엔드가 scope 업로드를 거절하니 미리 멈춘다.
    if needs_internal:
        try:
            if not scoped_ingest:
                raise ScopeNotSupportedError(be_refusal)
            await _require_scope_support(ctx, bot_uid)
        except ScopeNotSupportedError:
            _audit_import(ingested=0, failed=0, outcome="scope_unsupported")
            raise

    done: list[dict] = []
    failed: list[dict] = []
    for n, p in enumerate(live):
        match = existing.get(p["source_title"])
        uid = match[0] if match else None
        # 고객용은 예전처럼 scope 를 보내지 않는다(서버 기본 = 고객용, BE 모드도 그대로 동작).
        # 직원용은 _ingest_one 이 저장된 범위를 확인해 다르면 ScopeNotAppliedError 를 던진다.
        scope = "internal" if p["scope"] == "internal" else None
        try:
            res = await _ingest_one(ctx, c, bot_uid, p["source_title"], p["_markdown"], None, uid, None, scope)
        except ScopeNotAppliedError as e:
            # 직원용이어야 할 글이 고객용으로 저장됐을 수 있다 — 남은 비공개 글을 더 보내지 않고 멈춘다.
            _audit_import(ingested=len(done), failed=len(failed), stopped_at=p["source_title"],
                          outcome="scope_not_applied")
            failed_note = f" 실패 {len(failed)}건: {', '.join(f['source_title'] for f in failed)}." if failed else ""
            raise ScopeNotAppliedError(
                f"{len(live)}건 중 {n + 1}번째 '{p['source_title']}' 에서 멈췄습니다({e}). "
                f"이미 올라간 {len(done)}건은 그대로이고, 남은 {len(live) - n - 1}건은 올리지 않았습니다.{failed_note}"
            ) from e
        except Exception as exc:  # 한 건 실패로 나머지를 포기하지 않는다
            failed.append({"source_title": p["source_title"], "error": str(exc)[:200]})
            continue
        done.append(
            {
                "source_title": p["source_title"],
                "kind": p["kind"],
                "scope": p["scope"],
                "updated": bool(uid),
                "source_uid": _source_uid_of(res) or uid,
            }
        )

    _audit_import(ingested=len(done), failed=len(failed))
    updated = sum(1 for d in done if d["updated"])
    summary.update(
        {
            "ingested": len(done),
            "updated": updated,
            "created": len(done) - updated,
            "failed": failed,
            "sources": done,
            # 기존 소스가 있는데 제목 매칭이 0건이면 필드명이 어긋난 것이다. 다음 실행에서
            # 중복이 쌓이기 전에 알아챌 수 있도록 결과에 남긴다.
            "existing_sources_seen": len(existing),
        }
    )
    if source_rows and not existing:
        summary["warning"] = (
            f"봇에 지식 소스 {len(source_rows)}건이 있는데 제목으로 매칭된 건 0건입니다. "
            "소스 목록의 제목·uid 필드명이 예상과 다를 수 있습니다(실측 FE 는 sourceName, "
            "operator 는 title). 재실행하면 중복이 쌓이고 고객 클라이언트엔 삭제가 없으니, 먼저 "
            "list_knowledge_sources 응답의 키를 확인하세요."
        )
    return summary
