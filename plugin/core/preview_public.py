"""Least-privilege projection for member-owned FE preview records.

FE DTOs also carry inspector-only request/response payloads, mocked action
events and internal member identifiers. Public adapters expose only the fields
needed for preview sessions, answers and bounded retrieval evidence.
"""

from __future__ import annotations

from typing import Any

from core.errors import BackendError, ValidationError

# Preview inputs and projections can be included in MCP/model transcripts.
# Keep scalar text bounded independently from the narrower evidence limits.
MAX_PREVIEW_QUESTION_CHARS = 10_000
MAX_PUBLIC_SCALAR_TEXT_CHARS = 4_000
MAX_PUBLIC_EVIDENCE_SOURCES = 10
MAX_PUBLIC_EVIDENCE_METADATA_CHARS = 512
MAX_PUBLIC_EVIDENCE_EXCERPT_CHARS = 2_000
MAX_PUBLIC_MESSAGE_OPTIONS = 20
MAX_PUBLIC_QUICK_BUTTON_NOTICE_CHARS = 2_000


def validate_preview_question(question: Any) -> str:
    """Validate a preview question before identity resolution or any FE write."""
    if not isinstance(question, str) or not question.strip():
        raise ValidationError("Preview question must be a nonempty string")
    if len(question) > MAX_PREVIEW_QUESTION_CHARS:
        raise ValidationError(
            f"Preview question must contain at most {MAX_PREVIEW_QUESTION_CHARS} characters"
        )
    return question


def _scalars(value: Any, fields: set[str]) -> dict:
    if not isinstance(value, dict):
        return {}
    output = {}
    for key, item in value.items():
        if key not in fields:
            continue
        if isinstance(item, str):
            output[key] = item[:MAX_PUBLIC_SCALAR_TEXT_CHARS]
        elif item is None or isinstance(item, (bool, int)):
            output[key] = item
    return output


def _sources(value: Any) -> tuple[list[dict], bool]:
    if not isinstance(value, list):
        return [], False
    output: list[dict] = []
    truncated = len(value) > MAX_PUBLIC_EVIDENCE_SOURCES
    for source in value[:MAX_PUBLIC_EVIDENCE_SOURCES]:
        if not isinstance(source, dict):
            continue
        citation: dict = {}
        for key in (
            "itemUid", "sourceUid", "folderKey", "title", "fileName", "source",
            "pageContent", "page_content", "contents",
        ):
            text = source.get(key)
            if not isinstance(text, str):
                continue
            limit = (
                MAX_PUBLIC_EVIDENCE_EXCERPT_CHARS
                if key in {"pageContent", "page_content", "contents"}
                else MAX_PUBLIC_EVIDENCE_METADATA_CHARS
            )
            citation[key] = text[:limit]
            truncated = truncated or len(text) > limit
        page = source.get("pageNum")
        if isinstance(page, int) and not isinstance(page, bool) and page >= 0:
            citation["pageNum"] = page
        if citation:
            output.append(citation)
    return output, truncated


def _message(value: Any) -> dict:
    if not isinstance(value, dict) or not isinstance(value.get("id"), str) or not value["id"]:
        raise BackendError("Preview service returned an invalid message")
    output = _scalars(value, {
        "id", "role", "personType", "plainText", "inputFormId", "inputType",
        "cancel", "latencyMs", "ttftMs", "createdAt", "updatedAt", "sessionId",
        "questionId",
    })
    for key in ("options", "relatedQuestions"):
        items = value.get(key)
        if isinstance(items, list):
            output[key] = [
                item[:MAX_PUBLIC_EVIDENCE_METADATA_CHARS]
                for item in items[:MAX_PUBLIC_MESSAGE_OPTIONS]
                if isinstance(item, str)
            ]
            if len(items) > MAX_PUBLIC_MESSAGE_OPTIONS or any(
                isinstance(item, str) and len(item) > MAX_PUBLIC_EVIDENCE_METADATA_CHARS
                for item in items[:MAX_PUBLIC_MESSAGE_OPTIONS]
            ):
                output[f"{key}_truncated"] = True
    output["sources"], truncated = _sources(value.get("sources"))
    if truncated:
        output["sources_truncated"] = True
    return output


def _session(value: Any) -> dict:
    if not isinstance(value, dict) or not isinstance(value.get("id"), str) or not value["id"]:
        raise BackendError("Preview service returned an invalid session")
    return _scalars(value, {"id", "title", "botId", "createdAt", "updatedAt"})


def _quick_button_session(value: Any) -> dict | None:
    if value is None:
        return None
    return _scalars(
        value, {"created_at", "updated_at", "current_button_id", "state", "message_id"}
    )


def _quick_button_summaries(value: Any) -> list[dict] | None:
    if value is None:
        return None
    if not isinstance(value, list):
        return []
    fields = {
        "id", "buttonType", "title", "isActive", "orderNo", "showOnUi",
        "parentButtonId", "level", "isRoot", "createdAt", "updatedAt", "usageCount",
    }
    return [_scalars(item, fields) for item in value if isinstance(item, dict)]


def public_preview_response(result: Any, action: str) -> dict:
    """Project an FE preview response onto the documented consumer contract."""
    if not isinstance(result, dict):
        raise BackendError("Preview service returned an invalid response")
    if action == "list_preview_sessions":
        sessions = result.get("sessions")
        if not isinstance(sessions, list):
            raise BackendError("Preview service returned an invalid session list")
        return {"sessions": [_session(session) for session in sessions]}
    if action in {"create_preview_session", "get_preview_session"}:
        output = {"session": _session(result.get("session"))}
        if action == "get_preview_session":
            output["quickButtonSession"] = _quick_button_session(result.get("quickButtonSession"))
            output["quickButtonSystemButtons"] = _quick_button_summaries(
                result.get("quickButtonSystemButtons")
            )
            notice = result.get("quickButtonNoticeMessage")
            output["quickButtonNoticeMessage"] = (
                notice[:MAX_PUBLIC_QUICK_BUTTON_NOTICE_CHARS]
                if isinstance(notice, str)
                else None
            )
        return output
    if action == "delete_preview_session":
        return {"ok": result.get("ok") is True}
    if action == "list_preview_messages":
        messages = result.get("messages")
        if not isinstance(messages, list):
            raise BackendError("Preview service returned an invalid message list")
        output: dict = {
            "messages": [_message(message) for message in messages],
            "hasNextPage": result.get("hasNextPage") is True,
        }
        cursor = result.get("nextCursor")
        if isinstance(cursor, str):
            output["nextCursor"] = cursor
        return output
    if action == "send_preview_message":
        output = _scalars(result, {"session_uid", "question_uid", "answer"})
        output["message"] = _message(result.get("message"))
        output["sources"], truncated = _sources(result.get("sources"))
        if truncated:
            output["sources_truncated"] = True
        skill = result.get("matched_skill")
        if isinstance(skill, str):
            output["matched_skill"] = skill[:MAX_PUBLIC_EVIDENCE_METADATA_CHARS]
        elif isinstance(skill, dict):
            output["matched_skill"] = _scalars(
                skill, {"skillUid", "skillName", "executed"}
            )
        else:
            output["matched_skill"] = None
        return output
    raise BackendError("Preview service returned an unsupported response")
