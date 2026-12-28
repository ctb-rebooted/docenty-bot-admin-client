"""Adapter audit sinks. Retain identifiers, outcomes and counts, never free text."""
from __future__ import annotations

import json
import logging
import os
import stat
from pathlib import Path
from typing import Any, Callable

logger = logging.getLogger("docenty_bot_admin.audit")

_FIELDS = frozenset({
    "ts", "action", "actor_email", "role", "bot_uid", "workspace_uid", "skill_uid",
    "item_uid", "source_uid", "button_id", "new_uid", "new_id", "space_id", "run_uid",
    "changed", "fields", "chars", "old_chars", "files", "size_bytes", "steps", "tools",
    "scope", "stored_scope", "outcome", "success", "active", "version", "metric",
    "articles", "faq", "planned", "ingested", "failed", "chats", "count", "with_transcript",
})


def _serialize(rec: dict[str, Any]) -> str:
    return json.dumps({k: v for k, v in rec.items() if k in _FIELDS}, ensure_ascii=False)


def _open_private(path: str, flags: int) -> int:
    fd = os.open(path, flags | getattr(os, "O_NOFOLLOW", 0), 0o600)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise OSError("invalid audit destination")
        if os.name == "posix":
            if info.st_uid != os.getuid():
                raise OSError("invalid audit owner")
            os.fchmod(fd, 0o600)
        return fd
    except BaseException:
        os.close(fd)
        raise


def file_sink(path: str | None = None) -> Callable[..., None]:
    configured = path or os.getenv("DCTY_AUDIT_LOG")
    target = Path(configured) if configured else Path.home() / ".docenty-bot-admin" / "audit.log"

    def sink(**rec: Any) -> None:
        try:
            if not configured:
                target.parent.mkdir(mode=0o700, exist_ok=True)
                if target.parent.is_symlink():
                    raise OSError("invalid audit directory")
                if os.name == "posix":
                    target.parent.chmod(0o700)
            with open(target, "a", encoding="utf-8", opener=_open_private) as f:
                f.write(_serialize(rec) + "\n")
        except (OSError, TypeError, ValueError):
            logger.warning("audit write failed")

    return sink


def logging_sink(**rec: Any) -> None:
    logger.info("audit %s", _serialize(rec))
