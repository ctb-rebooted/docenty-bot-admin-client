"""Member-owned FE validation runs. Starting schedules work; it is not completion.

The FE routes authorize both the bot and the run's creating member. These
operations never delegate to operator/master-key APIs or retry a mutation.
"""
from __future__ import annotations

import math
from typing import Any

from core.context import AdminContext
from core.errors import BackendError, NotFoundError, ValidationError

_EXPECTED = {'answer_with_evidence', 'ask_clarification', 'acknowledge_unknown'}
_NONEMPTY = {'id', 'question', 'generationSource', 'patternLabel'}
_NULLABLE = {'patternDescription', 'patternExample', 'topic'}
_FIELDS = _NONEMPTY | _NULLABLE | {'expectedHandling', 'generationConfidence'}

# These requests are persisted and may be executed asynchronously.  Keep both
# individual fields and the total caller-controlled text bounded before any FE
# authorization or write can occur.
MAX_VALIDATION_QUESTIONS = 200
MAX_VALIDATION_QUESTION_CHARS = 10_000
MAX_VALIDATION_GUIDELINE_CHARS = 10_000
MAX_VALIDATION_REQUEST_CHARS = 100_000

# Public validation records are copied into MCP/model transcripts.  Evidence
# has its own narrower bounds below; this cap applies to every scalar string.
MAX_PUBLIC_SCALAR_TEXT_CHARS = 4_000
MAX_PUBLIC_EVIDENCE_SOURCES = 10
MAX_PUBLIC_EVIDENCE_METADATA_CHARS = 512
MAX_PUBLIC_EVIDENCE_EXCERPT_CHARS = 2_000


def _identifier(value: Any, field: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValidationError(f'{field} must be a nonempty string')
    return value.strip()


def _questions(values: Any) -> list[dict]:
    if not isinstance(values, list) or not 1 <= len(values) <= MAX_VALIDATION_QUESTIONS:
        raise ValidationError(f'questions must contain 1 to {MAX_VALIDATION_QUESTIONS} objects')
    result = []
    for value in values:
        if not isinstance(value, dict) or set(value) - _FIELDS:
            raise ValidationError('question contains unsupported fields')
        item = dict(value)
        item['question'] = _identifier(value.get('question'), 'question')
        if len(item['question']) > MAX_VALIDATION_QUESTION_CHARS:
            raise ValidationError(
                f'question must contain at most {MAX_VALIDATION_QUESTION_CHARS} characters'
            )
        expected = value.get('expectedHandling')
        if not isinstance(expected, str) or expected not in _EXPECTED:
            raise ValidationError('expectedHandling must be answer_with_evidence, ask_clarification or acknowledge_unknown')
        for field in _NONEMPTY - {'question'}:
            if field in item:
                item[field] = _identifier(item[field], field)
        for field in _NULLABLE:
            if field in item and item[field] is not None and not isinstance(item[field], str):
                raise ValidationError(f'{field} must be a string or null')
        if 'generationConfidence' in item:
            confidence = item['generationConfidence']
            if isinstance(confidence, bool) or not isinstance(confidence, (int, float)) or not math.isfinite(confidence) or not 0 <= confidence <= 1:
                raise ValidationError('generationConfidence must be a finite number from 0 to 1')
        result.append(item)
    return result


def _request_text_cost(questions: list[dict], guideline: str | None) -> int:
    """Return the size of caller-controlled text included in the FE payload."""
    return (len(guideline) if guideline is not None else 0) + sum(
        len(value)
        for question in questions
        for value in question.values()
        if isinstance(value, str)
    )


def _public_response(result: Any, action: str) -> dict:
    """Expose caller content and reported results, never raw execution diagnostics.

    FE historical/publicly editable JSON is not trusted execution provenance.
    Citation metadata is therefore explicitly unverified, even when a stored
    rawEvaluation claims that a real backend supplied it.
    """
    if not isinstance(result, dict):
        raise BackendError('Validation service returned an invalid response')

    def scalars(value: dict, fields: set[str]) -> dict:
        output = {}
        for key, item in value.items():
            if key not in fields:
                continue
            if isinstance(item, str):
                output[key] = item[:MAX_PUBLIC_SCALAR_TEXT_CHARS]
            elif item is None or isinstance(item, (bool, int)) or (
                isinstance(item, float) and math.isfinite(item)
            ):
                output[key] = item
        return output

    def item(value: Any) -> dict:
        if not isinstance(value, dict):
            raise BackendError('Validation service returned an invalid item')
        output = scalars(value, {
            'id', 'runId', 'order', 'question', 'expectedHandling', 'label', 'answer', 'reason',
            'manualLabel', 'manualReason', 'feedbackLabel', 'feedbackReason', 'createdAt', 'updatedAt',
        })
        output['error'] = 'validation_execution_failed' if value.get('error') else None
        output['answer_provenance'] = 'unknown'
        output['evidence_provenance'] = 'unknown'
        sources = value.get('sources')
        output['sources'] = []
        truncated = False
        if isinstance(sources, list):
            truncated = len(sources) > MAX_PUBLIC_EVIDENCE_SOURCES
            for source in sources[:MAX_PUBLIC_EVIDENCE_SOURCES]:
                if not isinstance(source, dict):
                    continue
                citation = {}
                for key in ('itemUid', 'sourceUid', 'folderKey', 'title', 'pageContent', 'page_content', 'contents'):
                    text = source.get(key)
                    if isinstance(text, str):
                        limit = (MAX_PUBLIC_EVIDENCE_EXCERPT_CHARS
                                 if key in {'pageContent', 'page_content', 'contents'}
                                 else MAX_PUBLIC_EVIDENCE_METADATA_CHARS)
                        citation[key] = text[:limit]
                        truncated = truncated or len(text) > limit
                page = source.get('pageNum')
                if isinstance(page, int) and not isinstance(page, bool) and page >= 0:
                    citation['pageNum'] = page
                if citation:
                    output['sources'].append(citation)
        if truncated:
            output['sources_truncated'] = True
        return output

    def run(value: Any, *, optional: bool = False) -> dict | None:
        if value is None:
            if optional:
                return None
            raise NotFoundError('Validation run was not found or is outside your scope')
        if not isinstance(value, dict) or not isinstance(value.get('id'), str) or not value['id']:
            raise BackendError('Validation service returned an invalid run')
        output = scalars(value, {
            'id', 'botId', 'botName', 'status', 'questionCount', 'guidelineText', 'createdAt', 'updatedAt',
        })
        summary = value.get('summary')
        if isinstance(summary, dict):
            output['summary'] = {key: count for key, count in summary.items()
                                 if key in {'total', 'completed', 'sufficient', 'partial', 'improvement'}
                                 and isinstance(count, int) and not isinstance(count, bool) and count >= 0}
        if 'items' in value:
            if not isinstance(value['items'], list):
                raise BackendError('Validation service returned an invalid item list')
            output['items'] = [item(entry) for entry in value['items']]
        return output

    listing = action == 'list_validation_runs'
    output = {'run': run(result.get('run'), optional=listing)}
    if listing:
        if not isinstance(result.get('runs'), list):
            raise BackendError('Validation service returned an invalid run list')
        output['runs'] = [run(entry) for entry in result['runs']]
    if action == 'start_validation_run':
        status = result.get('http_status')
        if type(status) is not int or status not in (200, 202):
            raise BackendError('Validation start response is missing its HTTP status')
        output['http_status'] = status
    return output


async def _call(ctx: AdminContext, action: str, bot_uid: str, *args, write: bool = False):
    method = getattr(ctx.backend, action, None)
    if not callable(method):
        raise ValidationError('Validation runs require the authenticated FE backend')
    if write:
        await ctx.resolve_actor()
    await ctx.backend.assert_read(ctx.actor_email, bot_uid)
    result = await method(bot_uid, *args)
    if write:
        from core.operations import _audit
        _audit(ctx, action, bot_uid=bot_uid)
    return _public_response(result, action)


async def create_validation_run(ctx: AdminContext, bot_uid: str, questions: list[dict], guideline: str | None = None) -> dict:
    bot_uid = _identifier(bot_uid, 'bot_uid')
    normalized = _questions(questions)
    if guideline is not None and not isinstance(guideline, str):
        raise ValidationError('guideline must be a string or null')
    if guideline is not None and len(guideline) > MAX_VALIDATION_GUIDELINE_CHARS:
        raise ValidationError(
            f'guideline must contain at most {MAX_VALIDATION_GUIDELINE_CHARS} characters'
        )
    if _request_text_cost(normalized, guideline) > MAX_VALIDATION_REQUEST_CHARS:
        raise ValidationError(
            f'validation request text must contain at most {MAX_VALIDATION_REQUEST_CHARS} characters'
        )
    body = {'botId': bot_uid, 'questionCount': len(normalized), 'questions': normalized}
    if guideline is not None:
        body['guidelineText'] = guideline
    return await _call(ctx, 'create_validation_run', bot_uid, body, write=True)


async def get_validation_run(ctx: AdminContext, bot_uid: str, run_uid: str) -> dict:
    bot_uid = _identifier(bot_uid, 'bot_uid')
    run_uid = _identifier(run_uid, 'run_uid')
    return await _call(ctx, 'get_validation_run', bot_uid, run_uid)


async def list_validation_runs(ctx: AdminContext, bot_uid: str, limit: int = 20) -> dict:
    bot_uid = _identifier(bot_uid, 'bot_uid')
    if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 50:
        raise ValidationError('limit must be an integer from 1 to 50')
    return await _call(ctx, 'list_validation_runs', bot_uid, limit)


async def start_validation_run(ctx: AdminContext, bot_uid: str, run_uid: str) -> dict:
    bot_uid = _identifier(bot_uid, 'bot_uid')
    run_uid = _identifier(run_uid, 'run_uid')
    result = await _call(ctx, 'start_validation_run', bot_uid, run_uid, write=True)
    # HTTP 202 means background work was scheduled, never that answers passed.
    if not isinstance(result, dict) or result.get('http_status') not in (200, 202):
        raise BackendError('Validation start response is missing its HTTP status')
    return result
