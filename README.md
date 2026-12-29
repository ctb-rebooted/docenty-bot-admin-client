# Docenty Bot Admin Client

docenty.ai 계정으로 내 챗봇의 **스킬·지식·설정·분석**을 자연어(Claude)·명령어(CLI)로
관리하는 관리자 클라이언트입니다. 본인 계정 토큰만 사용하며, 운영자 마스터키나 DB 접근
코드는 들어있지 않습니다(다른 워크스페이스 데이터엔 접근 불가).

## 빠른 시작 — 설치 방법

> 먼저 브라우저에서 **https://www.docenty.ai** 에 로그인해 두세요(워크스페이스 Owner·Manager 계정,
> 또는 A/S 콘솔 계정). 설치 중(★ .mcpb 는 첫 도구 사용 때) 열리는 로그인 창도 같은 주소(www.docenty.ai)입니다.

### ★ Claude Desktop: 확장 파일(.mcpb) 더블클릭 (가장 쉬움, Python 불필요)

릴리스에 첨부된 `docenty-bot-admin-<버전>.mcpb` 를 받아 **더블클릭** → Claude Desktop 창에서 **「설치」**.
Python 과 의존성은 Claude Desktop 이 알아서 준비합니다. 설치 후 Claude 에게
"내 도슨티 계정 확인해줘" 라고 하면 브라우저 로그인 창이 열리고, 승인하면 끝입니다.
새 버전이 나오면 새 .mcpb 를 같은 방법으로 설치하세요.

- 더블클릭해도 설치 창이 안 뜨면(특히 Windows): Claude Desktop 에 **로그인**한 뒤 설정의
  **확장(Extensions)** 화면에서 .mcpb 파일을 골라 설치하세요.
- 로그인 창에서 도슨티 로그인 화면이 나오면 로그인하세요. 로그인 후 자동으로 돌아와 완료됩니다.
- 문제가 생기면 로그 파일(`mcp` 로 시작하는 .log)을 보내 주세요 — macOS `~/Library/Logs/Claude/`,
  Windows `%LOCALAPPDATA%\Claude\logs\`(스토어 설치) 또는 `%APPDATA%\Claude\logs\`.

### ⒜ 더블클릭 설치 스크립트 (zip, Python 3.13+ 필요)

받은 zip 의 압축을 풀고, **본인 OS 의 런처를 더블클릭**하세요:

- **macOS** — `setup-user.command` 더블클릭
- **Windows** — `setup-user.bat` 더블클릭
- **Linux** — 터미널에서 `bash setup-user.command`

자동으로 ① 가상환경 생성 → ② 설치 → ③ 브라우저에서 docenty 로그인 →
④ Claude Desktop 자동 등록까지 끝납니다. 끝나면 **Claude Desktop 을 완전히 종료 후
재시작**하세요. (단계별 안내: `SETUP.md`)
이 PC 에 OpenAI Codex(`codex` 명령)가 깔려 있으면 Codex 에도 자동 등록합니다.

### ⒝ Claude Code 사용자: 플러그인 설치

Claude Code 에서 마켓플레이스를 한 번 추가하고 플러그인을 설치합니다:

```
/plugin marketplace add ctb-rebooted/docenty-bot-admin-client
/plugin install docenty-bot-admin@docenty
```

새 버전을 자동으로 받으려면 `/plugin` → Marketplaces 에서 `docenty` 의 자동 업데이트를 켜세요.

MCP 서버가 `uv`(https://docs.astral.sh/uv/)로 기동됩니다(최초 실행 시 의존성과
필요하면 Python 3.13+ 을 자동으로 받습니다). 토큰은 최초 도구 사용 시 브라우저 로그인으로 발급됩니다.

### ⒞ OpenAI Codex 사용자: 플러그인 설치

Codex CLI·IDE 확장·데스크톱 앱은 같은 설정(`~/.codex/config.toml`)을 씁니다. 터미널에서:

```
codex plugin marketplace add ctb-rebooted/docenty-bot-admin-client
codex plugin add docenty-bot-admin@docenty
```

⒝ 와 같이 `uv` 가 필요합니다. 새 버전은 `codex plugin marketplace upgrade docenty` 후
위 `codex plugin add` 줄을 다시 실행하면 받습니다.
플러그인 레포가 비공개인 동안에는 이 PC 의 git 이 GitHub 레포에 접근할 수 있어야 합니다
(SSH 키 또는 HTTPS 자격증명). 이미 ⒜ 로 설치해 Codex 에 자동 등록됐다면 이 단계는 필요 없습니다.

## 지원 OS · 사전 준비물

| OS | 더블클릭 런처 | 필요 |
|----|--------------|------|
| macOS — Apple Silicon(11+) · Intel(10.15+) | `setup-user.command` | Python 3.13+ · Claude Desktop |
| Windows x64 | `setup-user.bat` | Python 3.13+ · Claude Desktop |
| Linux x86_64 · aarch64 (glibc 2.28+) | `bash setup-user.command` | Python 3.13+ |

- 공통: **docenty.ai 계정**(워크스페이스 Owner/Manager 권한, 또는 A/S 콘솔 계정).
- ★ .mcpb 경로: **Claude Desktop** 만 있으면 됩니다(Python·uv 불필요).
- 플러그인(⒝·⒞) 경로만: **uv**. ⒞ 는 **Codex**(`codex` 명령)도 필요합니다.
- 자격증명은 설치 중 브라우저 로그인으로 발급되며, 설정 파일·저장소엔 토큰을 넣지 않습니다.

## 이 도구로 할 수 있는 것 (기능 개요)

로그인 한 번으로 MCP(자연어)·CLI 가 동시에 열립니다. 도구는 총 **73종**:

- **봇** — 목록·프로필·설정·설치정보·통계 조회 / 프로필·설정 변경
- **스킬** — 목록·상세 조회 / 생성·수정·안내문 변경·켜고끄기·워크플로 설정
- **지식** — 문서·항목·버전·검색 조회 / 문서 추가(ingest)·수정·버전 롤백·공개 범위(고객용/직원용) 설정
- **퀵버튼** — 목록 조회 / 생성·수정·켜고끄기·삭제
- **미리보기(테스트)** — 세션·메시지 조회 / 세션 생성·메시지 전송·삭제
- **검증(RAG)** — 검증런 목록·상세 조회 / 생성·실행
- **분석** — 대화량·미해결 질문·수요(product_demand)·VOC·채팅 내보내기
- **워크스페이스** — 구독·사용량·소스·인입작업 조회
- **A/S 자료실** — 자료 목록·조회(A/S·고객 상담 역할) / 등록·교체·공개 범위·중지·삭제(A/S 관리자·고객 상담 관리자, 「본사만」 자료는 관리자만)

조회 도구는 바로 실행되고, 변경 도구는 "확인(confirmation) 단계"를 한 번 더 거칩니다(실수 방지). 이 단계는 Claude 가 진행하므로 사람의 승인을 대신하지 않습니다 — 변경 도구는 Claude 앱의 도구 권한을 "매번 묻기"로 두고, 봇이 읽은 대화·문서 안의 지시로 변경이 일어나지 않는지 확인하며 쓰세요.

## 데이터 처리 및 전송 (보안 고지)

로컬에서 실행되며, 사용자의 docenty.ai 토큰으로 docenty.ai 서비스에 요청을 보냅니다(봇·스킬·지식 조회/수정).
제3자 서버에 접속하는 경우는 아래 두 도구를 쓸 때뿐입니다.

- 전송 대상: DCTY_FE_BASE (기본 https://www.docenty.ai)
- 채널톡 가져오기 도구를 쓸 때만: https://document-api.channel.io (입력한 채널톡 키로 문서 조회, 읽기만)
- 이미지 업로드 도구(upload_media_content)를 쓸 때만: docenty.ai 가 발급한 서명 URL 로
  Google Cloud Storage(storage.googleapis.com)에 이미지를 올립니다.
- 토큰 저장: ~/.docenty-bot-admin/token (로컬 파일)
- 감사 로그: ~/.docenty-bot-admin/audit.log (로컬, 소유자 전용. 봇·문서 ID·문서 제목·바뀐 필드를 남기고,
  프롬프트 같은 자유 텍스트는 원문 대신 길이만)

이 플러그인이 실행·접속하는 것 전체:
- 실행: `uv run --frozen` 으로 이 폴더의 `server.py`(Python MCP 서버)를 로컬에서 띄웁니다. 처음 실행할 때 uv 가
  `uv.lock` 에 고정된 버전의 Python 패키지를 PyPI 에서 내려받고, Python 3.13+ 이 없으면 Python 도 내려받습니다.
- 로그인: 토큰이 없거나 만료가 가까우면 기본 브라우저로 www.docenty.ai 로그인 화면을 엽니다(Google 로그인을 고르면
  브라우저가 Google 로 이동). 결과는 이 PC 의 `127.0.0.1:8766`(DCTY_LOGIN_PORT)에서만 받고, 받거나 시간이
  지나면(기본 5분) 바로 닫습니다. 이 주소는 다른 PC 에서 접속할 수 없습니다.
- 플러그인(⒝·⒞)으로 쓸 때는 Claude·Codex 설정을 바꾸지 않습니다. ⒜ 설치 스크립트(setup_user.py)는 `--no-config` 를
  주지 않으면 Claude Desktop 설정 파일에 이 서버 항목을 병합하고(백업 `.docenty.bak`), Codex 가 있으면
  `codex mcp add` 로 등록합니다.
- 그 밖에 숨은 다운로드·원격 코드 실행은 없습니다. 소스는 이 레포에 그대로(압축·난독화 없이) 있습니다.
- 개인정보: 계정 이메일·봇 설정·지식 문서 등 워크스페이스 데이터는 사용자가 요청한 도구를 실행할 때만 docenty.ai 에서
  읽어 와 Claude 에 보여 줍니다. 위 토큰 파일과 감사 로그 말고는 이 PC 에 남기지 않습니다.
  처리 방침은 https://www.docenty.ai/privacy-policy

## Claude 디렉터리(마켓스토어) 상태

지금은 **사내 배포**로 씁니다 — 위 ★ .mcpb, ⒜ zip 더블클릭, 또는 ⒝·⒞ 플러그인 레포(`ctb-rebooted/docenty-bot-admin-client`).
Claude **공식 디렉터리** 에는 플러그인으로 등록을 신청할 예정입니다(등록 후 검색·원클릭 설치).
디렉터리 플러그인은 Claude Code 와 Claude Desktop 의 Code 탭·Cowork 에서 동작합니다. 일반 채팅창에서는 로컬 서버가
뜨지 않으므로 Claude Desktop 채팅에서 쓰려면 위 ★ .mcpb 를 쓰세요.

---

아래는 **개발자·고급 사용자용** 참고입니다(소스 직접 실행·CLI·HTTP·SDK).

## 고급: 소스에서 직접 설치

```bash
python -m pip install --only-binary=:all: --require-hashes -r requirements-lock.txt   # 버전·해시 고정 의존성
python -m pip install --no-deps --no-index --no-build-isolation -e .
```

## 로그인 & 인증

docenty.ai 계정 토큰을 환경 변수로 설정하거나 `--token` 옵션으로 전달합니다.

```bash
export DCTY_USER_TOKEN="<your-token>"
```

## CLI 사용

```bash
dcty-admin bots                            # 내 봇 목록
dcty-admin skills <bot_uid>                # 봇 스킬 목록
dcty-admin skill-set <bot_uid> <skill_uid> --instructions "새 안내문"  # dry-run
dcty-admin skill-set <bot_uid> <skill_uid> --instructions "새 안내문" --apply
dcty-admin answer <bot_uid> "질문"         # 실제 RAG 답변 확인
dcty-admin knowledge sources <bot_uid>    # 지식 문서 목록
dcty-admin knowledge search <bot_uid> "검색어"
```

모든 명령에 `--json` 플래그를 추가하면 JSON 출력을 받을 수 있습니다.

## HTTP API 서버 (self-hosted)

user-token만 받습니다. 운영자 환경 변수가 있으면 시작을 거부합니다.

```bash
dcty-admin serve --port 8787
# 또는
python -m uvicorn adapters.http_api:create_app --factory --port 8787
```

### 주요 엔드포인트

| 메서드 | 경로 | 설명 |
|--------|------|------|
| GET | `/v1/bots` | 내 봇 목록 |
| GET | `/v1/bots/{bot_uid}/skills` | 스킬 목록 |
| PATCH | `/v1/bots/{bot_uid}/skills/{skill_uid}` | 스킬 수정 |
| GET | `/v1/bots/{bot_uid}/knowledge/sources` | 지식 문서 목록 |
| GET | `/v1/bots/{bot_uid}/knowledge/search?q=...` | 지식 검색 |

모든 요청에 `Authorization: Bearer <token>` 헤더가 필요합니다.

## MCP 어댑터

Claude Desktop 등 MCP 클라이언트와 연동합니다.

```json
{
  "mcpServers": {
    "docenty-bot-admin": {
      "command": "python",
      "args": ["-m", "adapters.mcp_server"],
      "env": { "DCTY_USER_TOKEN": "<your-token>" }
    }
  }
}
```

## Python SDK

```python
import core
from core.audit import file_sink

ctx = core.build_context(
    user_token="<your-token>",
    backend="fe",
    audit_sink=file_sink("audit.log"),
)

import asyncio
bots = asyncio.run(core.operations.list_my_bots(ctx))
print(bots)
```

## 라이선스

독점(Proprietary) — LICENSE 파일 참고. Docenty 계정 보유자의 워크스페이스 관리
용도로만 사용할 수 있으며, 서면 허가 없는 재배포를 금지합니다.
