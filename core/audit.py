"""Adapter audit sinks. Retain identifiers, outcomes and counts, never free text."""
from __future__ import annotations

import json
import logging
import os
from pathlib import Path
from typing import Any, Callable

from core.private_files import open_private, private_directory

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


def file_sink(path: str | None = None) -> Callable[..., None]:
    configured = path or os.getenv("DCTY_AUDIT_LOG")
    target = Path(configured) if configured else Path.home() / ".docenty-bot-admin" / "audit.log"

    def sink(**rec: Any) -> None:
        try:
            if not configured:
                private_directory(target.parent, create=True)
            with open(target, "a", encoding="utf-8", opener=open_private) as f:
                f.write(_serialize(rec) + "\n")
        except (OSError, TypeError, ValueError):
            logger.warning("audit write failed")

    return sink


def logging_sink(**rec: Any) -> None:
    logger.info("audit %s", _serialize(rec))
