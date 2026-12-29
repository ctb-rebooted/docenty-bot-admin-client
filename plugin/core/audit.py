"""Audit sinks shared by adapters. Records carry actor_email + action + before/after;
never secrets, and free text (prompts, instructions) only as lengths. file_sink writes
JSONL to an owner-only file; logging_sink emits to the logger."""

from __future__ import annotations

import json
import logging
import os
import stat
from pathlib import Path
from typing import Any, Callable

logger = logging.getLogger("docenty_bot_admin.audit")

_POSIX = os.name == "posix"


def default_audit_path() -> Path:
    """기본 감사 파일 위치. 실행 위치(CWD)에 흩뿌리지 않고 사용자 홈 아래 한 곳에 둔다."""
    return Path.home() / ".docenty-bot-admin" / "audit.log"


def _resolve_target(path: str | None) -> tuple[Path, bool]:
    """(대상 경로, 기본 경로 사용 여부)."""
    if path:
        return Path(path).expanduser(), False
    env = os.getenv("DCTY_AUDIT_LOG")
    if env:
        return Path(env).expanduser(), False
    return default_audit_path(), True


def _is_link(directory: Path) -> bool:
    # Windows 디렉터리 정션은 is_symlink() 에 안 걸린다(py3.12+ is_junction).
    return directory.is_symlink() or bool(getattr(directory, "is_junction", lambda: False)())


def _ensure_default_dir(directory: Path) -> None:
    """기본 디렉터리를 0700 으로 만든다. 심볼릭 링크면 거부한다(다른 곳으로 기록이 새는 것 방지)."""
    if _is_link(directory):
        raise OSError("audit directory is a symlink")
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    if _is_link(directory) or not directory.is_dir():
        raise OSError("audit directory is not a real directory")
    if _POSIX:
        st = directory.stat()
        if hasattr(os, "getuid") and st.st_uid != os.getuid():
            raise OSError("audit directory is not owned by the current user")
        if stat.S_IMODE(st.st_mode) & 0o077:
            os.chmod(directory, 0o700)


def _open_append(target: Path) -> int:
    flags = os.O_WRONLY | os.O_APPEND | os.O_CREAT
    # O_NOFOLLOW 은 POSIX 전용 — 마지막 경로 요소가 심볼릭 링크면 열지 않는다.
    flags |= getattr(os, "O_NOFOLLOW", 0)
    # Windows 의 os.open 은 기본이 CRT 텍스트 모드라 \n 이 \r\n 으로 바뀐다 — 바이트 그대로 쓴다.
    flags |= getattr(os, "O_BINARY", 0)
    fd = os.open(target, flags, 0o600)
    try:
        if _POSIX:
            # 이미 있던 0644 파일도 소유자 전용으로 좁힌다(os.open 의 mode 는 새 파일에만 적용).
            os.fchmod(fd, 0o600)
    except OSError:
        os.close(fd)
        raise
    return fd


def file_sink(path: str | None = None) -> Callable[..., None]:
    """JSONL 감사 싱크. 대상: ``path`` → ``DCTY_AUDIT_LOG`` → ``~/.docenty-bot-admin/audit.log``.

    파일은 소유자 전용(0600)으로 열고, 기본 디렉터리는 0700 으로 만든다. 기록 실패가 실제
    작업을 막지는 않는다 — 경고만 남기고, 경로·예외 문구는 싣지 않는다.
    """

    def sink(**rec: Any) -> None:
        line = (json.dumps(rec, ensure_ascii=False, default=str) + "\n").encode("utf-8")
        try:
            # 경로는 기록 시점에 정한다 — 홈 디렉터리를 못 찾는 환경(RuntimeError)이
            # 서버 import 자체를 죽이지 않게.
            target, is_default = _resolve_target(path)
            if is_default:
                _ensure_default_dir(target.parent)
            fd = _open_append(target)
            with os.fdopen(fd, "ab") as f:
                f.write(line)
        except (OSError, RuntimeError) as e:
            logger.warning("audit write failed (%s)", type(e).__name__)

    return sink


def quiet_http_client_logs() -> None:
    """httpx/httpcore 의 요청 URL 로그(INFO)를 끈다 — 서명 URL 의 쿼리에 자격 증명이 실린다."""
    for name in ("httpx", "httpcore"):
        logging.getLogger(name).setLevel(logging.WARNING)


def logging_sink(**rec: Any) -> None:
    logger.info("audit %s", json.dumps(rec, ensure_ascii=False, default=str))
