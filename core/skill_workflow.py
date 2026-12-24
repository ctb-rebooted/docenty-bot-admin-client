"""워크플로우 스킬(steps/tools)의 저장 전 순수 검증.

왜 여기서 막나: BE 는 `steps`/`tools` 를 **구조**만 검사한다(SkillStepDto/SkillToolDto).
스텝 사이의 의미(참조가 실제 앞선 스텝인지, tool 이름이 실존하는지)는 아무도 안 본다.
어긋나도 저장은 성공하고, 엔진(SkillStepEngine)은 런타임에 조용히 빈 문자열로 인자를
채우거나("도구를 찾을 수 없습니다") 대화 중간에 멈춘다 — 저작 시점에 잡는 게 유일하게
싸다. 순수 함수라 백엔드 없이 단독 테스트된다.

근거(BE `deep_agent_bot/skill_step_engine.py`, 2026-09 실측):
- 도구 표는 `{t.api_name: t for t in api_tools if t.api_name}` — api_name 없는 도구
  (knowledge_search)는 애초에 호출 대상이 될 수 없다.
- `$step_id.field` 는 `api_results` 에서 읽는다. `api_results` 는 **call_api 스텝만** 자기 id 로
  채운다 → 앞선 call_api 스텝만 참조 가능(성공 여부와는 무관하다: `api_results[step.id] = result_data`
  가 성공 판정보다 먼저 실행돼 타임아웃·에러 폴백 JSON 도 기록된다).
- `$` 없는 source 는 `collected_fields`(ask 가 모은 값)에서 읽는다 → 참조 검사 대상 아님.
"""

from __future__ import annotations

import re
from copy import deepcopy
from typing import Any
from urllib.parse import unquote, urlsplit

ACTIONS = ("ask", "confirm", "call_api")
EXTERNAL_API = "external_api"

# "$step_id.field" — step_id 에는 '.' 이 없고, field 는 나머지 전부(중첩 키 허용).
_REF = re.compile(r"^\$([^.]+)\.(.+)$")

_MASK = "***"

# 경로 세그먼트가 이 길이 이상이면 자격증명으로 보고 가린다(근거는 _mask_endpoint_secrets 참조).
_PATH_SECRET_MIN_LEN = 16

# 쿼리 값 매칭 — `?` 도 구분자로 취급해 `?a=1?b=2` 뒷부분 소실을 막는다.
_QUERY_VALUE_RE = re.compile(r"([^=&?#]+)=([^&?#]*)")


def _mask_headers(v: Any) -> Any:
    # 키 이름은 남긴다 — 무엇이 설정돼 있었는지는 감사에 필요하고, 이름 자체는 비밀이 아니다.
    return {k: _MASK for k in v} if isinstance(v, dict) else _MASK


def _mask_all(_v: Any) -> str:
    return _MASK


def _secret_len(seg: str) -> int:
    """경로 세그먼트의 "비밀다움" 길이 — **퍼센트 디코딩 후** 잰다.

    URL 인코딩된 한글은 한 글자가 9바이트(`%EC%A1%B0`)라 두 글자만 넘어도 임계를 넘어버린다
    (`/%EC%A1%B0%ED%9A%8C`(조회)=18자). 디코딩해서 재면 그 부류가 살아나고, Slack/Telegram
    토큰은 디코딩해도 길이가 그대로라 보안 손실이 0이다.
    """
    return len(unquote(seg))


def _mask_endpoint_secrets(v: Any) -> Any:
    """URL 에서 자격증명이 들어올 수 있는 자리만 가리고 구조는 남긴다.

    가리는 자리 3곳:
    1. **userinfo** (`//user:pass@host`) — 통째로 제거. 사용자명도 남기지 않는다(계정명 자체가 단서).
    2. **쿼리 값** — BE 는 엔드포인트에 박힌 고정 인증 파라미터를 공식 지원한다
       (`deep_agent_bot/tools/_url.py: split_fixed_query` — "고정 인증 파라미터(OC, apiKey 등)").
       즉 `?serviceKey=SECRET` 은 오작동이 아니라 정상 경로라 실제 키가 여기로 들어온다.
    3. **긴 경로 세그먼트** — Slack 웹훅(`/services/T00/B00/<token>`)·Telegram
       (`/bot<id>:<token>/sendMessage`)처럼 비밀이 **경로에** 박히는 게 실전에서 가장 흔하다.

    경로 임계값 `_PATH_SECRET_MIN_LEN`: 정상 경로 세그먼트(`v1`, `orders`, `sendMessage`=11,
    `services`=8)는 짧고, 토큰은 길다(Slack 위 예시 17자, Telegram 23자). 16 은 그 사이를 가른다.
    임계 미달 세그먼트를 건드리면 "어느 엔드포인트였나"를 잃어 감사 가치가 죽으므로 남긴다.

    되쓰기 방어와 짝이다 — 여기서 만드는 모든 형태를 `_has_masked_endpoint_value` 가 검출해야 한다.
    """
    if not isinstance(v, str):
        return v
    scheme, sep, rest = v.partition("://")
    if not sep:  # 스킴 없는 값은 URL 로 취급하지 않는다(구조를 모른 채 자르면 더 위험)
        return v
    # 프래그먼트·쿼리를 authority 보다 **먼저** 떼어낸다. `/` 로 먼저 자르면 경로 없는 URL
    # (`https://host?k=v`)의 쿼리가 authority 에 삼켜져 마스킹을 통째로 건너뛴다.
    rest, hsep, frag = rest.partition("#")
    rest, qsep, query = rest.partition("?")
    authority, slash, path = rest.partition("/")
    if authority.rpartition("@")[0]:  # userinfo 제거. 빈 userinfo(`//@host`)는 비밀이 아니므로 건드리지 않는다
        authority = f"{_MASK}@{authority.rpartition('@')[2]}"
    # 긴 경로 세그먼트만 값 마스킹 — 슬래시 구조와 짧은 세그먼트는 보존
    path = "/".join(_MASK if _secret_len(seg) >= _PATH_SECRET_MIN_LEN else seg for seg in path.split("/"))
    # 쿼리 값 마스킹. `?` 가 여러 개인 URL 도 뒷부분을 잃지 않도록 `?` 를 구분자로 함께 취급한다
    # (기존 구현은 `?a=1?b=2` 를 `?a=***` 로 만들어 `?b=2` 를 소실시켰다).
    query = _QUERY_VALUE_RE.sub(rf"\1={_MASK}", query)
    out = f"{scheme}://{authority}"
    if slash:
        out += "/" + path
    if qsep:
        out += "?" + query
    if hsep:
        out += "#" + frag
    return out


# 감사 로그·반환값에서 가리는 도구 필드 → 마스킹 방식. 마스킹 루프가 이 표를 그대로 돌기 때문에
# 여기에 필드를 추가하면 실제로 가려진다(정의만 되고 안 쓰이는 오신호 상수 금지).
_SECRET_TOOL_FIELDS = {
    "api_headers": _mask_headers,
    "api_body_template": _mask_all,
    "api_endpoint": _mask_endpoint_secrets,
}

# `get_skill` is an MCP/model-facing read, rather than an internal backend read.
# Keep this deliberately small and positive: adding a field to the backend DTO
# must not make it visible in an LLM transcript by accident.  The tool/step
# fields are the documented workflow authoring surface (adapters/mcp_server.py).
_PUBLIC_SKILL_FIELDS = (
    "uid",
    "name",
    "description",
    "active",
    "priority",
    "trigger_condition",
    "instructions",
    "content_refs",
)
_PUBLIC_TOOL_FIELDS = (
    "type",
    "api_name",
    "api_description",
    "api_endpoint",
    "api_method",
    "api_headers",
    "api_body_template",
    "api_required_fields",
)
_PUBLIC_STEP_FIELDS = (
    "id",
    "action",
    "tool",
    "field_mapping",
    "prompt",
    "required_fields",
    "max_failures",
    "failure_prompt",
    "retry_safe",
)


def redact_tool_secrets(tools: Any) -> list:
    """도구 목록의 비밀 필드를 가린 **사본**을 만든다(원본 불변).

    감사 로그(`core/audit.py`: "never secrets")와 어댑터 반환값 전용이다. 백엔드로 나가는
    본문에는 절대 쓰지 마라 — 진짜 값이 가야 한다. BE `_to_resp` 가 `api_headers` 를
    그대로 돌려주기 때문에(2026-09 실측) get_skill 로 읽은 before 에는 실제 API 키가 들어있다.
    헤더는 **키 이름은 남기고 값만** 가린다(무엇이 설정돼 있었는지는 감사에 필요).
    """
    out = []
    for t in tools if isinstance(tools, list) else []:
        if not isinstance(t, dict):
            out.append(t)
            continue
        red = dict(t)
        for field, mask in _SECRET_TOOL_FIELDS.items():
            if red.get(field) is not None:
                red[field] = mask(red[field])
        out.append(red)
    return out


def project_public_tools(tools: Any) -> list[dict]:
    """Return the explicit, secret-safe tool contract exposed to MCP clients.

    This is intentionally not a generic ``dict`` copy plus redaction.  Backend
    responses can gain private fields without a corresponding MCP review, and a
    broad copy would immediately disclose them.  Secret values become stable
    ``***`` placeholders while their key/field metadata remains available for
    an opaque read-modify-write (resolved by ``restore_projected_tool_secrets``).
    """
    out: list[dict] = []
    for tool in tools if isinstance(tools, list) else []:
        if not isinstance(tool, dict):
            # A malformed backend tool is not useful to an author and must not
            # be reflected verbatim into a transcript.
            continue
        public = {field: deepcopy(tool[field]) for field in _PUBLIC_TOOL_FIELDS if field in tool}
        for field, mask in _SECRET_TOOL_FIELDS.items():
            if field in public and public[field] is not None:
                # Public reads never reveal an endpoint at all: credentials can
                # occupy arbitrary path segments that no heuristic can classify
                # perfectly. Audit views may retain a masked URL shape, but the
                # model-facing projection uses one opaque preserve sentinel.
                public[field] = _MASK if field == "api_endpoint" else mask(public[field])
        out.append(public)
    return out


def project_public_skill(skill: Any) -> dict:
    """Allowlist-project a backend skill before it can reach an MCP transcript."""
    if not isinstance(skill, dict):
        return {}
    public = {field: deepcopy(skill[field]) for field in _PUBLIC_SKILL_FIELDS if field in skill}
    public["steps"] = project_public_steps(skill.get("steps"))
    public["tools"] = project_public_tools(skill.get("tools"))
    return public


def project_public_steps(steps: Any) -> list[dict]:
    """Project workflow steps with the same positive-contract rule as tools."""
    if not isinstance(steps, list):
        return []
    return [
        {field: deepcopy(step[field]) for field in _PUBLIC_STEP_FIELDS if field in step}
        for step in steps
        if isinstance(step, dict)
    ]


def _has_masked_endpoint_value(url: str) -> bool:
    """`_mask_endpoint_secrets` 가 만들 수 있는 **모든** 형태를 검출한다.

    검출 누락은 곧 파괴적 쓰기다 — 마스킹된 URL 이 조용히 저장되면 엔드포인트가 깨진다.
    형태 3종: 쿼리 값 `k=***`, userinfo `//***@`, 경로 세그먼트 `/***`.
    """
    _, sep, rest = url.partition("://")
    if not sep:
        return False
    rest = rest.partition("#")[0]
    rest, _, query = rest.partition("?")
    authority, slash, path = rest.partition("/")
    if f"{_MASK}@" in authority:
        return True
    if slash and _MASK in path.split("/"):
        return True
    return any(m.group(2) == _MASK for m in _QUERY_VALUE_RE.finditer(query))


def _tool_identity(tool: dict) -> tuple[str, str] | None:
    """Stable public identity for an external API tool.

    ``api_name`` is the name used by workflow steps and is unique in an
    executable workflow.  It is therefore the only stable identity available
    across the backend DTO and the public projection; list position is not safe
    (an editor may reorder tools).  Do not attempt an opaque restoration for a
    tool without this identity.
    """
    name = tool.get("api_name")
    if tool.get("type") != EXTERNAL_API or not isinstance(name, str) or not name:
        return None
    return (EXTERNAL_API, name)


def _placeholder_error() -> ValueError:
    # Keep this deliberately value-free: callers may have supplied a credential
    # canary, and operation errors are themselves MCP-visible.
    return ValueError(
        "가려진 비밀 placeholder는 현재 external_api 도구 하나와 안전하게 연결될 때만 사용할 수 있습니다. "
        "도구 이름을 유지한 채 get_skill 결과를 수정하거나, 새 실제 비밀 값을 제공하세요."
    )


def _restore_tool_placeholders(incoming: dict, previous: dict) -> dict:
    """Merge public ``***`` placeholders with a matching raw backend tool.

    Only a placeholder is restored.  A non-placeholder incoming value is a
    deliberate replacement and is left intact, so rotating a credential still
    works.  Endpoint placeholders are all-or-nothing: joining a changed public
    URL to a secret raw URL is ambiguous and could silently send credentials to
    a different destination, so it fails closed.
    """
    resolved = deepcopy(incoming)
    restored_secret = False

    headers = resolved.get("api_headers")
    if headers == _MASK:
        if "api_headers" not in previous:
            raise _placeholder_error()
        resolved["api_headers"] = deepcopy(previous["api_headers"])
        restored_secret = True
    elif isinstance(headers, dict):
        old_headers = previous.get("api_headers")
        for name, value in headers.items():
            if value == _MASK:
                if not isinstance(old_headers, dict) or name not in old_headers:
                    raise _placeholder_error()
                headers[name] = deepcopy(old_headers[name])
                restored_secret = True

    if resolved.get("api_body_template") == _MASK:
        if "api_body_template" not in previous:
            raise _placeholder_error()
        resolved["api_body_template"] = deepcopy(previous["api_body_template"])
        restored_secret = True

    endpoint = resolved.get("api_endpoint")
    if endpoint == _MASK:
        old_endpoint = previous.get("api_endpoint")
        if not isinstance(old_endpoint, str) or not old_endpoint:
            raise _placeholder_error()
        resolved["api_endpoint"] = old_endpoint
    elif isinstance(endpoint, str) and _has_masked_endpoint_value(endpoint):
        old_endpoint = previous.get("api_endpoint")
        if not isinstance(old_endpoint, str) or _mask_endpoint_secrets(old_endpoint) != endpoint:
            raise _placeholder_error()
        resolved["api_endpoint"] = old_endpoint

    # 헤더·바디의 비밀을 되살렸다면 **목적지가 그대로여야 한다.** 그렇지 않으면 `***` 를
    # 유지한 채 api_endpoint 만 바꿔 저장된 자격증명을 다른 호스트로 보낼 수 있다
    # (Authorization 헤더가 attacker.example 로 실려 나간다). 쿼리는 바뀌어도 되지만
    # scheme·host·port·path 는 같아야 한다.
    if restored_secret and _destination(resolved.get("api_endpoint")) != _destination(previous.get("api_endpoint")):
        raise ValueError(
            "가려진 비밀(***)을 유지하면서 api_endpoint 의 목적지(scheme·host·port·path)를 바꿀 수 없습니다. "
            "목적지를 바꾸려면 헤더·바디의 비밀 값을 새로 제공하세요."
        )
    return resolved


def _destination(endpoint: Any) -> tuple | None:
    if not isinstance(endpoint, str):
        return None
    try:
        u = urlsplit(endpoint.strip())
        scheme = u.scheme.lower()
        # `https://x/a` 와 `https://x:443/a` 는 같은 목적지다.
        port = u.port or {"http": 80, "https": 443}.get(scheme)
        return (scheme, (u.hostname or "").lower(), port, u.path or "/")
    except ValueError:
        return None


def restore_projected_tool_secrets(incoming_tools: Any, previous_tools: Any) -> list[dict]:
    """Resolve safe public placeholders before a workflow replacement writes.

    A public projection intentionally never contains credentials.  On a
    read-modify-write, ``***`` means "retain the raw value of this same tool",
    not a literal credential.  Matching is by the unique external API name,
    never by array position.  Missing or duplicated matches are rejected rather
    than guessing and risking a cross-tool secret transfer.
    """
    if not isinstance(incoming_tools, list):
        return incoming_tools
    previous_by_identity: dict[tuple[str, str], list[dict]] = {}
    for tool in previous_tools if isinstance(previous_tools, list) else []:
        if isinstance(tool, dict) and (identity := _tool_identity(tool)) is not None:
            previous_by_identity.setdefault(identity, []).append(tool)

    resolved: list[dict] = []
    for tool in incoming_tools:
        if not isinstance(tool, dict):
            resolved.append(tool)
            continue
        contains_placeholder = (
            tool.get("api_headers") == _MASK
            or (isinstance(tool.get("api_headers"), dict) and _MASK in tool["api_headers"].values())
            or tool.get("api_body_template") == _MASK
            or (
                isinstance(tool.get("api_endpoint"), str)
                and (tool["api_endpoint"] == _MASK or _has_masked_endpoint_value(tool["api_endpoint"]))
            )
        )
        if not contains_placeholder:
            resolved.append(deepcopy(tool))
            continue
        identity = _tool_identity(tool)
        matches = previous_by_identity.get(identity, []) if identity is not None else []
        if len(matches) != 1:
            raise _placeholder_error()
        resolved.append(_restore_tool_placeholders(tool, matches[0]))
    return resolved


def _assert_not_masked(index: int, tool: dict) -> None:
    """가려진 값(`***`)이 그대로 되돌아오면 거부한다.

    직접 검증 경로에는 이전 raw 도구가 없어 placeholder를 해석할 수 없다. 그 상태에서
    BE 타입(`dict[str, str]`)에도 맞는 placeholder를 보내면 **라이브 API 키가 리터럴
    '***' 로 덮인다**. `set_skill_workflow`만 이전 도구와 안정 identity를 대조해 먼저
    복원하며, 대조할 수 없는 호출은 여기서 거부한다.
    """
    hint = (
        f"tools[{index}]{{{tool.get('api_name') or tool.get('type')}}} 에 가려진 값('{_MASK}')이 들어있습니다 "
        "— before/감사 로그의 마스킹된 사본을 그대로 되밀면 실제 API 키가 '***' 로 덮입니다. "
        "set_skill_workflow 에는 get_skill의 projection을 그대로 보내거나 새 실제 비밀 값을 보내세요."
    )
    for field in _SECRET_TOOL_FIELDS:
        v = tool.get(field)
        if v is None:
            continue
        if v == _MASK:
            raise ValueError(hint)
        if isinstance(v, dict) and any(hv == _MASK for hv in v.values()):
            raise ValueError(hint)
        if field == "api_endpoint" and isinstance(v, str) and _has_masked_endpoint_value(v):
            raise ValueError(hint)


_BLOCKED_HOST_SUFFIXES = (".internal", ".local", ".localhost", ".svc", ".cluster.local")


def _assert_public_endpoint(name: str, endpoint: Any) -> None:
    """스킬 도구가 **공개 인터넷 주소만** 부르게 한다.

    BE 는 스킬 엔드포인트를 IP 제한 없이 호출하고 응답 본문을 봇 모델에 돌려준다.
    그래서 엔드포인트가 사설망·루프백·링크로컬이면 그 서버 안쪽을 읽는 통로가 된다 —
    특히 `169.254.169.254`/`metadata.google.internal` 은 헤더 하나(Metadata-Flavor)로
    서비스 계정 토큰을 내준다. 근본 방어는 BE(호출 시점 DNS 해석 후 IP 검사)에 있어야
    하고 이건 MCP 로 들어오는 경로만 막는 앞단이다. DNS 로 사설 IP 를 가리키는 도메인은
    여기서 못 막는다.
    """
    import ipaddress

    import httpx

    if not isinstance(endpoint, str):
        raise ValueError(f"external_api 도구 '{name}' 의 api_endpoint 는 문자열이어야 합니다.")
    # 호스트는 **BE 가 실제로 쓰는 파서(httpx)** 로 정규화한 뒤 본다. urlsplit 은 `。`·`．`·`｡`
    # 를 평범한 글자로 두지만 httpx 는 IDNA 처리에서 `.` 로 바꾼다 — `169．254．169．254` 가
    # 검사를 지나 메타데이터 서버로 갔다.
    try:
        u = httpx.URL(endpoint.strip())
        # raw_host 는 IDNA 를 거친 ASCII(퓨니코드)다. host 는 유니코드로 되돌려 준다.
        host = u.raw_host.decode("ascii").lower().rstrip(".")
        scheme = u.scheme
    except Exception as exc:
        raise ValueError(f"external_api 도구 '{name}' 의 api_endpoint 가 올바른 URL 이 아닙니다.") from exc
    if scheme not in ("http", "https") or not host or not host.isascii():
        raise ValueError(f"external_api 도구 '{name}' 의 api_endpoint 는 http(s) 절대 URL 이어야 합니다.")
    # 점 없는 이름(`app`·`redis`)은 컨테이너·클러스터 안에서만 뜻이 있다.
    blocked = "." not in host.strip("[]") or host.endswith(_BLOCKED_HOST_SUFFIXES)
    try:
        ip = ipaddress.ip_address(host.strip("[]"))
    except ValueError:
        # 정수·8진·16진·혼합 진법(`2852039166`·`0177.0.0.1`·`169.254.0xa9.0xfe`)은 OS 의
        # inet_aton 이 IP 로 읽고 그대로 접속한다. 같은 파서로 판정한다.
        import socket
        try:
            ip = ipaddress.IPv4Address(socket.inet_aton(host))
        except (OSError, ValueError):
            ip = None
    if ip is not None:
        if ip.version == 6:
            # IPv4 를 품은 IPv6 표기(매핑 ::ffff:a.b.c.d, 호환 ::a.b.c.d, NAT64 64:ff9b::/96)는
            # 안의 IPv4 로 판정한다. 그대로 두면 `[::a9fe:a9fe]` 가 전역 주소로 보인다.
            n = int(ip)
            if ip.ipv4_mapped or n >> 32 == 0 or (n >> 32) == 0x64FF9B << 64:
                ip = ipaddress.IPv4Address(n & 0xFFFFFFFF)
        blocked = blocked or not ip.is_global
    if blocked:
        raise ValueError(
            f"external_api 도구 '{name}' 의 api_endpoint 가 내부·사설 주소를 가리킵니다({host}). "
            "공개 인터넷 주소만 쓸 수 있습니다. 이미 저장돼 있던 도구라면 이 도구의 주소를 바꾸거나 "
            "tools 에서 빼야 워크플로우를 저장할 수 있습니다(워크플로우는 통째로 검증된다)."
        )


def _external_api_names(tools: list[Any]) -> set[str]:
    """호출 가능한 external_api 도구 이름. 엔진의 도구 표와 같은 필터를 쓴다.

    엔진은 `[t for t in skill.tools if t.type == EXTERNAL_API and t.api_endpoint]` 로 후보를
    추린 뒤 `{t.api_name: t ...}` 로 접는다(skill_bridge.py:44, engine.py:2350). 즉
    **api_endpoint 없는 도구는 아예 표에 없고**, 이름이 겹치면 뒤엣것만 남는다.
    """
    names: set[str] = set()
    for i, t in enumerate(tools):
        if not isinstance(t, dict):
            raise ValueError(f"tools[{i}] 는 객체(dict)여야 합니다: {t!r}")
        _assert_not_masked(i, t)
        if t.get("type") != EXTERNAL_API:
            continue
        if t.get("api_endpoint"):
            _assert_public_endpoint(t.get("api_name") or f"tools[{i}]", t["api_endpoint"])
        name = t.get("api_name")
        if not name:
            continue  # 이름 없는 도구는 애초에 호출 대상이 아니다(참조되면 아래 tool 검사에서 걸린다).
        if not t.get("api_endpoint"):
            raise ValueError(
                f"external_api 도구 '{name}' 에 api_endpoint 가 없습니다 "
                "— 엔진의 도구 표에 실리지 않아 런타임에 '도구를 찾을 수 없습니다'가 됩니다."
            )
        if name in names:
            raise ValueError(
                f"external_api 도구 이름이 중복됩니다: '{name}' "
                "— 엔진은 뒤엣것만 남겨서 앞 도구가 도달 불가가 됩니다."
            )
        names.add(name)
    return names


def _assert_required_fields(sid: str, required: Any) -> None:
    """ask 스텝이 실제로 무언가를 물을 수 있는지 본다.

    빈 목록은 아무것도 묻지 않고 지나가는 죽은 스텝이고, 빈 문자열 원소는 더 나쁘다:
    엔진의 `missing = [f for f in required if f not in collected]` 이 그 원소를 영원히
    못 채워 해당 ask 스텝이 무한 반복한다. 원소 하나만 비어도 전체가 막히므로 전수 검사한다.
    """
    if not isinstance(required, list) or not required:
        raise ValueError(
            f"ask 스텝 '{sid}' 의 required_fields 가 비어있거나 리스트가 아닙니다: {required!r} "
            "— 아무것도 묻지 않고 지나가는 죽은 스텝입니다."
        )
    for f in required:
        if not isinstance(f, str) or not f.strip():
            raise ValueError(
                f"ask 스텝 '{sid}' 의 required_fields 에 쓸 수 없는 필드명이 있습니다: {f!r} "
                "— 빈 필드명은 영원히 수집되지 않아 그 스텝이 무한 반복합니다."
            )


def validate_workflow(steps: Any, tools: Any) -> None:
    """워크플로우가 실행 가능한지 검사한다. 문제가 있으면 `ValueError` 로 중단한다.

    통과하면 `None`. 호출자는 통과 뒤에만 백엔드에 write 해야 한다(원자적 교체).
    """
    if not isinstance(steps, list) or not isinstance(tools, list):
        raise ValueError("steps 와 tools 는 각각 리스트여야 합니다.")

    api_names = _external_api_names(tools)
    seen: set[str] = set()          # 여기까지 등장한 스텝 id(현재 스텝 제외)
    prior_call_api: set[str] = set()  # 그중 call_api 스텝 id — $ref 가 가리킬 수 있는 대상

    for i, step in enumerate(steps):
        if not isinstance(step, dict):
            raise ValueError(f"steps[{i}] 는 객체(dict)여야 합니다.")

        sid = step.get("id")
        if not isinstance(sid, str) or not sid.strip():
            raise ValueError(f"steps[{i}] 에 스텝 id 가 없습니다(각 스텝은 고유한 id 가 필요).")
        if sid in seen:
            raise ValueError(f"스텝 id 가 중복됩니다: '{sid}' — id 는 참조 키라 고유해야 합니다.")

        action = step.get("action")
        if action not in ACTIONS:
            raise ValueError(f"스텝 '{sid}' 의 action 이 올바르지 않습니다: {action!r} (허용: {'|'.join(ACTIONS)})")

        if action == "ask":
            _assert_required_fields(sid, step.get("required_fields"))

        if action == "call_api":
            tool = step.get("tool")
            if tool not in api_names:
                raise ValueError(
                    f"call_api 스텝 '{sid}' 의 tool {tool!r} 이 tools 안의 external_api 도구에 없습니다. "
                    f"사용 가능: {sorted(api_names) or '(없음)'}"
                )

        # field_mapping 은 현재 스텝을 seen 에 넣기 **전에** 검사해야 자기참조가 걸린다.
        mapping = step.get("field_mapping") or {}
        if not isinstance(mapping, dict):
            raise ValueError(f"스텝 '{sid}' 의 field_mapping 은 객체(dict)여야 합니다.")
        for param, source in mapping.items():
            if not isinstance(source, str):
                raise ValueError(
                    f"스텝 '{sid}' 의 field_mapping['{param}'] 값이 문자열이 아닙니다: {source!r} "
                    "(BE 도 dict[str, str] 만 받습니다)"
                )
            m = _REF.match(source)
            if not m:
                if source.startswith("$"):
                    # 엔진은 '$' 로 시작하면 무조건 참조로 해석하고, 형태가 깨지면 collected 로
                    # 폴백하지 않고 빈 문자열을 넣는다(_resolve_arguments). 리터럴로 봐주면 안 된다.
                    raise ValueError(
                        f"스텝 '{sid}' 의 field_mapping['{param}'] 참조 형식이 잘못됐습니다: {source!r} "
                        "('$스텝id.필드' 형태여야 합니다. 수집한 값을 쓰려면 '$' 없이 필드명만)"
                    )
                continue  # 리터럴 source → collected_fields 에서 해석. 참조 검사 대상 아님.
            ref_id = m.group(1)
            if ref_id not in seen:
                raise ValueError(
                    f"스텝 '{sid}' 의 field_mapping['{param}'] 이 앞서지 않은 스텝을 참조합니다: '{ref_id}' "
                    "(전방 참조·자기 참조·없는 스텝은 런타임에 빈 값이 됩니다)"
                )
            if ref_id not in prior_call_api:
                raise ValueError(
                    f"스텝 '{sid}' 의 field_mapping['{param}'] 이 call_api 가 아닌 스텝 '{ref_id}' 을 참조합니다 "
                    "(API 결과는 call_api 스텝만 남깁니다. ask 로 모은 값은 '$' 없이 필드명만 쓰세요)"
                )

        seen.add(sid)
        if action == "call_api":
            prior_call_api.add(sid)
