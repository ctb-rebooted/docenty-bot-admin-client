"""FastAPI HTTP API — user-token ONLY. Imports the fe backend exclusively;
never be_client/authz/DB (enforced by tests/test_http_isolation.py). Every
request carries `Authorization: Bearer <docenty.ai token>`; role checks happen
at the FE proxy."""

from __future__ import annotations

from typing import Literal, Optional

import httpx
from fastapi import Depends, FastAPI, Header, HTTPException, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import BaseModel

from adapters.http_security import assert_no_operator_env, status_for
from core import operations
from core.audit import logging_sink
from core.context import build_context
from core.errors import AdminError


def _bearer(authorization: Optional[str] = Header(None)) -> str:
    if not authorization or not authorization.lower().startswith("bearer "):
        raise HTTPException(status_code=401, detail="missing bearer token")
    token = authorization.split(" ", 1)[1].strip()
    if not token:
        raise HTTPException(status_code=401, detail="empty bearer token")
    return token


def _ctx(token: str):
    # HTTP is ALWAYS fe. Audit lands in the server log (logging_sink).
    return build_context(user_token=token, backend="fe", audit_sink=logging_sink)


class InstructionsBody(BaseModel):
    instructions: Optional[str] = None
    name: Optional[str] = None
    description: Optional[str] = None
    trigger_condition: Optional[str] = None
    priority: Optional[int] = None
    active: Optional[bool] = None


class CreateSkillBody(BaseModel):
    name: str
    trigger_condition: str
    instructions: str
    description: str = ""
    priority: int = 0
    knowledge_search: bool = True


class WorkflowBody(BaseModel):
    # 둘 다 필수 — 원자적 교체라 생략하면 그쪽이 빈 값으로 지워진다.
    steps: list[dict]
    tools: list[dict]


class AnswerBody(BaseModel):
    question: str


class PatchItemBody(BaseModel):
    modified_page_content: str
    title: Optional[str] = None


class IngestMarkdownBody(BaseModel, extra="forbid"):
    scope: Literal["customer", "internal"] | None = None
    upload_receipt: Optional[str] = None
    source_title: str
    markdown: str
    file_refs: Optional[list[dict]] = None
    source_uid: Optional[str] = None
    start_part: Optional[int] = None
    resume_token: Optional[str] = None


class UploadMediaBody(BaseModel):
    file_names: list[str]


def create_app() -> FastAPI:
    assert_no_operator_env()  # fail-closed at boot
    app = FastAPI(title="Docenty Bot Admin API", version="0.2.0")

    @app.middleware("http")
    async def private_responses(request: Request, call_next):
        response = await call_next(request)
        response.headers["Cache-Control"] = "no-store"
        response.headers["X-Content-Type-Options"] = "nosniff"
        return response

    @app.exception_handler(RequestValidationError)
    async def _invalid_request(_: Request, exc: RequestValidationError):
        # The default errors can echo the entire input (including credentials).
        # Keep the error category and location, never values or arbitrary keys.
        detail = []
        for error in exc.errors()[:10]:
            loc = error.get("loc", ())
            if error["type"] == "extra_forbidden":
                loc = loc[:-1]
            detail.append({"loc": loc, "type": error["type"], "msg": "Invalid request field"})
        return JSONResponse(status_code=422, content={"detail": detail})

    @app.exception_handler(AdminError)
    async def _admin_err(_: Request, exc: AdminError):
        return JSONResponse(status_code=status_for(exc), content={"error": str(exc)})

    @app.exception_handler(ValueError)
    async def _value_err(_: Request, exc: ValueError):
        # Bad caller input (e.g. empty update body). status_for maps ValueError->400.
        return JSONResponse(status_code=status_for(exc), content={"error": str(exc)})

    @app.exception_handler(httpx.HTTPStatusError)
    async def _fe_err(_: Request, exc: httpx.HTTPStatusError):
        # Propagate FE client-errors (403/404/400) so callers get useful status;
        # everything else (5xx/unreachable) becomes 502. Never echo the FE body.
        code = exc.response.status_code
        status = code if 400 <= code < 500 else 502
        return JSONResponse(status_code=status, content={"error": "upstream error"})

    @app.exception_handler(httpx.RequestError)
    async def _transport_error(_: Request, exc: httpx.RequestError):
        return JSONResponse(status_code=502, content={"error": "upstream unavailable"})

    @app.exception_handler(Exception)
    async def _unhandled(_: Request, exc: Exception):
        # Starlette's last-resort handler runs outside application middleware.
        return JSONResponse(status_code=500, content={"error": "internal error"},
                            headers={"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"})

    @app.get("/v1/me")
    async def me(tok: str = Depends(_bearer)):
        return await operations.whoami(_ctx(tok))

    @app.get("/v1/bots")
    async def bots(tok: str = Depends(_bearer)):
        return await operations.list_my_bots(_ctx(tok))

    @app.get("/v1/bots/{bot}/skills")
    async def list_skills(bot: str, tok: str = Depends(_bearer)):
        return await operations.list_skills(_ctx(tok), bot)

    @app.get("/v1/bots/{bot}/skills/{skill}")
    async def get_skill(bot: str, skill: str, tok: str = Depends(_bearer)):
        return await operations.get_skill(_ctx(tok), bot, skill)

    @app.get("/v1/bots/{bot}/knowledge/sources")
    async def k_sources(bot: str, tok: str = Depends(_bearer)):
        return await operations.list_knowledge_sources(_ctx(tok), bot)

    @app.get("/v1/bots/{bot}/knowledge/search")
    async def k_search(bot: str, q: str, limit: int = Query(10, ge=1, le=100), tok: str = Depends(_bearer)):
        return await operations.search_knowledge(_ctx(tok), bot, q, limit)

    @app.get("/v1/bots/{bot}/knowledge/items/{item}")
    async def k_get(bot: str, item: str, tok: str = Depends(_bearer)):
        return await operations.get_knowledge_item(_ctx(tok), bot, item)

    @app.post("/v1/bots/{bot}/answer")
    async def answer(bot: str, body: AnswerBody, tok: str = Depends(_bearer)):
        return await operations.test_answer(_ctx(tok), bot, body.question)

    @app.patch("/v1/bots/{bot}/skills/{skill}")
    async def update_skill(bot: str, skill: str, body: InstructionsBody, tok: str = Depends(_bearer)):
        if body.instructions is not None and all(
            getattr(body, f) is None for f in ["name", "description", "trigger_condition", "priority", "active"]
        ):
            return await operations.update_skill_instructions(_ctx(tok), bot, skill, body.instructions)
        return await operations.update_skill(_ctx(tok), bot, skill, **body.model_dump())

    @app.post("/v1/bots/{bot}/skills")
    async def create_skill(bot: str, body: CreateSkillBody, tok: str = Depends(_bearer)):
        return await operations.create_skill(_ctx(tok), bot, **body.model_dump())

    @app.put("/v1/bots/{bot}/skills/{skill}/workflow")
    async def set_workflow(bot: str, skill: str, body: WorkflowBody, tok: str = Depends(_bearer)):
        # 워크플로우는 원자적 교체(PUT) — 검증 실패는 ValueError → 400.
        return await operations.set_skill_workflow(_ctx(tok), bot, skill, body.steps, body.tools)

    @app.patch("/v1/bots/{bot}/skills/{skill}/toggle")
    async def toggle_skill(bot: str, skill: str, tok: str = Depends(_bearer)):
        return await operations.toggle_skill(_ctx(tok), bot, skill)

    @app.patch("/v1/bots/{bot}/knowledge/items/{item}")
    async def patch_item(bot: str, item: str, body: PatchItemBody, tok: str = Depends(_bearer)):
        return await operations.patch_knowledge_item(_ctx(tok), bot, item, body.modified_page_content, body.title)

    @app.post("/v1/bots/{bot}/knowledge/markdown")
    async def ingest_md(bot: str, body: IngestMarkdownBody, tok: str = Depends(_bearer)):
        return await operations.ingest_markdown(
            _ctx(tok), bot,
            source_title=body.source_title,
            markdown=body.markdown,
            file_refs=body.file_refs,
            scope=body.scope,
            upload_receipt=body.upload_receipt,
            source_uid=body.source_uid,
            start_part=body.start_part,
            resume_token=body.resume_token,
        )

    @app.post("/v1/bots/{bot}/knowledge/media")
    async def upload_media(bot: str, body: UploadMediaBody, tok: str = Depends(_bearer)):
        return await operations.upload_media(_ctx(tok), bot, file_names=body.file_names)

    return app
