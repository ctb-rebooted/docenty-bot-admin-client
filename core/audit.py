"""Audit sinks shared by adapters. Records carry actor_email + action + before/after;
never secrets. file_sink writes JSONL; logging_sink emits to the logger."""

from __future__ import annotations

import json
import logging
from typing import Any, Callable

logger = logging.getLogger("docenty_bot_admin.audit")


def file_sink(path: str) -> Callable[..., None]:
    def sink(**rec: Any) -> None:
        try:
            with open(path, "a", encoding="utf-8") as f:
                f.write(json.dumps(rec, ensure_ascii=False, default=str) + "\n")
        except OSError as e:
            logger.warning("audit write failed: %s", e)

    return sink


def logging_sink(**rec: Any) -> None:
    logger.info("audit %s", json.dumps(rec, ensure_ascii=False, default=str))
