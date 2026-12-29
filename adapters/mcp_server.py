"""MCP adapter delegating to core operations through a session-bound principal.

Public MCP schemas never accept credentials. The server binds one operator or
consumer principal for its lifetime, keeps consumer credentials out of model
transcripts, and supports only local stdio transport.
"""

from __future__ import annotations

import logging
import os
from functools import lru_cache
from pathlib import Path
from typing import Literal, TypedDict

from mcp.server.fastmcp import FastMCP
from mcp.types import ToolAnnotations

from core import as_library, operations, token_store
from core import validation
from core import management
from core.media_upload import upload_media_content as upload_image_bytes
from core.capabilities import (
    get_capabilities as capability_catalog,
    get_workflow_guide as workflow_guide,
)
from core.audit import file_sink, quiet_http_client_logs
from core.confirmation import ConfirmationStore
from core.context import build_context, operator_env_present

logging.basicConfig(level=logging.INFO)
# httpx/httpcore 는 INFO 에서 요청 URL 을 통째로 찍는다. 서명된 업로드 URL(쿼리에 자격 증명)이
# MCP 호스트의 stderr 로그 파일에 남지 않도록 경고 이상만 낸다.
quiet_http_client_logs()
logger = logging.getLogger("docenty_bot_admin")
_READ = ToolAnnotations(
    readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=False
)
_ADD = ToolAnnotations(
    readOnlyHint=False, destructiveHint=False, idempotentHint=False, openWorldHint=False
)
# 우리 쪽에는 쓰지 않지만 **제3자 API**(채널톡)에 고객 키를 보내고 로컬 파일을 읽는다.
_READ_EXTERNAL = ToolAnnotations(
    readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=True
)
_CHANGE = ToolAnnotations(
    readOnlyHint=False, destructiveHint=True, idempotentHint=False, openWorldHint=False
)
_EXECUTE = ToolAnnotations(
    readOnlyHint=False, destructiveHint=True, idempotentHint=False, openWorldHint=True
)

mcp = FastMCP(
    "docenty-bot-admin",
    instructions=(
        "세션을 시작하면(연결 직후) 먼저 `status_briefing` 을 1회 호출해 그 결과를 사용자에게 "
        "한국어로 간단히 요약·전달하라 — 접근 가능한 봇의 대화량·응답률, 건강 라벨(미해결율·피드백), "
        "개선 제안(집계값만, 고객 질문 원문은 없음). 브리핑은 세션당 1회면 충분하며, 그 뒤엔 사용자의 "
        "요청을 처리한다. 실제 미해결 질문은 사용자가 원할 때만 `unresolved_summary` 로 조회하라."
    ),
)
# 대상: DCTY_AUDIT_LOG → ~/.docenty-bot-admin/audit.log (소유자 전용 0600).
_SINK = file_sink()

RiskyAction = Literal[
    "create_bot",
    "create_preview_session",
    "create_quick_button",
    "create_skill",
    "create_validation_run",
    "get_preview_session",
    "update_bot_profile",
    "start_validation_run",
    "delete_preview_session",
    "send_preview_message",
    "update_skill_instructions",
    "update_skill",
    "set_skill_workflow",
    "toggle_skill",
    "patch_knowledge_item",
    "test_answer",
    "ingest_markdown",
    "rollback_knowledge_version",
    "set_source_scope",
    "upload_media_content",
    "update_quick_button",
    "toggle_quick_button",
    "delete_quick_button",
    "update_bot_settings",
    "channeltalk_import",
    "delete_knowledge_sources",
    "as_library_create",
    "as_library_update",
    "as_library_replace_text",
    "as_library_set_retired",
    "as_library_delete",
]
_RISKY_ACTIONS = set(RiskyAction.__args__)
_CONFIRMATIONS = ConfirmationStore(_RISKY_ACTIONS)


@lru_cache(maxsize=1)
def _ctx():
    """Bind one principal/backend for this MCP process.

    A cached context pins FE identity to the token selected at process startup.
    This prevents model-authored tool input or later environment changes from
    switching principals and keeps credentials out of MCP transcripts.
    """
    explicit = os.getenv("DCTY_MCP_BACKEND")
    if explicit in ("be", "fe"):
        backend = explicit
    elif token_store.has_cached_token():
        backend = "fe"
    elif operator_env_present():
        backend = "be"
    else:
        backend = "fe"
    session_token = token_store.ensure_token() if backend == "fe" else None
    return build_context(user_token=session_token, backend=backend, audit_sink=_SINK)


async def _confirmed(
    action: RiskyAction, confirmation_token: str, arguments: dict
):
    ctx = _ctx()
    actor = await ctx.resolve_actor()
    _CONFIRMATIONS.consume(confirmation_token, actor, action, arguments)
    return ctx


@mcp.tool(title="기능 확인", annotations=_READ)
async def get_capabilities(domain: str | None = None) -> dict:
    """사용 가능한 기능·도구·아직 없는 기능을 확인한다. 처음 연결하거나 기능을 찾을 때 호출."""
    return capability_catalog(domain)


@mcp.tool(title="워크플로우 안내", annotations=_READ)
async def get_workflow_guide(workflow: str = "start") -> dict:
    """작업별 도구 순서·검증·오류 복구 안내. start/teach/restore/configure/improve."""
    return workflow_guide(workflow)


@mcp.tool(title="변경 확인 준비", annotations=_ADD)
async def prepare_mutation(action: RiskyAction, arguments: dict) -> dict:
    """위험 작업을 실행하지 않고 5분짜리 1회용 확인 capability를 준비한다.

    arguments는 대상 도구의 confirmation_token을 제외한 인자와 같아야 한다.
    서버는 principal·action·정규화된 인자를 묶으며 confirm 호출 전에 다른 인자로
    바꾸거나 capability를 재사용하면 거부한다. 호스트는 이 별도 단계에서 사용자
    승인을 받아야 하며, 모델의 자체 호출만으로 사람 승인을 증명하지는 못한다.
    """
    ctx = _ctx()
    actor = await ctx.resolve_actor()
    return _CONFIRMATIONS.prepare(actor, action, arguments)


class WelcomeBubblePatch(TypedDict, total=False):
    text: str | None
    imagePath: str | None
    imageAlt: str | None
    linkUrl: str | None


class BotProfilePatch(TypedDict, total=False):
    name: str
    avatarUrl: str
    coverImageUrl: str | None
    themeColor: str
    welcomeBubbles: list[WelcomeBubblePatch]
    buttonImageUrl: str
    buttonLabelText: str
    showButtonLabelText: bool
    persistLabelDismiss: bool
    buttonSize: int
    marginX: int
    marginY: int
    anchor: Literal["bottom-right", "bottom-left", "top-right", "top-left"]


@mcp.tool(title="봇 프로필 조회", annotations=_READ)
async def get_bot_profile(bot_uid: str) -> dict:
    """봇 프로필·전체 웰컴 버블·버튼 스타일을 조회한다."""
    return await management.get_bot_profile(_ctx(), bot_uid)


@mcp.tool(title="봇 프로필 수정", annotations=_CHANGE)
async def update_bot_profile(
    bot_uid: str, changes: BotProfilePatch, confirmation_token: str
) -> dict:
    """Owner/Manager가 명시한 프로필 필드만 저장한다. welcomeBubbles는1~5개 전체교체이며 이미지도 보존해서 전달한다.
    게시/별칭 변경은 지원하지 않는다. 오류 후 재조회하고, 동시 편집을 덮어쓰거나 자동 재시도하지 않는다."""
    ctx = await _confirmed(
        "update_bot_profile",
        confirmation_token,
        {"bot_uid": bot_uid, "changes": changes},
    )
    return await management.update_bot_profile(ctx, bot_uid, changes)


@mcp.tool(title="설치 정보 조회", annotations=_READ)
async def get_bot_installation(bot_uid: str) -> dict:
    """설치 스크립트·현재 게시 메타데이터를 조회한다. 외부 사이트 설치·게시 완료를 뜻하지 않는다."""
    return await management.get_bot_installation(_ctx(), bot_uid)


@mcp.tool(title="워크스페이스 소스", annotations=_READ)
async def list_workspace_sources(workspace_uid: str) -> dict:
    """워크스페이스 전체 지식 소스를 조회한다. 봇 한 개에만 속한 목록은 아니다."""
    return await management.list_workspace_sources(_ctx(), workspace_uid)


@mcp.tool(title="지식 처리 작업", annotations=_READ)
async def list_ingest_tasks(
    workspace_uid: str,
    state: Literal["active", "history"] = "active",
    page: int | None = None,
    limit: int | None = None,
) -> dict:
    """워크스페이스 지식 처리 작업 상태를 조회한다. history만 page/limit 사용(default1/20,max100). 취소는 지원하지 않는다."""
    return await management.list_ingest_tasks(_ctx(), workspace_uid, state, page, limit)


@mcp.tool(
    title="사용량 조회",
    annotations=ToolAnnotations(
        readOnlyHint=False,
        destructiveHint=False,
        idempotentHint=True,
        openWorldHint=False,
    )
)
async def get_workspace_usage(workspace_uid: str) -> dict:
    """현재 구독 주기 사용량을 조회한다.60초 캐시 갱신으로 파생 사용량 스냅샷을 저장할 수 있지만 청구·구독은 변경하지 않는다."""
    return await management.get_workspace_usage(_ctx(), workspace_uid)


@mcp.tool(title="구독 상태 조회", annotations=_READ)
async def get_workspace_subscription(workspace_uid: str) -> dict:
    """워크스페이스 구독 상태·기간·쿼터 속성을 조회한다. 카드·결제 변경은 지원하지 않는다."""
    return await management.get_workspace_subscription(_ctx(), workspace_uid)


class ValidationQuestion(TypedDict):
    question: str
    expectedHandling: Literal[
        "answer_with_evidence", "ask_clarification", "acknowledge_unknown"
    ]


@mcp.tool(title="검증 실행 준비", annotations=_ADD)
async def create_validation_run(
    bot_uid: str,
    questions: list[ValidationQuestion],
    confirmation_token: str,
    guideline: str | None = None,
) -> dict:
    """1~200개 질문과 기대 처리 방식으로 내 검증 실행을 준비한다. 아직 답변 시험을 실행하지 않는다."""
    arguments = {"bot_uid": bot_uid, "questions": questions, "guideline": guideline}
    ctx = await _confirmed("create_validation_run", confirmation_token, arguments)
    return await validation.create_validation_run(ctx, bot_uid, questions, guideline)


@mcp.tool(title="검증 실행 조회", annotations=_READ)
async def get_validation_run(bot_uid: str, run_uid: str) -> dict:
    """내 검증 실행의 실제 진행 상태·항목별 답변·평가를 조회한다. 대기 상태는 성공 판정이 아니다."""
    return await validation.get_validation_run(_ctx(), bot_uid, run_uid)


@mcp.tool(title="검증 실행 이력", annotations=_READ)
async def list_validation_runs(bot_uid: str, limit: int = 20) -> dict:
    """내 검증 실행 이력을 조회한다. limit은 1~50."""
    return await validation.list_validation_runs(_ctx(), bot_uid, limit)


@mcp.tool(title="검증 실행 시작", annotations=_EXECUTE)
async def start_validation_run(
    bot_uid: str, run_uid: str, confirmation_token: str
) -> dict:
    """저장된 검증 실행을 시작한다. HTTP202는 접수이며 get_validation_run으로 완료 여부를 확인한다.
    설정된 스킬의 외부 동작이 실행될 수 있다. 실패 후에는 상태 조회 없이 자동 재시도하지 않는다."""
    ctx = await _confirmed(
        "start_validation_run",
        confirmation_token,
        {"bot_uid": bot_uid, "run_uid": run_uid},
    )
    return await validation.start_validation_run(ctx, bot_uid, run_uid)


@mcp.tool(title="시험 세션 목록", annotations=_READ)
async def list_preview_sessions(bot_uid: str) -> dict:
    """내 계정의 격리된 봇 시험 세션 목록. 운영 고객 대화와 분리된다."""
    return await operations.list_preview_sessions(_ctx(), bot_uid)


@mcp.tool(title="시험 세션 생성", annotations=_ADD)
async def create_preview_session(bot_uid: str, confirmation_token: str) -> dict:
    """다회차 답변 시험 세션을 만든다. 반환 session.id를 send_preview_message에 사용."""
    ctx = await _confirmed(
        "create_preview_session", confirmation_token, {"bot_uid": bot_uid}
    )
    return await operations.create_preview_session(ctx, bot_uid)


@mcp.tool(title="시험 세션 조회", annotations=_ADD)
async def get_preview_session(
    bot_uid: str, session_uid: str, confirmation_token: str
) -> dict:
    """내 시험 세션과 퀵버튼 상태를 조회하며 필요한 퀵버튼 세션을 초기화한다. 다른 멤버의 세션은 볼 수 없다."""
    ctx = await _confirmed(
        "get_preview_session",
        confirmation_token,
        {"bot_uid": bot_uid, "session_uid": session_uid},
    )
    return await operations.get_preview_session(ctx, bot_uid, session_uid)


@mcp.tool(title="시험 세션 삭제", annotations=_CHANGE)
async def delete_preview_session(
    bot_uid: str, session_uid: str, confirmation_token: str
) -> dict:
    """내 시험 세션을 삭제한다. 운영 고객 대화에는 영향을 주지 않는다."""
    ctx = await _confirmed(
        "delete_preview_session",
        confirmation_token,
        {"bot_uid": bot_uid, "session_uid": session_uid},
    )
    return await operations.delete_preview_session(ctx, bot_uid, session_uid)


@mcp.tool(title="시험 메시지 목록", annotations=_READ)
async def list_preview_messages(
    bot_uid: str, session_uid: str, cursor: str | None = None
) -> dict:
    """시험 질문·답변·근거를 페이지 단위로 읽는다. 다음 페이지는 반환 nextCursor를 사용."""
    return await operations.list_preview_messages(_ctx(), bot_uid, session_uid, cursor)


@mcp.tool(title="시험 질문 전송", annotations=_EXECUTE)
async def send_preview_message(
    bot_uid: str, session_uid: str, question: str, confirmation_token: str
) -> dict:
    """다회차 시험 질문과 최종 답변·근거를 저장한다. 최장120초, 응답1MiB 제한.
    실패하면 질문이 이미 저장됐을 수 있으므로 list_preview_messages로 확인하고 자동 재전송하지 않는다.
    운영 대화 기록과 분리되지만 설정된 스킬의 외부 동작은 실행될 수 있다."""
    ctx = await _confirmed(
        "send_preview_message",
        confirmation_token,
        {"bot_uid": bot_uid, "session_uid": session_uid, "question": question},
    )
    return await operations.send_preview_message(ctx, bot_uid, session_uid, question)


@mcp.tool(title="내 정보", annotations=_READ)
async def whoami() -> dict:
    """현재 인증된 사용자(email)와 소속 워크스페이스·역할. bot_uid 불필요."""
    return await operations.whoami(_ctx())


@mcp.tool(title="내 봇 목록", annotations=_READ)
async def list_my_bots() -> list[dict]:
    """접근 가능한 챗봇 목록(이름·bot_uid·역할). 먼저 호출해 대상 봇을 정한다."""
    return await operations.list_my_bots(_ctx())


@mcp.tool(title="스킬 목록", annotations=_READ)
async def list_skills(bot_uid: str) -> list[dict]:
    """봇이 실제 사용하는 스킬 목록. 수정 전 먼저 호출해 정확한 uid 확인."""
    return await operations.list_skills(_ctx(), bot_uid)


@mcp.tool(title="스킬 조회", annotations=_READ)
async def get_skill(bot_uid: str, skill_uid: str) -> dict:
    """단일 스킬의 공개 투영(trigger/instructions/tools/content_refs)을 읽는다.

    api_headers, api_body_template, 자격 증명이 포함된 endpoint는 MCP 전사에
    노출되지 않는다. 비밀 필드는 workflow 갱신 시 같은 도구 이름의 '***'로
    안전하게 보존할 수 있다.
    """
    return await operations.get_skill(_ctx(), bot_uid, skill_uid)


@mcp.tool(title="스킬 지침 수정", annotations=_CHANGE)
async def update_skill_instructions(
    bot_uid: str, skill_uid: str, instructions: str, confirmation_token: str
) -> dict:
    """스킬 instructions 만 교체(가장 안전). ⚠️ 호출 전 before→after 를 사용자에게 보여주고 승인 후 실행."""
    arguments = {
        "bot_uid": bot_uid,
        "skill_uid": skill_uid,
        "instructions": instructions,
    }
    ctx = await _confirmed(
        "update_skill_instructions", confirmation_token, arguments
    )
    return await operations.update_skill_instructions(ctx, bot_uid, skill_uid, instructions)


@mcp.tool(title="스킬 수정", annotations=_CHANGE)
async def update_skill(
    bot_uid: str,
    skill_uid: str,
    confirmation_token: str,
    name: str | None = None,
    description: str | None = None,
    trigger_condition: str | None = None,
    instructions: str | None = None,
    priority: int | None = None,
    active: bool | None = None,
) -> dict:
    """스킬 임의 필드 수정(trigger 보내면 임베딩 재생성). ⚠️ before→after 승인 후 실행."""
    arguments = {
        "bot_uid": bot_uid,
        "skill_uid": skill_uid,
        "name": name,
        "description": description,
        "trigger_condition": trigger_condition,
        "instructions": instructions,
        "priority": priority,
        "active": active,
    }
    ctx = await _confirmed("update_skill", confirmation_token, arguments)
    return await operations.update_skill(
        ctx,
        bot_uid,
        skill_uid,
        name=name,
        description=description,
        trigger_condition=trigger_condition,
        instructions=instructions,
        priority=priority,
        active=active,
    )


@mcp.tool(title="워크플로우 스킬 설정", annotations=_CHANGE)
async def set_skill_workflow(
    bot_uid: str,
    skill_uid: str,
    steps: list[dict],
    tools: list[dict],
    confirmation_token: str,
) -> dict:
    """스킬을 **워크플로우 스킬**로 만든다 — steps(대화 흐름) + tools(도구)를 통째로 교체.

    tools[]: {type: "knowledge_search" | "external_api", api_name, api_description,
    api_endpoint, api_method, api_headers, api_body_template, api_required_fields}.
    steps[]: {id, action: "ask" | "confirm" | "call_api", tool, required_fields,
    field_mapping, prompt, max_failures, failure_prompt, retry_safe}.
    field_mapping 값은 앞선 call_api 스텝 결과를 쓸 땐 "$스텝id.필드", ask 로 모은 값은
    "$" 없이 필드명만.

    **부분 수정이 아니라 원자적 교체**다(둘 다 보내야 하며, 빠뜨린 쪽은 지워진다).
    저장 전에 스텝/도구 정합성을 검증하고 어긋나면 아무것도 쓰지 않는다.
    get_skill/before 의 '***' 는 opaque 보존 표식이다. 같은 api_name 도구에 그대로 보내면
    서버가 기존 비밀을 모델에게 공개하지 않고 보존한다. 새 비밀은 신뢰된 로컬 설정 경로에서만 넣어라.
    ⚠️ get_skill 로 현재 steps/tools 를 보여주고 before→after 승인 후 실행."""
    arguments = {
        "bot_uid": bot_uid,
        "skill_uid": skill_uid,
        "steps": steps,
        "tools": tools,
    }
    ctx = await _confirmed("set_skill_workflow", confirmation_token, arguments)
    return await operations.set_skill_workflow(ctx, bot_uid, skill_uid, steps, tools)


@mcp.tool(title="스킬 생성", annotations=_ADD)
async def create_skill(
    bot_uid: str,
    name: str,
    trigger_condition: str,
    instructions: str,
    confirmation_token: str,
    description: str | None = None,
    priority: int | None = None,
    knowledge_search: bool | None = None,
) -> dict:
    """새 지식 스킬 생성(동일 name 가드). ⚠️ 생성안 승인 후 실행."""
    arguments = {
        "bot_uid": bot_uid,
        "name": name,
        "trigger_condition": trigger_condition,
        "instructions": instructions,
        "description": description,
        "priority": priority,
        "knowledge_search": knowledge_search,
    }
    ctx = await _confirmed("create_skill", confirmation_token, arguments)
    resolved_description = "" if description is None else description
    resolved_priority = 0 if priority is None else priority
    resolved_knowledge_search = True if knowledge_search is None else knowledge_search
    return await operations.create_skill(
        ctx,
        bot_uid,
        name=name,
        trigger_condition=trigger_condition,
        instructions=instructions,
        description=resolved_description,
        priority=resolved_priority,
        knowledge_search=resolved_knowledge_search,
    )


@mcp.tool(title="스킬 활성 토글", annotations=_CHANGE)
async def toggle_skill(
    bot_uid: str, skill_uid: str, confirmation_token: str
) -> dict:
    """스킬 활성/비활성 토글. ⚠️ 바뀔 상태 승인 후 실행."""
    ctx = await _confirmed(
        "toggle_skill",
        confirmation_token,
        {"bot_uid": bot_uid, "skill_uid": skill_uid},
    )
    return await operations.toggle_skill(ctx, bot_uid, skill_uid)


@mcp.tool(title="지식 청크 수정", annotations=_CHANGE)
async def patch_knowledge_item(
    bot_uid: str,
    item_uid: str,
    modified_page_content: str,
    confirmation_token: str,
    title: str | None = None,
) -> dict:
    """지식 청크 본문 교체 + 재벡터화. ⚠️ get_knowledge_item 으로 현재본문 보여주고 승인 후 실행."""
    arguments = {
        "bot_uid": bot_uid,
        "item_uid": item_uid,
        "modified_page_content": modified_page_content,
        "title": title,
    }
    ctx = await _confirmed("patch_knowledge_item", confirmation_token, arguments)
    return await operations.patch_knowledge_item(
        ctx, bot_uid, item_uid, modified_page_content, title
    )


@mcp.tool(title="지식 문서 목록", annotations=_READ)
async def list_knowledge_sources(bot_uid: str) -> list[dict]:
    """봇의 지식 '문서' 목록(title·청크수·총글자수·source_uid)."""
    return await operations.list_knowledge_sources(_ctx(), bot_uid)


@mcp.tool(title="대화 내보내기", annotations=_READ)
async def export_chats(bot_uid: str, limit: int = 50, with_transcript: bool = False) -> dict:
    """대화 목록(상태·주제·메시지수 등 recent_chats 행)을 내보낸다 — 수요 인사이트·파이프라인 입력용.

    기본은 목록만이다. 대화 본문(고객 원문)은 사용자가 명시적으로 원할 때만
    with_transcript=True 로 요청한다. 건수가 감사에 남는다. limit 은 1~500.
    반환: chats·count·failed_transcripts·truncated·transcript_cap. truncated 면 뒤에 더 있다."""
    return await operations.export_chats(_ctx(), bot_uid, limit, with_transcript)


@mcp.tool(title="문의 현황", annotations=_READ)
async def voc_inquiry_status(bot_uid: str, start_date: str, end_date: str) -> dict:
    """기간 내 문의 현황 — 총 대화·메시지 수, AI/상담원/고객 비중.

    날짜는 YYYY-MM-DD. 조회 범위는 봇이 속한 워크스페이스로 고정된다."""
    return await operations.voc_metric(_ctx(), bot_uid, "inquiry-status",
                                       {"startDate": start_date, "endDate": end_date})


@mcp.tool(title="주제 분포", annotations=_READ)
async def voc_topic_distribution(bot_uid: str, year: int) -> dict:
    """연도별 문의 유형(주제) 분포 — 어떤 주제가 얼마나 들어오는지."""
    return await operations.voc_metric(_ctx(), bot_uid, "topic-distribution",
                                       {"year": year})


@mcp.tool(title="챗봇 응대 지표", annotations=_READ)
async def voc_chatbot_stats(bot_uid: str, start_date: str, end_date: str) -> dict:
    """기간 내 챗봇 응대 지표 — 응답률·상담원 전환·업무시간 내외 비중 등."""
    return await operations.voc_metric(_ctx(), bot_uid, "chatbot-stats",
                                       {"startDate": start_date, "endDate": end_date})


@mcp.tool(title="퀵버튼 경로", annotations=_READ)
async def voc_quickbutton_path(bot_uid: str, year: int) -> dict:
    """퀵버튼 이동 경로 분석 — 사용자가 어떤 버튼을 거쳐 가는지."""
    return await operations.voc_metric(_ctx(), bot_uid, "quickbutton-path",
                                       {"year": year})


@mcp.tool(title="상품 수요 랭킹", annotations=_READ)
async def product_demand_ranking(bot_uid: str, start_date: str, end_date: str,
                                 limit: int = 20) -> dict:
    """기간 내 상품별 질문 수 Top-N — 어떤 상품에 수요가 몰리는지."""
    return await operations.voc_metric(
        _ctx(), bot_uid, "product-ranking",
        {"startDate": start_date, "endDate": end_date, "limit": limit})


@mcp.tool(title="상품 수요 추이", annotations=_READ)
async def product_demand_trend(bot_uid: str, start_date: str, end_date: str,
                               granularity: str = "day", platform: str | None = None) -> dict:
    """상품 질문 추이 — granularity 는 day/week/month, platform 은 NAVER/CAFE24(선택).

    BE 필드명이 granularity 다. interval 로 보내면 조용히 버려지고 항상 day 로 집계된다."""
    body = {"startDate": start_date, "endDate": end_date, "granularity": granularity}
    if platform:
        body["platform"] = platform
    return await operations.voc_metric(_ctx(), bot_uid, "product-trend", body)


@mcp.tool(title="상품 수요 분해", annotations=_READ)
async def product_demand_breakdown(bot_uid: str, start_date: str, end_date: str) -> dict:
    """상품 질문 세부 분해 — 부정 의도·키워드·하위 분류."""
    return await operations.voc_metric(
        _ctx(), bot_uid, "product-breakdown",
        {"startDate": start_date, "endDate": end_date})


@mcp.tool(title="채널별 상품 수요", annotations=_READ)
async def product_demand_by_channel(bot_uid: str, start_date: str, end_date: str) -> dict:
    """채널별 상품 질문 랭킹 — 어느 채널에서 어떤 상품 수요가 오는지."""
    return await operations.voc_metric(
        _ctx(), bot_uid, "product-channel-ranking",
        {"startDate": start_date, "endDate": end_date})


@mcp.tool(title="지식 항목 목록", annotations=_READ)
async def list_knowledge_items(bot_uid: str, source_uid: str | None = None,
                               limit: int = 200) -> list[dict]:
    """봇의 지식 '항목'(청크) 목록 — item_uid·문서명·스니펫.

    list_knowledge_sources 는 문서(source) 단위라 item_uid 가 없어 get_knowledge_item /
    patch_knowledge_item 으로 이어지지 않는다. source_uid 를 주면 그 문서 안으로 좁힌다."""
    return await operations.list_knowledge_items(_ctx(), bot_uid, source_uid, limit)


@mcp.tool(title="지식 검색", annotations=_READ)
async def search_knowledge(bot_uid: str, query: str, limit: int = 10) -> list[dict]:
    """지식 본문 부분일치로 청크 찾기(item_uid·문서명·스니펫)."""
    return await operations.search_knowledge(_ctx(), bot_uid, query, limit)


@mcp.tool(title="지식 청크 조회", annotations=_READ)
async def get_knowledge_item(bot_uid: str, item_uid: str) -> dict:
    """청크 한 개의 현재 본문(HTML 원문)과 메타."""
    return await operations.get_knowledge_item(_ctx(), bot_uid, item_uid)


@mcp.tool(title="답변 검증(RAG)", annotations=_EXECUTE)
async def test_answer(
    bot_uid: str, question: str, confirmation_token: str
) -> dict:
    """실제 RAG 로 답 생성(검증). answer+matched_skill 반환."""
    ctx = await _confirmed(
        "test_answer",
        confirmation_token,
        {"bot_uid": bot_uid, "question": question},
    )
    return await operations.test_answer(ctx, bot_uid, question)


@mcp.tool(title="지식 등록(MD)", annotations=_CHANGE)
async def ingest_markdown(
    bot_uid: str,
    source_title: str,
    markdown: str,
    confirmation_token: str,
    file_refs: list[dict] | None = None,
    source_uid: str | None = None,
    upload_receipt: str | None = None,
    scope: Literal["customer", "internal"] | None = None,
    start_part: int | None = None,
    resume_token: str | None = None,
) -> dict:
    """구조화 Markdown을 봇 지식에 등록하거나 source_uid의 새 버전으로 교체한다.
    ⚠️ A/S 를 쓰는 워크스페이스(A/S 콘솔 고객사)의 자료는 여기가 아니라 as_library_create(A/S 자료실)로 올린다.
    A/S 를 쓰는지 모르면 as_library_options 를 불러 본다(통하면 A/S 고객사).
    300KB(한글 약 10만 자)를 넘는 새 문서는 제목 경계로 자동으로 나눠 "제목 (1/N)"… 문서 N개로 차례로 올린다.
    원문은 나누지 말고 통째로 넘긴다. 큰 문서는 source_uid 교체가 안 된다(콘솔에서 옛 문서를 지우고 새로 올린다).
    나눠 올리면 첨부 이미지는 1번 조각 문서에만 붙는다.
    중간 조각이 실패하면 거기서 멈추고 몇 번 조각부터 이어 올릴지와 resume_token 을 알려 준다 —
    같은 원문으로 start_part 와 resume_token 을 주면 그 조각부터 올린다(원문이 바뀌면 거절된다).
    이미지 첨부는 upload_media_content의 file_ref와 upload_receipt를 함께 전달한다.
    receipt는 동일 봇·파일에만 유효하며 15분 안에 사용한다. 부분 실패 후 상태 조회 없이 재시도하지 않는다.
    scope: 공개 범위. "customer"(고객용, 고객 답변에 씀) | "internal"(직원용, 고객 답변에 쓰지 않음).
    새 문서에서 생략하면 고객용, source_uid 교체에서 생략하면 지금 범위를 그대로 둔다.
    내부 기준·단가·직원 안내처럼 고객에게 보이면 안 되는 문서는 반드시 "internal" 로 올린다.
    "internal" 은 올리기 전에 서버가 범위를 지원하는지 확인하고, 확인되지 않으면 아무것도 올리지 않고 오류를 낸다.
    올린 뒤 저장된 범위가 요청과 다르면(종류 규칙 등) 오류를 낸다 — 그때 문서는 이미 저장됐으니 list_knowledge_sources 로 확인한다."""
    arguments = {
        "bot_uid": bot_uid,
        "source_title": source_title,
        "markdown": markdown,
        "file_refs": file_refs,
        "source_uid": source_uid,
        "upload_receipt": upload_receipt,
        "scope": scope,
        "start_part": start_part,
        "resume_token": resume_token,
    }
    ctx = await _confirmed("ingest_markdown", confirmation_token, arguments)
    return await operations.ingest_markdown(
        ctx,
        bot_uid,
        source_title=source_title,
        markdown=markdown,
        file_refs=file_refs,
        source_uid=source_uid,
        upload_receipt=upload_receipt,
        scope=scope,
        start_part=start_part,
        resume_token=resume_token,
    )


@mcp.tool(title="지식 공개 범위 변경", annotations=_CHANGE)
async def set_source_scope(
    bot_uid: str,
    source_uid: str,
    scope: Literal["customer", "internal"],
    confirmation_token: str,
) -> dict:
    """지식 문서 하나의 공개 범위를 바꾼다. scope: "customer"(고객용) | "internal"(직원용 — 고객 답변에 쓰지 않음).
    source_uid 와 지금 범위(docMeta.scope)는 list_knowledge_sources 에서 본다. Owner·Manager 만.
    A/S 자료실이 관리하는 문서는 바꿀 수 없다(콘솔 A/S 자료실에서 바꾼다)."""
    ctx = await _confirmed(
        "set_source_scope",
        confirmation_token,
        {"bot_uid": bot_uid, "source_uid": source_uid, "scope": scope},
    )
    return await operations.set_source_scope(ctx, bot_uid, source_uid, scope)


# ── A/S 자료실(데이터레이크 문서 대장) ──
# A/S 를 쓰는 고객사는 자료실이 원본이다(자료실 → A/S 챗봇 · 기사 포털). 그 워크스페이스의 자료는
# ingest_markdown 이 아니라 아래 도구로 자료실에 쓴다. 설명: core/as_library.py


@mcp.tool(title="A/S 자료실 선택지", annotations=_READ)
async def as_library_options(workspace_uid: str) -> dict:
    """A/S 자료실 문서에 달 수 있는 값: 종류(kind) · 범위(scope, 볼 수 있는 것만) · 제품(id·모델) · 문제 종류 · 내용 상한.
    문서를 올리거나 고치기 전에 product_ids · problem_types 를 여기서 고른다(추측하지 않는다).
    workspace_uid 는 whoami 에서 얻는다. A/S 역할(관리자 · 접수 담당 · 고객 상담)이 있어야 한다."""
    return await as_library.options(_ctx(), workspace_uid)


@mcp.tool(title="A/S 자료실 목록", annotations=_READ)
async def as_library_list(
    workspace_uid: str,
    query: str | None = None,
    scope: Literal["customer", "internal", "hq"] | None = None,
    retired: bool = False,
    page: int = 1,
) -> dict:
    """A/S 자료실 문서 목록(콘솔 문서 대장과 같다, 한 쪽 50건). query 는 이름 · 설명 찾기, retired=True 면 사용 중지 문서.
    각 문서의 scope 는 실제로 쓰이는 범위(customer 고객 챗봇·기사 포털 / internal 직원만 / hq 본사 관리자만),
    latest.text_status 는 학습 상태(ready 면 답에 쓰인다). 「본사만」 문서는 관리자에게만 보인다.
    A/S 를 쓰는 워크스페이스(A/S 콘솔 고객사)의 자료는 봇 지식(ingest_markdown)이 아니라 A/S 자료실에 올린다 —
    자료실에 올려야 콘솔에 보이고, 학습이 끝나면 범위에 맞는 A/S 챗봇 · 기사 포털에 자동으로 쓰인다."""
    return await as_library.list_documents(_ctx(), workspace_uid, query=query, scope=scope, retired=retired, page=page)


@mcp.tool(title="A/S 자료실 문서 읽기", annotations=_READ)
async def as_library_get(workspace_uid: str, document_id: str) -> dict:
    """A/S 자료실 문서 하나: 정보와 가장 새 내용의 글(text). 파일로 올린 문서는 학습해 둔 글을 이어 준다(학습 전이면 빈 글).
    고치기 전에 반드시 읽고, 바꿀 부분만 고친 전체 글을 as_library_replace_text 로 보낸다.
    ⚠️ text_source="file"(파일 문서) 이거나 truncated=True(앞부분만 옴)면 그 글은 원본 전체가 아니다 — 글로 교체하지 말고
    사용자에게 콘솔에서 새 파일로 고치게 안내한다(replace_text 도 거절한다)."""
    return await as_library.get_document(_ctx(), workspace_uid, document_id)


@mcp.tool(title="A/S 자료실 문서 올리기", annotations=_ADD)
async def as_library_create(
    workspace_uid: str,
    title: str,
    scope: Literal["customer", "internal", "hq"],
    body: str,
    confirmation_token: str,
    kind: Literal["manual", "guide", "rule", "faq", "policy", "notice", "glossary", "etc"] | None = None,
    product_ids: list[str] | None = None,
    problem_types: list[str] | None = None,
    description: str | None = None,
    owner_name: str | None = None,
) -> dict:
    """글(Markdown) 문서를 A/S 자료실에 올린다. 학습이 끝나면 범위에 맞는 곳에 쓰인다:
    customer = 고객 A/S 챗봇 + 기사 포털, internal = 기사 포털 · 직원만, hq = 본사 관리자만.
    kind(생략하면 manual): manual 사용 설명서 · guide 수리 가이드 · rule 본사 규칙 · faq 자주 묻는 질문 · policy 보증·접수 안내 · notice 공지 · glossary 용어집 · etc.
    ⚠️ guide · rule 은 고객 챗봇에 쓰지 않아 customer 를 골라도 internal 로 저장된다 — 고객이 찾아야 할 문제 해결 글은 faq · manual 로.
    product_ids · problem_types 는 as_library_options 에서 고른다(비우면 모든 제품 · 문제 종류). 내용은 200,000자까지.
    이름 120자 · 설명 500자 · 담당 40자 · 문제 종류 20개(각 20자)까지만 저장되고, 워크스페이스에 없는 제품 id 는 버려진다.
    A/S 관리자 · 고객 상담 관리자만. 같은 이름이 있어도 새 문서가 생긴다 — 기존 문서를 바꾸려면 as_library_replace_text."""
    args = {
        "workspace_uid": workspace_uid, "title": title, "scope": scope, "body": body, "kind": kind,
        "product_ids": product_ids, "problem_types": problem_types, "description": description, "owner_name": owner_name,
    }
    # 생략한 선택 인자는 None 으로 받아 확인 인자와 같게 묶는다(prepare 에서 빼도 일치 — confirmation._argument_digest)
    ctx = await _confirmed("as_library_create", confirmation_token, args)
    return await as_library.create_document(
        ctx, workspace_uid, title=title, scope=scope, body=body, kind=kind or "manual", product_ids=product_ids,
        problem_types=problem_types, description=description or "", owner_name=owner_name or "",
    )


@mcp.tool(title="A/S 자료실 문서 정보 수정", annotations=_CHANGE)
async def as_library_update(
    workspace_uid: str,
    document_id: str,
    fields: dict,
    confirmation_token: str,
) -> dict:
    """A/S 자료실 문서의 정보만 고친다. fields 에 바꿀 칸만 담는다(나머지는 그대로):
    title · kind · scope("customer"|"internal"|"hq") · product_ids · problem_types · description · owner_name.
    범위를 바꾸면 고객 챗봇에 쓰이는지가 바로 바뀐다. guide · rule 은 customer 로 저장되지 않는다(internal) — kind 나 scope 를
    바꾸면 응답의 kind · scope 가 저장된 실제 값이다. 내용은 as_library_replace_text 로 바꾼다. A/S 관리자 · 고객 상담 관리자만."""
    ctx = await _confirmed(
        "as_library_update", confirmation_token,
        {"workspace_uid": workspace_uid, "document_id": document_id, "fields": fields},
    )
    return await as_library.update_document(ctx, workspace_uid, document_id, fields)


@mcp.tool(title="A/S 자료실 문서 내용 교체", annotations=_CHANGE)
async def as_library_replace_text(
    workspace_uid: str,
    document_id: str,
    body: str,
    confirmation_token: str,
) -> dict:
    """A/S 자료실 문서의 내용을 새 판으로 교체한다(전체 글을 보낸다 — 일부만 보내면 나머지가 사라진다).
    새 내용의 학습이 끝날 때까지는 이전 내용으로 답한다. 이전 판은 자료실에 남는다.
    먼저 as_library_get 으로 지금 글을 읽는다. 파일 문서 · 앞부분만 읽힌 긴 문서는 거절한다(원본이 사라지므로).
    200,000자까지. A/S 관리자 · 고객 상담 관리자만."""
    ctx = await _confirmed(
        "as_library_replace_text", confirmation_token,
        {"workspace_uid": workspace_uid, "document_id": document_id, "body": body},
    )
    return await as_library.replace_text(ctx, workspace_uid, document_id, body)


@mcp.tool(title="A/S 자료실 문서 사용 중지·재개", annotations=_CHANGE)
async def as_library_set_retired(
    workspace_uid: str,
    document_id: str,
    retired: bool,
    confirmation_token: str,
) -> dict:
    """retired=True 면 사용 중지(답의 근거에서 바로 빠진다, 문서와 판은 남는다), False 면 다시 사용.
    틀린 문서를 당장 빼야 할 때 쓴다 — 지우지 않아 되돌릴 수 있다. A/S 관리자 · 고객 상담 관리자만."""
    ctx = await _confirmed(
        "as_library_set_retired", confirmation_token,
        {"workspace_uid": workspace_uid, "document_id": document_id, "retired": retired},
    )
    return await as_library.set_retired(ctx, workspace_uid, document_id, retired)


@mcp.tool(title="A/S 자료실 문서 삭제", annotations=_CHANGE)
async def as_library_delete(
    workspace_uid: str,
    document_id: str,
    confirmation_token: str,
) -> dict:
    """A/S 자료실 문서를 지운다. ⚠️ **되돌릴 수 없다**(모든 판 · 파일 · 챗봇 사본이 지워진다).
    사용 중지(as_library_set_retired)한 문서만 지울 수 있다. 지우기 전에 문서 이름을 사용자에게 보여 주고 승인받는다.
    잘못 올린 문서를 치울 때만 쓰고, 잠시 빼는 거라면 사용 중지로 둔다. A/S 관리자 · 고객 상담 관리자만."""
    ctx = await _confirmed(
        "as_library_delete", confirmation_token, {"workspace_uid": workspace_uid, "document_id": document_id},
    )
    return await as_library.delete_document(ctx, workspace_uid, document_id)


@mcp.tool(title="지식 버전 이력", annotations=_READ)
async def list_knowledge_versions(
    bot_uid: str,
    source_uid: str,
) -> list[dict]:
    """봇 지식 문서의 버전 이력 목록. source_uid 는 list_knowledge_sources 에서 얻는다.
    각 버전의 청크 수·활성 여부·생성 시각을 반환한다."""
    return await operations.list_knowledge_versions(_ctx(), bot_uid, source_uid)


@mcp.tool(title="지식 버전 롤백", annotations=_CHANGE)
async def rollback_knowledge_version(
    bot_uid: str,
    source_uid: str,
    version: int,
    confirmation_token: str,
) -> dict:
    """지식 문서를 이전 버전으로 롤백한다. 현재 활성 청크가 비활성화되고 대상 버전이 활성화된다.
    ⚠️ 사용자 승인 후 실행 — 재벡터화가 발생하며 되돌리려면 다시 롤백해야 한다."""
    ctx = await _confirmed(
        "rollback_knowledge_version",
        confirmation_token,
        {"bot_uid": bot_uid, "source_uid": source_uid, "version": version},
    )
    return await operations.rollback_knowledge_version(ctx, bot_uid, source_uid, version)


@mcp.tool(title="이미지 업로드", annotations=_EXECUTE)
async def upload_media_content(
    bot_uid: str,
    file_name: str,
    content_type: str,
    content_base64: str,
    confirmation_token: str,
) -> dict:
    """제공된 이미지 바이트를 업로드한다. PNG/JPEG/WebP/GIF, 최대 5MiB의 표준 base64.
    로컬 파일 경로를 읽지 않는다. 반환 file_ref와 upload_receipt를 ingest_markdown에 함께 전달해 연결한다.
    실패하면 부분 업로드가 남을 수 있으므로 자동 재시도하지 않는다."""
    arguments = {
        "bot_uid": bot_uid,
        "file_name": file_name,
        "content_type": content_type,
        "content_base64": content_base64,
    }
    ctx = await _confirmed("upload_media_content", confirmation_token, arguments)
    return await upload_image_bytes(ctx, bot_uid, file_name, content_type, content_base64)


@mcp.tool(title="최근 대화 목록", annotations=_READ)
async def recent_chats(bot_uid: str, limit: int = 20) -> list[dict]:
    """봇의 최근 대화 세션 목록(상태·주제·메시지수, 최근 활동순). 진단 시작점. 해당 봇의 워크스페이스 권한이 필요하다."""
    return await operations.recent_chats(_ctx(), bot_uid, limit)


@mcp.tool(title="대화 전사 조회", annotations=_READ)
async def chat_transcript(bot_uid: str, chat_id: str, limit: int = 200) -> list[dict]:
    """한 대화(chat_id=recent_chats 의 id)의 메시지 전사(시간순). 실제 사용자↔봇 대화 확인. 해당 봇의 워크스페이스 권한이 필요하다."""
    return await operations.chat_transcript(_ctx(), bot_uid, chat_id, limit)


@mcp.tool(title="봇 진단 통계", annotations=_READ)
async def bot_stats(bot_uid: str, since: str | None = None, until: str | None = None) -> dict:
    """봇 진단 통계: 응답주체 분포·챗봇 응답비중·핸드오프·피드백(👍👎)·대화상태,
    그리고 **채널별·월별 상담 인입(inflow_by_channel)** — 네이버 톡톡(NAVER_TALKTALK)·카카오(KAKAO)·
    사이트 채팅창(WIDGET, 어느 사이트인지는 widget_sites)별로 월마다 상담 수(chats)와 질문 수(questions).
    "네이버/카페24 몰 월별 상담 건수", "채널별 문의량 추이"는 이 값으로 답한다. 쇼핑몰(카페24 등)에
    붙인 채팅창은 WIDGET 이고 widget_sites 의 도메인으로 어느 몰인지 확인한다. questions 는 헬프데스크
    '질문 통계' 총 질문수와 같은 기준(퀵버튼 클릭 포함). 정의는 inflow_by_channel.basis 를 그대로 전한다.
    기간: since 이상 · until 미만. 날짜만 주면 한국 자정(예 since='2026-07', until='2026-08' = 7월). 월은 한국 시간.
    해당 봇의 워크스페이스 권한이 필요하다."""
    return await operations.bot_stats(_ctx(), bot_uid, since, until)


@mcp.tool(title="미해결 질문 목록", annotations=_READ)
async def unresolved_questions(
    bot_uid: str, limit: int = 50, since: str | None = None
) -> list[dict]:
    """봇이 답하지 못한 사용자 질문 목록(개별 행). 지식/스킬 보강 후보.
    since=ISO8601(예 '2026-08-05')로 '어제 이후' 등 기간 제한."""
    return await operations.unresolved_questions(_ctx(), bot_uid, limit, since)


@mcp.tool(title="미해결 질문 요약", annotations=_READ)
async def unresolved_summary(
    bot_uid: str, limit: int = 20, since: str | None = None
) -> list[dict]:
    """미해결 질문을 문구 정규화 후 **빈도순으로 묶은 요약**(예: '평면도 어디?' 8회 1위).
    무엇을 먼저 지식으로 메울지 우선순위를 도구가 제시. since=ISO8601로 '어제 대화 기준' 등
    기간 제한. [{question, count, last_asked}]."""
    return await operations.unresolved_summary(_ctx(), bot_uid, limit, since)


@mcp.tool(title="현황 브리핑", annotations=_READ)
async def status_briefing(bot_uid: str | None = None, since: str | None = None) -> dict:
    """세션 시작 현황 브리핑 — 접근 가능한 봇(또는 bot_uid 지정 봇)의 현황을 1회 요약:
    대화량·응답률, 건강 라벨(미해결율·피드백), 개선 제안(집계값만 — 고객 질문 원문은 담지 않는다.
    필요하면 unresolved_summary 를 따로 호출). bot_uid 생략 시 내 봇 전체(상한 있음).
    since=ISO8601로 기간 제한. **MCP 연결 직후 1회 자동 호출 권장.**"""
    return await operations.status_briefing(_ctx(), bot_uid=bot_uid, since=since)


@mcp.tool(title="퀵버튼 목록", annotations=_READ)
async def list_quick_buttons(bot_uid: str) -> dict:
    """봇의 퀵버튼 목록(userButtons 트리 + systemButtons)."""
    return await operations.list_quick_buttons(_ctx(), bot_uid)


@mcp.tool(title="퀵버튼 생성", annotations=_ADD)
async def create_quick_button(
    bot_uid: str,
    title: str,
    confirmation_token: str,
    actions: list[dict] | None = None,
    order_no: int | None = None,
) -> dict:
    """퀵버튼 생성. ⚠️ 생성안(제목·액션) 승인 후 실행."""
    arguments = {
        "bot_uid": bot_uid,
        "title": title,
        "actions": actions,
        "order_no": order_no,
    }
    ctx = await _confirmed("create_quick_button", confirmation_token, arguments)
    resolved_order_no = 0 if order_no is None else order_no
    return await operations.create_quick_button(
        ctx, bot_uid, title=title, actions=actions, order_no=resolved_order_no
    )


@mcp.tool(title="퀵버튼 수정", annotations=_CHANGE)
async def update_quick_button(
    bot_uid: str,
    button_id: str,
    confirmation_token: str,
    title: str | None = None,
    order_no: int | None = None,
    is_active: bool | None = None,
    actions: list[dict] | None = None,
) -> dict:
    """퀵버튼 수정. actions는 전체 액션 목록을 교체하며 []는 액션을 비운다.
    먼저 list_quick_buttons로 기존 액션 구조를 확인한다. ⚠️ 변경안 승인 후 실행."""
    arguments = {
        "bot_uid": bot_uid,
        "button_id": button_id,
        "title": title,
        "order_no": order_no,
        "is_active": is_active,
        "actions": actions,
    }
    ctx = await _confirmed("update_quick_button", confirmation_token, arguments)
    return await operations.update_quick_button(
        ctx,
        bot_uid,
        button_id,
        title=title,
        order_no=order_no,
        is_active=is_active,
        actions=actions,
    )


@mcp.tool(title="퀵버튼 토글", annotations=_CHANGE)
async def toggle_quick_button(
    bot_uid: str, button_id: str, confirmation_token: str
) -> dict:
    """퀵버튼 활성/비활성 토글. ⚠️ 승인 후 실행."""
    ctx = await _confirmed(
        "toggle_quick_button",
        confirmation_token,
        {"bot_uid": bot_uid, "button_id": button_id},
    )
    return await operations.toggle_quick_button(ctx, bot_uid, button_id)


@mcp.tool(title="퀵버튼 삭제", annotations=_CHANGE)
async def delete_quick_button(
    bot_uid: str, button_id: str, confirmation_token: str
) -> dict:
    """퀵버튼 삭제. ⚠️ 승인 후 실행."""
    ctx = await _confirmed(
        "delete_quick_button",
        confirmation_token,
        {"bot_uid": bot_uid, "button_id": button_id},
    )
    return await operations.delete_quick_button(ctx, bot_uid, button_id)


@mcp.tool(title="봇 생성", annotations=_ADD)
async def create_bot(
    workspace_uid: str, name: str, confirmation_token: str, prompt: str | None = None
) -> dict:
    """내가 멤버(Owner/Manager)인 워크스페이스에 빈 챗봇 생성 → bot_uid 반환.
    이후 ingest_markdown/create_skill/퀵버튼으로 세팅. ⚠️ 생성안(워크스페이스+이름) 승인 후 실행."""
    arguments = {"workspace_uid": workspace_uid, "name": name, "prompt": prompt}
    ctx = await _confirmed("create_bot", confirmation_token, arguments)
    return await operations.create_bot(ctx, workspace_uid, name, prompt=prompt)


@mcp.tool(title="봇 설정 조회", annotations=_READ)
async def get_bot_settings(bot_uid: str) -> dict:
    """봇의 텍스트 설정 조회: 시스템 프롬프트·fallback 문구·환영/마감 문구."""
    return await operations.get_bot_settings(_ctx(), bot_uid)


@mcp.tool(title="봇 설정 수정", annotations=_CHANGE)
async def update_bot_settings(
    bot_uid: str,
    confirmation_token: str,
    system_prompt: str | None = None,
    fallback_message: str | None = None,
    welcome_message: str | None = None,
    closing_message: str | None = None,
) -> dict:
    """봇 텍스트 설정 변경(전달한 항목만). ⚠️ get_bot_settings 로 현재값(before)을 보여주고 before→after 승인 후 실행."""
    arguments = {
        "bot_uid": bot_uid,
        "system_prompt": system_prompt,
        "fallback_message": fallback_message,
        "welcome_message": welcome_message,
        "closing_message": closing_message,
    }
    ctx = await _confirmed("update_bot_settings", confirmation_token, arguments)
    return await operations.update_bot_settings(
        ctx,
        bot_uid,
        system_prompt=system_prompt,
        fallback_message=fallback_message,
        welcome_message=welcome_message,
        closing_message=closing_message,
    )


# ── 고객(가입/구독) 조회 — operator 전용 ────────────────────────────────────
# core.customers 는 operator 전용(마스터 DB·PII)이라 배포 클라 빌드에서 제외된다.
# 현재 배포본의 파일만 확인한다. find_spec 은 같은 Python 환경의 다른 editable
# 설치를 발견할 수 있어 고객 배포본에도 운영자 도구를 잘못 등록한다.
if (Path(__file__).resolve().parents[1] / "core" / "customers.py").is_file():

    @mcp.tool(title="고객 목록", annotations=_READ)
    async def customers_list(
        status: str | None = None,
        since: str | None = None,
        limit: int = 100,
    ) -> list[dict]:
        """가입/구독 고객 목록(이메일·이름·가입일·상태·워크스페이스·대표봇·직전결제일·트라이얼 만료일 등).
        status=paid|trial|free 필터, since=가입일 ISO8601(예 '2026-07-01') 필터, 최신 가입순.
        예) '지난달 가입자 중 트라이얼' → status='trial', since=지난달1일.
        ※operator 전용(로컬 DB·계정 PII 포함, 접근 감사됨)."""
        return await operations.customers_list(
            _ctx(), status=status, since=since, limit=limit
        )

    @mcp.tool(title="가입 전환 퍼널", annotations=_READ)
    async def customers_funnel(since: str | None = None) -> dict:
        """가입 → 트라이얼 → 유료 전환 퍼널 집계(PII 없음). since=가입일 ISO8601 필터. ※operator 전용."""
        return await operations.customers_funnel(_ctx(), since=since)


# 지식 소스 삭제는 operator 전용이다. `core/knowledge.py` 가 배포 클라에서 빠지므로
# 도구가 등록되지 않는다. 고객에게 준 클라이언트가 지식을 대량 삭제할 수 있으면 안 된다.
# customers_* 와 같이 **이 배포본의 파일**로 판정한다 — find_spec 은 같은 환경의 다른
# editable 설치(개발 머신의 이 레포)를 찾아 고객 배포본에도 도구를 등록했다.
if (Path(__file__).resolve().parents[1] / "core" / "knowledge.py").is_file():

    @mcp.tool(title="지식 소스 삭제", annotations=_CHANGE)
    async def delete_knowledge_sources(
        bot_uid: str,
        source_uids: list[str],
        confirmation_token: str,
        dry_run: bool = True,
        max_delete: int = 20,
    ) -> dict:
        """지식 소스(문서)와 그에 매달린 항목을 삭제. ⚠️ **되돌릴 수 없다.**

        ⚠️ **dry_run=True 가 기본이다.** 먼저 그대로 호출해 `targets`(지울 소스의 uid·제목)를
        받아 **사용자에게 보여주고 승인받은 뒤** dry_run=False 로 다시 호출하라. 지식의 다른
        쓰기는 버전·롤백으로 되돌릴 수 있지만 삭제는 못 되돌린다.

        source_uid 는 list_knowledge_sources 에서 얻는다. 이 봇의 소스가 아니면 404 로 막고,
        한 번에 max_delete(기본 20)건까지만 지운다 — 더 지울 거면 그 값을 올려 의도를 밝혀라.

        ※operator 전용. FE 프록시에 삭제 라우트가 없어 사용자 토큰 경로로는 안 된다."""
        ctx = await _confirmed(
            "delete_knowledge_sources",
            confirmation_token,
            {
                "bot_uid": bot_uid,
                "source_uids": source_uids,
                "dry_run": dry_run,
                "max_delete": max_delete,
            },
        )
        return await operations.delete_knowledge_sources(
            ctx, bot_uid, source_uids, dry_run=dry_run, max_delete=max_delete
        )


# ── 채널톡 → 도슨티 지식 이관 ──
# 키는 인자로만 받고 저장하지 않는다. 이 MCP 는 로컬(stdio)에서 돌기 때문에 고객이
# 자기 기기에서 실행하면 Documents 키가 우리 서버로 가지 않는다 — 이관 설득의 핵심이다.


@mcp.tool(title="채널톡 미리보기", annotations=_READ_EXTERNAL)
async def channeltalk_preview(
    channeltalk_access_key: str,
    channeltalk_access_secret: str,
    language: str | None = None,
    faq_file: str | None = None,
    include_drafts: bool = False,
) -> dict:
    """채널톡(ALF)에서 우리 쪽으로 **무엇을 가져올 수 있는지** 읽기 전용 진단. 아무것도 쓰지 않는다.

    키는 고객이 채널톡 `스페이스 설정 > 연동 > API 인증 키 관리` 에서 발급한다(공식 문서 문구).
    secret 은 발급 직후 한 번만 보이므로 그때 받아적어야 한다(공식 문서 명시). 필요한 역할은
    공식 문서에 적혀 있지 않으니 **워크스페이스 권한 설정을 따른다** — 스페이스 설정이 안 보이면
    권한 문제이거나 스페이스가 아직 없는 것이다. 키는 **스페이스 단위**라 스페이스가 여러 개면
    각각 발급해 따로 호출한다.

    faq_file: 고객이 데스크 `[팀]>[도큐먼트]>스페이스>[FAQ]` 에서 내린 JSONL/XLSX 경로(선택).
    FAQ 는 채널톡 API 에 리소스가 없어 파일만이 경로다.

    include_drafts: 편집 중 초안(draft)까지 가져온다. 기본은 끔 - 초안은 목록 API 로 안 나와서
    **아티클당 요청이 한 번 더** 들고(아티클 1,000건이면 2분쯤 추가), 아직 내보내지 않은 글이다.
    적재 시 소스 제목에 `(초안)` 이 붙어 발행분과 구분되고, **직원용**으로만 들어간다.

    공개 범위: import 의 기본은 **발행분(published)만 고객용**이다. 비공개(unpublished)·상태 미확인
    아티클과 발행 상태가 아닌 FAQ 행은 기본으로 빠지고, include_private=True 일 때 **직원용**(고객 답변에
    안 씀)으로만 들어간다. 결과의 articles.by_scope·faq.private_rows·scope_notice 로 몇 건인지 알 수 있으니
    **사용자에게 먼저 알려라.**

    결과의 not_migratable(규칙·태스크·지식 폴더구조·업로드 원본파일 등)을 **반드시 사용자에게
    먼저 알려라.** 이관 후에 알리면 실망이 훨씬 비싸다."""
    return await operations.channeltalk_preview(
        _ctx(),
        access_key=channeltalk_access_key,
        access_secret=channeltalk_access_secret,
        language=language,
        faq_file=faq_file,
        include_drafts=include_drafts,
    )


@mcp.tool(title="채널톡 이관", annotations=_EXECUTE)
async def channeltalk_import(
    bot_uid: str,
    channeltalk_access_key: str,
    channeltalk_access_secret: str,
    confirmation_token: str,
    language: str | None = None,
    faq_file: str | None = None,
    include_drafts: bool = False,
    dry_run: bool = True,
    source_prefix: str = "[채널톡] ",
    limit: int | None = None,
    include_private: bool = False,
) -> dict:
    """채널톡 아티클(+FAQ 파일)을 이 봇의 지식으로 적재.

    공개 범위: 기본은 **발행분(published) 아티클·FAQ 행만 고객용**으로 올린다. 비공개·상태 미확인은
    건너뛰고(결과의 private_skipped·skipped 에 수가 나온다), include_private=True 면 **직원용**(고객 답변에
    안 씀)으로 제목에 `(직원용)` 을 붙여 올린다. 초안(include_drafts=True)은 늘 직원용이다. 서버가 직원용을
    지원하지 않으면 아무것도 올리지 않고, 저장된 범위가 직원용이 아니면 거기서 멈춘다. 같은 제목의 기존
    소스가 다른 범위면 덮어쓰지 않고 건너뛴다.

    ⚠️ **dry_run=True 가 기본이다.** 먼저 그대로 호출해 계획(planned/skipped/not_migratable)을
    받아 사용자에게 보여주고 **승인받은 뒤** dry_run=False 로 다시 호출하라. 이 MCP 에
    지식 소스 삭제는 operator 전용이라(`delete_knowledge_sources`) 고객 클라이언트로는
    치울 수 없다(되돌리기는 rollback_knowledge_version 뿐).

    같은 제목의 소스가 있으면 새 소스를 만들지 않고 **그 소스의 새 버전**으로 올린다 →
    재실행이 안전하다. limit 으로 일부만 먼저 넣어 품질을 확인할 수 있다.

    confirmation_token 은 prepare_mutation 으로 받는다. 인자에는 channeltalk_access_key 를
    **포함한다**(secret 은 넣지 않는다). 키가 빠지면 승인 뒤 다른 채널톡 스페이스의 키로 바꿔
    엉뚱한 지식을 적재할 수 있다. 확인 저장소는 인자의 SHA-256 다이제스트만 남긴다."""
    ctx = await _confirmed(
        "channeltalk_import",
        confirmation_token,
        {
            "bot_uid": bot_uid,
            "channeltalk_access_key": channeltalk_access_key,
            "language": language,
            "faq_file": faq_file,
            "include_drafts": include_drafts,
            "dry_run": dry_run,
            "source_prefix": source_prefix,
            "limit": limit,
            "include_private": include_private,
        },
    )
    return await operations.channeltalk_import(
        ctx,
        bot_uid,
        access_key=channeltalk_access_key,
        access_secret=channeltalk_access_secret,
        language=language,
        faq_file=faq_file,
        include_drafts=include_drafts,
        dry_run=dry_run,
        source_prefix=source_prefix,
        limit=limit,
        include_private=include_private,
    )


def main() -> None:
    transport = os.getenv("DCTY_MCP_TRANSPORT", "stdio")
    if transport != "stdio":
        raise RuntimeError(
            "DCTY_MCP_TRANSPORT must be 'stdio'; unauthenticated network "
            "MCP transports are not supported."
        )
    mcp.run(transport="stdio")


if __name__ == "__main__":
    main()
