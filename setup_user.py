#!/usr/bin/env python3
"""외부/일반 사용자용 원샷 셋업 — operator(마스터키) 아님, user-token 전용.

gcloud·마스터키 불필요. 브라우저 도슨티 로그인만으로:
  1) 토큰 발급·저장(~/.docenty-bot-admin/token — MCP/CLI 가 자동 사용)
  2) 로그인 검증(whoami + 내 봇 목록)
  3) Claude Desktop 설정에 MCP 항목 자동 등록(env 는 DCTY_FE_BASE 만; 토큰은 파일에서 자동 로드)
  4) OpenAI Codex(CLI·IDE·데스크톱 앱 공통 ~/.codex/config.toml)가 깔려 있으면 공식 `codex mcp add` 로 등록

사용:
    python setup_user.py                 # www.docenty.ai 에 연결
    python setup_user.py --no-config     # Claude·Codex 설정은 건드리지 않고 로그인/검증만
"""

from __future__ import annotations

import argparse
import json
import os
import shlex
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))  # `core` 패키지 임포트 보장(설치/미설치·CWD 무관)

FE_BASE = "https://www.docenty.ai"
SERVER_NAME = "docenty-bot-admin"


def _config_path() -> Path:
    """OS 별 Claude Desktop 설정 파일 경로(gui_setup.py 와 동일)."""
    if sys.platform == "darwin":
        return Path.home() / "Library/Application Support/Claude/claude_desktop_config.json"
    if sys.platform.startswith("win"):
        return Path(os.environ.get("APPDATA", str(Path.home()))) / "Claude/claude_desktop_config.json"
    return Path.home() / ".config/Claude/claude_desktop_config.json"


class ConfigWriteError(RuntimeError):
    """기존 Claude Desktop 설정을 안전하게 병합할 수 없어 기록을 포기했다(사용자 설정 보존)."""


BACKUP_SUFFIX = ".docenty.bak"


def _atomic_write(path: Path, data: bytes, mode: int | None) -> None:
    """같은 폴더 임시파일 → fsync → os.replace. 중간에 실패해도 기존 파일은 그대로 남고,
    대상이 심볼릭 링크여도 링크를 따라가 다른 파일을 덮지 않는다(링크 자체가 교체됨)."""
    fd, tmp = tempfile.mkstemp(prefix=path.name + ".", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        if mode is not None and os.name == "posix":
            os.chmod(tmp, mode)  # mkstemp 는 0600 — 기존 설정 파일이 있으면 그 권한을 유지한다(새 파일은 0600)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except FileNotFoundError:
            pass
        raise


def _write_config(fe_base: str) -> Path:
    """Claude Desktop 설정에 docenty-bot-admin 항목을 병합 기록.
    env 는 DCTY_FE_BASE 만 — 토큰(DCTY_USER_TOKEN)은 ~/.docenty-bot-admin/token 에서 런타임에 자동 로드된다.
    (마스터키/DB URI 를 config 에 넣지 않는다 = operator 와 분리.)

    사용자의 다른 MCP 서버 설정을 절대 잃지 않도록:
      - 기존 파일이 JSON 이 아니거나 구조가 예상과 다르면 쓰지 않고 ConfigWriteError.
      - 설정 경로가 심볼릭 링크면 거부(링크 대상 파일을 엉뚱하게 덮지 않게).
      - 우리 항목이 이미 같으면 아무것도 쓰지 않는다.
      - 처음 바꿀 때 원본 바이트를 <설정>.docenty.bak 로 남기고(이미 있으면 첫 원본을 보존하려고 덮지 않음),
        같은 폴더 임시파일 → fsync → os.replace 로 원자적 교체.
    """
    entry = {
        "command": sys.executable,  # 이 스크립트를 실행한 인터프리터(= .venv/bin/python 권장)
        "args": [str(HERE / "server.py")],
        "env": {"DCTY_FE_BASE": fe_base, "DCTY_MCP_BACKEND": "fe"},
    }
    path = _config_path()
    if path.is_symlink():
        raise ConfigWriteError(f"설정 파일이 심볼릭 링크라 자동 기록하지 않았습니다: {path}")
    path.parent.mkdir(parents=True, exist_ok=True)

    original: bytes | None = path.read_bytes() if path.exists() else None
    cfg: dict = {}
    if original is not None and original.strip():
        try:
            cfg = json.loads(original.decode("utf-8-sig"))
        except (UnicodeDecodeError, json.JSONDecodeError) as e:
            raise ConfigWriteError(f"기존 설정 파일이 올바른 JSON 이 아닙니다({e}): {path}") from e
    if not isinstance(cfg, dict):
        raise ConfigWriteError(f"기존 설정 파일의 최상위가 객체({{...}})가 아닙니다: {path}")
    servers = cfg.setdefault("mcpServers", {})
    if not isinstance(servers, dict):
        raise ConfigWriteError(f"기존 설정의 mcpServers 가 객체({{...}})가 아닙니다: {path}")
    if servers.get("docenty-bot-admin") == entry:
        return path  # 이미 같은 설정 — 건드리지 않는다

    servers["docenty-bot-admin"] = entry
    mode = path.stat().st_mode & 0o777 if original is not None else None
    backup = Path(str(path) + BACKUP_SUFFIX)
    if original is not None and not os.path.lexists(backup):
        _atomic_write(backup, original, mode)
    _atomic_write(path, json.dumps(cfg, ensure_ascii=False, indent=2).encode("utf-8"), mode)
    return path


CODEX_TIMEOUT_SEC = 60
# codex 는 UTF-8 로 출력한다. 한국어 Windows 기본 인코딩(cp949)으로 디코딩하면 한글 경로에서 예외가 난다.
# stdin 을 닫아 codex 가 무언가 물어도(업데이트 안내 등) 설치기가 입력을 기다리며 멈추지 않게 한다.
_RUN = {"encoding": "utf-8", "errors": "replace", "stdin": subprocess.DEVNULL, "capture_output": True}


def _codex_env(fe_base: str) -> dict[str, str]:
    """Codex 항목의 env. Claude Desktop 항목과 같은 이유로 fe 모드를 고정하고, 주소는 기본값이 아닐 때만 넣는다."""
    env = {"DCTY_MCP_BACKEND": "fe"}
    if fe_base != FE_BASE:
        env["DCTY_FE_BASE"] = fe_base
    return env


def _codex_entry_matches(raw: str, command: str, args: list[str], env: dict[str, str]) -> bool:
    """`codex mcp get --json` 출력이 우리가 넣을 항목과 같은지. 읽을 수 없거나 꺼져(enabled=false) 있으면
    다르다고 본다 — 다시 add 하면 항목이 통째로 교체되며 켜진다(설치기를 실행했다는 건 쓰겠다는 뜻)."""
    try:
        cur = json.loads(raw)
    except json.JSONDecodeError:
        return False
    t = cur.get("transport") if isinstance(cur, dict) else None
    if not isinstance(t, dict):
        return False
    return (
        cur.get("enabled") is not False
        and t.get("type") == "stdio"
        and t.get("command") == command
        and t.get("args") == args
        and (t.get("env") or {}) == env
        and not t.get("cwd")
    )


def _register_codex(fe_base: str, python: str | None = None) -> str:
    """Codex 에 MCP 서버를 등록한다. TOML 을 직접 고치지 않고 공식 CLI(`codex mcp get/add`)만 쓴다.

    반환: "not-installed" | "unchanged" | "added" | "failed". 예외를 밖으로 내지 않는다 —
    Codex 쪽 실패가 이미 끝난 Claude Desktop 설정을 되돌리거나 셋업을 중단시키면 안 되기 때문이다.
    `codex mcp add` 는 같은 이름이 있으면 항목 전체를 교체하므로(0.160.1 실측) remove 를 먼저 하지 않는다.
    """
    codex = shutil.which("codex")
    if codex is None:
        print("\n· Codex 가 설치돼 있지 않아(codex 명령 없음) Codex 등록은 건너뜁니다.")
        return "not-installed"

    command = python or sys.executable  # Claude Desktop 항목과 같은 인터프리터(= .venv 의 python)
    args = [str(HERE / "server.py")]
    env = _codex_env(fe_base)
    add_cmd = [codex, "mcp", "add", SERVER_NAME]
    for key, value in env.items():
        add_cmd += ["--env", f"{key}={value}"]
    add_cmd += ["--", command, *args]
    try:
        got = subprocess.run(
            [codex, "mcp", "get", SERVER_NAME, "--json"],
            timeout=CODEX_TIMEOUT_SEC, **_RUN,
        )
        if got.returncode == 0 and _codex_entry_matches(got.stdout, command, args, env):
            print(f"\n✅ Codex 에 이미 같은 설정으로 등록돼 있습니다({SERVER_NAME}).")
            return "unchanged"
        done = subprocess.run(add_cmd, timeout=CODEX_TIMEOUT_SEC, **_RUN)
    except (OSError, subprocess.SubprocessError) as e:
        return _codex_failed(str(e), add_cmd)
    if done.returncode != 0:
        return _codex_failed((done.stderr or done.stdout).strip() or f"종료 코드 {done.returncode}", add_cmd)
    print(f"\n✅ Codex 등록 완료({SERVER_NAME}) — Codex CLI·IDE 확장·데스크톱 앱이 같은 설정을 씁니다.")
    print("▶ 열려 있는 Codex 세션은 새로 시작해야 도구가 보입니다.")
    return "added"


def _codex_failed(reason: str, add_cmd: list[str]) -> str:
    print(f"\n⚠️ Codex 자동 등록에 실패했습니다(Claude Desktop 설정과 로그인에는 영향 없음).\n   {reason}")
    shown = ["codex", *add_cmd[1:]]  # 사용자가 그대로 붙여넣을 수 있게 OS 셸 규칙으로 따옴표 처리
    line = subprocess.list2cmdline(shown) if os.name == "nt" else shlex.join(shown)
    print("   직접 등록하려면 터미널에서: " + line)
    return "failed"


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
    # 사내 테스트용 — 고객 안내에는 쓰지 않는다(도움말에 숨김)
    ap.add_argument("--fe-base", default=None, help=argparse.SUPPRESS)
    ap.add_argument("--no-config", action="store_true", help="Claude Desktop·Codex 설정을 건드리지 않고 로그인/검증만")
    args = ap.parse_args()

    fe_base = (args.fe_base or FE_BASE).rstrip("/")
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

    # 3) Claude Desktop 등록 / 4) Codex 등록 — 서로 독립: 한쪽이 실패해도 다른 쪽은 진행·유지한다.
    if args.no_config:
        print("\n(설정 파일 기록 생략 — CLI 로 바로 사용 가능: `dcty-admin bots`)")
        return 0

    rc = 0
    try:
        path = _write_config(fe_base)
    except (ConfigWriteError, OSError) as e:
        print(f"\n❌ Claude Desktop 설정을 자동으로 바꾸지 않았습니다 — 기존 설정을 지키기 위해서입니다.\n   {e}")
        print("   설정 파일을 고치거나 다른 곳으로 옮긴 뒤 다시 실행하세요. 로그인(토큰)은 이미 저장돼 있습니다.")
        rc = 2
    else:
        print(f"\n✅ Claude Desktop 설정 완료: {path}")
        print("▶ Claude Desktop 을 완전히 종료 후 재시작하세요.")
        print('   이후 Claude 에게: "내 봇 목록 보여줘" / "○○봇에 이 문서 지식 추가하고 검증해줘"')

    # Codex 실패는 종료 코드에 반영하지 않는다 — 런처가 비정상 종료를 '설치 실패'로 안내해 Claude 쪽 성공까지 가리기 때문.
    _register_codex(fe_base)
    return rc


if __name__ == "__main__":
    raise SystemExit(main())
