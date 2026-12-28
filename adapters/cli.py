"""Typer CLI (`dcty-admin`). Reads/verify + gated writes (dry-run unless --apply).
Auth: --token / DCTY_USER_TOKEN → fe backend; else operator env (local only)."""

from __future__ import annotations

import asyncio
import json as jsonlib
import os
from enum import Enum
from pathlib import Path
from typing import Optional

import httpx
import typer

from core import operations, token_store
from core.audit import file_sink, quiet_http_client_logs
from core.context import build_context, operator_env_present
from core.errors import AdminError
from core.md_split import split_markdown
from core.skill_workflow import validate_workflow

app = typer.Typer(add_completion=False, help="Docenty bot admin CLI")


def _ctx(token: str | None, backend: str | None):
    # If caller explicitly supplied --backend, honour it.
    # Otherwise: fe when a user token is available OR when no operator env is set;
    # be only when operator env vars are present and no token is provided.
    if backend:
        be = backend
    elif token or token_store.has_cached_token():
        be = "fe"
    elif operator_env_present():
        be = "be"
    else:
        be = "fe"
    return build_context(
        # Only --token is fixed for this invocation. Let FeClient obtain env/cache
        # credentials so an expired login can still be refreshed automatically.
        user_token=token,
        backend=be,
        # 대상: DCTY_AUDIT_LOG → ~/.docenty-bot-admin/audit.log (소유자 전용 0600).
        audit_sink=file_sink(),
    )


def _run(coro):
    try:
        return asyncio.run(coro)
    except AdminError as e:
        typer.secho(f"error: {e}", fg=typer.colors.RED, err=True)
        raise typer.Exit(1)
    except httpx.HTTPStatusError as e:
        typer.secho(f"backend error: {e}", fg=typer.colors.RED, err=True)
        raise typer.Exit(1)


def _emit(data, as_json: bool):
    if as_json:
        typer.echo(jsonlib.dumps(data, ensure_ascii=False, indent=2, default=str))
    else:
        if isinstance(data, list):
            if not data:
                # Empty list on a table command is otherwise silent — a blank screen
                # is indistinguishable from a crash for a non-developer operator.
                typer.secho("(결과 없음 / no results)", fg=typer.colors.YELLOW)
                return
            for row in data:
                typer.echo(" | ".join(f"{k}={v}" for k, v in row.items()) if isinstance(row, dict) else str(row))
        elif isinstance(data, dict):
            for k, v in data.items():
                typer.echo(f"{k}: {v}")
        else:
            typer.echo(str(data))


TokenOpt = typer.Option(None, "--token", help="user docenty.ai token (fe backend)")
BackendOpt = typer.Option(None, "--backend", help="be|fe")
JsonOpt = typer.Option(False, "--json", help="machine-readable output")


@app.command()
def whoami(token: Optional[str] = TokenOpt, backend: Optional[str] = BackendOpt, json: bool = JsonOpt):
    _emit(_run(operations.whoami(_ctx(token, backend))), json)


@app.command()
def bots(token: Optional[str] = TokenOpt, backend: Optional[str] = BackendOpt, json: bool = JsonOpt):
    _emit(_run(operations.list_my_bots(_ctx(token, backend))), json)


@app.command()
def skills(bot_uid: str, token: Optional[str] = TokenOpt, backend: Optional[str] = BackendOpt, json: bool = JsonOpt):
    _emit(_run(operations.list_skills(_ctx(token, backend), bot_uid)), json)


@app.command()
def skill(
    bot_uid: str,
    skill_uid: str,
    token: Optional[str] = TokenOpt,
    backend: Optional[str] = BackendOpt,
    json: bool = JsonOpt,
):
    _emit(_run(operations.get_skill(_ctx(token, backend), bot_uid, skill_uid)), json)


@app.command()
def answer(
    bot_uid: str,
    question: str,
    token: Optional[str] = TokenOpt,
    backend: Optional[str] = BackendOpt,
    json: bool = JsonOpt,
):
    _emit(_run(operations.test_answer(_ctx(token, backend), bot_uid, question)), json)


knowledge_app = typer.Typer(help="knowledge read/patch")
app.add_typer(knowledge_app, name="knowledge")


@knowledge_app.command("sources")
def k_sources(bot_uid: str, token: Optional[str] = TokenOpt, backend: Optional[str] = BackendOpt, json: bool = JsonOpt):
    _emit(_run(operations.list_knowledge_sources(_ctx(token, backend), bot_uid)), json)


@knowledge_app.command("search")
def k_search(
    bot_uid: str,
    query: str,
    limit: int = 10,
    token: Optional[str] = TokenOpt,
    backend: Optional[str] = BackendOpt,
    json: bool = JsonOpt,
):
    _emit(_run(operations.search_knowledge(_ctx(token, backend), bot_uid, query, limit)), json)


@knowledge_app.command("get")
def k_get(
    bot_uid: str,
    item_uid: str,
    token: Optional[str] = TokenOpt,
    backend: Optional[str] = BackendOpt,
    json: bool = JsonOpt,
):
    _emit(_run(operations.get_knowledge_item(_ctx(token, backend), bot_uid, item_uid)), json)


def _gate(apply: bool, preview: dict):
    if not apply:
        typer.secho("dry-run (no change). re-run with --apply to commit:", fg=typer.colors.YELLOW)
        _emit(preview, False)
        raise typer.Exit(0)


@app.command("skill-set")
def skill_set(
    bot_uid: str,
    skill_uid: str,
    instructions: str = typer.Option(..., "--instructions"),
    apply: bool = typer.Option(False, "--apply"),
    token: Optional[str] = TokenOpt,
    backend: Optional[str] = BackendOpt,
    json: bool = JsonOpt,
):
    _gate(apply, {"bot_uid": bot_uid, "skill_uid": skill_uid, "new_instructions": instructions})
    _emit(_run(operations.update_skill_instructions(_ctx(token, backend), bot_uid, skill_uid, instructions)), json)


@app.command("skill-update")
def skill_update(
    bot_uid: str,
    skill_uid: str,
    name: Optional[str] = None,
    trigger: Optional[str] = None,
    instructions: Optional[str] = None,
    priority: Optional[int] = None,
    active: Optional[bool] = None,
    apply: bool = typer.Option(False, "--apply"),
    token: Optional[str] = TokenOpt,
    backend: Optional[str] = BackendOpt,
    json: bool = JsonOpt,
):
    fields = {
        "name": name,
        "trigger_condition": trigger,
        "instructions": instructions,
        "priority": priority,
        "active": active,
    }
    _gate(
        apply,
        {"bot_uid": bot_uid, "skill_uid": skill_uid, "changed": {k: v for k, v in fields.items() if v is not None}},
    )
    _emit(_run(operations.update_skill(_ctx(token, backend), bot_uid, skill_uid, **fields)), json)


@app.command("skill-create")
def skill_create(
    bot_uid: str,
    name: str = typer.Option(...),
    trigger: str = typer.Option(...),
    instructions: str = typer.Option(...),
    description: str = "",
    priority: int = 0,
    apply: bool = typer.Option(False, "--apply"),
    token: Optional[str] = TokenOpt,
    backend: Optional[str] = BackendOpt,
    json: bool = JsonOpt,
):
    _gate(apply, {"bot_uid": bot_uid, "name": name, "trigger": trigger})
    _emit(
        _run(
            operations.create_skill(
                _ctx(token, backend),
                bot_uid,
                name=name,
                trigger_condition=trigger,
                instructions=instructions,
                description=description,
                priority=priority,
            )
        ),
        json,
    )


@app.command("skill-workflow")
def skill_workflow(
    bot_uid: str,
    skill_uid: str,
    file: str = typer.Option(..., "--file", help='워크플로우 JSON 파일: {"steps": [...], "tools": [...]}'),
    apply: bool = typer.Option(False, "--apply"),
    token: Optional[str] = TokenOpt,
    backend: Optional[str] = BackendOpt,
    json: bool = JsonOpt,
):
    """스킬 워크플로우(steps+tools)를 파일 내용으로 **통째로 교체**. --apply 없으면 dry-run.

    dry-run 도 검증까지는 실제로 돌린다 — '괜찮다'고 해놓고 --apply 에서 터지면 게이트가 아니다.
    """
    try:
        data = jsonlib.loads(Path(file).read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:  # ValueError: JSONDecodeError · UnicodeDecodeError
        typer.secho(f"워크플로우 파일을 읽지 못했습니다: {e}", fg=typer.colors.RED, err=True)
        raise typer.Exit(1)
    if not isinstance(data, dict) or "steps" not in data or "tools" not in data:
        typer.secho(
            '워크플로우 JSON 에 "steps" 와 "tools" 키가 모두 필요합니다 '
            "— 원자적 교체라 빠뜨린 쪽은 빈 값으로 지워집니다.",
            fg=typer.colors.RED,
            err=True,
        )
        raise typer.Exit(1)
    steps, tools = data["steps"], data["tools"]
    try:
        validate_workflow(steps, tools)
    except ValueError as e:
        typer.secho(f"워크플로우 검증 실패: {e}", fg=typer.colors.RED, err=True)
        raise typer.Exit(1)

    _gate(
        apply,
        {
            "bot_uid": bot_uid,
            "skill_uid": skill_uid,
            "file": file,
            "validated": "ok",
            "tools": ", ".join(t.get("api_name") or t.get("type", "?") for t in tools) or "(없음)",
            "steps": " → ".join(f"{s['id']}({s['action']})" for s in steps) or "(없음)",
            "note": "--apply 시 이 스킬의 기존 steps/tools 가 위 내용으로 완전히 대체됩니다.",
        },
    )
    _emit(_run(operations.set_skill_workflow(_ctx(token, backend), bot_uid, skill_uid, steps, tools)), json)


@app.command("bot-create")
def bot_create(
    workspace_uid: str,
    name: str,
    prompt: Optional[str] = typer.Option(None, "--prompt"),
    apply: bool = typer.Option(False, "--apply"),
    token: Optional[str] = TokenOpt,
    backend: Optional[str] = BackendOpt,
    json: bool = JsonOpt,
):
    _gate(apply, {"workspace_uid": workspace_uid, "name": name, "prompt": prompt})
    _emit(_run(operations.create_bot(_ctx(token, backend), workspace_uid, name, prompt=prompt)), json)


@app.command("skill-toggle")
def skill_toggle(
    bot_uid: str,
    skill_uid: str,
    apply: bool = typer.Option(False, "--apply"),
    token: Optional[str] = TokenOpt,
    backend: Optional[str] = BackendOpt,
    json: bool = JsonOpt,
):
    _gate(apply, {"bot_uid": bot_uid, "skill_uid": skill_uid, "action": "toggle"})
    _emit(_run(operations.toggle_skill(_ctx(token, backend), bot_uid, skill_uid)), json)


@knowledge_app.command("patch")
def k_patch(
    bot_uid: str,
    item_uid: str,
    content_file: str = typer.Option(..., "--content-file"),
    title: Optional[str] = None,
    apply: bool = typer.Option(False, "--apply"),
    token: Optional[str] = TokenOpt,
    backend: Optional[str] = BackendOpt,
    json: bool = JsonOpt,
):
    content = Path(content_file).read_text(encoding="utf-8")
    _gate(apply, {"bot_uid": bot_uid, "item_uid": item_uid, "chars": len(content)})
    _emit(_run(operations.patch_knowledge_item(_ctx(token, backend), bot_uid, item_uid, content, title)), json)


class SourceScope(str, Enum):
    customer = "customer"
    internal = "internal"


@knowledge_app.command("ingest-md")
def k_ingest_md(
    bot_uid: str,
    title: str = typer.Option(..., "--title", help="소스 제목(지식 목록에 표시)"),
    file: str = typer.Option(..., "--file", help="인제스트할 Markdown 파일 경로"),
    source_uid: Optional[str] = typer.Option(None, "--source-uid", help="기존 소스 uid(재인제스트 시 동일값 → 교체)"),
    start_part: Optional[int] = typer.Option(None, "--start-part", help="나눠 올리다 멈춘 경우 이어 올릴 조각 번호"),
    resume_token: Optional[str] = typer.Option(None, "--resume-token", help="멈췄을 때 안내된 resume_token"),
    scope: Optional[SourceScope] = typer.Option(
        None, "--scope",
        help="공개 범위: customer(고객용, 고객 답변에 씀) | internal(직원용, 고객 답변에 안 씀). "
             "생략 시 신규=customer, --source-uid 교체=기존 범위 유지. "
             "operator(be) 모드는 --scope 업로드를 거절하므로 user-token(fe) 모드에서 쓴다",
    ),
    apply: bool = typer.Option(False, "--apply"),
    token: Optional[str] = TokenOpt,
    backend: Optional[str] = BackendOpt,
    json: bool = JsonOpt,
):
    """Markdown 파일을 봇 지식으로 인제스트(신규 또는 교체). --apply 없으면 dry-run."""
    md_path = Path(file)
    markdown = md_path.read_text(encoding="utf-8")
    # Preview that actually tells a non-developer manager WHAT will change:
    #  - create vs replace (source_uid present → replaces that source's content)
    #  - a content preview so they can eyeball the text before committing
    #  - a plain-language note that committing re-indexes RAG (answers change after)
    preview_len = 280
    n_parts = len(split_markdown(markdown))
    content_preview = markdown.strip().replace("\n", " ")
    if len(content_preview) > preview_len:
        content_preview = content_preview[:preview_len] + " …"
    _gate(
        apply,
        {
            "bot_uid": bot_uid,
            "title": title,
            "file": str(md_path),
            "mode": (
                "교체(replace 기존 소스)" if source_uid
                else f"신규 소스 {n_parts}개로 나눠 생성(300KB 초과)" if n_parts > 1
                else "신규 소스 생성(create)"
            ),
            "target_source_uid": source_uid or "(신규)",
            "scope": scope.value if scope else ("기존 범위 유지" if source_uid else "customer"),
            "chars": len(markdown),
            "content_preview": content_preview,
            "note": "--apply 시 이 소스가 봇 지식에 반영되고 RAG 재색인됩니다(이후 답변이 바뀔 수 있음).",
        },
    )
    _emit(
        _run(
            operations.ingest_markdown(
                _ctx(token, backend), bot_uid,
                source_title=title, markdown=markdown, source_uid=source_uid,
                scope=scope.value if scope else None,
                start_part=start_part, resume_token=resume_token,
            )
        ),
        json,
    )


@knowledge_app.command("set-scope")
def k_set_scope(
    bot_uid: str,
    source_uid: str,
    scope: SourceScope = typer.Argument(..., help="customer(고객용) | internal(직원용)"),
    apply: bool = typer.Option(False, "--apply"),
    token: Optional[str] = TokenOpt,
    backend: Optional[str] = BackendOpt,
    json: bool = JsonOpt,
):
    """지식 문서 하나의 공개 범위를 바꾼다(Owner·Manager, user-token(fe) 모드 전용). --apply 없으면 dry-run."""
    _gate(apply, {"bot_uid": bot_uid, "source_uid": source_uid, "scope": scope.value})
    _emit(_run(operations.set_source_scope(_ctx(token, backend), bot_uid, source_uid, scope.value)), json)


@knowledge_app.command("upload-media")
def k_upload_media(
    bot_uid: str,
    file: list[str] = typer.Option(..., "--file", help="업로드할 파일명(여러 번 사용 가능)"),
    apply: bool = typer.Option(False, "--apply"),
    token: Optional[str] = TokenOpt,
    backend: Optional[str] = BackendOpt,
    json: bool = JsonOpt,
):
    """봇 GCS 버킷에 파일 업로드용 서명된 PUT URL 발급. --apply 없으면 dry-run."""
    _gate(apply, {"bot_uid": bot_uid, "files": file})
    _emit(_run(operations.upload_media(_ctx(token, backend), bot_uid, file_names=list(file))), json)


history_app = typer.Typer(help="이력/통계(진단) — operator 전용")
app.add_typer(history_app, name="history")


@history_app.command("chats")
def h_chats(
    bot_uid: str,
    limit: int = 20,
    token: Optional[str] = TokenOpt,
    backend: Optional[str] = BackendOpt,
    json: bool = JsonOpt,
):
    """봇 최근 대화 세션 목록."""
    _emit(_run(operations.recent_chats(_ctx(token, backend), bot_uid, limit)), json)


@history_app.command("transcript")
def h_transcript(
    bot_uid: str,
    chat_id: str,
    limit: int = 200,
    token: Optional[str] = TokenOpt,
    backend: Optional[str] = BackendOpt,
    json: bool = JsonOpt,
):
    """한 대화(chat_id)의 메시지 전사."""
    _emit(_run(operations.chat_transcript(_ctx(token, backend), bot_uid, chat_id, limit)), json)


@history_app.command("stats")
def h_stats(
    bot_uid: str,
    since: Optional[str] = typer.Option(None, "--since", help="ISO8601(예 2026-07-01) 이후만 집계"),
    until: Optional[str] = typer.Option(None, "--until", help="ISO8601(예 2026-08-01) 이전만 집계(미포함)"),
    token: Optional[str] = TokenOpt,
    backend: Optional[str] = BackendOpt,
    json: bool = JsonOpt,
):
    """봇 진단 통계(응답비중·핸드오프·피드백·대화상태·채널별 월별 인입)."""
    _emit(_run(operations.bot_stats(_ctx(token, backend), bot_uid, since, until)), json)


@history_app.command("unresolved")
def h_unresolved(
    bot_uid: str,
    limit: int = 50,
    since: Optional[str] = typer.Option(None, "--since", help="ISO8601(예 2026-08-05) 이후만"),
    token: Optional[str] = TokenOpt,
    backend: Optional[str] = BackendOpt,
    json: bool = JsonOpt,
):
    """봇이 답 못한 사용자 질문 목록(개별 행)."""
    _emit(_run(operations.unresolved_questions(_ctx(token, backend), bot_uid, limit, since)), json)


@history_app.command("unresolved-top")
def h_unresolved_top(
    bot_uid: str,
    limit: int = 20,
    since: Optional[str] = typer.Option(None, "--since", help="ISO8601(예 2026-08-05) 이후만. '어제 대화 기준' 등"),
    token: Optional[str] = TokenOpt,
    backend: Optional[str] = BackendOpt,
    json: bool = JsonOpt,
):
    """미해결 질문을 빈도순으로 묶은 요약(무엇부터 지식 보강할지 우선순위)."""
    _emit(_run(operations.unresolved_summary(_ctx(token, backend), bot_uid, limit, since)), json)


# customers 는 operator 전용(마스터 DB 직결·계정 PII)이라 배포 클라 빌드에서 core/customers.py
# 가 제외된다. 다른 editable 설치가 아닌 현재 배포본의 파일 존재로 명령을 등록한다.
if (Path(__file__).resolve().parents[1] / "core" / "customers.py").is_file():
    customers_app = typer.Typer(help="가입/구독 조회 — operator 전용(로컬 DB, 계정 PII 포함)")
    app.add_typer(customers_app, name="customers")

    def _require_operator() -> None:
        """customers 는 마스터 DB 직접 조회 + 계정 PII → operator(로컬) 전용. user-token 은 거부한다."""
        # customers 는 Postgres 직접 조회가 필요하다(DCTY_PG_URL). user-token 이 있거나
        # PG URL 이 없으면 거부한다(operator_env_present 는 PG 없이 통과할 수 있어 부정확).
        if os.getenv("DCTY_USER_TOKEN") or not os.getenv("DCTY_PG_URL"):
            typer.secho(
                "customers 는 operator 전용입니다(로컬 DB 접근 필요). "
                "DCTY_PG_URL 등 operator 환경변수를 설정하고 user-token 없이 실행하세요.",
                fg=typer.colors.RED,
                err=True,
            )
            raise typer.Exit(1)

    @customers_app.command("funnel")
    def c_funnel(
        since: Optional[str] = typer.Option(None, "--since", help="ISO8601(예 2026-07-01) 이후 가입만"),
        json: bool = JsonOpt,
    ):
        """가입 → 트라이얼 → 유료 전환 퍼널 집계(PII 없음)."""
        _require_operator()
        from core import customers  # operator 전용(asyncpg) — 지연 로드(클라 위생 유지)

        _emit(_run(customers.funnel(since)), json)

    @customers_app.command("list")
    def c_list(
        status: Optional[str] = typer.Option(None, "--status", help="paid|trial|free 필터"),
        since: Optional[str] = typer.Option(None, "--since", help="ISO8601(예 2026-07-01) 이후 가입만"),
        limit: int = typer.Option(100, "--limit", help="최대 행수(상한 500)"),
        json: bool = JsonOpt,
    ):
        """가입 고객 목록(이메일·가입일·상태·워크스페이스·대표봇·직전결제일).

        ⚠️ 계정 PII(이메일 등) 포함 — 컨택/마케팅 사용 시 수신동의 확인 및 취급 주의.
        """
        _require_operator()
        from core import customers  # operator 전용(asyncpg) — 지연 로드

        _emit(_run(customers.list_customers(status=status, since=since, limit=limit)), json)


quick_button_app = typer.Typer(help="퀵버튼 read/write(gated by --apply)")
app.add_typer(quick_button_app, name="quick-button")


@quick_button_app.command("list")
def qb_list(
    bot_uid: str,
    token: Optional[str] = TokenOpt,
    backend: Optional[str] = BackendOpt,
    json: bool = JsonOpt,
):
    """봇의 퀵버튼 목록(userButtons 트리 + systemButtons)."""
    _emit(_run(operations.list_quick_buttons(_ctx(token, backend), bot_uid)), json)


@quick_button_app.command("create")
def qb_create(
    bot_uid: str,
    title: str = typer.Option(..., "--title"),
    order_no: int = typer.Option(0, "--order-no"),
    apply: bool = typer.Option(False, "--apply"),
    token: Optional[str] = TokenOpt,
    backend: Optional[str] = BackendOpt,
    json: bool = JsonOpt,
):
    """퀵버튼 생성. --apply 없으면 dry-run."""
    _gate(apply, {"bot_uid": bot_uid, "title": title, "order_no": order_no, "action": "create"})
    _emit(
        _run(operations.create_quick_button(_ctx(token, backend), bot_uid, title=title, order_no=order_no)),
        json,
    )


@quick_button_app.command("update")
def qb_update(
    bot_uid: str,
    button_id: str,
    title: Optional[str] = None,
    order_no: Optional[int] = None,
    is_active: Optional[bool] = None,
    apply: bool = typer.Option(False, "--apply"),
    token: Optional[str] = TokenOpt,
    backend: Optional[str] = BackendOpt,
    json: bool = JsonOpt,
):
    """퀵버튼 수정. --apply 없으면 dry-run."""
    fields = {"title": title, "order_no": order_no, "is_active": is_active}
    _gate(
        apply,
        {"bot_uid": bot_uid, "button_id": button_id, "changed": {k: v for k, v in fields.items() if v is not None}},
    )
    _emit(_run(operations.update_quick_button(_ctx(token, backend), bot_uid, button_id, **fields)), json)


@quick_button_app.command("toggle")
def qb_toggle(
    bot_uid: str,
    button_id: str,
    apply: bool = typer.Option(False, "--apply"),
    token: Optional[str] = TokenOpt,
    backend: Optional[str] = BackendOpt,
    json: bool = JsonOpt,
):
    """퀵버튼 활성/비활성 토글. --apply 없으면 dry-run."""
    _gate(apply, {"bot_uid": bot_uid, "button_id": button_id, "action": "toggle"})
    _emit(_run(operations.toggle_quick_button(_ctx(token, backend), bot_uid, button_id)), json)


@quick_button_app.command("delete")
def qb_delete(
    bot_uid: str,
    button_id: str,
    apply: bool = typer.Option(False, "--apply"),
    token: Optional[str] = TokenOpt,
    backend: Optional[str] = BackendOpt,
    json: bool = JsonOpt,
):
    """퀵버튼 삭제. --apply 없으면 dry-run."""
    _gate(apply, {"bot_uid": bot_uid, "button_id": button_id, "action": "delete"})
    _emit(_run(operations.delete_quick_button(_ctx(token, backend), bot_uid, button_id)), json)


bot_settings_app = typer.Typer(help="봇 텍스트 설정 read/write(gated by --apply)")
app.add_typer(bot_settings_app, name="bot-settings")


@bot_settings_app.command("get")
def bs_get(
    bot_uid: str,
    token: Optional[str] = TokenOpt,
    backend: Optional[str] = BackendOpt,
    json: bool = JsonOpt,
):
    """봇 텍스트 설정 조회(systemPrompt·fallback·환영/마감 문구)."""
    _emit(_run(operations.get_bot_settings(_ctx(token, backend), bot_uid)), json)


@bot_settings_app.command("set")
def bs_set(
    bot_uid: str,
    system_prompt: Optional[str] = typer.Option(None, "--system-prompt"),
    fallback: Optional[str] = typer.Option(None, "--fallback"),
    welcome: Optional[str] = typer.Option(None, "--welcome"),
    closing: Optional[str] = typer.Option(None, "--closing"),
    apply: bool = typer.Option(False, "--apply"),
    token: Optional[str] = TokenOpt,
    backend: Optional[str] = BackendOpt,
    json: bool = JsonOpt,
):
    """봇 텍스트 설정 변경(전달한 항목만). --apply 없으면 dry-run."""
    fields = {
        "system_prompt": system_prompt,
        "fallback_message": fallback,
        "welcome_message": welcome,
        "closing_message": closing,
    }
    _gate(apply, {"bot_uid": bot_uid, "changed": {k: v for k, v in fields.items() if v is not None}})
    _emit(_run(operations.update_bot_settings(_ctx(token, backend), bot_uid, **fields)), json)


@app.command()
def serve(host: str = "127.0.0.1", port: int = 8787):
    """Run the user-token HTTP API (refuses to start with operator env set)."""
    import uvicorn

    from adapters.http_api import create_app

    if host == "0.0.0.0":
        typer.secho("WARNING: binding 0.0.0.0 exposes the API on all interfaces.", fg=typer.colors.YELLOW)
    quiet_http_client_logs()
    # 접근 로그는 요청 줄(경로·쿼리)을 찍는다 — 끈다.
    uvicorn.run(create_app(), host=host, port=port, access_log=False)


if __name__ == "__main__":
    app()
