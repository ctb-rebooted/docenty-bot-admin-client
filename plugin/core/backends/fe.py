"""End-user backend: delegates via the user's docenty.ai token to FE /api/v2
proxies, which perform the role check. NO master key, NO DB access. This is the
ONLY backend the HTTP adapter is allowed to import.

Authorization is delegated to FE: assert_read/assert_admin are no-ops here that
return an empty context; FE returns 401/403 which the FE client maps to
PrincipalError/AuthzError. ws_uid/acnt_uid for create/patch are derived by FE
server-side from the bot, so callers never supply them."""

from __future__ import annotations

import asyncio

from core.fe_client import FeClient
from core.errors import AuthzError, NotFoundError, PrincipalError



# 봇이 안 쓰는 항목 상태. `core.knowledge.INACTIVE_STATUSES` 와 **같은 값이어야 한다**.
# 거기서 import 하지 않는 이유: core/knowledge.py 는 pymongo 를 모듈 수준에서 끌어오고
# 배포 클라(scripts/build_client.py)에서 통째로 빠지는 operator 전용 파일이다.
# 두 값이 어긋나지 않는지는 tests/test_knowledge_items.py 가 묶어 둔다.
INACTIVE_ITEM_STATUSES = frozenset({"UNUSED", "DELETE"})


def _is_active_item(row: dict) -> bool:
    """봇이 실제로 쓰는 항목인가. BE 모드와 같은 기준이다.

    FE 목록은 상태를 거르지 않아 **되돌린 버전의 청크(UNUSED)까지 돌려준다**
    (실측 2026-10-08: 2판 적재 후 1판으로 롤백 → 버전 조회는 1판 활성/청크 1개인데
    항목 목록은 2건). 그대로 흘리면 롤백된 본문이 현재 지식으로 보이고, 운영자가
    그 청크를 고치러 들어간다. BE 모드는 이미 거르고 있어 백엔드마다 답이 달랐다.
    """
    status = row.get("status") or (row.get("documents") or {}).get("status")
    return str(status or "").upper() not in INACTIVE_ITEM_STATUSES


_KNOWLEDGE_DELETE_BE_ONLY = (
    "지식 소스 삭제는 operator(마스터키) 백엔드 전용입니다. FE 프록시에 삭제 라우트가 "
    "없습니다(GET 만). 콘솔에서 지우거나 operator 환경으로 다시 실행하세요."
)


class FeBackend:
    def __init__(self, token: str | None = None) -> None:
        # FeClient defers token acquisition; construction fails only on a non-https DCTY_FE_BASE. A missing/expired
        # token surfaces as FeConfigError (a PrincipalError) from the first request.
        self._c = FeClient(token=token)
        self._identity: dict | None = None
        self._identity_lock = asyncio.Lock()

    async def identity(self) -> dict:
        async with self._identity_lock:
            if self._identity is None:
                me = await self._c.me(pin_token=True)
                if not isinstance(me, dict) or not isinstance(me.get("email"), str) or not me["email"].strip():
                    raise PrincipalError("FE 신원 응답에 유효한 이메일이 없습니다.")
                self._identity = me
            return self._identity

    # ── authz: delegated to FE proxy (returns empty ctx; FE enforces) ──
    async def assert_read(self, actor_email: str, bot_uid: str) -> dict:
        return {"ws_uid": None, "acnt_uid": None, "role": None}

    async def assert_admin(self, actor_email: str, bot_uid: str) -> dict:
        # 인가는 FE 프록시가 강제(권한 없으면 403). skill 생성/지식 patch 라우트가 botUid 에서
        # ws_uid/acnt_uid 를 서버유도해 BE 에 주입하므로(2026-08 배포), 클라는 tenant ID 를
        # 알 필요가 없다 → 여기서 유도(지식 1건 필요)하던 선행조건 제거(지식 0건 봇도 동작).
        return {"ws_uid": None, "acnt_uid": None, "role": None}

    async def bot_context(self, bot_uid: str) -> dict:
        return {"ws_uid": None, "acnt_uid": None}

    async def workspaces_for_actor(self, actor_email: str) -> list[dict]:
        me = await self.identity()
        return me.get("workspaces", []) if isinstance(me, dict) else []

    async def bots_for_actor(self, actor_email: str) -> list[dict]:
        return await self._c.my_bots()

    # ── bot lifecycle (workspace-scoped; FE enforces membership+role) ──
    async def create_bot(self, workspace_uid: str, name: str, prompt: str | None = None) -> dict:
        return await self._c.create_bot(workspace_uid, name, prompt)

    # ── skills ──

    # Core management: resource authorization remains in FE.
    async def get_bot_profile(self, bot_uid: str) -> dict:
        return await self._c.get_bot_profile(bot_uid)

    async def get_bot_installation(self, bot_uid: str) -> dict:
        return await self._c.get_bot_installation(bot_uid)

    async def list_workspace_sources(self, workspace_uid: str) -> dict:
        return await self._c.list_workspace_sources(workspace_uid)

    async def get_workspace_usage(self, workspace_uid: str) -> dict:
        return await self._c.get_workspace_usage(workspace_uid)

    async def get_workspace_subscription(self, workspace_uid: str) -> dict:
        return await self._c.get_workspace_subscription(workspace_uid)

    async def update_bot_profile(self, bot_uid: str, changes: dict) -> dict:
        return await self._c.update_bot_profile(bot_uid, changes)

    async def list_ingest_tasks(self, workspace_uid: str, state: str = "active", page: int | None = None, limit: int | None = None) -> dict:
        return await self._c.list_ingest_tasks(workspace_uid, state, page, limit)

    async def create_validation_run(self, bot_uid: str, body: dict) -> dict:
        return await self._c.create_validation_run(bot_uid, body)

    async def get_validation_run(self, bot_uid: str, run_uid: str) -> dict:
        return await self._c.get_validation_run(bot_uid, run_uid)

    async def list_validation_runs(self, bot_uid: str, limit: int = 20) -> dict:
        return await self._c.list_validation_runs(bot_uid, limit)

    async def start_validation_run(self, bot_uid: str, run_uid: str) -> dict:
        return await self._c.start_validation_run(bot_uid, run_uid)

    async def list_skills(self, bot_uid: str) -> list[dict]:
        return await self._c.list_skills(bot_uid)

    async def get_skill(self, bot_uid: str, skill_uid: str) -> dict:
        return await self._c.get_skill(bot_uid, skill_uid)

    async def create_skill(self, bot_uid: str, body: dict) -> dict:
        return await self._c.create_skill(bot_uid, body)

    async def update_skill(self, bot_uid: str, skill_uid: str, body: dict) -> dict:
        return await self._c.update_skill(bot_uid, skill_uid, body)

    async def toggle_skill(self, bot_uid: str, skill_uid: str) -> dict:
        return await self._c.toggle_skill(bot_uid, skill_uid)

    # ── knowledge (FE proxy endpoints; added when FE exposes them) ──
    async def assert_sources_deletable(self, bot_uid: str, source_uids: list[str]) -> str:
        raise AuthzError(_KNOWLEDGE_DELETE_BE_ONLY)

    async def knowledge_source_states(self, bot_uid: str, source_uids: list[str]) -> dict:
        raise AuthzError(_KNOWLEDGE_DELETE_BE_ONLY)

    async def delete_knowledge_sources(self, bot_uid: str, source_uids: list[str]) -> dict:
        """FE 프록시에 삭제 라우트가 없다 - `/api/v2/bots/{uid}/knowledge/sources` 는 GET 만이다
        (origin/main·origin/develop 둘 다 실측 2026-10-14). 그래서 거부한다.

        왜 메서드를 아예 안 두지 않는가: 없으면 호출부가 `hasattr` 로 가려야 하고, 그러면
        **아무 목으로 만든 백엔드가 그 게이트를 우연히 통과한다.** 레포의 관용(`be.py` 의
        `_QB_FE_ONLY` 등)대로 메서드를 두고 거부해, 시그니처 동등성 검사에도 걸리게 한다.
        """
        raise AuthzError(_KNOWLEDGE_DELETE_BE_ONLY)

    async def patch_knowledge_item(self, bot_uid: str, body: dict) -> dict:
        return await self._c.patch_knowledge_item(bot_uid, body)

    async def list_knowledge_sources(self, bot_uid: str) -> list[dict]:
        return await self._c.list_knowledge_sources(bot_uid)

    async def voc_metric(self, actor_email: str, bot_uid: str, metric: str,
                         body: dict | None = None) -> dict:
        # 인가는 FE 라우트가 authorizeBot 으로 강제하고 wsIds 도 서버에서 유도한다.
        return await self._c.voc_metric(bot_uid, metric, body)

    # 소스 한정 조회에서 서버가 안 좁혔을 때 훑을 상한.
    # limit 을 그대로 넘기면 그 값이 **스캔 상한**이 되어, 봇 전체 목록의 뒤쪽에 있는
    # 소스는 존재하는데도 0건으로 보인다(실측: 전체 22건에서 limit=20 이면 0건).
    # ⚠️ 상한을 올린 것이지 없앤 것이 아니다. 항목이 이보다 많은 봇에서 소스가 뒤쪽에
    # 있으면 같은 모양으로 부족하게 나온다. BE 소스 필터가 배포되면 이 경로 자체가
    # 안 쓰이므로(서버가 좁힌다) 그때까지의 한시 조치다.
    SOURCE_SCAN_CAP = 2000

    async def list_knowledge_items(self, bot_uid: str, source_uid: str | None = None,
                                   limit: int = 200) -> list[dict]:
        """지식 항목 목록. source_uid 를 주면 그 문서 항목만 남긴다.

        BE 가 소스 필터와 응답 sourceUid 를 갖추면 서버에서 좁힌다. 아직 올라가지
        않은 배포는 **질의 파라미터를 조용히 무시**하고 전체를 돌려주므로, 서버를
        믿지 않고 응답으로 판별한다. 배포 상태가 셋이라 셋 다 맞춰야 한다.

          - 항목에 sourceUid 가 있고 서버가 좁혔다 → 그 값으로 한 번 더 거른다.
          - 항목에 sourceUid 는 있는데 서버가 안 좁혔다(DTO 만 올라간 중간 배포)
            → 같은 거르기가 그대로 먹는다.
          - sourceUid 가 아예 없다(구 배포) → 소스 제목으로 좁힌다. 같은 제목의 소스가
            둘이면 섞이지만, 전체를 돌려주는 것보다는 낫다.

        어느 쪽이든 결과가 비면 **소스가 실재하는지 확인하고**, 없으면 빈 목록이 아니라
        오류를 낸다 — '항목이 없음'과 '그런 문서가 없음'은 다른 상황이고, BE 모드도
        같은 계약이다. 거르기로 비었다고 바로 돌려주면 그 구분이 사라진다.
        """
        if not source_uid:
            # 거르기를 페이징 안으로 넣는다. 받은 뒤에 거르면 앞쪽 한 페이지가 전부
            # 되돌린 청크일 때 멀쩡한 항목이 뒤 페이지에 있는데도 부족하게 나온다.
            return await self._c.list_knowledge_items(
                bot_uid, limit=limit,
                keep=lambda r: not isinstance(r, dict) or _is_active_item(r))

        rows = [r for r in await self._c.list_knowledge_items(
            bot_uid, limit=max(limit, self.SOURCE_SCAN_CAP), source_uid=source_uid,
            keep=lambda r: not isinstance(r, dict) or _is_active_item(r))
            if isinstance(r, dict)]
        picked = ([r for r in rows if r.get("sourceUid") == source_uid]
                  if any("sourceUid" in r for r in rows) else None)
        if picked:
            return picked[:limit]

        # 여기까지 왔으면 걸러진 것이 0건이거나 구 배포다. 소스 실재를 확인한다.
        # **존재 판정과 제목 추출을 나눈다.** 제목으로 판정하면 이름이 빈 소스가
        # '없는 소스'(404)로 보인다.
        sources = await self._c.list_knowledge_sources(bot_uid)
        src = next((s for s in sources
                    if isinstance(s, dict)
                    and (s.get("sourceUid") or s.get("source_uid")) == source_uid), None)
        if src is None:
            raise NotFoundError(f"이 봇에 없는 문서입니다: {source_uid}")
        if picked is not None:
            return []            # 소스는 있고 항목이 0건이다
        title = src.get("sourceName") or src.get("title") or ""
        if not title:
            # 구 배포에서는 제목이 유일한 단서다. 그것이 비면 좁힐 방법이 없다.
            # 전체를 돌려주면 '이 소스의 항목'이라고 거짓말하게 되므로 빈 목록을 준다.
            return []
        return [r for r in rows if (r.get("title") or "") == title][:limit]

    async def search_knowledge(self, bot_uid: str, query: str, limit: int) -> list[dict]:
        return await self._c.search_knowledge(bot_uid, query, limit)

    async def get_knowledge_item(self, bot_uid: str, item_uid: str) -> dict:
        return await self._c.get_knowledge_item(bot_uid, item_uid)

    # ── 지식 인제스트 ──
    async def ingest_markdown(self, bot_uid: str, body: dict) -> dict:
        return await self._c.ingest_markdown(bot_uid, body)

    async def list_knowledge_versions(self, bot_uid: str, source_uid: str) -> list[dict]:
        return await self._c.list_knowledge_versions(bot_uid, source_uid)

    async def rollback_knowledge_version(self, bot_uid: str, source_uid: str, version: int) -> dict:
        return await self._c.rollback_knowledge_version(bot_uid, source_uid, version)

    async def set_source_scope(self, bot_uid: str, source_uid: str, scope: str) -> dict:
        return await self._c.set_source_scope(bot_uid, source_uid, scope)

    async def upload_media(self, bot_uid: str, body: dict) -> dict:
        return await self._c.upload_media(bot_uid, body)

    # ── A/S 자료실 — 인가(A/S 역할·범위)는 FE 라우트가 사용자 토큰으로 강제 ──
    async def as_library(self, op: str, *args):
        return await getattr(self._c, f"as_library_{op}")(*args)

    # ── verify ──
    async def test_answer(self, bot_uid: str, question: str, ws_uid: str, acnt_uid: str) -> dict:
        return await self._c.test_answer(bot_uid, question)

    # ── 이력/통계(진단) — FE 이력 라우트 경유. 인가(멤버십)는 FE 가 사용자 토큰으로 강제. ──
    async def recent_chats(self, actor_email: str, bot_uid: str, limit: int) -> list[dict]:
        return await self._c.recent_chats(bot_uid, limit)

    async def chat_transcript(self, actor_email: str, bot_uid: str, chat_id: str, limit: int) -> list[dict]:
        return await self._c.chat_transcript(bot_uid, chat_id, limit)

    async def bot_stats(
        self, actor_email: str, bot_uid: str, since: str | None, until: str | None = None, include_inflow: bool = True
    ) -> dict:
        return await self._c.bot_stats(bot_uid, since, until, include_inflow)

    async def unresolved_questions(
        self, actor_email: str, bot_uid: str, limit: int, since: str | None = None
    ) -> list[dict]:
        return await self._c.unresolved_questions(bot_uid, limit, since)

    async def unresolved_summary(
        self, actor_email: str, bot_uid: str, limit: int, since: str | None = None
    ) -> list[dict]:
        return await self._c.unresolved_summary(bot_uid, limit, since)

    # ── 퀵버튼 ──
    async def list_quick_buttons(self, actor_email: str, bot_uid: str) -> dict:
        return await self._c.list_quick_buttons(bot_uid)

    async def create_quick_button(self, bot_uid: str, body: dict) -> dict:
        return await self._c.create_quick_button(bot_uid, body)

    async def update_quick_button(self, bot_uid: str, button_id: str, body: dict) -> dict:
        return await self._c.update_quick_button(bot_uid, button_id, body)

    async def toggle_quick_button(self, bot_uid: str, button_id: str) -> dict:
        return await self._c.toggle_quick_button(bot_uid, button_id)

    async def delete_quick_button(self, bot_uid: str, button_id: str) -> dict:
        return await self._c.delete_quick_button(bot_uid, button_id)

    # ── 봇 설정 ──
    async def get_bot_settings(self, actor_email: str, bot_uid: str) -> dict:
        return await self._c.get_bot_settings(bot_uid)

    async def update_bot_settings(self, bot_uid: str, body: dict) -> dict:
        return await self._c.update_bot_settings(bot_uid, body)

    async def list_preview_sessions(self, bot_uid: str) -> dict:
        return await self._c.list_preview_sessions(bot_uid)

    async def create_preview_session(self, bot_uid: str) -> dict:
        return await self._c.create_preview_session(bot_uid)

    async def get_preview_session(self, bot_uid: str, session_uid: str) -> dict:
        return await self._c.get_preview_session(bot_uid, session_uid)

    async def delete_preview_session(self, bot_uid: str, session_uid: str) -> dict:
        return await self._c.delete_preview_session(bot_uid, session_uid)

    async def list_preview_messages(self, bot_uid: str, session_uid: str, cursor: str | None = None) -> dict:
        return await self._c.list_preview_messages(bot_uid, session_uid, cursor)

    async def send_preview_message(self, bot_uid: str, session_uid: str, question: str) -> dict:
        return await self._c.send_preview_message(bot_uid, session_uid, question)
