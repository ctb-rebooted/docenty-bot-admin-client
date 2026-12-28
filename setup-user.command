#!/usr/bin/env bash
# 도슨티 챗봇 관리 MCP — 일반 사용자 셋업(user-token). 마스터키·gcloud 불필요.
# macOS: 더블클릭.  Linux: `bash setup-user.command`.
# 로그인 확인만 하려면(Claude 설정은 그대로) 터미널에서:  ./setup-user.command --no-config
set -euo pipefail
cd "$(dirname "$0")"

PY="python3"
command -v "$PY" >/dev/null 2>&1 || { echo "[X] python3 가 필요합니다."; exit 1; }

if [ ! -d .venv ]; then
  echo "▶ 가상환경 생성…"
  "$PY" -m venv .venv
fi

echo "▶ 의존성 설치…"
./.venv/bin/python -m pip install -q --only-binary=:all: --require-hashes -r requirements-lock.txt
./.venv/bin/python -m pip install -q --no-index --no-build-isolation --no-deps -e .

echo "▶ 셋업 실행(브라우저 로그인)…"
./.venv/bin/python setup_user.py "$@"

echo ""
echo "끝났습니다. 이 창은 닫아도 됩니다."
