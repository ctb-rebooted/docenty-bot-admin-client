#!/usr/bin/env bash
# 도슨티 챗봇 관리 MCP — 일반 사용자 셋업(user-token). 마스터키·gcloud 불필요.
# macOS: 더블클릭.  Linux: `bash setup-user.command`.
# 로그인 확인만 하려면(Claude 설정은 그대로) 터미널에서:  ./setup-user.command --no-config
set -euo pipefail
cd "$(dirname "$0")"

PY="python3"
command -v "$PY" >/dev/null 2>&1 || { echo "[X] python3 가 필요합니다."; exit 1; }
# requirements-lock.txt 는 배포본(zip) 빌드 때 생긴다 — 소스 저장소에서 바로 실행하면 없다.
[ -f requirements-lock.txt ] || { echo "[X] requirements-lock.txt 가 없습니다. 배포 zip 을 푼 폴더에서 실행하세요."; exit 1; }
PY_OK='import sys; sys.exit(0 if sys.version_info >= (3, 13) else 1)'

if [ ! -d .venv ]; then
  "$PY" -c "$PY_OK" || { echo "[X] Python 3.13 이상이 필요합니다(현재: $("$PY" --version 2>&1))."; exit 1; }
  echo "▶ 가상환경 생성…"
  "$PY" -m venv .venv
fi
./.venv/bin/python -c "$PY_OK" || { echo "[X] .venv 의 Python 이 3.13 미만입니다. .venv 폴더를 지우고 다시 실행하세요."; exit 1; }

echo "▶ 의존성 설치(고정 버전·해시 검증)…"
# requirements-lock.txt = 빌드 때 uv.lock 에서 뽑은 버전·해시 고정본. 설치 시점에 PyPI 최신판을 새로 고르지 않고,
# 해시가 다르면 설치를 멈춘다. 소스 배포본(setup.py 실행)은 받지 않고 휠만 쓴다.
./.venv/bin/python -m pip install -q --disable-pip-version-check \
  --only-binary=:all: --require-hashes -r requirements-lock.txt
# 이 폴더(dcty-admin 명령 포함) — 의존성은 위에서 끝났으니 인덱스에 다시 가지 않는다.
./.venv/bin/python -m pip install -q --disable-pip-version-check \
  --no-deps --no-index --no-build-isolation -e .

echo "▶ 셋업 실행(브라우저 로그인)…"
./.venv/bin/python setup_user.py "$@"

echo ""
echo "끝났습니다. 이 창은 닫아도 됩니다."
