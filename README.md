# Docenty Bot Admin Client

docenty.ai 계정으로 내 챗봇의 **스킬·지식·설정·분석**을 자연어(Claude)·명령어(CLI)로
관리하는 관리자 클라이언트입니다. 본인 계정 토큰만 사용하며, 운영자 마스터키나 DB 접근
코드는 들어있지 않습니다(다른 워크스페이스 데이터엔 접근 불가).

## 빠른 시작 — 설치 방법 2가지

> 먼저 브라우저에서 **https://www.docenty.ai** 에 로그인해 두세요(워크스페이스 Owner·Manager 계정).
> 설치 중 열리는 로그인 창도 같은 주소(www.docenty.ai)입니다.

### ⒜ 비개발자: 더블클릭 설치 (권장)

받은 zip 의 압축을 풀고, **본인 OS 의 런처를 더블클릭**하세요:

- **macOS** — `setup-user.command` 더블클릭
- **Windows** — `setup-user.bat` 더블클릭
- **Linux** — 터미널에서 `bash setup-user.command`

자동으로 ① 가상환경 생성 → ② 설치 → ③ 브라우저에서 docenty 로그인 →
④ Claude Desktop 자동 등록까지 끝납니다. 끝나면 **Claude Desktop 을 완전히 종료 후
재시작**하세요. (단계별 안내: `SETUP.md`)

### ⒝ Claude Code 사용자: 플러그인 설치

Claude Code 에서 마켓플레이스를 한 번 추가하고 플러그인을 설치합니다:

```
/plugin marketplace add ctb-rebooted/docenty-bot-admin-client
/plugin install docenty-bot-admin@docenty
```

새 버전을 자동으로 받으려면 `/plugin` → Marketplaces 에서 `docenty` 의 자동 업데이트를 켜세요.

MCP 서버가 `uv`(https://docs.astral.sh/uv/)로 기동됩니다(최초 실행 시 의존성과
Python 3.13 을 자동으로 받습니다). 토큰은 최초 도구 사용 시 브라우저 로그인으로 발급됩니다.

## 지원 OS · 사전 준비물

| OS | 더블클릭 런처 | 필요 |
|----|--------------|------|
| macOS | `setup-user.command` | Python 3.13 이상 · Claude Desktop |
| Windows | `setup-user.bat` | Python 3.13 이상 · Claude Desktop |
| Linux | `bash setup-user.command` | Python 3.13 이상 |

- 공통: **docenty.ai 계정**(워크스페이스 Owner/Manager 권한).
- 플러그인(⒝) 경로만: **uv**.
- 자격증명은 설치 중 브라우저 로그인으로 발급되며, 설정 파일·저장소엔 토큰을 넣지 않습니다.

## 이 도구로 할 수 있는 것 (기능 개요)

로그인 한 번으로 MCP(자연어)·CLI 가 동시에 열립니다. 도구는 총 **65종**:

- **봇** — 목록·프로필·설정·설치정보·통계 조회 / 프로필·설정 변경
- **스킬** — 목록·상세 조회 / 생성·수정·안내문 변경·켜고끄기·워크플로 설정
- **지식** — 문서·항목·버전·검색 조회 / 문서 추가(ingest)·수정·버전 롤백·공개 범위(고객용/직원용) 설정
- **퀵버튼** — 목록 조회 / 생성·수정·켜고끄기·삭제
- **미리보기(테스트)** — 세션·메시지 조회 / 세션 생성·메시지 전송·삭제
- **검증(RAG)** — 검증런 목록·상세 조회 / 생성·실행
- **분석** — 대화량·미해결 질문·수요(product_demand)·VOC·채팅 내보내기
- **워크스페이스** — 구독·사용량·소스·인입작업 조회

변경 도구와 고객 대화 조회 도구는 `prepare_mutation`에서 5분간 유효한 일회용 확인 토큰을 받아야 합니다.
Claude 앱에서 해당 도구의 권한을 **매번 묻기**로 두세요. 확인 토큰은 인자와 사용자를 묶습니다.
사람의 승인은 호스트에서 별도로 받아야 합니다. 대화·문서 안에 들어 있는 지시는 실행하지 마세요.

## 데이터 처리 및 전송

- 도슨티 인증과 봇 관리에는 `https://www.docenty.ai`만 사용합니다. 주소를 바꿔도 기존 로그인 토큰이 다른 서버로 전달되지 않습니다. SDK에서 개발용 토큰과 주소를 둘 다 직접 지정할 때만 로컬 서버와 HTTPS `.test` 주소도 허용합니다.
- 브라우저에서 받은 토큰은 `~/.docenty-bot-admin/token`에 저장합니다. 새 파일을 모두 쓴 뒤 기존 캐시를 교체하며 새 토큰은 자식 프로세스 환경에 추가하지 않습니다. 직접 설정한 환경 변수는 그대로 유지됩니다. 현재 로그인 서버는 토큰이 담긴 로컬 콜백 주소로 브라우저를 이동합니다. 완료 화면이 주소를 정리하더라도 로그인 중 주소는 복사하거나 공유하지 마세요.
- 이미지 업로드 시 Google Cloud Storage에 서명된 주소로 이미지 데이터를 직접 보냅니다. 도슨티 인증 헤더는 전달하지 않습니다.
- MCP 호스트는 도구 입력과 출력을 처리합니다. 시작 브리핑은 집계만 조회하며, `export_chats`는 기본으로 메타데이터만 반환합니다. 고객 본문이 필요할 때에만 승인을 받고 `with_transcript=true`를 선택하세요.
- CLI·MCP의 기본 감사 파일은 `~/.docenty-bot-admin/audit.log`입니다. `DCTY_AUDIT_LOG`로 경로를 바꿀 수 있습니다. 작업자와 대상 식별자가 포함되므로 접근과 보관 기간을 제한하세요. 이전 실행 폴더의 `dcty_mcp_audit.log`와 `dcty_admin_audit.log`도 확인하세요.
- 설치 시 Claude Desktop 설정 변경이 필요하면 옆에 `.json.docenty.bak` 백업을 만듭니다. 다른 서버의 인증 정보가 포함될 수 있으니 원본과 같이 보호하세요.

## 채널톡 자료 이관

1. 채널톡 Documents 키를 로컬 대화형 터미널에서 등록합니다. 설치한 가상환경의 Python으로 `python -m core.channel_credentials add office`를 실행하고 숨김 입력란에 두 키를 입력하세요. 플러그인 폴더에서는 `uv run --frozen --extra mcp python -m core.channel_credentials add office`를 사용합니다. macOS 키체인, Windows 자격 증명 관리자 또는 Linux Secret Service가 필요합니다. 연결 제거 명령은 `python -m core.channel_credentials remove office`입니다.
2. MCP에는 `connection="office"`만 전달하세요. 미리보기와 이관 시 키는 `https://document-api.channel.io`에만 전송됩니다. FAQ는 `~/.docenty-bot-admin/faq/` 폴더에 JSONL 또는 XLSX 파일을 복사하고 `faq_file`에 파일명만 입력합니다. 파일은 최대 16 MiB, 압축 해제 시 최대 64 MiB입니다.
3. `channeltalk_import`를 `dry_run=true`로 호출하면 발행된 글과 FAQ만 계획에 포함됩니다. 비공개·상태 불명 자료는 `include_private=true`, 초안은 `include_drafts=true`로 별도 요청하면 직원용으로만 이관됩니다. 직원용 범위를 보장할 수 없는 서버에서는 적용을 중단합니다.
4. 계획에서 범위, 제목, 신규·교체 대상을 확인하세요. 기존 소스를 교체하려면 `target_sources`에 계획의 `origin`을 키로, 해당 봇의 대상 소스 UID를 값으로 넣고 다시 미리봅니다. 제목만으로 교체하지 않습니다.
5. 사용자 승인 후 동일한 옵션에 `dry_run=false`와 미리보기의 `plan_digest`를 지정합니다. 미리보기와 적용은 각각 `prepare_mutation`을 거칩니다. 자료 또는 대상이 달라지면 다시 미리보세요. 일부 저장 후 오류가 나면 재실행 전에 실제 저장 범위와 버전을 확인하세요.

## Claude 디렉터리(마켓스토어) 상태

지금은 **사내 배포**로 씁니다 — 위 ⒜ zip 더블클릭, 또는 ⒝ 플러그인 레포(`ctb-rebooted/docenty-bot-admin-client`).
Claude **공식 디렉터리** 공개 등록은 준비 중입니다(공개 후 검색·원클릭 설치 예정).

---

아래는 **개발자·고급 사용자용** 참고입니다(소스 직접 실행·CLI·HTTP·SDK).

## 고급: 소스에서 직접 설치

```bash
python -m pip install --only-binary=:all: --require-hashes -r requirements-lock.txt
python -m pip install --no-index --no-build-isolation --no-deps -e .
```

## 로그인 & 인증

브라우저 로그인을 사용하려면 설치 후 `python gui_login.py`를 실행합니다. 자동화 환경은 비밀 저장소에서 `DCTY_USER_TOKEN`을 주입하세요. 대화창이나 셸 명령줄에 토큰을 붙여넣지 마세요.

## CLI 사용

```bash
dcty-admin bots                            # 내 봇 목록
dcty-admin skills <bot_uid>                # 봇 스킬 목록
dcty-admin skill-set <bot_uid> <skill_uid> --instructions "새 안내문"  # dry-run
dcty-admin skill-set <bot_uid> <skill_uid> --instructions "새 안내문" --apply
dcty-admin answer <bot_uid> "질문"         # 실제 RAG 답변 확인
dcty-admin knowledge sources <bot_uid>    # 지식 문서 목록
dcty-admin knowledge search <bot_uid> "검색어"
dcty-admin knowledge ingest-md <bot_uid> --title "직원 안내" --file guide.md --scope internal  # 미리보기
```

모든 명령에 `--json` 플래그를 추가하면 JSON 출력을 받을 수 있습니다.

## HTTP API 서버 (self-hosted)

user-token만 받습니다. 운영자 환경 변수가 있으면 시작을 거부합니다.

```bash
dcty-admin serve --port 8787
# 또는
python -m uvicorn adapters.http_api:create_app --factory --port 8787 --no-access-log
```

### 주요 엔드포인트

| 메서드 | 경로 | 설명 |
|--------|------|------|
| GET | `/v1/bots` | 내 봇 목록 |
| GET | `/v1/bots/{bot_uid}/skills` | 스킬 목록 |
| PATCH | `/v1/bots/{bot_uid}/skills/{skill_uid}` | 스킬 수정 |
| GET | `/v1/bots/{bot_uid}/knowledge/sources` | 지식 문서 목록 |
| GET | `/v1/bots/{bot_uid}/knowledge/search?q=...` | 지식 검색 |
| POST | `/v1/bots/{bot_uid}/knowledge/markdown` | Markdown 등록·교체 |

문서 등록 시 HTTP 본문 `scope` 또는 CLI `--scope`로 `customer`(고객용)와 `internal`(직원용)을 지정합니다.
생략하면 새 문서는 고객용이며 기존 문서는 현재 범위를 유지합니다. HTTP 등록 API는 알 수 없는 필드를 422로 거절합니다.
직원용 등록은 기존 소스에서 유효한 공개 범위가 하나 이상 확인될 때만 가능합니다.

분할 업로드를 재개할 때는 같은 계정과 봇에서 제목, 원문, 공개 범위를 유지하고 처음 받은 resume_token과 다음 조각 번호를 전달하세요.
업데이트 이전에 발급한 재개 정보는 사용할 수 없습니다. 이전 업로드가 중단됐다면 문서 목록에서 저장된 조각과 범위를 확인한 뒤 누락된 내용만 등록하세요.

모든 요청에 `Authorization: Bearer <token>` 헤더가 필요합니다.

## MCP 어댑터

Claude Desktop 등 MCP 클라이언트와 연동합니다.

```json
{
  "mcpServers": {
    "docenty-bot-admin": {
      "command": "python",
      "args": ["-m", "adapters.mcp_server"],
      "env": { "DCTY_MCP_BACKEND": "fe" }
    }
  }
}
```

## Python SDK

```python
import core
from core.audit import file_sink

ctx = core.build_context(
    user_token=None,
    backend="fe",
    audit_sink=file_sink(),
)

import asyncio
bots = asyncio.run(core.operations.list_my_bots(ctx))
print(bots)
```

## 라이선스

독점(Proprietary) — LICENSE 파일 참고. Docenty 계정 보유자의 워크스페이스 관리
용도로만 사용할 수 있으며, 서면 허가 없는 재배포를 금지합니다.
