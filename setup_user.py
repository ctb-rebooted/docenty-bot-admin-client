#!/usr/bin/env python3
"""외부/일반 사용자용 원샷 셋업 — operator(마스터키) 아님, user-token 전용.

gcloud·마스터키 불필요. 브라우저 도슨티 로그인만으로:
  1) 토큰 발급·저장(~/.docenty-bot-admin/token — MCP/CLI 가 자동 사용)
  2) 로그인 검증(whoami + 내 봇 목록)
  3) Claude Desktop 설정에 MCP 항목 자동 등록(env 는 DCTY_FE_BASE 만; 토큰은 파일에서 자동 로드)

사용:
    python setup_user.py                 # www.docenty.ai 에 연결
    python setup_user.py --no-config     # Claude 설정은 건드리지 않고 로그인/검증만
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from tempfile import NamedTemporaryFile
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))  # `core` 패키지 임포트 보장(설치/미설치·CWD 무관)

FE_BASE = "https://www.docenty.ai"


def _config_path() -> Path:
    """OS 별 Claude Desktop 설정 파일 경로(gui_setup.py 와 동일)."""
    if sys.platform == "darwin":
        return Path.home() / "Library/Application Support/Claude/claude_desktop_config.json"
    if sys.platform.startswith("win"):
        return Path(os.environ.get("APPDATA", str(Path.home()))) / "Claude/claude_desktop_config.json"
    return Path.home() / ".config/Claude/claude_desktop_config.json"


def _atomic_write(path: Path, data: bytes) -> None:
    # Temporary files and backups can contain credentials for other servers.
    with NamedTemporaryFile(dir=path.parent, delete=False) as f:
        tmp = Path(f.name)
        try:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        except Exception:
            f.close()
            tmp.unlink(missing_ok=True)
            raise
    try:
        tmp.replace(path)
    finally:
        tmp.unlink(missing_ok=True)


def _write_config(fe_base: str) -> Path:
    """Claude Desktop 설정에 docenty-bot-admin 항목을 병합 기록.
    env 는 DCTY_FE_BASE 만 — 토큰(DCTY_USER_TOKEN)은 ~/.docenty-bot-admin/token 에서 런타임에 자동 로드된다.
    (마스터키/DB URI 를 config 에 넣지 않는다 = operator 와 분리.)"""
    entry = {
        "command": sys.executable,  # 이 스크립트를 실행한 인터프리터(= .venv/bin/python 권장)
        "args": [str(HERE / "server.py")],
        "env": {"DCTY_FE_BASE": fe_base, "DCTY_MCP_BACKEND": "fe"},
    }
    path = _config_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.is_symlink():
        raise ValueError("Claude 설정 파일의 심볼릭 링크를 확인하세요.")
    original = path.read_bytes() if path.exists() else None
    cfg = json.loads(original) if original is not None else {}
    if not isinstance(cfg, dict) or not isinstance(cfg.get("mcpServers", {}), dict):
        raise ValueError("Claude 설정 형식을 확인하세요.")
    servers = cfg.setdefault("mcpServers", {})
    if servers.get("docenty-bot-admin") == entry:
        return path
    servers["docenty-bot-admin"] = entry
    if original is not None:
        _atomic_write(path.with_suffix(".json.docenty.bak"), original)
    _atomic_write(path, json.dumps(cfg, ensure_ascii=False, indent=2).encode("utf-8"))
    return path


async def _verify() -> None:
    """로그인 검증 — whoami + 내 봇 목록 출력(gui_login._verify 와 동일 경로)."""
    from core.fe_client import FeClient

    fe = FeClient()
    me = await fe.me()
    print(f"\n✅ 로그인 성공 — {me.get('email')} / 워크스페이스 {len(me.get('workspaces', []))}개")
    bots = await fe.my_bots()
    print(f"   접근 가능한 봇: {len(bots)}개")
    for b in bots[:15]:
        print(f"     - {b.get('name')} | {b.get('bot_uid')} | {b.get('role')}")
    if not bots:
        print("   ⚠️ 이 계정으로 보이는 봇이 없습니다(해당 환경 DB 에 봇이 없거나 권한 없음).")


def main() -> int:
    ap = argparse.ArgumentParser(description="Docenty MCP 사용자 셋업(user-token, 마스터키 불필요)")
    ap.add_argument("--no-config", action="store_true", help="Claude Desktop 설정을 건드리지 않고 로그인/검증만")
    args = ap.parse_args()

    fe_base = FE_BASE
    os.environ["DCTY_FE_BASE"] = fe_base
    print(f"▶ 대상 서버: {fe_base}")

    # 1) 브라우저 로그인 → 토큰 저장(+DCTY_USER_TOKEN 세팅)
    from core.token_store import browser_login

    print("▶ 브라우저가 열립니다. 도슨티(Google/Kakao)로 로그인 후 승인하세요…")
    browser_login(log=print)

    # 2) 검증
    import asyncio

    try:
        asyncio.run(_verify())
    except Exception as e:  # noqa: BLE001 — 사용자에게 원인만 보여주면 충분
        print(f"❌ 로그인 검증 실패: {e}")
        return 1

    # 3) Claude Desktop 등록
    if args.no_config:
        print("\n(설정 파일 기록 생략 — CLI 로 바로 사용 가능: `dcty-admin bots`)")
        return 0

    try:
        path = _write_config(fe_base)
    except (ValueError, OSError):
        print("Claude 설정을 갱신하지 못했습니다. 기존 JSON 형식과 파일 권한을 확인하세요.")
        return 1
    print(f"\n✅ Claude Desktop 설정 완료: {path}")
    print("▶ Claude Desktop 을 완전히 종료 후 재시작하세요.")
    print('   이후 Claude 에게: "내 봇 목록 보여줘" / "○○봇에 이 문서 지식 추가하고 검증해줘"')
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
