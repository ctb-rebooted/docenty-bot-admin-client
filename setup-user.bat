@echo off
chcp 65001 >nul
REM 도슨티 챗봇 관리 MCP - 일반 사용자 셋업(user-token). 마스터키/gcloud 불필요.
REM 더블클릭. 로그인 확인만 하려면(Claude 설정은 그대로) 명령창에서: setup-user.bat --no-config
setlocal
cd /d "%~dp0" || goto :fail

set "PY=python"
where py >nul 2>nul && set "PY=py -3"

REM requirements-lock.txt 는 배포본(zip) 빌드 때 생긴다 - 소스 저장소에서 바로 실행하면 없다.
if not exist "requirements-lock.txt" (
  echo [X] requirements-lock.txt 가 없습니다. 배포 zip 을 푼 폴더에서 실행하세요.
  goto :fail
)

if not exist ".venv\" (
  %PY% -c "import sys; sys.exit(0 if sys.version_info >= (3, 13) else 1)" || (
    echo [X] Python 3.13 이상이 필요합니다.
    goto :fail
  )
  echo - 가상환경 생성...
  %PY% -m venv .venv || goto :fail
)
.venv\Scripts\python -c "import sys; sys.exit(0 if sys.version_info >= (3, 13) else 1)" || (
  echo [X] .venv 의 Python 이 3.13 미만입니다. .venv 폴더를 지우고 다시 실행하세요.
  goto :fail
)

echo - 의존성 설치(고정 버전/해시 검증)...
REM requirements-lock.txt = 빌드 때 uv.lock 에서 뽑은 버전/해시 고정본. 해시가 다르면 설치를 멈춘다. 휠만 쓴다.
.venv\Scripts\python -m pip install -q --disable-pip-version-check --only-binary=:all: --require-hashes -r requirements-lock.txt || goto :fail
REM 이 폴더(dcty-admin 명령 포함) - 의존성은 위에서 끝났으니 인덱스에 다시 가지 않는다.
.venv\Scripts\python -m pip install -q --disable-pip-version-check --no-deps --no-index --no-build-isolation -e . || goto :fail

echo - 셋업 실행(브라우저 로그인)...
.venv\Scripts\python setup_user.py %* || goto :fail

echo.
echo 끝났습니다. 이 창은 닫아도 됩니다.
pause
exit /b 0

:fail
echo.
echo [X] 설치/셋업이 끝나지 않았습니다. 위 메시지를 확인해 주세요.
pause
exit /b 1
