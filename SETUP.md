# Docenty MCP 설치 — Claude 실행 플레이북 (user-token)

사용자가 이 폴더를 주며 **"이거 세팅해줘"** 라고 하면, 이 문서대로 진행한다.
대상은 **일반 사용자(user-token)** — 마스터키·gcloud 불필요. 연결 대상은 **https://www.docenty.ai** 하나다.

## 0. 실행 환경 판별 (먼저 확인)

- **셸(Bash)을 쓸 수 있는 Claude(예: Claude Code)** → 아래 "A. Claude 가 직접 실행"을 수행한다.
- **OpenAI Codex(CLI·IDE 확장·데스크톱 앱)** → 아래 "A" 를 그대로 해도 되고(Codex 가 깔려 있으면 자동 등록), 플러그인으로 설치하려면 "B. Codex 플러그인" 을 본다.
- **셸이 없는 Claude(예: Claude Desktop)** → 명령을 대신 못 돌리므로, 사용자에게 이렇게 안내하고 끝낸다:
  > "이 폴더의 **`setup-user.command`(맥) / `setup-user.bat`(윈도우)** 을 더블클릭하세요. 브라우저에서 도슨티 로그인만 하면 자동으로 끝나고, Claude Desktop 을 재시작하면 됩니다."

## A. Claude 가 직접 실행 (셸 가능할 때)

전제: 현재 작업 폴더가 이 저장소 루트(= `server.py`, `setup_user.py` 가 보이는 곳)여야 한다. 아니면 먼저 그리로 이동하거나 클론한다.

1. **도슨티 로그인 확인** — 사용자에게 먼저 브라우저에서 https://www.docenty.ai 에 로그인해 두라고 안내한다(워크스페이스 Owner·Manager 계정).
2. **설치** (Python 3.13 이상)
   ```bash
   python3 -m venv .venv
   ./.venv/bin/python -m pip install -q --only-binary=:all: --require-hashes -r requirements-lock.txt
   ./.venv/bin/python -m pip install -q --no-deps --no-index --no-build-isolation -e .
   ```
   - `requirements-lock.txt` 는 배포본에 동봉된 **버전·해시 고정** 목록이다. 버전을 올리거나 `pip install --upgrade` 로 바꾸지 말 것(설치기가 검증한 조합만 쓴다).
   - 지원 플랫폼: **macOS Apple Silicon(11+)·macOS Intel(10.15+)·Windows x64·Linux x86_64/aarch64(glibc 2.28+)**, Python 3.13~3.15. 목록에 플랫폼별 버전이 따로 적힌 줄(예: Intel Mac 용 `cryptography`)이 있어도 pip 가 현재 PC 에 맞는 줄만 고르니 손대지 말 것.
3. **셋업 실행** — 브라우저 로그인이 뜬다:
   ```bash
   ./.venv/bin/python setup_user.py
   ```
   - **여기서 브라우저가 열리면, 사용자에게 "도슨티(Google/Kakao) 로그인 후 승인" 을 요청한다.** 이 클릭만은 사람이 해야 한다(OAuth).
   - 스크립트가 `whoami` + 내 봇 목록을 출력하고, Claude Desktop 설정(`claude_desktop_config.json`)에 MCP 항목을 자동 기록한다. 토큰은 `~/.docenty-bot-admin/token` 에 저장되어 런타임에 자동 로드되므로 **설정 파일엔 토큰이 안 들어간다.**
   - `codex` 명령이 있으면 공식 CLI(`codex mcp add docenty-bot-admin ...`)로 Codex 에도 등록한다(`~/.codex/config.toml` 을 직접 고치지 않는다). Codex 등록이 실패해도 Claude Desktop 설정은 그대로이며, 출력된 명령을 직접 실행하면 된다.
4. **재시작 안내** — "Claude Desktop 을 완전히 종료 후 재시작하세요." Codex 는 새 세션을 열면 도구가 보인다.
5. **(선택) 즉시 확인** — `./.venv/bin/dcty-admin bots`

## B. Codex 플러그인 (uv 가 있을 때)

zip 없이 플러그인 레포에서 바로 설치한다. Python 3.13 과 의존성은 `uv` 가 첫 실행 때 받는다.

```bash
codex plugin marketplace add ctb-rebooted/docenty-bot-admin-client
codex plugin add docenty-bot-admin@docenty
```

- 레포가 비공개인 동안에는 이 PC 의 git 이 GitHub 에 접근할 수 있어야 한다(SSH 키 또는 HTTPS 자격증명).
- 토큰은 첫 도구 사용 때 브라우저 로그인(https://www.docenty.ai)으로 발급된다.
- "A" 로 이미 Codex 에 등록했다면 같은 이름의 설정(`~/.codex/config.toml`)이 플러그인보다 우선한다 — 둘 중 하나만 쓰면 된다.

## 실패 대응

- `bots` 가 비어 있음 → 로그인한 계정에 봇이 없거나 권한이 없다. 다른 도슨티 계정으로 로그인했는지, 워크스페이스 역할(Owner·Manager)을 확인한다.
- 브라우저가 자동으로 안 열림 → 터미널에 출력된 URL 을 사용자가 수동으로 연다.
- 2단계에서 `No matching distribution found` → 지원 플랫폼 밖(예: macOS 10.14 이하 Intel Mac, Windows ARM)이거나 Python 이 3.13 미만이다. `python3 -c "import platform,sys; print(platform.platform(), platform.machine(), sys.version)"` 결과를 담당자에게 전달한다.
- `ModuleNotFoundError` → 3단계를 `.venv/bin/python` 으로 실행했는지 확인(시스템 python 아님).

## 절대 하지 말 것

- **마스터키(`DCTY_BE_API_KEY`)·gcloud 를 요구하지 말 것.** 그건 도슨티 내부 운영자 전용이라 이 배포본엔 없다. 일반 사용자 셋업엔 불필요하고, 요구하면 안 된다.
- **토큰을 설정 파일이나 저장소에 하드코딩하지 말 것.** `setup_user.py` 가 `~/.docenty-bot-admin/token` 에 저장하고 자동 로드한다.
- 사용자의 `wsUid`/`acntUid` 를 수동으로 넘기지 말 것 — 서버가 `bot_uid` 에서 유도한다(IDOR-safe).

## 설치 후 — 무엇을 할 수 있나

로그인 하나로 **MCP·CLI 가 동시에** 열린다. 자연어(MCP) 또는 `dcty-admin`(CLI)로:
- `내 봇 목록` / `bots`
- `스킬 조회·수정` / `skills <bot_uid>`, `skill-update ...`
- `지식 검색·추가` / `knowledge search`, `ingest_markdown`(문서→봇 지식)
- `실제 답변 검증` / `answer <bot_uid> "질문"`

자세한 지식 주입 워크플로는 `SKILL.md`(Bot Knowledge Ingest Playbook) 참고.
