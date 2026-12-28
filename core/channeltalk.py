"""채널톡 → 도슨티 지식 이관(읽기 전용 수집 + 변환).

ALF 를 쓰던 고객이 우리 쪽으로 넘어올 때, 그 고객의 지식을 **고객이 직접 여는 공식
경로로만** 가져온다. 경로는 둘뿐이다.

  1. **Documents Open API** (`https://document-api.channel.io`)
     고객이 `스페이스 설정 > 연동 > API 인증 키 관리` 에서 발급한 Access Key/Secret
     (HTTP Basic). 키는 **스페이스 단위**라 스페이스가 여러 개면 키도 여러 개다.
     secret 은 발급 직후 한 번만 보인다.
     공식 스펙: `https://document-api.channel.io/swagger/doc.json` (v1, 30 경로)

  2. **FAQ 일괄 다운로드 파일** (JSONL 또는 XLSX)
     고객이 `[팀] > [도큐먼트] > 스페이스 > [FAQ]` 에서 내린 파일. 최대 1만건.
     FAQ 는 Documents API 에 **리소스가 없다**(`/open/v1/spaces/$me/faqs` → 404,
     2026-10-13 실측). 그래서 파일이 유일한 경로다.

## 스펙에서 반드시 지켜야 하는 것

- `GET /articles` 와 `GET /articles/{id}` 의 **`language` 는 required=True** 다(스펙 실측).
  빼면 400 이다. 호출자가 안 주면 스페이스의 `defaultLanguage`/`supportedLanguages` 에서
  유도한다 — 둘 다 없으면 조용히 빈 결과를 내지 않고 `ValidationError` 로 멈춘다.
- 아티클의 정체성은 `(id, language)` 다. `id` 만으로 중복을 지우면 다국어 스페이스에서
  두 번째 언어가 사라진다.
- `state` 쿼리 enum 은 `published` | `unpublished` 둘뿐인데, 응답 `state` 에는 **`draft`**
  도 있다("this revision can be edited"). 즉 **편집 중 초안은 이 필터로 못 가져온다**
  (리비전 경로가 필요하다). `MIGRATABLE` 문구가 이 한계를 넘지 않게 적어 둔다.
- `dto.Article.body` 는 스펙에 **타입·예시가 없다**("body is the block-formatted content").
  다만 쓰기 스키마(`articles.articleCreateRequest.body`)가 `{"type":"array","items":
  {"type":"object"}}` 이므로 **컨테이너 모양(객체 배열)은 스펙으로 확인된다.** 블록 어휘
  (타입 이름·attrs)만 미정의다 — 그래서 공개 도움말 실측으로 어휘를 맞췄고, 그 가정이
  틀렸을 때를 대비해 `body_text_coverage()` 로 **런타임에 탐지**한다(아래).
  `bodyHtml` 은 반대로 스펙에 `type: string` 이 박혀 있어 교차 기준으로 쓸 수 있다.
- `dto.Space` 에 `systemDomain` 은 **없다**. 필드는 avatarUrl·channelId·createdAt·
  defaultLanguage·id·name·publishState·supportedLanguages·updatedAt·website 다.
  그리고 **`name` 은 문자열이 아니라 언어별 맵**일 수 있다(`{"ko": "...", "en": "..."}`).

## 일부러 하지 않는 것

- **로그인 세션·비공식 엔드포인트·도움말센터 RSC 페이로드 자동 수집.**
  도움말센터 페이지에 `RSC: 1` 헤더를 붙이면 본문이 구조화 JSON 으로 나오는 것은 사실이지만
  (실측), Next.js 내부 구현이라 버전이 올라가면 깨지고, 고객 약관의 경쟁 목적 이용 금지
  조항과 부딪히는 면이 가장 넓다.
- **채널톡 Open API(`api.channel.io`) 로 상담 대화를 긁어오는 것.** 그 키는 읽기 전용
  구분이 없어 같은 자격증명으로 삭제까지 된다. 이 모듈은 Documents 키만 받는다.
- **키 저장.** 호출 인자로만 받고 디스크·환경변수에 쓰지 않으며 감사 로그에도 남기지 않는다.
- **ALF 프롬프트·파라미터 추출.** 채널톡 약관이 명시 금지한다.
- **쓰기.** Documents API 에 POST/PATCH/PUT/DELETE 가 있지만 구현하지 않는다. 고객
  스페이스를 건드릴 표면을 아예 두지 않는다(테스트가 쓰기 동사 등장을 막는다).
"""

from __future__ import annotations

import asyncio
import contextlib
import base64
import html
import io
import json
import os
import re
import time
import xml.etree.ElementTree as ET
import zipfile
import zlib
from typing import Any, Iterable

import httpx

try:  # zipfile 처럼 선택 모듈로 다룬다(lzma 없이 빌드된 파이썬이 있다).
    import lzma
except ImportError:  # pragma: no cover
    lzma = None  # type: ignore[assignment]

from core.errors import BackendError, PrincipalError, ValidationError

DOC_API_BASE = os.getenv("CHANNELTALK_DOC_API_BASE", "https://document-api.channel.io")


def _env_float(name: str, default: float) -> float:
    """잘못된 env 값으로 **첫 도구 호출이 ValueError 로 죽는 것**을 막는다."""
    try:
        return float(os.getenv(name) or default)
    except ValueError:
        return default


# 스페이스당 10 req/s (공식 문서). 여유를 두고 8. 429 를 맞고 재시도하는 것보다 안 맞는 쪽이 빠르다.
_RPS = _env_float("CHANNELTALK_DOC_RPS", 8.0)
_MAX_RETRY = 3
# 스펙에 limit 최대값 명시가 없다. 100 은 보수값이다.
_PAGE = 100
# 폭주 방지. 넘으면 끝까지 돌지 않고 **잘랐다고 보고한다**(조용히 자르지 않는다).
_MAX_PAGES = 200

MIGRATABLE = (
    "도큐먼트 아티클 - 기본은 발행분(published)만, 고객용으로. 요약·부제 포함",
    (
        "비공개분(unpublished)·상태 미확인 아티클 - `include_private=True` 일 때만, **직원용(internal)**으로"
        "(고객 답변에 쓰지 않는다). 소스 제목에 `(직원용)` 이 붙는다"
    ),
    "편집 중 초안(draft) - `include_drafts=True` 일 때만, **직원용(internal)**으로. 리비전 경로를 타므로 "
    "**아티클당 요청이 한 번 더** 든다(아티클 1,000건이면 2분쯤 더 걸린다)",
    (
        "FAQ(대표질문 + 추가질문 최대 10개 + 답변) — 고객이 내린 JSONL/XLSX 파일로. publishState 가 "
        "published 인 행만 고객용, 나머지는 `include_private=True` 일 때 `FAQ (직원용)` 으로"
    ),
)

NOT_MIGRATABLE = (
    "ALF 규칙(최대 30개 × 2,000자) — 내보내기 경로 없음",
    "ALF 태스크(다단계 시나리오) — 내보내기 경로 없음",
    "지식 폴더 구조·참조 설명·필터 조건 — 내보내기 경로 없음",
    "업로드한 엑셀·PDF 원본 — 재다운로드 불가(읽기 전용 미리보기만). 고객 로컬 원본을 받아야 한다",
    "웹사이트 지식 크롤 결과(최대 1만 페이지) — 내보내기 경로 없음",
    "상품·추천상품 지식 — 커머스 연동 자동생성이라 수정·삭제·내보내기 모두 불가. "
    "쇼핑몰이면 채널톡 대신 커머스 플랫폼에서 직접 가져오는 쪽이 맞다",
)


def space_display_name(space: dict) -> str:
    """`dto.Space.name` 은 **언어별 맵일 수 있다**(스펙 예시 `{"en": ..., "ko": ...}`).
    문자열로 가정하면 UI·로그에 dict 가 그대로 찍힌다."""
    name = space.get("name")
    if isinstance(name, str):
        return name
    if isinstance(name, dict) and name:
        default = space.get("defaultLanguage")
        if default and name.get(default):
            return str(name[default])
        return str(next(iter(name.values())))
    return ""


def space_languages(space: dict, requested: str | None = None) -> list[str]:
    """수집할 언어 목록. `language` 가 required 라서 반드시 하나 이상 확정해야 한다."""
    if requested:
        return [requested]
    langs = [str(x) for x in (space.get("supportedLanguages") or []) if x]
    if langs:
        return langs
    default = space.get("defaultLanguage")
    if default:
        return [str(default)]
    raise ValidationError(
        "채널톡 스페이스에서 언어를 확정할 수 없습니다(supportedLanguages·defaultLanguage 둘 다 비어 있음). "
        "`language` 인자로 직접 지정하세요(예: 'ko')."
    )


# ──────────────────────────────────────────────────────────────────────────────
# Documents Open API 클라이언트
# ──────────────────────────────────────────────────────────────────────────────


class ChannelTalkAuthError(PrincipalError):
    """채널톡이 Documents API 키를 거부했다(401/403). 메시지에 키를 담지 않는다.

    `PrincipalError` 를 쓰는 이유: HTTP 어댑터가 이걸 401 로 매핑한다. **우리 쪽** 신원
    실패와 구분하려면 메시지가 '채널톡' 을 명시해야 한다(그래서 모든 메시지가 그렇게 시작한다).
    """


# 스페이스당 10 req/s 는 **프로세스 전체** 기준이다. 클라이언트 인스턴스마다 스로틀을 두면
# operation 이 매번 새 클라이언트를 만드는 지금 구조에서 경계마다 통째로 우회된다(실측).
#
# ⚠️ `asyncio.Lock()` 을 **모듈 수준에서 만들면 안 된다.** 경합이 생긴 첫 이벤트루프에
# 묶이고, 다른 루프에서 쓰면 `RuntimeError: ... is bound to a different event loop` 가
# 나면서 **락이 잠긴 채 남아 그 뒤 모든 호출이 죽는다**(실측). 여러 `asyncio.run()` 을
# 쓰는 호스트(CLI·테스트)에서 바로 밟는다.
#
# 그래서 락 없이 **다음 슬롯을 예약**하는 방식을 쓴다. 읽고 쓰는 사이에 await 가 없어
# 한 루프 안에서는 끼어들 수 없고(대입은 원자적), 루프·스레드가 달라도 최악이 약간
# 몰리는 것뿐이다. 교착도, 루프 묶임도 없다.
_NEXT_SLOT = 0.0


async def _throttle() -> None:
    global _NEXT_SLOT
    gap = 1.0 / _RPS if _RPS > 0 else 0.0
    if gap <= 0:
        return
    now = time.monotonic()
    slot = max(_NEXT_SLOT, now)
    _NEXT_SLOT = slot + gap      # 예약을 먼저 끝낸다(여기까지 await 없음)
    if slot > now:
        await asyncio.sleep(slot - now)


class DocumentsClient:
    """채널톡 Documents Open API **읽기** 클라이언트."""

    def __init__(
        self,
        access_key: str,
        access_secret: str,
        *,
        base_url: str | None = None,
        timeout: float = 30.0,
    ) -> None:
        if not access_key or not access_secret:
            # 호출자가 인자를 잘못 준 것이다(채널톡이 거부한 게 아니다) → ValidationError.
            raise ValidationError(
                "채널톡 Documents API 키가 필요합니다. 고객이 "
                "'스페이스 설정 > 연동 > API 인증 키 관리' 에서 발급해야 하고, "
                "'도큐먼트 수정' 권한이 있는 멤버만 발급할 수 있습니다."
            )
        token = base64.b64encode(f"{access_key}:{access_secret}".encode()).decode()
        self._auth = f"Basic {token}"
        self.base_url = (base_url or DOC_API_BASE).rstrip("/")
        self.timeout = timeout

    async def _get(self, path: str, params: dict[str, Any] | None = None) -> dict:
        url = f"{self.base_url}{path}"
        clean = {k: v for k, v in (params or {}).items() if v is not None}
        last_exc: Exception | None = None
        last_status: int | None = None
        async with httpx.AsyncClient(timeout=self.timeout) as c:
            for attempt in range(_MAX_RETRY):
                await _throttle()
                try:
                    r = await c.get(url, headers={"Authorization": self._auth}, params=clean)
                except httpx.HTTPError as exc:  # 네트워크 계층 — 재시도 가치가 있다
                    last_exc = exc
                    if attempt + 1 < _MAX_RETRY:  # 마지막 시도 뒤 잠드는 건 낭비다
                        await asyncio.sleep(0.5 * (attempt + 1))
                    continue
                last_status = r.status_code
                if r.status_code in (401, 403):
                    raise ChannelTalkAuthError(
                        f"채널톡이 Documents API 접근을 거부했습니다({r.status_code}). "
                        "키가 이 스페이스의 것인지, 삭제되지 않았는지, 발급한 멤버에게 "
                        "'도큐먼트 수정' 권한이 있는지 확인하세요. secret 은 발급 직후 한 번만 "
                        "보이므로 받아적지 못했다면 재발급해야 합니다."
                    )
                if r.status_code == 429:
                    wait = _retry_after_seconds(r.headers.get("Retry-After"), default=1.0 + attempt)
                    if attempt + 1 < _MAX_RETRY:
                        await asyncio.sleep(wait)
                    continue
                if r.status_code == 400:
                    # 가장 흔한 원인이 required 파라미터 누락이다. 일반 메시지로 묻으면
                    # 호출자가 무엇이 빠졌는지 알 수 없다.
                    raise BackendError(
                        f"채널톡이 요청을 거부했습니다(400): GET {path} params={sorted(clean)}."
                    )
                if r.status_code == 404:
                    raise BackendError(
                        f"채널톡 Documents API 경로를 찾을 수 없습니다(404): GET {path}. "
                        "스펙이 바뀌었을 수 있습니다."
                    )
                if r.status_code >= 400:
                    raise BackendError(
                        f"채널톡 Documents API 오류 GET {path} -> {r.status_code}"
                    )
                try:
                    return r.json()
                except ValueError as exc:
                    # 응답 본문은 싣지 않는다 — 오류 문구는 모델·사용자·로그로 흘러가고, 본문에
                    # 고객 문서 내용이나 업스트림 내부 정보가 섞일 수 있다. 상태 코드와 경로면 충분하다.
                    raise BackendError(
                        f"채널톡이 JSON 이 아닌 응답을 반환했습니다 (GET {path} -> {r.status_code})"
                    ) from exc
        # 마지막 상태를 싣는다. 이게 없으면 '레이트리밋이라 잠시 뒤 재시도' 와 '채널톡 장애' 가
        # 같은 문장으로 보여 운영자가 원인을 못 가린다(실측).
        why = f"마지막 응답 {last_status}" if last_status else f"네트워크 오류({type(last_exc).__name__})"
        hint = " 레이트리밋(429)입니다 — 잠시 뒤 다시 시도하세요." if last_status == 429 else ""
        raise BackendError(
            f"채널톡 Documents API 에 {_MAX_RETRY}회 시도 모두 실패했습니다 (GET {path}). {why}.{hint}"
        ) from last_exc

    async def space(self) -> dict:
        """스페이스 정보. 키 유효성 확인과 **언어 유도**에 쓴다."""
        d = await self._get("/open/v1/spaces/$me")
        return d.get("space", d) if isinstance(d, dict) else {}

    async def articles(self, *, language: str, state: str | None = None) -> list[dict]:
        """한 언어의 아티클 목록을 커서(`next` → `since`)로 끝까지 모은다.

        `language` 는 **스펙상 required** 다. 기본값을 두지 않는 이유가 그것이다.
        """
        if not language:
            raise ValidationError(
                "채널톡 아티클 조회에는 language 가 필수입니다(스펙 required). "
                "스페이스의 defaultLanguage 를 쓰거나 직접 지정하세요."
            )
        out: list[dict] = []
        since: str | None = None
        for _ in range(_MAX_PAGES):
            d = await self._get(
                "/open/v1/spaces/$me/articles",
                {"language": language, "state": state, "limit": _PAGE, "since": since},
            )
            page = d.get("articles") or []
            for a in page:
                if isinstance(a, dict):
                    # 응답에 language 가 없다. 어느 언어로 받은 건지 호출자가 알아야
                    # (id, language) 로 중복을 지우고 제목을 가를 수 있다.
                    a.setdefault("language", language)
                    out.append(a)
            since = d.get("next") or None
            if not since or not page:
                return out
        raise BackendError(
            f"아티클이 {_MAX_PAGES * _PAGE}건을 넘어 수집을 중단했습니다(language={language}). "
            "범위를 좁혀 다시 시도하세요."
        )

    async def revisions(self, article_id: str, *, language: str) -> list[dict]:
        """한 아티클의 리비전 목록. `language` 는 **스펙상 required** 다.

        `dto.Revision` 은 아티클과 같은 본문 필드(`body`·`bodyHtml`·`title`·`subtitle`·
        `summary`)를 갖고, `state` 에 **`draft`** 가 있다("the revision can be edited and
        is not visible to the public"). 발행분·비공개분은 `state` 쿼리로 받을 수 있으니
        여기서는 초안을 건지는 데만 쓴다.
        """
        if not article_id or not language:
            raise ValidationError("리비전 조회에는 article_id 와 language 가 모두 필요합니다.")
        out: list[dict] = []
        since: str | None = None
        for _ in range(_MAX_PAGES):
            d = await self._get(
                f"/open/v1/spaces/$me/articles/{article_id}/revisions",
                {"language": language, "limit": _PAGE, "since": since, "order": "desc"},
            )
            page = d.get("revisions") or []
            out.extend(r for r in page if isinstance(r, dict))
            since = d.get("next") or None
            if not since or not page:
                return out
        raise BackendError(
            f"리비전이 {_MAX_PAGES * _PAGE}건을 넘어 수집을 중단했습니다(article={article_id})."
        )

    async def draft_revisions(self, articles: list[dict]) -> tuple[list[dict], list[str]]:
        """아티클들의 **편집 중 초안**을 아티클 모양으로 돌려준다.

        `state` 쿼리 enum 이 published|unpublished 뿐이라 초안은 목록으로 안 나온다.
        리비전을 타야 하는데 **아티클당 요청이 한 번 더** 드니 호출자가 opt-in 해야 한다.

        한 아티클에 초안이 여럿일 수 있다(언어별·수정 이력). 최신순(`order=desc`)으로
        받아 **아티클·언어당 하나만** 담는다 - 과거 초안까지 전부 적재하면 같은 글의
        옛 판본이 지식에 쌓인다.
        """
        out: list[dict] = []
        warnings: list[str] = []
        failed = 0
        for a in articles:
            aid = str(a.get("id") or "")
            lang = str(a.get("language") or "")
            if not aid or not lang:
                continue
            try:
                revs = await self.revisions(aid, language=lang)
            except (BackendError, ValidationError):
                failed += 1
                continue
            # `order=desc` 로 받으므로 **처음 만나는 초안이 현재 작업분**이다. 하나만 담고
            # 그 아티클은 끝낸다 — 과거 초안까지 적재하면 같은 글의 옛 판본이 지식에 쌓인다.
            # (호출자가 넘기는 `articles` 는 `(id, language)` 로 이미 중복 제거돼 있어
            #  아티클·언어당 이 루프를 한 번만 돈다.)
            for r in revs:
                if str(r.get("state") or "") != "draft":
                    continue
                out.append({
                    **r,
                    "id": aid,                        # 어느 아티클의 초안인지
                    "revision_id": str(r.get("id") or ""),
                    "language": lang,
                    "state": "draft",
                })
                break
        if failed:
            warnings.append(
                f"아티클 {failed}건의 리비전을 읽지 못해 초안 수집에서 건너뛰었습니다"
                "(발행분·비공개분은 영향 없습니다)."
            )
        return out, warnings

    async def all_articles(
        self, *, language: str | None = None, space: dict | None = None, include_drafts: bool = False
    ) -> tuple[list[dict], list[str]]:
        """수집 가능한 모든 아티클 + 경고 목록.

        - 언어: `language` 를 주면 그것만, 안 주면 스페이스의 `supportedLanguages` 전부.
        - 상태: `published` 와 `unpublished` 를 **명시해 두 번** 부른다. `state` 가 단일값
          enum 이라 한 번에 둘 다 못 받고, 서버 기본값이 무엇인지 스펙에 없다.
        - 응답 항목에 `state` 가 없으면 받아 온 쿼리의 state 로 채운다(응답 값이 있으면 그대로 둔다).
        - 중복 제거 키는 **`(id, language)`** 다. `id` 만 쓰면 다국어 스페이스에서 두 번째
          언어가 사라진다.
        - `id` 가 없는 아티클은 버리지 않고 `(slug, language)` 로, 그것도 없으면 수집 순번으로
          가른다. 조용히 사라지는 쪽이 더 나쁘다.
        """
        space = space if space is not None else await self.space()
        langs = space_languages(space, language)
        merged: dict[tuple[str, str], dict] = {}
        warnings: list[str] = []
        no_id = 0
        for lang in langs:
            for state in ("published", "unpublished"):
                for i, a in enumerate(await self.articles(language=lang, state=state)):
                    key = str(a.get("id") or "")
                    if not key:
                        no_id += 1
                        key = f"slug:{a.get('slug')}" if a.get("slug") else f"seq:{state}:{i}"
                    # 응답에 state 가 없으면 **어느 state 쿼리로 받았는지**로 채운다. 응답 값이 있으면 그게 이긴다
                    # (unpublished·draft 라고 오면 그대로 — fail closed). 원본 dict 는 건드리지 않는다.
                    merged.setdefault((key, lang), {**a, "state": a.get("state") or state})
        if no_id:
            warnings.append(
                f"id 가 없는 아티클 {no_id}건을 slug·순번으로 갈라 담았습니다. "
                "재실행 시 같은 항목으로 매칭되지 않을 수 있습니다."
            )
        out = list(merged.values())
        if include_drafts:
            drafts, dw = await self.draft_revisions(out)
            out.extend(drafts)
            warnings.extend(dw)
        return out, warnings


def _retry_after_seconds(raw: str | None, *, default: float) -> float:
    """`Retry-After` 를 초로. 초 단위 정수만 처리하고(채널톡이 그 형태로 준다), HTTP-date 나
    파싱 불가 값은 기본값으로 떨어진다 — 여기서 예외를 던지면 재시도 자체가 죽는다."""
    try:
        v = float(str(raw).strip())
    except (TypeError, ValueError):
        return default
    return min(max(v, 0.0), 30.0) or default


# ──────────────────────────────────────────────────────────────────────────────
# 아티클 본문(블록 트리) → 마크다운
# ──────────────────────────────────────────────────────────────────────────────

# 실측(2026-10-13, docs.channel.io 3개 스페이스 · 아티클 177건).
# 블록 45,719개 / 20종, 마크 11,843개 / 7종. (둘을 합산하면 57,562 인데 마크는 블록이 아니다.)
#   컨테이너  text 13774 / listItem 6157 / bullets 2136 / tableCell 1479 / heading 1351 /
#             tableRow 544 / callout 371 / blockquote 195 / orderedList 194 /
#             tableHeaderCell 151 / table 88
#   잎        plain 17513 / image 870 / emoji 739 / video 18 / code 18 / divider 100 /
#             webPage 16 / file 3 / embed 2
#   마크      color 6419 / bold 3118 / backgroundColor 911 / hyperlink 814 /
#             inlineCode 496 / underline 60 / italic 25
#
# ⚠️ 마크 이름이 중요하다. 링크는 `link` 가 아니라 **`hyperlink`**, 인라인 코드는 `code` 가
# 아니라 **`inlineCode`** 다. 처음에 합성 픽스처로 지어낸 이름(`link`/`code`)을 썼다가
# 실측에서 **링크 814건의 URL 이 전부 유실**되는 것을 잡았다.
# color/backgroundColor/underline 은 마크다운 대응이 없어 의도적으로 버린다(글자는 남는다).
# 모르는 타입은 **버리지 않고** 자식을 재귀해 텍스트를 건진다.
#
# 반환 단위가 "줄 목록" 이 아니라 **"문단(줄 묶음) 목록"** 인 이유: 문단 사이에만 빈 줄을
# 넣어야 한다. 줄 목록으로 평탄화한 뒤 첫 글자로 빈 줄을 추측하면 ① 코드펜스 **안**에
# 빈 줄이 끼고 ② 리스트·인용 뒤 문단이 lazy continuation 으로 **합쳐진다**(실측).
_HEADING = {1: "#", 2: "##", 3: "###", 4: "####", 5: "#####", 6: "######"}
_MAX_DEPTH = 100


def _marks(node: dict) -> set[str]:
    raw = node.get("marks")
    if not isinstance(raw, (list, tuple)):  # dict·int·str 로 와도 죽지 않는다
        return set()
    return {str(m["type"]) for m in raw if isinstance(m, dict) and m.get("type")}


def _link_href(node: dict) -> str | None:
    raw = node.get("marks")
    if not isinstance(raw, (list, tuple)):
        return None
    for m in raw:
        # 실측 이름은 `hyperlink` 다. `link` 로 찾으면 전부 놓친다.
        if isinstance(m, dict) and m.get("type") in ("hyperlink", "link"):
            href = (m.get("attrs") or {}).get("href")
            if href:
                return str(href)
    return None


# 블록에서 꺼낸 **평문**은 마크다운 문법이 아니다. 그대로 흘리면 렌더러가 해석해 글자가
# 사라진다. 실측(실제 아티클 177건 → CommonMark 렌더):
#   `<투자 연구 멤버십>`  → HTML 태그로 먹힘 (한국어 제목 표기에 흔하다)
#   `특수 문자(.$%\)`    → 백슬래시가 이스케이프로 소비됨
#   `# 을 누르고`         → 제목으로 해석
# 우리 BE 는 `ingest_markdown` 으로 받은 마크다운을 HTML 로 바꿔 저장한다
# (`get_knowledge_item` 이 "HTML 원문" 을 돌려준다) → 렌더링이 실제로 일어난다.
#
# CommonMark 는 모든 ASCII 구두점의 백슬래시 이스케이프를 인정한다. 다만 **전부** 이스케이프하면
# 저장된 본문에 백슬래시 잡음이 끼어 RAG 검색 품질을 깎는다. 그래서 **해석을 바꾸는 문자만**
# 그 위치에서 이스케이프한다(줄 처음에서만 의미를 갖는 것은 줄 처음에서만).
_INLINE_SPECIAL = str.maketrans({c: f"\\{c}" for c in "\\`*_[]<"})
# ⚠️ 백슬래시는 **ASCII 구두점 앞**에서만 이스케이프가 된다. `\1.` 은 숫자 앞이라
# 이스케이프가 아니고 백슬래시가 글자로 남는다(실측: 렌더 결과에 `\1.` 이 그대로 보였다).
# 숫자 목록은 구두점만 막는다 → `1\.`
_LINE_START_SYM = re.compile(r"^(\s*)([#>+\-])(?=\s|$)")
_LINE_START_NUM = re.compile(r"^(\s*)(\d+)([.)])(?=\s|$)")
# 이미 리스트 줄인가(중첩 리스트 앞의 불필요한 빈 줄을 막는 데 쓴다)
_LIST_LINE = re.compile(r"^\s*(?:[-*+]|\d+[.)])\s")


def _escape_text(text: str) -> str:
    """블록의 literal 텍스트를 마크다운 평문으로 안전하게 만든다."""
    out = text.translate(_INLINE_SPECIAL)

    def fix(ln: str) -> str:
        ln = _LINE_START_SYM.sub(lambda m: f"{m.group(1)}\\{m.group(2)}", ln)
        return _LINE_START_NUM.sub(lambda m: f"{m.group(1)}{m.group(2)}\\{m.group(3)}", ln)

    # 줄 처음의 `#` `>` `-` `1.` 등은 블록 문법이 된다. 그 자리에서만 막는다.
    return "\n".join(fix(ln) for ln in out.split("\n"))


def _escape_oneline(text: str) -> str:
    """한 줄에 들어가야 하는 자리(제목·부제·인용 한 줄·FAQ 질문)용.

    이스케이프에 더해 **줄바꿈을 접는다.** `# 제목` 안에 개행이 들어가면 제목이 끊기고
    뒤쪽이 본문 문단이 된다.
    """
    # `\r` 단독도 CommonMark 의 줄 끝이다. `\n` 만 접으면 제목이 끊긴다(실측).
    return _escape_text(re.sub(r"\s*[\r\n]+\s*", " ", str(text or "")).strip())


def _emphasize(text: str, wrapper: str) -> str:
    """강조 기호는 공백에 붙으면 렌더되지 않는다(`** 7일 **`). 바깥 공백을 밖으로 뺀다."""
    lead = text[: len(text) - len(text.lstrip())]
    trail = text[len(text.rstrip()) :]
    core = text.strip()
    return f"{lead}{wrapper}{core}{wrapper}{trail}" if core else text


def _inline(node: Any, depth: int = 0) -> str:
    if depth > _MAX_DEPTH:
        return ""
    if isinstance(node, list):
        return "".join(_inline(n, depth + 1) for n in node)
    if not isinstance(node, dict):
        return ""
    t = node.get("type")
    attrs = node.get("attrs") if isinstance(node.get("attrs"), dict) else {}
    if t == "plain":
        text = str(attrs.get("text") or "")
        if not text.strip():
            return text
        marks = _marks(node)
        if marks & {"inlineCode", "code"}:   # 실측 이름은 inlineCode
            # 코드 스팬 **안에서는 백슬래시 이스케이프가 동작하지 않는다**(CommonMark).
            # 이스케이프하면 `\*` 가 글자로 그대로 보인다(실측: `=(B2-DATE(1970,1,1))\*86400000`).
            # 대신 내용보다 긴 백틱 울타리로 감싼다 — 내용에 백틱이 있어도 안전하다.
            longest = max((len(m) for m in re.findall(r"`+", text)), default=0)
            fence = "`" * (longest + 1)
            pad = " " if text.startswith("`") or text.endswith("`") else ""
            return f"{fence}{pad}{text}{pad}{fence}"
        text = _escape_text(text)
        if "bold" in marks:
            text = _emphasize(text, "**")
        if "italic" in marks:
            text = _emphasize(text, "*")
        href = _link_href(node)
        if href:
            lead = text[: len(text) - len(text.lstrip())]
            trail = text[len(text.rstrip()) :]
            text = f"{lead}[{text.strip()}]({href}){trail}"
        return text
    if t == "image":
        src = str(attrs.get("src") or "")
        out = f"![{attrs.get('alt') or ''}]({src})" if src else ""
        # 캡션은 노드가 아니라 **attrs 안**에 블록 트리로 달린다
        # (실측: image.attrs = ['alt','caption','height','mime','src','width']). 캡션은 글이다.
        cap = _inline(attrs.get("caption"), depth + 1).strip()
        return f"{out} {cap}".strip() if cap else out
    if t == "video":
        src = str(attrs.get("src") or "")
        return f"[영상]({src})" if src else ""
    if t == "emoji":
        # attrs.name 만 있는 잎이다(실측 739건). 폴백으로 흘리면 **통째로 사라진다.**
        name = str(attrs.get("name") or "").strip()
        return f":{name}:" if name else ""
    if t == "webPage":
        # 링크 카드. 제목·설명이 글이라 버리면 안 된다.
        #
        # ⚠️ `title` 이 먼저다. 실측 16건 전부 `title` 을 갖고 `name` 은 3건뿐인데, 그 3건의
        # `name` 은 전부 사이트명(`Channel.io`)이고 `title` 이 사람이 읽는 카드 제목이다
        # (`title='채널톡이 처음이신가요? 우선 이것부터 보세요!'`). `name` 을 먼저 쓰면
        # 링크 텍스트가 사이트명이 되고 제목 3건이 사라진다.
        href = str(attrs.get("href") or "")
        label = str(attrs.get("title") or attrs.get("name") or href or "링크").strip()
        site = str(attrs.get("name") or "").strip()
        desc = str(attrs.get("description") or "").strip()
        base = f"[{_escape_oneline(label)}]({href})" if href else _escape_oneline(label)
        # 사이트명이 제목과 다르면 그것도 글이다(출처 표시).
        tail = " ".join(x for x in (site if site and site != label else "", _escape_text(desc)) if x)
        return f"{base} {tail}".strip() if tail else base
    if t == "file":
        src = str(attrs.get("src") or "")
        name = _escape_oneline(str(attrs.get("name") or "첨부파일"))
        return f"[{name}]({src})" if src else name
    if t == "embed":
        src = str(attrs.get("src") or "")
        return f"[임베드]({src})" if src else ""
    return _inline(node.get("content"), depth + 1)


def _raw_text(node: Any, depth: int = 0) -> str:
    """이스케이프·마크업 없이 텍스트만 이어 붙인다. **코드 블록 전용.**

    펜스 안에서는 백슬래시가 글자다(CommonMark). `_inline` 을 쓰면 `1\\.` 처럼
    이스케이프가 그대로 보인다(실측: ALF 테스트 문서의 시나리오 코드 블록).
    """
    if depth > _MAX_DEPTH:
        return ""
    if isinstance(node, list):
        return "".join(_raw_text(n, depth + 1) for n in node)
    if not isinstance(node, dict):
        return ""
    attrs = node.get("attrs") if isinstance(node.get("attrs"), dict) else {}
    if node.get("type") == "plain":
        return str(attrs.get("text") or "")
    inner = _raw_text(node.get("content"), depth + 1)
    # 블록 경계에서 줄을 바꾼다(문단이 여러 개인 코드 블록).
    return f"{inner}\n" if node.get("type") in ("text", "paragraph") else inner


def _para(lines: list[str]) -> list[list[str]]:
    return [lines] if lines else []


def _blocks(node: Any, depth: int = 0, indent: str = "") -> list[list[str]]:
    """블록 노드 → **문단(줄 묶음) 목록.** 문단 하나는 사이에 빈 줄이 들어가지 않는다.

    `indent` 를 `depth` 와 따로 두는 이유 두 가지.

    ① 리스트 들여쓰기를 재귀 깊이로 계산하면 callout 처럼 한 겹 감싸인 안에서 4칸 이상이
       되어 **마크다운이 그걸 코드블록으로 렌더한다**(실측 `>       - 항목`).
    ② 단계당 2칸 고정도 틀리다. 중첩 블록은 **부모의 내용 열**에 맞춰야 하는데 그 열이
       마커 폭에 달려 있다 — `- ` 는 2, `1. ` 은 3 이다. 2칸 고정이면 번호 리스트 아래
       중첩이 부모 내용 열에 못 미쳐 **중첩으로 안 걸린다**(실측 데이터에 다수).
    그래서 `indent` 는 단계 수가 아니라 **이 블록의 내용이 시작하는 열(공백 문자열)** 이다.
    """
    if depth > _MAX_DEPTH:
        return []
    if isinstance(node, list):
        out: list[list[str]] = []
        for n in node:
            out.extend(_blocks(n, depth + 1, indent))
        return out
    if not isinstance(node, dict):
        return []
    t = node.get("type")
    attrs = node.get("attrs") if isinstance(node.get("attrs"), dict) else {}
    content = node.get("content")

    if t == "heading":
        level = attrs.get("level")
        hashes = _HEADING.get(level if isinstance(level, int) else 2, "##")
        line = _inline(content).strip()
        return _para([f"{hashes} {line}"]) if line else []

    if t in ("bullets", "bulletList", "orderedList"):
        ordered = t == "orderedList"
        lines: list[str] = []
        idx = 1
        for child in content or []:
            marker = f"{idx}." if ordered else "-"
            # 자식의 내용 열 = 내 열 + 마커 폭 + 공백 하나. (`- `=2, `1. `=3)
            child_indent = indent + " " * (len(marker) + 1)
            groups = _blocks(child, depth + 1, child_indent)
            if not any(g for g in groups):
                continue
            # 항목 안에 문단이 여러 개면 빈 줄로 가른다. 안 가르면 뒤 문단이 앞 문단에
            # lazy continuation 으로 붙는다. 단 **중첩 리스트 앞에는 넣지 않는다** —
            # 거기선 불필요하고 리스트를 느슨하게(<li><p>) 만들 뿐이다.
            flat: list[str] = []
            for gi, g in enumerate(groups):
                if gi and g and not _LIST_LINE.match(g[0]):
                    flat.append("")
                flat.extend(g)

            def _at(ln: str) -> str:
                """자식 줄을 child_indent 열에 맞춘다(중첩 리스트는 이미 맞춰져 있다).

                이게 없으면 항목 안의 **두 번째 문단이 0열**로 나와 리스트가 끊긴다
                (실측: `1. ...` 다음 문단이 0열 → 뒤따르는 `2.` 가 새 리스트가 된다).
                """
                if not ln:
                    return ""
                return ln if ln.startswith(child_indent) else child_indent + ln.lstrip()

            body = [_at(ln) for ln in flat]
            head = body[0][len(child_indent):]
            lines.append(f"{indent}{marker} {head}")
            lines.extend(body[1:])
            idx += 1
        # 리스트 전체가 **한 문단**이다. 항목 사이에 빈 줄이 들어가면 느슨한 리스트가 된다.
        return _para(lines)

    if t == "listItem":
        # 리스트 분기가 이미 자식 열을 계산해 넘겼다. 여기서 또 올리면 두 배로 밀린다.
        return _blocks(content, depth + 1, indent)

    if t == "callout" or t == "blockquote":
        groups = _blocks(content, depth + 1, indent)
        lines: list[str] = []
        for gi, g in enumerate(groups):
            if gi:
                lines.append(">")  # 인용 안에서 문단을 가른다
            lines.extend(f"> {ln}" if ln else ">" for ln in g)
        return _para(lines)

    if t in ("code", "codeBlock"):
        # 원문 그대로 담는다(이스케이프 금지 — 펜스 안에서는 백슬래시가 글자다).
        body = (_raw_text(content) or str(attrs.get("text") or "")).rstrip("\n")
        # 내용에 백틱 울타리가 있으면 더 긴 울타리로 감싼다.
        longest = max((len(m) for m in re.findall(r"^\s*(`{3,})", body, re.M)), default=0)
        fence = "`" * max(3, longest + 1)
        lang = str(attrs.get("language") or attrs.get("lang") or "").strip()
        # 펜스 안은 한 문단이어야 한다. 빈 줄이 끼면 코드가 쪼개진다.
        return _para([f"{fence}{lang}", *body.split("\n"), fence])

    if t in ("divider", "horizontalRule"):
        return _para(["---"])

    if t == "tableRow":
        cells = [" ".join(ln for g in _blocks(c, depth + 1, "") for ln in g).strip() for c in content or []]
        cells = [c for c in cells if c]
        # 마크다운 표로 복원하려면 헤더 구분행이 필요한데 블록만으로는 헤더를 모른다.
        # 행 단위로 ` | ` 로 이어 **행 연관만 지킨다**(지식 검색에는 그게 중요하다).
        return _para([" | ".join(cells)]) if cells else []

    if t == "table":
        lines = [ln for g in _blocks(content, depth + 1, indent) for ln in g]
        return _para(lines)

    if t in ("text", "paragraph", None):
        line = _inline(content if content is not None else node).strip()
        return _para([line]) if line else []

    if t in ("tableCell", "tableHeaderCell"):
        return _blocks(content, depth + 1, "")

    if t in ("plain", "image", "video", "emoji", "webPage", "file", "embed"):
        line = _inline(node).strip()
        return _para([line]) if line else []

    return _blocks(content, depth + 1, indent)


def blocks_to_markdown(body: Any) -> str:
    """아티클 `body`(블록 트리) → 마크다운. 모르는 블록도 텍스트는 보존한다."""
    groups = [g for g in _blocks(body) if any(ln.strip() for ln in g)]
    return "\n\n".join("\n".join(g) for g in groups).strip()


# ──────────────────────────────────────────────────────────────────────────────
# HTML → 마크다운
# ──────────────────────────────────────────────────────────────────────────────

# 채널톡 FAQ 답변이 허용하는 태그는 닫힌 집합이다: <div> <b> <i> <li> <ul> <pre> <a href>.
# **이 집합 중 하나가 실제로 보일 때만** HTML 로 취급한다. 바깥 `<` 하나로 판정하면
# `<환불 규정>을 확인하세요` 같은 평범한 한국어 본문이 꺾쇠째 삭제된다(실측).
_HTML_LIKE = re.compile(
    r"</?(?:div|p|br|b|strong|i|em|u|s|ul|ol|li|pre|code|a|h[1-6]|table|thead|tbody|tr|td|th|"
    r"blockquote|hr|img|span)\b[^>]*>",
    re.I,
)
# 줄바꿈을 넣어야 하는 닫는 블록 태그. 이게 없으면 제목이 다음 문단과, 표 셀이 서로 붙는다.
_CLOSE_BLOCK = re.compile(
    r"</\s*(?:div|p|ul|ol|pre|li|h[1-6]|tr|td|th|table|thead|tbody|blockquote)\s*>", re.I
)
_A_HREF = re.compile(r"""<a\b[^>]*\bhref\s*=\s*(?:["']([^"']+)["']|([^\s>]+))[^>]*>(.*?)</a\s*>""", re.I | re.S)
_ANY_TAG = re.compile(r"</?[A-Za-z][A-Za-z0-9]*\b[^>]*>")


def looks_like_html(raw: str) -> bool:
    """실제 HTML 태그가 보이는가. 꺾쇠만으로 판정하지 않는다."""
    return bool(_HTML_LIKE.search(raw or ""))


def html_to_markdown(raw: str) -> str:
    """HTML → 마크다운. 허용 집합(FAQ)과 임의 본문(bodyHtml) 양쪽에 쓴다.

    태그를 제거할 때 **HTML 태그 모양만** 지운다(`</?이름...>`). `[^>]+` 로 지우면
    `재고 < 3개 이면 품절 > 표시` 처럼 꺾쇠가 섞인 평문에서 글자가 사라진다.
    """
    s = raw or ""
    s = _A_HREF.sub(
        lambda m: f"[{_ANY_TAG.sub('', m.group(3)).strip()}]({m.group(1) or m.group(2)})", s
    )
    s = re.sub(r"<\s*br\s*/?\s*>", "\n", s, flags=re.I)
    s = re.sub(r"<\s*(b|strong)\b[^>]*>(.*?)<\s*/\s*\1\s*>", lambda m: _emphasize(m.group(2), "**"), s, flags=re.I | re.S)
    s = re.sub(r"<\s*(i|em)\b[^>]*>(.*?)<\s*/\s*\1\s*>", lambda m: _emphasize(m.group(2), "*"), s, flags=re.I | re.S)
    s = re.sub(r"<\s*li\b[^>]*>", "\n- ", s, flags=re.I)
    s = _CLOSE_BLOCK.sub("\n", s)
    s = _ANY_TAG.sub("", s)
    s = html.unescape(s)
    s = re.sub(r"[ \t]+\n", "\n", s)
    s = re.sub(r"\n{3,}", "\n\n", s)
    return s.strip()


# 이름 호환(예전 호출부·테스트). FAQ 답변 경로의 의미를 유지한다.
plainhtml_to_markdown = html_to_markdown


def article_body_markdown(article: dict) -> str:
    """아티클의 **본문만**. `body`(블록) 우선, 없으면 `bodyHtml` 폴백.

    제목을 섞지 않는 이유: "내용이 있나" 판정에 제목이 섞이면 제목만 있는 껍데기도 늘
    '내용 있음' 으로 통과한다(실측 버그).
    """
    body = article.get("body")
    md = blocks_to_markdown(body) if body else ""
    if not md:
        md = html_to_markdown(str(article.get("bodyHtml") or ""))
    return md


_HTML_TAGS = re.compile(r"<[^>]+>")


def body_text_coverage(article: dict) -> float | None:
    """블록(`body`)으로 뽑은 본문이 `bodyHtml` 의 글을 **얼마나 담았는지** 비율.

    왜 필요한가: 블록 어휘(타입 이름·attrs)는 스펙에 정의가 없어서 공개 도움말 실측으로
    맞췄다. 실제 Documents API 응답이 그 어휘와 다르면, 모르는 잎 블록은 폴백으로 흘러
    **텍스트가 조용히 사라진다**(이번 작업에서 emoji 739건·webPage 21건이 정확히 그랬다).
    `bodyHtml` 은 스펙에 `type: string` 이 박혀 있으니 교차 기준으로 쓸 수 있다.

    둘 다 있을 때만 재고, 없으면 `None`. 1.0 을 넘을 수 있다 — 블록 경로는 이미지 URL·
    `:emoji:` 숏코드·`[영상](url)` 라벨을 더 담기 때문이다. 그래서 **밑으로 벗어날 때만**
    문제다.
    """
    html = str(article.get("bodyHtml") or "")
    if not html or not article.get("body"):
        return None
    html_text = re.sub(r"\s+", "", html_unescape_text(html))
    if not html_text:
        return None
    block_text = re.sub(r"\s+", "", blocks_to_markdown(article.get("body")))
    return len(block_text) / len(html_text)


def html_unescape_text(raw: str) -> str:
    """HTML 에서 태그를 걷고 엔티티를 푼 **글만**. 순서가 중요하다 — 엔티티를 먼저 풀면
    `&lt;제목&gt;` 이 태그로 오인돼 지워진다(이번 작업에서 실제로 데인 지점이다)."""
    return html.unescape(_HTML_TAGS.sub(" ", raw or ""))


# 이 밑으로 떨어지면 블록 어휘가 어긋났다고 본다. 블록 경로가 더 많이 담는 게 정상이라
# 여유를 두고 0.9 로 둔다(0.9~1.0 구간의 정상 변동을 오경보로 만들지 않는다).
BODY_COVERAGE_FLOOR = 0.9


def article_content_markdown(article: dict) -> str:
    """적재 가치가 있는 부분(본문 + 요약). 제목·부제는 제외 — 판정 전용."""
    parts = [article_body_markdown(article)]
    summary = str(article.get("summary") or "").strip()
    if summary:
        parts.append(summary)
    return "\n\n".join(p for p in parts if p).strip()


def article_to_markdown(article: dict) -> str:
    """아티클 → 적재용 마크다운(제목·부제·요약·본문)."""
    # ⚠️ 제목·부제·요약도 **literal 텍스트**다. 본문(plain 블록)만 이스케이프하고 여기를
    # 빠뜨리면 같은 유실이 그대로 남는다(실측: 요약의 `# 중요` 가 인용 안 제목으로 승격돼
    # `#` 이 사라졌다). 1차에서 본문만 고쳐 놓고 '고쳤다' 고 주장한 지점이다.
    parts: list[str] = []
    title = str(article.get("title") or article.get("name") or "").strip()
    if title:
        parts.append(f"# {_escape_oneline(title)}")
    subtitle = str(article.get("subtitle") or "").strip()
    if subtitle:
        parts.append(f"_{_escape_oneline(subtitle)}_")
    summary = str(article.get("summary") or "").strip()
    if summary and summary != subtitle:
        # 요약은 여러 줄일 수 있다. 인용 블록이므로 줄마다 `> ` 를 붙인다.
        quoted = "\n".join(f"> {ln}" for ln in _escape_text(summary).split("\n"))
        parts.append(quoted)
    body = article_body_markdown(article)
    if body:
        parts.append(body)
    return "\n\n".join(p for p in parts if p).strip()


# ──────────────────────────────────────────────────────────────────────────────
# FAQ 일괄 다운로드 파일 파서 (JSONL / XLSX)
# ──────────────────────────────────────────────────────────────────────────────

# 공식 템플릿 열(도움말 문서에 표로 공개됨):
#   id(선택, 있으면 덮어쓰기) / language(필수) / question1(필수) /
#   question2~question11(선택) / answer(필수, plaintext|plainhtml) /
#   publishState(published|unpublished)
# 다운로드 시 "질문·답변만" 받을 수도 있어 열이 적게 올 수 있다. 그래서 꼭 필요한 열은
# question1·answer 둘로만 본다.
FAQ_QUESTION_KEYS = tuple(f"question{i}" for i in range(1, 12))
FAQ_REQUIRED_KEYS = ("question1", "answer")
_FAQ_ALIASES = {
    "faqid": "id",
    "faq_id": "id",
    "publishstate": "publishState",
    "publish_state": "publishState",
    "질문": "question1",
    "대표질문": "question1",
    "답변": "answer",
    "언어": "language",
    "상태": "publishState",
}


def _norm_key(k: str) -> str:
    s = str(k or "").strip()
    return _FAQ_ALIASES.get(s.lower().replace(" ", ""), s)


def _normalize_faq_row(raw: dict) -> dict:
    row = {_norm_key(k): v for k, v in raw.items()}
    questions = [str(row.get(k) or "").strip() for k in FAQ_QUESTION_KEYS]
    questions = [q for q in questions if q]
    answer_raw = str(row.get("answer") or "").strip()
    # 꺾쇠만 보고 HTML 로 단정하면 평문이 깎인다. 실제 태그가 보일 때만 변환한다.
    is_html = looks_like_html(answer_raw)
    # `answer` 는 **사람이 읽는 원문 그대로** 둔다(미리보기·진단에 쓴다).
    # `answer_md` 는 마크다운에 바로 끼울 수 있는 형태다 — HTML 이면 변환 결과,
    # 평문이면 이스케이프한 것. 둘을 갈라 두지 않으면 변환된 마크다운을 다시
    # 이스케이프해 `**교환**` 이 `\*\*교환\*\*` 로 깨진다.
    return {
        "id": str(row.get("id") or "").strip() or None,
        "language": str(row.get("language") or "").strip() or None,
        "questions": questions,
        "answer": html_to_markdown(answer_raw) if is_html else answer_raw,
        "answer_md": html_to_markdown(answer_raw) if is_html else _escape_text(answer_raw),
        "publishState": str(row.get("publishState") or "").strip() or None,
    }


# ── 입력 상한 ────────────────────────────────────────────────────────────────
# 고객이 넘긴 파일은 신뢰하지 않는다. 채널톡 FAQ 다운로드는 1회 최대 1만건이고(1만건
# XLSX 회귀 테스트가 이 상한에서 돈다), 상한은 그 2배 여유를 둔다. 넘으면 조용히 자르지
# 않고 ValidationError 로 거절한다 — 일부만 적재되면 "다 들어갔다" 로 오해한다.
MAX_FAQ_BYTES = 16 * 1024 * 1024  # 파일 자체(JSONL 원문 또는 XLSX 압축본)
MAX_FAQ_ROWS = 20_000  # JSONL 비어 있지 않은 줄 / XLSX 시트 행(헤더 1행은 별도 허용)
MAX_FAQ_COLUMNS = 256  # XLSX 열 인덱스 상한 — 조작된 셀 참조("ZZZZZZZZ1")로 거대한 범위를 만들지 못하게
MAX_XLSX_MEMBERS = 512  # zip 안 항목 수
MAX_XLSX_BYTES = 64 * 1024 * 1024  # zip 항목 압축 해제 크기 합(zip bomb 방어)
MAX_XLSX_SHARED_STRINGS = 1_000_000  # sharedStrings 항목 수(1만건×열 몇 개면 수만 개)
# 행(<row>)·공유 문자열(<si>) 하나 안의 하위 요소 수. 대상 요소의 자식은 그 요소가 닫힐
# 때까지 메모리에 남으므로, 한 <row> 안에 <c/> 수백만 개를 넣으면 스트리밍이어도 쌓인다.
# 정상 행은 열 256개 × (c, v 또는 is/t/서식 run 몇 개) 수준이다.
MAX_XLSX_NODES_PER_ITEM = 50_000
# XML 중첩 깊이. 열린 요소는 닫힐 때까지 스택에 남으므로 "<x>" 를 끝없이 여는 파일도 막는다.
# 정상 XLSX 는 worksheet/sheetData/row/c/is/r/t 수준(10 미만)이다.
MAX_XLSX_DEPTH = 64


def _too_many_rows() -> ValidationError:
    return ValidationError(
        f"FAQ 행이 {MAX_FAQ_ROWS:,}건을 넘습니다. 파일을 나눠서 가져와 주세요."
    )


def faq_is_published(row: dict) -> bool:
    """FAQ 행이 채널톡에서 **발행(published)** 상태인가. 값이 없거나 다르면 비공개로 본다(fail closed)."""
    return str(row.get("publishState") or "").strip().lower() == "published"


def faq_publish_state_missing(rows: Iterable[dict]) -> bool:
    """쓸 수 있는 FAQ 행 전부에 publishState 값이 없다 = 파일에 그 열이 없다("질문·답변만" 다운로드 등).
    이때는 모든 행이 비공개로 분류되므로 호출자가 사용자에게 **분명히** 알려야 한다."""
    rows = list(rows)
    return bool(rows) and not any(str(r.get("publishState") or "").strip() for r in rows)


def parse_faq_jsonl(text: str) -> tuple[list[dict], list[str]]:
    rows: list[dict] = []
    problems: list[str] = []
    seen = 0
    for n, line in enumerate(text.splitlines(), start=1):
        line = line.strip()
        if not line:
            continue
        seen += 1
        if seen > MAX_FAQ_ROWS:
            raise _too_many_rows()
        try:
            obj = json.loads(line)
        except ValueError:
            problems.append(f"{n}번째 줄: JSON 으로 읽히지 않습니다")
            continue
        if not isinstance(obj, dict):
            problems.append(f"{n}번째 줄: 객체가 아닙니다({type(obj).__name__})")
            continue
        rows.append(_normalize_faq_row(obj))
    return rows, problems


# ── XLSX: 의존성 없이 stdlib(zipfile + ElementTree)로 읽는다 ──────────────────
# openpyxl 을 쓰지 않는 이유: 이 패키지 런타임 의존성은 httpx 하나뿐이고 배포 클라이언트가
# 그 최소 의존성에 기대고 있다. FAQ 는 JSONL 로도 내려받을 수 있으니 XLSX 는 "고객이 이미
# xlsx 로 내렸을 때" 를 위한 편의 경로다.
_SSML = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
_RELNS = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}"


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def _col_index(ref: str, fallback: int) -> int:
    """셀 참조("A1", "AB12") → 0-기반 열 인덱스. `r` 은 ECMA-376 에서 **선택**이라
    빠진 파일이 실제로 있다 — 그때 전부 0열로 뭉개지 않고 등장 순서를 쓴다."""
    n = 0
    for ch in ref or "":
        if not ch.isalpha():
            break
        # `ch.upper()` 로 비교하면 "ß"→"SS" 처럼 두 글자가 돼 검사를 지나친다. 원문 그대로 본다.
        if not ("A" <= ch <= "Z" or "a" <= ch <= "z"):
            raise ValidationError("XLSX 셀 참조가 올바르지 않습니다(영문 열 이름이 아님).")
        n = n * 26 + (ord(ch.upper()) - 64)
        if n > MAX_FAQ_COLUMNS:
            raise _too_many_columns()
    idx = n - 1 if n else fallback
    # `r` 이 없는 셀은 등장 순서(fallback)로 열을 정하므로 그 경로도 같은 상한을 받는다.
    if idx >= MAX_FAQ_COLUMNS:
        raise _too_many_columns()
    return idx


def _too_many_columns() -> ValidationError:
    return ValidationError(
        f"XLSX 열이 {MAX_FAQ_COLUMNS}개를 넘습니다. 채널톡 FAQ 템플릿 양식 그대로인지 확인해 주세요."
    )


def _iter_parsed(z: zipfile.ZipFile, name: str, want) -> Iterable[ET.Element]:
    """zip 항목을 **스트리밍**으로 파싱하며 `want(tag)` 인 요소를 닫힐 때마다 넘긴다.

    `z.read()` + `ET.fromstring()` 은 쓰지 않는다. `read()` 는 압축을 한 번에 풀고 나서야
    선언 크기로 자르므로 크기를 속인 항목 하나로 수 GiB 를 쓰게 되고(리뷰 실측 ~2GiB),
    작은 요소 수천만 개짜리 XML 은 트리만으로 1GiB 가 된다. iterparse 는 고정 크기 청크로
    읽어(`read(n)` 은 압축 해제량도 n 으로 묶인다) 넘긴 요소·무관한 요소를 바로 부모에서
    떼어 내므로 트리가 쌓이지 않는다. 남는 것은 지금 열려 있는 대상 요소의 하위 요소뿐이고,
    그 수는 `MAX_XLSX_NODES_PER_ITEM` 으로 묶는다.

    소비하는 쪽은 `contextlib.closing` 으로 감싼다 — 중간에 예외로 빠져도 항목 파일을
    바로 닫게.
    """
    with z.open(name) as f:
        stack: list[ET.Element] = []
        inside = 0
        nodes = 0  # 지금 열린 대상 요소 안에서 시작된 하위 요소 수
        for event, el in ET.iterparse(f, events=("start", "end")):
            if event == "start":
                stack.append(el)
                if len(stack) > MAX_XLSX_DEPTH:
                    raise ValidationError(
                        f"XLSX XML 중첩이 {MAX_XLSX_DEPTH}단계를 넘습니다. 파일이 손상됐는지 확인하세요."
                    )
                if inside:
                    nodes += 1
                    if nodes > MAX_XLSX_NODES_PER_ITEM:
                        raise ValidationError(
                            f"XLSX 한 행(또는 문자열) 안의 요소가 {MAX_XLSX_NODES_PER_ITEM:,}개를 넘습니다. "
                            "파일이 손상됐는지 확인하세요."
                        )
                if want(el.tag):
                    if not inside:
                        nodes = 0
                    inside += 1
                continue
            stack.pop()
            if want(el.tag):
                inside -= 1
                yield el
            if inside == 0 and stack:
                stack[-1].remove(el)


def _shared_strings(z: zipfile.ZipFile) -> list[str]:
    if "xl/sharedStrings.xml" not in z.NameToInfo:
        return []
    out: list[str] = []
    with contextlib.closing(
        _iter_parsed(z, "xl/sharedStrings.xml", lambda tag: _local(tag) == "si")
    ) as items:
        for si in items:
            if len(out) >= MAX_XLSX_SHARED_STRINGS:
                raise ValidationError(
                    f"XLSX 공유 문자열이 {MAX_XLSX_SHARED_STRINGS:,}개를 넘습니다. "
                    "파일을 나누거나 JSONL 로 내려받아 주세요."
                )
            # <si> 안에 <t> 하나이거나, 서식이 섞이면 <r><t> 여러 개다.
            # <rPh>(후리가나)는 IME 왕복 뒤 엑셀이 끼워 넣는 발음 정보라 본문이 아니다.
            parts = []
            for child in si:
                if _local(child.tag) == "rPh":
                    continue
                parts.extend(t.text or "" for t in child.iter() if _local(t.tag) == "t")
            out.append("".join(parts))
    return out


def _sheet_paths_in_order(z: zipfile.ZipFile) -> list[str]:
    """워크북이 선언한 **시트 순서**로 경로를 돌려준다.

    파일명 숫자순(sheet1, sheet2…)은 워크북 순서와 다를 수 있다. 데이터가 sheet2.xml 에
    있는 내보내기 파일에서 조용히 0건이 나오던 원인이다.
    """
    # 워크북 관계·시트 선언은 모두 패키지 안 항목을 가리키므로 항목 수 상한을 넘을 수 없다.
    # 넘으면 조작된 파일이다 — 스트리밍이어도 dict·list 가 끝없이 커지지 않게 막는다.
    def _collect(name: str, want, pick) -> list:
        got: list = []
        with contextlib.closing(_iter_parsed(z, name, want)) as items:
            for el in items:
                if len(got) >= MAX_XLSX_MEMBERS:
                    raise ValidationError(
                        f"XLSX 워크북 선언이 {MAX_XLSX_MEMBERS}개를 넘습니다. 파일이 손상됐는지 확인하세요."
                    )
                got.append(pick(el))
        return got

    try:
        target = dict(_collect(
            "xl/_rels/workbook.xml.rels",
            lambda tag: _local(tag) == "Relationship",
            lambda r: (r.get("Id"), r.get("Target") or ""),
        ))
        sheet_rids = _collect(
            "xl/workbook.xml",
            lambda tag: tag == f"{_SSML}sheet",
            lambda el: el.get(f"{_RELNS}id") or "",
        )
    except (KeyError, ET.ParseError):
        sheet_rids = []
    ordered: list[str] = []
    if sheet_rids:
        names = set(z.namelist())
        for rid in sheet_rids:
            tgt = target.get(rid)
            if not tgt:
                continue
            path = tgt[1:] if tgt.startswith("/") else f"xl/{tgt.lstrip('./')}"
            if path in names:
                ordered.append(path)
    if ordered:
        # 두 <sheet> 가 같은 대상을 가리키면 같은 시트를 두 번 읽게 된다. 순서는 유지한다.
        return list(dict.fromkeys(ordered))
    # zip 은 같은 이름의 항목을 여러 번 담을 수 있다 — 한 번만 읽는다.
    names = list(dict.fromkeys(
        n for n in z.namelist() if n.startswith("xl/worksheets/sheet") and n.endswith(".xml")
    ))
    if not names:
        raise ValidationError("XLSX 안에 워크시트가 없습니다. 파일이 손상됐는지 확인하세요.")

    def key(n: str) -> int:
        m = re.search(r"sheet(\d+)\.xml$", n)
        return int(m.group(1)) if m else 0

    return sorted(names, key=key)


def _read_sheet_rows(z: zipfile.ZipFile, path: str, strings: list[str]) -> list[dict[int, str]]:
    rows: list[dict[int, str]] = []
    with contextlib.closing(
        _iter_parsed(z, path, lambda tag: tag == f"{_SSML}row")
    ) as items:
        for row in items:
            cells: dict[int, str] = {}
            pos = 0
            for c in row:
                if _local(c.tag) != "c":
                    continue
                ctype = c.get("t")
                v = next((e for e in c if _local(e.tag) == "v"), None)
                if ctype == "s":
                    try:
                        text = strings[int(v.text or "0")]
                    except (ValueError, IndexError, AttributeError):
                        text = ""
                elif ctype == "inlineStr":
                    text = "".join(t.text or "" for t in c.iter() if _local(t.tag) == "t")
                else:
                    text = (v.text or "") if v is not None else ""
                idx = _col_index(c.get("r") or "", pos)
                cells[idx] = text
                pos = idx + 1
            # 빈 행은 헤더 탐색·데이터 변환 모두 건너뛰므로 담지도, 세지도 않는다 — 서식만 남은
            # 빈 <row> 때문에 정상 파일이 상한에 걸리지 않게. 헤더 1행을 더해 허용하므로
            # 데이터 행 수 ≤ MAX_FAQ_ROWS 가 여기서 보장된다.
            if not cells:
                continue
            if len(rows) >= MAX_FAQ_ROWS + 1:
                raise _too_many_rows()
            rows.append(cells)
    return rows


_XLSX_READ_ERRORS: tuple[type[BaseException], ...] = (
    zipfile.BadZipFile,  # CRC 불일치 등
    zlib.error,  # 깨진 deflate 스트림
    EOFError,  # 압축 스트림이 중간에 끝남
    NotImplementedError,  # 지원하지 않는 압축 방식
    RuntimeError,  # 암호화된 항목(비밀번호 필요)
    OSError,  # bzip2 스트림 손상
    ET.ParseError,  # 깨진 XML
) + ((lzma.LZMAError,) if lzma is not None else ())


@contextlib.contextmanager
def _xlsx_read_errors():
    """zip 항목을 읽는 호출만 감싼다. 헤더 탐색·행 변환은 밖에 둬서, 변환 버그가
    "XLSX 손상" 안내로 가려지지 않게 한다. ValidationError 는 이 튜플에 없어 그대로 올라간다."""
    try:
        yield
    except _XLSX_READ_ERRORS as exc:
        # 선언 크기와 실제 내용이 어긋남(CRC 불일치), 깨진 deflate 스트림, 지원하지 않는
        # 압축 방식·암호화, 깨진 XML — 읽다가 나는 손상은 전부 같은 안내로 바꾼다.
        raise ValidationError(
            "XLSX 내부가 손상됐습니다. 채널톡에서 내린 원본 파일인지 확인하거나, "
            "JSONL 로 다시 내려받아 주세요."
        ) from exc


def parse_faq_xlsx(data: bytes) -> tuple[list[dict], list[str]]:
    """FAQ XLSX 를 읽는다. 헤더에 필수 열이 없으면 **조용히 0건을 내지 않고 보고한다.**"""
    problems: list[str] = []
    try:
        z = zipfile.ZipFile(io.BytesIO(data))
    except zipfile.BadZipFile as exc:
        raise ValidationError(
            "XLSX 로 읽히지 않습니다. 채널톡에서 내린 원본 파일인지 확인하거나, "
            "JSONL 로 다시 내려받아 주세요."
        ) from exc
    with z:
        # 항목을 하나라도 읽기 전에 중앙 디렉터리만 보고 거른다. `file_size` 는 파일이
        # 선언한 값이다. 스트리밍 읽기(`_iter_parsed`)는 선언 크기를 넘겨 풀지 않고 CRC
        # 불일치로 멈추므로, 이 합계가 실제로 풀리는 양의 상한이 된다.
        infos = z.infolist()
        if len(infos) > MAX_XLSX_MEMBERS:
            raise ValidationError(
                f"XLSX 안의 항목이 {MAX_XLSX_MEMBERS}개를 넘습니다. 채널톡에서 내린 원본 파일인지 확인해 주세요."
            )
        if sum(i.file_size for i in infos) > MAX_XLSX_BYTES:
            raise ValidationError(
                f"XLSX 압축을 풀면 {MAX_XLSX_BYTES // (1024 * 1024)}MiB 를 넘습니다. "
                "파일을 나누거나 JSONL 로 내려받아 주세요."
            )
        with _xlsx_read_errors():
            strings = _shared_strings(z)
            paths = _sheet_paths_in_order(z)
        rows: list[dict] = []
        tried: list[str] = []
        for path in paths:
            with _xlsx_read_errors():
                raw_rows = _read_sheet_rows(z, path, strings)
            # 헤더는 "필수 열이 실제로 있는 첫 행" 이다. 빈 셀만 있는 1행을 헤더로 삼으면
            # 모든 데이터 행이 {} 가 되어 0건이 나온다(실측). 빈 행은 `_read_sheet_rows` 가
            # 이미 걸러 낸다.
            header: list[str] = []
            start = 0
            for i, cells in enumerate(raw_rows):
                cand = [cells.get(j, "") for j in range(max(cells) + 1)]
                norm = {_norm_key(x) for x in cand if str(x).strip()}
                if all(k in norm for k in FAQ_REQUIRED_KEYS):
                    header, start = cand, i + 1
                    break
            tried.append(path)
            if not header:
                continue
            for cells in raw_rows[start:]:
                obj = {header[i]: cells.get(i, "") for i in range(len(header)) if str(header[i]).strip()}
                if any(str(x).strip() for x in obj.values()):
                    rows.append(_normalize_faq_row(obj))
            break
        else:
            problems.append(
                "필수 열(question1·answer)이 있는 헤더 행을 찾지 못했습니다"
                f"(시트 {len(tried)}개 확인). 채널톡 FAQ 템플릿 양식 그대로인지 확인하거나 "
                "JSONL 로 내려받아 주세요."
            )
    return rows, problems


def parse_faq_export(path: str) -> tuple[list[dict], list[str]]:
    """고객이 내린 FAQ 파일(JSONL/XLSX) → 정규화된 행 + 문제 목록.

    확장자가 아니라 **내용**으로 형식을 가른다 — 고객이 파일명을 바꿔 보내는 일이 흔하다.
    """
    if not path or not os.path.isfile(path):
        raise ValidationError(f"FAQ 파일을 찾을 수 없습니다: {path!r}")
    with open(path, "rb") as f:
        data = f.read(MAX_FAQ_BYTES + 1)
    if len(data) > MAX_FAQ_BYTES:
        raise ValidationError(
            f"FAQ 파일이 {MAX_FAQ_BYTES // (1024 * 1024)}MiB 를 넘습니다. 파일을 나눠서 가져와 주세요."
        )
    if not data.strip():
        raise ValidationError(f"FAQ 파일이 비어 있습니다: {path!r}")
    if data[:2] == b"PK":  # zip = xlsx
        return parse_faq_xlsx(data)
    try:
        text = data.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        raise ValidationError(
            "FAQ 파일을 UTF-8 로 읽을 수 없습니다. 채널톡에서 내린 JSONL/XLSX 원본을 그대로 주세요."
        ) from exc
    return parse_faq_jsonl(text)


# 지식 소스 하나의 상한. 채널톡 FAQ 는 1회 최대 1만건이고, 1만건을 한 문서로 묶으면
# 3.5MB 마크다운 한 덩이가 된다(실측) — 적재·청크·검색 모두에 나쁘다.
FAQ_CHARS_PER_SOURCE = 200_000


def faq_to_markdown(rows: Iterable[dict], *, title: str = "FAQ") -> str:
    """FAQ 행들 → 하나의 마크다운 문서(단일 문서 버전. 분할은 `faq_to_documents`)."""
    docs = faq_to_documents(rows, title=title, max_chars=0)
    return docs[0][1] if docs else ""


def faq_to_documents(
    rows: Iterable[dict], *, title: str = "FAQ", max_chars: int = FAQ_CHARS_PER_SOURCE
) -> list[tuple[str, str]]:
    """FAQ 행들 → `[(문서제목, 마크다운)]`. `max_chars` 를 넘으면 여러 문서로 나눈다.

    FAQ 를 건당 소스로 쪼개면 수천 개 소스가 생겨 관리가 불가능하고, 전부 한 덩이로 묶으면
    소스 하나가 수 MB 가 된다. 그 사이를 택한다.

    추가질문(question2~11)은 같은 답을 가리키는 동의어라 한 줄로 함께 싣는다 — 검색
    재현율에 직접 기여한다.
    """
    entries: list[str] = []
    for r in rows:
        qs = r.get("questions") or []
        if not qs or not r.get("answer"):
            continue
        # 질문은 제목 줄에 들어가므로 한 줄로 접고 이스케이프한다.
        block = [f"## {_escape_oneline(qs[0])}"]
        if len(qs) > 1:
            block.append("비슷한 질문: " + " / ".join(_escape_oneline(q) for q in qs[1:]))
        # answer_md 가 마크다운용이다. `answer`(원문)를 쓰면 평문이 렌더러에 먹힌다.
        # ⚠️ 폴백도 반드시 이스케이프한다. `_normalize_faq_row` 를 거치지 않은 행
        # (이 함수는 공개 API 다)이 오면 폴백이 **이 수정을 조용히 되돌린다**.
        block.append(str(r.get("answer_md") or _escape_text(str(r.get("answer") or ""))))
        entries.append("\n\n".join(block))
    if not entries:
        return []
    if max_chars <= 0:
        return [(title, "\n\n".join([f"# {title}", *entries]).strip())]

    out: list[tuple[str, str]] = []
    cur: list[str] = []
    size = 0
    for e in entries:
        if cur and size + len(e) > max_chars:
            out.append((title, cur))  # 제목은 아래에서 번호를 붙인다
            cur, size = [], 0
        cur.append(e)
        size += len(e)
    if cur:
        out.append((title, cur))
    total = len(out)
    docs: list[tuple[str, str]] = []
    for i, (_, chunk) in enumerate(out, start=1):
        name = title if total == 1 else f"{title} ({i}/{total})"
        docs.append((name, "\n\n".join([f"# {name}", *chunk]).strip()))
    return docs
