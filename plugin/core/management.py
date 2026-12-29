"""Explicit consumer management workflows; FE owns resource and host authorization."""
from __future__ import annotations

import re
from urllib.parse import urlsplit

import httpx

from core.context import AdminContext
from core.errors import NotFoundError, ValidationError

_ASSETS = {'avatarUrl', 'coverImageUrl', 'buttonImageUrl'}
_BOOLEANS = {'showButtonLabelText', 'persistLabelDismiss'}
_NUMBERS = {'buttonSize': (40, 100), 'marginX': (0, 200), 'marginY': (0, 200)}
_FIELDS = _ASSETS | _BOOLEANS | set(_NUMBERS) | {'name', 'themeColor', 'welcomeBubbles', 'buttonLabelText', 'anchor'}
_ANCHORS = {'bottom-right', 'bottom-left', 'top-right', 'top-left'}


def _id(value):
    if not isinstance(value, str) or not value.strip():
        raise ValidationError('Resource ID must be a nonempty string')
    return value.strip()


def _text(value, maximum, *, nonempty=False):
    if not isinstance(value, str) or len(value) > maximum or (nonempty and not value.strip()):
        raise ValidationError('Invalid profile text')
    return value


def _asset(value):
    value = _text(value, 2048, nonempty=True).strip()
    if re.search(r'[\\\x00-\x20\x7f]', value) or not re.match(r'^https?://', value, re.I):
        raise ValidationError('Asset URLs must use absolute HTTP(S) without credentials')
    try:
        parsed = urlsplit(value)
        if not parsed.hostname or parsed.username is not None or parsed.password is not None:
            raise ValueError()
        parsed.port
    except ValueError as exc:
        raise ValidationError('Invalid asset URL') from exc
    return value


def validate_profile(changes):
    if not isinstance(changes, dict) or not changes or set(changes) - _FIELDS:
        raise ValidationError('Supply supported profile fields only')
    body = dict(changes)
    for key, value in body.items():
        if key in _ASSETS:
            if key != 'coverImageUrl' or value is not None:
                body[key] = _asset(value)
        elif key in _BOOLEANS:
            if not isinstance(value, bool):
                raise ValidationError('Profile flags must be boolean')
        elif key in _NUMBERS:
            low, high = _NUMBERS[key]
            if isinstance(value, bool) or not isinstance(value, int) or not low <= value <= high:
                raise ValidationError('Invalid profile size or margin')
        elif key == 'name':
            body[key] = _text(value.strip() if isinstance(value, str) else value, 200, nonempty=True)
        elif key == 'buttonLabelText':
            _text(value, 500)
        elif key == 'themeColor':
            if not isinstance(value, str) or not re.fullmatch(r'#[0-9a-fA-F]{6}', value):
                raise ValidationError('themeColor must be #RRGGBB')
        elif key == 'anchor':
            if not isinstance(value, str) or value not in _ANCHORS:
                raise ValidationError('Invalid anchor')
        elif key == 'welcomeBubbles':
            if not isinstance(value, list) or not 1 <= len(value) <= 5:
                raise ValidationError('Supply 1 to 5 welcome bubbles')
            bubbles = []
            for bubble in value:
                if not isinstance(bubble, dict) or set(bubble) - {'text', 'imagePath', 'imageAlt', 'linkUrl'}:
                    raise ValidationError('Invalid welcome bubble fields')
                item = dict(bubble)
                for field in ('imagePath', 'linkUrl'):
                    if item.get(field) is not None:
                        item[field] = _asset(item[field])
                if item.get('text') is not None:
                    item['text'] = _text(item['text'], 10000).strip()
                if item.get('imageAlt') is not None:
                    _text(item['imageAlt'], 500)
                if not item.get('text') and not item.get('imagePath'):
                    raise ValidationError('Bubble needs text or image')
                if item.get('linkUrl') and not item.get('imagePath'):
                    raise ValidationError('Bubble link requires image')
                bubbles.append(item)
            body[key] = bubbles
    return body


# 워크스페이스 범위 도구는 `whoami` 가 돌려준 ws_uid 로 부르게 되는데, **그 목록에는
# 쓸 수 없는 워크스페이스가 섞여 있다.** FE `/api/v2/me` 는 멤버십의 deletedAt 만 거르고
# 워크스페이스 자신의 deletedAt 은 안 본다. 그래서 삭제된 워크스페이스가 목록에 남고,
# 관리 라우트는 그걸 `404 Workspace not found` 로 막는다.
# 실측(2026-10-14, prod): 한 계정의 워크스페이스 40개 중 24개가 이 404 였다.
#
# 그대로 404 를 올리면 호출자는 "내가 uid 를 잘못 넣었나" 로 읽는다. 무엇을 해야 하는지
# 말해 준다 — 다른 워크스페이스를 고르라는 것.
_WS_SCOPED = frozenset({
    'list_workspace_sources', 'list_ingest_tasks',
    'get_workspace_usage', 'get_workspace_subscription',
})


def _is_deleted_workspace(exc: Exception) -> bool:
    # 상태코드만 보면 안 된다 — 라우트가 배포되지 않은 FE 도 404(HTML)를 돌려준다. 그걸
    # '삭제된 워크스페이스' 로 바꾸면 계약 결함이 "다른 워크스페이스를 고르라" 로 가려진다.
    # FE 관리 라우트의 응답 모양: HTTP 404 + {"message": "Workspace not found"}
    # (core-management/access.ts managementError).
    response = getattr(exc, 'response', None)
    if not isinstance(exc, httpx.HTTPStatusError) or getattr(response, 'status_code', None) != 404:
        return False
    try:
        body = response.json()
    except ValueError:
        return False
    return isinstance(body, dict) and body.get('message') == 'Workspace not found'


def _explain(action: str, resource_id: str, exc: Exception) -> Exception:
    if action not in _WS_SCOPED or not _is_deleted_workspace(exc):
        return exc
    return NotFoundError(
        f"워크스페이스 {resource_id} 를 쓸 수 없습니다(삭제되었거나 접근 대상이 아닙니다). "
        "whoami 가 돌려주는 목록에는 **이미 삭제된 워크스페이스도 섞여 있습니다** - "
        "FE 가 멤버십만 걸러서 그렇습니다. 다른 워크스페이스로 다시 시도하세요."
    )


async def _call(ctx, action, resource_id, *args, write=False):
    resource_id = _id(resource_id)
    method = getattr(ctx.backend, action, None)
    if not callable(method):
        raise ValidationError('Management requires the authenticated FE backend')
    if write:
        await ctx.resolve_actor()
    # Workspace and bot roles are enforced by each concrete FE route. Never
    # pass a workspace ID to the older bot-scoped assert_read helper.
    try:
        result = await method(resource_id, *args)
    except Exception as exc:
        explained = _explain(action, resource_id, exc)
        if explained is exc:
            raise
        raise explained from exc
    if write:
        from core.operations import _audit
        _audit(ctx, action, bot_uid=resource_id, fields=sorted(args[0]))
    return result


async def get_bot_profile(ctx: AdminContext, bot_uid: str) -> dict:
    return await _call(ctx, 'get_bot_profile', bot_uid)


async def update_bot_profile(ctx: AdminContext, bot_uid: str, changes: dict) -> dict:
    return await _call(ctx, 'update_bot_profile', bot_uid, validate_profile(changes), write=True)


async def get_bot_installation(ctx: AdminContext, bot_uid: str) -> dict:
    return await _call(ctx, 'get_bot_installation', bot_uid)


async def list_workspace_sources(ctx: AdminContext, workspace_uid: str) -> dict:
    return await _call(ctx, 'list_workspace_sources', workspace_uid)


async def list_ingest_tasks(ctx: AdminContext, workspace_uid: str, state: str = 'active', page: int | None = None, limit: int | None = None) -> dict:
    if state not in ('active', 'history'):
        raise ValidationError('state must be active or history')
    if state == 'active' and (page is not None or limit is not None):
        raise ValidationError('Pagination is supported only for history')
    for value, maximum in ((page, 9007199254740991), (limit, 100)):
        if value is not None and (isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= maximum):
            raise ValidationError('Invalid pagination')
    return await _call(ctx, 'list_ingest_tasks', workspace_uid, state, page, limit)


async def get_workspace_usage(ctx: AdminContext, workspace_uid: str) -> dict:
    return await _call(ctx, 'get_workspace_usage', workspace_uid)


async def get_workspace_subscription(ctx: AdminContext, workspace_uid: str) -> dict:
    return await _call(ctx, 'get_workspace_subscription', workspace_uid)
