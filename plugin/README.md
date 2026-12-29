# Docenty Bot Admin (Claude 플러그인)

Docenty(https://www.docenty.ai) 워크스페이스 관리자가 Claude 에서 자기 챗봇의 봇 설정·스킬·지식 문서·퀵버튼을
조회하고 바꿀 수 있게 하는 MCP 서버입니다. Docenty 계정이 있어야 쓸 수 있고, 로그인한 계정이 접근할 수 있는
워크스페이스만 다룹니다.

Docenty Bot Admin lets Docenty workspace admins inspect and manage their own chatbots (bot settings, skills,
knowledge documents, quick buttons) from Claude. It needs a Docenty account and only touches workspaces that
account can access.

## 준비물
- [uv](https://docs.astral.sh/uv/) 와 Python 3.13 이상(이 플러그인은 Python 을 스스로 내려받지 않습니다.
  없다면 uv 안내에 따라 Python 3.13 을 먼저 설치하세요).
- Docenty 계정. 처음 도구를 쓰면 브라우저에 Docenty 로그인 화면이 열립니다.

## 이 플러그인이 실행·접속하는 것 전체
- 실행: `uv run --frozen` 으로 이 폴더의 `server.py`(Python MCP 서버)를 이 PC 에서 띄웁니다. 처음 실행할 때
  uv 가 `uv.lock` 에 고정된 버전의 Python 패키지를 PyPI 에서 내려받습니다.
- 로그인: 저장된 토큰이 없거나 만료가 가까우면 기본 브라우저로 www.docenty.ai 로그인 화면을 엽니다(Google
  로그인을 고르면 브라우저가 Google 로 이동). 결과는 이 PC 의 `127.0.0.1:8766` 에서만 받고 바로 닫습니다.
  받은 토큰은 `~/.docenty-bot-admin/token` 에 저장하고, Docenty 요청에만 씁니다.
- 전송: 도구를 쓸 때 www.docenty.ai 로 요청합니다. 예외는 사용자가 해당 도구를 쓸 때뿐입니다.
  - 채널톡 가져오기: 사용자가 입력한 채널톡 키로 https://document-api.channel.io 에서 문서를 읽습니다(읽기만).
  - 이미지 업로드: www.docenty.ai 가 발급한 서명 URL 로 Google Cloud Storage(storage.googleapis.com 또는 그
    하위 도메인)에 올립니다.
- 고급 설정: 환경변수 `DCTY_FE_BASE`(접속 주소, 기본 https://www.docenty.ai)·`DCTY_LOGIN_PORT`(로그인 콜백 포트,
  기본 8766)·`DCTY_AUDIT_LOG`(감사 로그 위치)로 바꿀 수 있습니다. `DCTY_USER_TOKEN` 을 주면 저장된 토큰 대신 씁니다.
- 이 PC 에 남기는 것: 위 토큰 파일과 감사 로그(`~/.docenty-bot-admin/audit.log`, 소유자 전용. 계정 이메일, 봇·문서
  ID, 봇·스킬·퀵버튼 이름과 문서 제목, 바뀐 필드를 남기고, 프롬프트 같은 자유 텍스트는 길이만). 그 밖에는 보관하지 않습니다.
- Claude 설정을 바꾸지 않고, 숨은 다운로드·원격 코드 실행이 없습니다. 소스는 이 폴더에 그대로 있습니다.
- 변경 도구는 `prepare_mutation` 으로 받은 1회용 확인 토큰이 있어야 실행됩니다.

개인정보 처리방침: https://www.docenty.ai/privacy-policy · 문의: https://www.docenty.ai

## 라이선스
독점(Proprietary) — LICENSE 참고. Docenty 계정 보유자의 워크스페이스 관리 용도로만 쓸 수 있습니다.
