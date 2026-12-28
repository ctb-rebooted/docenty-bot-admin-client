@echo off
REM 도슨티 챗봇 관리 MCP - 일반 사용자 셋업(user-token). 마스터키/gcloud 불필요.
REM 더블클릭. 로그인 확인만 하려면(Claude 설정은 그대로) 명령창에서: setup-user.bat --no-config
setlocal
cd /d "%~dp0" || exit /b 1

set "PY=python"
where py >nul 2>nul && set "PY=py -3"

if not exist ".venv\" (
  echo - 가상환경 생성...
  %PY% -m venv .venv || exit /b 1
)

echo - 의존성 설치...
.venv\Scripts\python -m pip install -q --only-binary=:all: --require-hashes -r requirements-lock.txt || exit /b 1
.venv\Scripts\python -m pip install -q --no-index --no-build-isolation --no-deps -e . || exit /b 1

echo - 셋업 실행(브라우저 로그인)...
.venv\Scripts\python setup_user.py %* || exit /b 1

echo.
echo 끝났습니다. 이 창은 닫아도 됩니다.
pause
