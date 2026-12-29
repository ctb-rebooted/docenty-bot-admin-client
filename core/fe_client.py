"""FE 경유 클라이언트 — gcloud·마스터키 없이 docenty.ai(FE) 엔드포인트를 사용자 토큰으로 호출.

비개발자 모드: 사용자가 도슨티 로그인으로 받은 getUser JWT(`Authorization: Bearer`)를 실어
docenty.ai 의 인증된 엔드포인트를 부른다. FE 가 키를 들고 역할을 검증하므로, 이 클라이언트엔
BE 마스터키도 DB 접속도 없다.

토큰 수명: FE 가 서명 시점에 고정하며 클라이언트가 늘릴 수 없다. 대신 token_store 가
만료 임박/401 시 loopback 로그인을 자동 재실행해 **무중단으로 재발급**한다(수명 연장 아님).

필요 env:
- DCTY_FE_BASE: docenty.ai 베이스(기본 https://www.docenty.ai). 로컬/프리뷰 테스트 시 교체.
- DCTY_USER_TOKEN: 로그인 토큰(선택). 없으면 ~/.docenty-bot-admin/token 캐시 → 없으면 자동 로그인.
"""

from __future__ import annotations

import asyncio
import os
import re
from urllib.parse import urlencode

import httpx

from core import token_store
from core import metrics
from core.errors import AdminError, AuthzError, BackendError, NotFoundError, PrincipalError, ValidationError
from core.preview_stream import final_preview_response


class FeConfigError(PrincipalError):
    pass



_SEGMENT = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,127}")


def _seg(value) -> str:
    """경로 세그먼트 하나에 들어갈 ID 를 **허용 문자만** 받는다(인코딩하지 않고 거부한다).

    ID 를 그대로 f-string 경로에 넣으면 `../` 가 httpx 에서 접혀 다른 라우트로 간다
    (`get_skill(bot_a, "../../BOT_B/skills/S")` → `/bot/BOT_B/skills/S`). 권한 검사는
    bot_uid 만 보므로 운영자(마스터 키) 모드에서는 다른 워크스페이스에 닿는다.
    `quote(safe='')` 로 감싸는 것으로는 안 된다 — FE(Next)는 경로 파라미터를 디코딩한 뒤
    그대로 BE 주소에 끼우므로 `..%2F..%2FBOT_B` 가 FE 안에서 다시 이탈이 된다.
    실제 ID(봇 uid·cuid·ObjectId·`skill-…`·`sourcekey-texts-…`·지표 이름)는 전부 이 형태다.
    """
    if not isinstance(value, str) or not _SEGMENT.fullmatch(value):
        raise ValidationError("식별자 형식이 올바르지 않습니다(영문·숫자로 시작, 영문·숫자·._:- 만, 128자 이하).")
    return value

# 403 만으로는 Claude 가 왜 막혔는지 모른다. 흔한 두 원인과 대안을 붙인다(고정 문구 — 응답 본문은 싣지 않는다)
# A/S 자료실 403 의 FE 사유(예: "A/S 플랫폼이 꺼져 있습니다")는 이유만 말한다 — 다음에 할 일을 붙인다.
_LIBRARY_FORBIDDEN_HINT = (
    " — A/S 자료실은 A/S 플랫폼이 켜진 워크스페이스에서만 쓸 수 있습니다. whoami 의 워크스페이스 중 A/S 를 쓰는 곳의"
    " workspace_uid 인지 확인하세요."
)
_LIBRARY_WRITE_FORBIDDEN_HINT = " 등록·교체·범위 변경·중지·삭제는 A/S 관리자·고객 상담 관리자만 할 수 있습니다."

_FORBIDDEN_HINT = (
    " 권한이 없습니다: 이 워크스페이스의 Owner/Manager 가 아니거나(쓰기), A/S 콘솔 전용 고객사 계정입니다"
    "(그 계정은 조회 · 답변 확인만 되고, 자료는 as_library_* 도구로 A/S 자료실에서 관리합니다)."
)


def _safe_error_context(method: str) -> str:
    """Expose only a fixed method label; URLs, IDs and upstream text are private."""
    safe_method = method if method in {"GET", "POST", "PATCH", "PUT", "DELETE", "HEAD", "OPTIONS"} else "REQUEST"
    return f"FE {safe_method}"


def _raise_for_envelope(d: object, method: str, path: str) -> None:
    """FE 는 오류를 HTTP 200 봉투 {data, meta:{code>=400, errors}} 로 감싸 보내기도 한다.
    이 경우 HTTP status 만 보면 성공으로 오인하므로, meta.code 를 검사해 적절한 예외를 던진다.

    이게 없으면 create_skill 등이 FE 422 를 받고도 ok:True 로 잘못 보고한다(관측된 버그).
    """
    if not isinstance(d, dict):
        return
    meta = d.get("meta")
    if not isinstance(meta, dict):
        return
    code = meta.get("code")
    if not isinstance(code, int) or code < 400:
        return
    where = _safe_error_context(method)
    if code == 401:
        raise FeConfigError(f"인증 실패(401) — {where}")
    if code == 403:
        raise AuthzError(f"권한이 없습니다(403) — {where}")
    if code == 404:
        raise NotFoundError(f"대상을 찾을 수 없습니다(404) — {where}")
    if code in (400, 422):
        raise ValidationError(f"요청이 거부되었습니다({code}) — {where}")
    raise BackendError(f"백엔드 오류({code}) — {where}")


class FeClient:
    def __init__(self, base_url: str | None = None, token: str | None = None, timeout: float = 60.0) -> None:
        self.base_url = token_store.check_fe_base(base_url or os.getenv("DCTY_FE_BASE", "https://www.docenty.ai"))
        # 명시 토큰이 주어지면 그대로 쓰고 자동 재발급을 하지 않는다(테스트/수동 모드).
        # None 이면 token_store 가 캐시/자동로그인으로 유효 토큰을 조달한다.
        self._explicit_token = token
        self.timeout = timeout

    async def _token(
        self, *, force: bool = False, rejected_token: str | None = None
    ) -> str:
        if self._explicit_token and not force:
            return self._explicit_token
        # browser_login 은 블로킹(loopback 서버 대기) → 이벤트 루프 밖으로.
        if rejected_token is None:
            return await asyncio.to_thread(token_store.ensure_token, force)
        return await asyncio.to_thread(token_store.ensure_token, force, None, rejected_token)

    def _h(self, token: str) -> dict:
        return {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}

    async def _req(self, method: str, path: str, *, json_body: dict | None = None, pin_token: bool = False, with_status: bool = False) -> dict:
        url = f"{self.base_url}{path}"
        # 선제 갱신: 곧 만료면 여기서 새 토큰을 받는다(요청 실패 전에).
        token = await self._token()
        d: object | None = None
        try:
            async with httpx.AsyncClient(timeout=self.timeout) as c:
                for attempt in range(2):
                    r = await c.request(method, url, headers=self._h(token), json=json_body)
                    auth_failed = r.status_code == 401
                    if r.status_code < 400:
                        try:
                            d = r.json()
                        except ValueError:
                            raise BackendError("FE가 JSON 응답을 반환하지 않았습니다.") from None
                        try:
                            _raise_for_envelope(d, method, path)
                        except FeConfigError:
                            auth_failed = True
                        if not auth_failed:
                            break
                    if not auth_failed:
                        break
                    if self._explicit_token:
                        raise FeConfigError("인증 실패(401). 전달된 토큰이 만료·무효입니다 — 다시 로그인하세요.")
                    if attempt == 1:
                        raise FeConfigError("재로그인 후에도 401. 도슨티 계정/권한을 확인하세요.")
                    rejected_token = token
                    token = await self._token(force=True, rejected_token=rejected_token)
        except httpx.RequestError as exc:
            # httpx transport messages can contain request URLs or proxy details.
            # Keep the concrete error type/request for internal handling, not its text.
            raise type(exc)(f"{_safe_error_context(method)} transport request failed.", request=exc.request) from None
        if r.status_code >= 400:
            raise httpx.HTTPStatusError(
                f"{_safe_error_context(method)} request failed (HTTP {r.status_code}).{_FORBIDDEN_HINT if r.status_code == 403 else ''}",
                request=r.request,
                response=r,
            )
        if d is None:
            try:
                d = r.json()
            except ValueError:
                # 상태코드를 싣는다. 없으면 '라우트 미배포(404 HTML)' 와 '게이트웨이 장애(502)'
                # 가 같은 문장으로 보여 원인을 못 가린다. 경로와 응답 본문은 싣지 않는다 —
                # 모델이 보는 문구에 내부 상세를 흘리지 않는다(`_safe_error_context` 와 같은 이유).
                raise BackendError(
                    f"{_safe_error_context(method)}가 JSON 이 아닌 응답을 반환했습니다 "
                    f"(HTTP {r.status_code})."
                ) from None
        # HTTP 200 이어도 FE 가 봉투 안에 담아 보낸 오류(meta.code>=400)를 여기서 예외로 승격.
        _raise_for_envelope(d, method, path)
        if pin_token:
            # Keep later mutations bound to the identity verified by this response.
            self._explicit_token = token
        if with_status:
            if not isinstance(d, dict):
                raise BackendError("FE가 객체 응답을 반환하지 않았습니다.")
            return {**d, "http_status": r.status_code}
        return d

    # ── 신원·내 봇 ──
    async def me(self, *, pin_token: bool = False) -> dict:
        return await self._req("GET", "/api/v2/me", pin_token=pin_token)

    async def my_bots(self) -> list[dict]:
        d = await self._req("GET", "/api/v2/my-bots")
        return d.get("items", d if isinstance(d, list) else [])


    # Explicit core management routes.
    async def get_bot_profile(self, bot_uid: str) -> dict:
        return await self._req("GET", f"/api/v2/bots/{_seg(bot_uid)}/profile")

    async def get_bot_installation(self, bot_uid: str) -> dict:
        return await self._req("GET", f"/api/v2/bots/{_seg(bot_uid)}/installation")

    async def list_workspace_sources(self, workspace_uid: str) -> dict:
        return await self._req("GET", f"/api/v2/workspaces/{_seg(workspace_uid)}/knowledge/sources")

    async def get_workspace_usage(self, workspace_uid: str) -> dict:
        return await self._req("GET", f"/api/v2/workspaces/{_seg(workspace_uid)}/usage")

    async def get_workspace_subscription(self, workspace_uid: str) -> dict:
        return await self._req("GET", f"/api/v2/workspaces/{_seg(workspace_uid)}/subscription")

    async def update_bot_profile(self, bot_uid: str, changes: dict) -> dict:
        return await self._req("PATCH", f"/api/v2/bots/{_seg(bot_uid)}/profile", json_body=changes)

    async def list_ingest_tasks(self, workspace_uid: str, state: str = "active", page: int | None = None, limit: int | None = None) -> dict:
        params = {"state": state}
        if page is not None:
            params["page"] = str(page)
        if limit is not None:
            params["limit"] = str(limit)
        return await self._req("GET", f"/api/v2/workspaces/{_seg(workspace_uid)}/knowledge/tasks?" + urlencode(params))

    async def create_validation_run(self, bot_uid: str, body: dict) -> dict:
        return await self._req("POST", "/api/v2/bot-validations/runs", json_body={**body, "botId": bot_uid})

    async def get_validation_run(self, bot_uid: str, run_uid: str) -> dict:
        return await self._req("GET", "/api/v2/bot-validations/runs?" + urlencode({"botId": bot_uid, "runId": run_uid}))

    async def list_validation_runs(self, bot_uid: str, limit: int = 20) -> dict:
        return await self._req("GET", "/api/v2/bot-validations/runs?" + urlencode({"botId": bot_uid, "limit": limit}))

    async def start_validation_run(self, bot_uid: str, run_uid: str) -> dict:
        return await self._req("POST", f"/api/v2/bot-validations/runs/{_seg(run_uid)}/run", json_body={"botId": bot_uid}, with_status=True)

    async def list_preview_sessions(self, bot_uid: str) -> dict:
        return await self._req("GET", "/api/v2/bot-test/sessions?" + urlencode({"botId": bot_uid}))

    async def create_preview_session(self, bot_uid: str) -> dict:
        return await self._req("POST", "/api/v2/bot-test/sessions", json_body={"botId": bot_uid})

    async def get_preview_session(self, bot_uid: str, session_uid: str) -> dict:
        return await self._req("GET", f"/api/v2/bot-test/sessions/{_seg(session_uid)}?" + urlencode({"botId": bot_uid}))

    async def delete_preview_session(self, bot_uid: str, session_uid: str) -> dict:
        return await self._req("DELETE", f"/api/v2/bot-test/sessions/{_seg(session_uid)}?" + urlencode({"botId": bot_uid}))

    async def list_preview_messages(self, bot_uid: str, session_uid: str, cursor: str | None = None) -> dict:
        query = {"botId": bot_uid}
        if cursor is not None:
            query["nextCursor"] = cursor
        return await self._req("GET", f"/api/v2/bot-test/sessions/{_seg(session_uid)}/messages?" + urlencode(query))

    async def _preview_answer(self, bot_uid: str, session_uid: str, question: str) -> dict:
        token = await self._token()
        body = {
            "botId": bot_uid, "sessionId": session_uid,
            "body": {"role": "USER", "botClsUid": bot_uid, "message": {"content": question}},
        }
        payload = bytearray()
        async with asyncio.timeout(min(self.timeout, 120.0)):
            async with httpx.AsyncClient(timeout=self.timeout) as client:
                async with client.stream(
                    "POST", f"{self.base_url}/api/v2/bot-test/stream", headers=self._h(token), json=body
                ) as response:
                    if response.status_code >= 400:
                        raise BackendError(f"답변 시험 스트림 요청 실패({response.status_code}). 질문이 저장됐을 수 있습니다.")
                    async for chunk in response.aiter_bytes():
                        if len(payload) + len(chunk) > 1024 * 1024:
                            raise BackendError("답변 시험 스트림이 1 MiB 제한을 넘었습니다.")
                        payload.extend(chunk)
        return final_preview_response(bytes(payload))

    async def send_preview_message(self, bot_uid: str, session_uid: str, question: str) -> dict:
        if not isinstance(question, str) or not question.strip() or len(question) > 10000:
            raise ValidationError("시험 질문은 1~10000자여야 합니다.")
        # Pin one verified login across all three calls, including SDK use.
        await self.me(pin_token=True)
        path = f"/api/v2/bot-test/sessions/{_seg(session_uid)}/messages"
        saved = await self._req("POST", path, json_body={
            "botId": bot_uid, "role": "user", "personType": "user", "plainText": question,
        })
        message = saved.get("message") if isinstance(saved, dict) else None
        question_uid = message.get("id") if isinstance(message, dict) else None
        if not isinstance(question_uid, str) or not question_uid:
            raise BackendError("시험 질문 저장 응답에 메시지 ID가 없습니다. 메시지를 재조회하세요.")
        try:
            response = await self._preview_answer(bot_uid, session_uid, question)
            datasource = response.get("datasource")
            if datasource is not None and not isinstance(datasource, dict):
                raise BackendError("시험 응답의 근거 형식이 올바르지 않습니다.")
            sources = (datasource or {}).get("chatSources") or []
            if not isinstance(sources, list):
                raise BackendError("시험 응답의 근거 목록 형식이 올바르지 않습니다.")
            answer = await self._req("POST", path, json_body={
                "botId": bot_uid, "role": "bot", "personType": "bot", "questionId": question_uid,
                "plainText": response["answer"], "sources": sources,
                "responsePayload": response,
            })
            if not isinstance(answer, dict) or not isinstance(answer.get("message"), dict) or not answer["message"].get("id"):
                raise BackendError("시험 답변 저장 응답에 메시지 ID가 없습니다.")
        except (httpx.HTTPError, AdminError, TimeoutError) as exc:
            raise BackendError(
                f"시험 질문({question_uid})은 저장됐지만 답변 완료를 확인하지 못했습니다. "
                "list_preview_messages로 확인하고 자동 재전송하지 마세요."
            ) from exc
        return {"session_uid": session_uid, "question_uid": question_uid,
                "message": answer.get("message"), "answer": response["answer"],
                "sources": sources, "matched_skill": response.get("skill")}

    async def create_bot(self, workspace_uid: str, name: str, prompt: str | None = None) -> dict:
        body: dict = {"name": name}
        if prompt is not None:
            body["prompt"] = prompt
        d = await self._req("POST", f"/api/v2/workspaces/{_seg(workspace_uid)}/bots", json_body=body)
        return d.get("data", d)

    # ── 스킬(FE 프록시, 인증됨) ──
    async def list_skills(self, bot_uid: str) -> list[dict]:
        d = await self._req("GET", f"/api/v2/skills/{_seg(bot_uid)}")
        data = d.get("data", d)
        return data.get("items", []) if isinstance(data, dict) else (data or [])

    async def get_skill(self, bot_uid: str, skill_uid: str) -> dict:
        d = await self._req("GET", f"/api/v2/skills/{_seg(bot_uid)}/{_seg(skill_uid)}")
        return d.get("data", d)

    async def update_skill(self, bot_uid: str, skill_uid: str, body: dict) -> dict:
        d = await self._req("PATCH", f"/api/v2/skills/{_seg(bot_uid)}/{_seg(skill_uid)}", json_body=body)
        return d.get("data", d)

    async def create_skill(self, bot_uid: str, body: dict) -> dict:
        d = await self._req("POST", f"/api/v2/skills/{_seg(bot_uid)}", json_body=body)
        return d.get("data", d)

    async def toggle_skill(self, bot_uid: str, skill_uid: str) -> dict:
        d = await self._req("PATCH", f"/api/v2/skills/{_seg(bot_uid)}/{_seg(skill_uid)}/toggle")
        return d.get("data", d)

    # ── A/S 자료실(데이터레이크 문서 대장) — /api/v2/after-sales/{ws}/library*. 콘솔 자료실과 같은 저장소 ──
    async def _library(self, method: str, path: str, json_body: dict | None = None) -> dict:
        """A/S 자료실 라우트 호출. FE 가 4xx 에 담아 준 사유(우리 FE 가 쓴 안내 문구)를 예외 문구로 옮긴다.

        자료실 라우트의 거절 사유는 고칠 방법이 담긴 우리 문구다(예: "사용 중인 문서는 지울 수 없습니다").
        'HTTP 409' 만 보이면 Claude 가 왜 실패했는지 모른다. 고객 문서 내용은 응답 사유에 들어가지 않는다.
        """
        try:
            return await self._req(method, path, json_body=json_body)
        except httpx.HTTPStatusError as exc:
            status = exc.response.status_code if exc.response is not None else 0
            msg = code = None
            try:
                body = exc.response.json() if exc.response is not None else None
                if isinstance(body, dict):
                    msg, code = body.get("error"), body.get("code")
            except ValueError:
                msg = None
            has_reason = isinstance(msg, str) and bool(msg)
            reason = msg[:300] if has_reason else f"HTTP {status}"
            # 비용 가드(구독 · 횟수 한도 · 일시 장애)는 문서를 만들기 전에 거절한다 — {error, code} 를 준다
            if code and status in (403, 429, 503):
                raise BackendError(f"{reason} (요청이 처리되지 않아 문서는 만들어지거나 바뀌지 않았습니다.)") from None
            if status == 403:
                hint = _LIBRARY_FORBIDDEN_HINT + ("" if method == "GET" else _LIBRARY_WRITE_FORBIDDEN_HINT)
                raise AuthzError(f"A/S 자료실 권한이 없습니다: {reason}{hint}") from None
            if status == 404:
                if not has_reason:
                    # 자료실 라우트의 404 는 항상 {error} 를 준다. 없으면 서버에 라우트가 아직 없는 것이다
                    raise NotFoundError("이 서버는 아직 A/S 자료실 API 를 지원하지 않습니다(서버 업데이트 후 사용 가능).") from None
                raise NotFoundError(f"A/S 자료실 문서를 찾을 수 없습니다: {reason}") from None
            if status in (400, 409, 413, 422):
                raise ValidationError(reason) from None
            raise

    async def as_library_options(self, workspace_uid: str) -> dict:
        return await self._library("GET", f"/api/v2/after-sales/{_seg(workspace_uid)}/library-options")

    async def as_library_list(self, workspace_uid: str, params: dict) -> dict:
        qs = urlencode({k: v for k, v in params.items() if v not in (None, "")})
        return await self._library("GET", f"/api/v2/after-sales/{_seg(workspace_uid)}/library" + (f"?{qs}" if qs else ""))

    async def as_library_get(self, workspace_uid: str, document_id: str) -> dict:
        return await self._library("GET", f"/api/v2/after-sales/{_seg(workspace_uid)}/library/{_seg(document_id)}")

    async def as_library_create(self, workspace_uid: str, body: dict) -> dict:
        return await self._library("POST", f"/api/v2/after-sales/{_seg(workspace_uid)}/library", body)

    async def as_library_update(self, workspace_uid: str, document_id: str, fields: dict) -> dict:
        return await self._library("PATCH", f"/api/v2/after-sales/{_seg(workspace_uid)}/library/{_seg(document_id)}", fields)

    async def as_library_replace_text(self, workspace_uid: str, document_id: str, body: str) -> dict:
        return await self._library(
            "POST", f"/api/v2/after-sales/{_seg(workspace_uid)}/library/{_seg(document_id)}/versions", {"body": body}
        )

    async def as_library_set_retired(self, workspace_uid: str, document_id: str, retired: bool) -> dict:
        return await self._library(
            "POST", f"/api/v2/after-sales/{_seg(workspace_uid)}/library/{_seg(document_id)}/retire", {"retired": retired}
        )

    async def as_library_delete(self, workspace_uid: str, document_id: str) -> dict:
        return await self._library("DELETE", f"/api/v2/after-sales/{_seg(workspace_uid)}/library/{_seg(document_id)}")

    async def test_answer(self, bot_uid: str, question: str) -> dict:
        d = await self._req("POST", f"/api/v2/bots/{_seg(bot_uid)}/answer", json_body={"question": question})
        return d.get("data", d)

    async def list_knowledge_sources(self, bot_uid: str) -> list[dict]:
        d = await self._req("GET", f"/api/v2/bots/{_seg(bot_uid)}/knowledge/sources")
        data = d.get("data", d)
        # BE /knowledge/sources 는 {result:[...], total_count, page_num, page_size} 형태.
        # (구 계약 items/ bare-list 도 폴백 처리)
        if isinstance(data, dict):
            return data.get("result", data.get("items", []))
        return data or []

    async def search_knowledge(self, bot_uid: str, query: str, limit: int = 10) -> list[dict]:
        # BE /knowledge/search 는 `query` 파라미터 필수(예전 `q` 는 422). limit 은 1~100개의 현재 유효한 청크로 제한한다.
        qs = urlencode({"query": query, "limit": limit})
        d = await self._req("GET", f"/api/v2/bots/{_seg(bot_uid)}/knowledge/search?{qs}")
        data = d.get("data", d)
        return data.get("items", []) if isinstance(data, dict) else (data or [])

    async def voc_metric(self, bot_uid: str, metric: str, body: dict | None = None) -> dict:
        """봇 단위 VoC·수요분석 지표. wsIds/botId 는 FE 라우트가 서버에서 채운다."""
        if metric not in metrics.NAMES:
            raise ValidationError(f"voc_metric: 지원하지 않는 지표 {metric!r}")
        d = await self._req("POST", f"/api/v2/bots/{_seg(bot_uid)}/voc/{_seg(metric)}",
                            json_body=body or {})
        return d.get("data", d)

    async def list_knowledge_items(self, bot_uid: str, limit: int = 200,
                                   source_uid: str | None = None,
                                   keep=None) -> list[dict]:
        """지식 '항목'(청크) 목록. BE 는 page 단위로만 주므로 여기서 페이지를 넘긴다.

        첫 페이지만 보면 뒤 페이지에 있는 항목을 없는 것으로 오판한다.

        source_uid 는 **서버에 그대로 넘긴다.** 소스 필터를 모르는 구(舊) 배포는 이 값을
        조용히 무시하므로(FastAPI 는 선언되지 않은 질의 파라미터를 버린다) 호출자가
        응답의 sourceUid 로 서버가 실제로 좁혔는지 확인해야 한다.

        `keep` 을 주면 **페이지를 넘기면서** 거르고 걸러진 것만 limit 에 센다.
        받은 뒤에 거르면 limit 이 '스캔 상한'이 되어, 앞쪽이 전부 버릴 항목일 때
        뒤 페이지에 있는 멀쩡한 항목이 없는 것처럼 보인다. 서버에 status 를 넘겨
        좁히는 방법은 쓰지 않는다 — 상태가 6종이라 USED 로 좁히면 진행 중
        (START/RUNNING/FAILED) 항목까지 가린다.
        """
        page_size = min(max(limit, 50), 200)
        rows: list[dict] = []
        seen = 0                                       # 서버가 준 전체 건수(거르기 전)
        for page in range(1, 51):                      # 안전 상한
            params = {"page_num": page, "page_size": page_size}
            if source_uid:
                params["source_uid"] = source_uid
            qs = urlencode(params)
            d = await self._req("GET", f"/api/v2/bots/{_seg(bot_uid)}/knowledge/items?{qs}")
            data = d.get("data", d)
            if isinstance(data, dict):
                chunk = data.get("result", data.get("items", []))
                total = data.get("total_count")
            else:
                chunk, total = (data or []), None
            if not chunk:
                break
            # BE 는 이 목록에서만 키를 'itemuid'(전부 소문자)로 준다.
            # search_knowledge 는 'item_uid' 라 그대로 두면 도구끼리 이어지지 않는다.
            for r in chunk:
                if isinstance(r, dict) and "item_uid" not in r:
                    uid = r.get("itemuid") or r.get("itemUid") or r.get("uid")
                    if uid:
                        r["item_uid"] = uid
            seen += len(chunk)
            rows.extend(chunk if keep is None else [r for r in chunk if keep(r)])
            if len(rows) >= limit:
                return rows[:limit]
            if total is not None and seen >= int(total):
                break
            if len(chunk) < page_size:
                break
        return rows[:limit]

    async def get_knowledge_item(self, bot_uid: str, item_uid: str) -> dict:
        d = await self._req("GET", f"/api/v2/bots/{_seg(bot_uid)}/knowledge/items/{_seg(item_uid)}")
        data = d.get("data", d)
        # BE get_item 은 단건이어도 WebResp[ItemGetResp] = {data:{result:[item], total_count,...}}
        # 로 감싼다(list_knowledge_sources 와 동일 계약). 단건이므로 result[0] 을 꺼낸다.
        # 가드는 구(舊) 배포의 bare-item(result 없는 flat dict)도 그대로 통과시킨다.
        if isinstance(data, dict) and "result" in data:
            res = data.get("result") or []
            return res[0] if res else {}
        return data

    async def patch_knowledge_item(self, bot_uid: str, body: dict) -> dict:
        # operations 는 공유(BE camelCase) body 를 넘긴다:
        #   {uid, acntUid, wsUid, document:{modified_pageContent, status, title?}}
        # FE v2 계약은 item_uid 를 **경로**에 두고 본문은 **flat snake_case** 로 받는다
        # (경로 botUid 에서 acnt/ws 를 서버유도 → 클라가 tenant ID 를 몰라도 됨).
        # 과거엔 uid 없는 `/knowledge/items` 로 camelCase body 를 보내 405 였다(2026-08-20 실측).
        item_uid = body.get("uid")
        if not item_uid:
            # uid 없이 보내면 경로가 `/knowledge/items/None` 이 돼 조용히 404/405 로 샌다.
            # 애초 이 버그(405)를 고치는 지점이므로, 빠진 uid 는 여기서 시끄럽게 실패시킨다.
            raise ValidationError("patch_knowledge_item: item_uid(body.uid) 가 필요합니다.")
        doc = body.get("document") or {}
        fe_body: dict = {"modified_page_content": doc.get("modified_pageContent", "")}
        if doc.get("title"):
            fe_body["title"] = doc["title"]
        d = await self._req(
            "PATCH", f"/api/v2/bots/{_seg(bot_uid)}/knowledge/items/{_seg(item_uid)}", json_body=fe_body
        )
        return d.get("data", d)

    async def ingest_markdown(self, bot_uid: str, body: dict) -> dict:
        d = await self._req("POST", f"/api/v2/bots/{_seg(bot_uid)}/knowledge/markdown", json_body=body)
        return d.get("data", d)

    async def list_knowledge_versions(self, bot_uid: str, source_uid: str) -> list[dict]:
        d = await self._req("GET", f"/api/v2/bots/{_seg(bot_uid)}/knowledge/sources/{_seg(source_uid)}/versions")
        data = d.get("data", d)
        return data.get("result", []) if isinstance(data, dict) else (data or [])

    async def rollback_knowledge_version(self, bot_uid: str, source_uid: str, version: int) -> dict:
        d = await self._req(
            "POST",
            f"/api/v2/bots/{_seg(bot_uid)}/knowledge/sources/{_seg(source_uid)}/rollback",
            json_body={"version": version},
        )
        return d.get("data", d)

    async def set_source_scope(self, bot_uid: str, source_uid: str, scope: str) -> dict:
        d = await self._req(
            "PATCH",
            f"/api/v2/bots/{_seg(bot_uid)}/knowledge/sources/{_seg(source_uid)}/meta",
            json_body={"scope": scope},
        )
        return d.get("data", d)

    async def upload_media(self, bot_uid: str, body: dict) -> dict:
        d = await self._req("POST", f"/api/v2/bots/{_seg(bot_uid)}/knowledge/media", json_body=body)
        return d.get("data", d)

    # ── 이력/통계(진단) — FE 이력 라우트 경유(사용자 토큰 인증+멤버십). 봇 원본 shape 반환. ──
    async def recent_chats(self, bot_uid: str, limit: int = 20) -> list[dict]:
        qs = urlencode({"limit": limit})
        d = await self._req("GET", f"/api/v2/bots/{_seg(bot_uid)}/history/chats?{qs}")
        return d if isinstance(d, list) else d.get("data", [])

    async def chat_transcript(self, bot_uid: str, chat_id: str, limit: int = 200) -> list[dict]:
        qs = urlencode({"chat_id": chat_id, "limit": limit})
        d = await self._req("GET", f"/api/v2/bots/{_seg(bot_uid)}/history/transcript?{qs}")
        return d if isinstance(d, list) else d.get("data", [])

    async def bot_stats(
        self, bot_uid: str, since: str | None = None, until: str | None = None, include_inflow: bool = True
    ) -> dict:
        path = f"/api/v2/bots/{_seg(bot_uid)}/history/stats"
        params = {k: v for k, v in (("since", since), ("until", until)) if v}
        if not include_inflow:
            params["inflow"] = "0"
        if params:
            path = f"{path}?{urlencode(params)}"
        try:
            d = await self._req("GET", path)
        except httpx.HTTPStatusError as exc:
            # FE 는 잘못된 since·until 에 400 + 고칠 방법을 준다. 그대로 올리면 Claude 에겐 'HTTP 400'
            # 만 보여 왜 실패했는지 모른다 → FE 문구를 ValidationError 로 옮긴다.
            msg = None
            if exc.response is not None and exc.response.status_code == 400:
                try:
                    body = exc.response.json()
                    msg = body.get("error") if isinstance(body, dict) else None
                except ValueError:
                    msg = None
            if isinstance(msg, str) and msg:
                raise ValidationError(msg[:300]) from None
            raise
        out = d.get("data", d) if isinstance(d, dict) else {}
        # until 을 모르는 예전 서버는 조용히 무시하고 전체 기간을 돌려준다 → '7월분'이라며 전체를 보고하게 된다
        if until and "until" not in out:
            raise BackendError("서버가 아직 until(기간 끝) 조회를 지원하지 않습니다. 잠시 후 다시 시도하거나 since 만 쓰세요.")
        return out

    async def unresolved_questions(self, bot_uid: str, limit: int = 50, since: str | None = None) -> list[dict]:
        params = {"limit": limit}
        if since:
            params["since"] = since
        d = await self._req("GET", f"/api/v2/bots/{_seg(bot_uid)}/history/unresolved?{urlencode(params)}")
        return d if isinstance(d, list) else d.get("data", [])

    async def unresolved_summary(self, bot_uid: str, limit: int = 20, since: str | None = None) -> list[dict]:
        params = {"limit": limit}
        if since:
            params["since"] = since
        d = await self._req("GET", f"/api/v2/bots/{_seg(bot_uid)}/history/unresolved-summary?{urlencode(params)}")
        return d if isinstance(d, list) else d.get("data", [])

    # ── 퀵버튼(FE 프록시, authorizeBot) ──
    async def list_quick_buttons(self, bot_uid: str) -> dict:
        d = await self._req("GET", f"/api/v2/bots/{_seg(bot_uid)}/quick-buttons")
        return d.get("data", d)

    async def create_quick_button(self, bot_uid: str, body: dict) -> dict:
        d = await self._req("POST", f"/api/v2/bots/{_seg(bot_uid)}/quick-buttons", json_body=body)
        return d.get("data", d)

    async def update_quick_button(self, bot_uid: str, button_id: str, body: dict) -> dict:
        d = await self._req("PUT", f"/api/v2/bots/{_seg(bot_uid)}/quick-buttons/{_seg(button_id)}", json_body=body)
        return d.get("data", d)

    async def toggle_quick_button(self, bot_uid: str, button_id: str) -> dict:
        d = await self._req("PATCH", f"/api/v2/bots/{_seg(bot_uid)}/quick-buttons/{_seg(button_id)}/toggle")
        return d.get("data", d)

    async def delete_quick_button(self, bot_uid: str, button_id: str) -> dict:
        d = await self._req("DELETE", f"/api/v2/bots/{_seg(bot_uid)}/quick-buttons/{_seg(button_id)}")
        return d.get("data", d)

    # ── 봇 설정(FE 프록시, authorizeBot) ──
    async def get_bot_settings(self, bot_uid: str) -> dict:
        d = await self._req("GET", f"/api/v2/bots/{_seg(bot_uid)}/settings")
        return d.get("data", d)

    async def update_bot_settings(self, bot_uid: str, body: dict) -> dict:
        d = await self._req("PATCH", f"/api/v2/bots/{_seg(bot_uid)}/settings", json_body=body)
        return d.get("data", d)
