"""신원(principal) 계층 — "사용자가 본인임"을 증명한다. 신원의 안정 키는 **email**.

도슨티 로그인은 Google/Kakao 소셜 OAuth(NextAuth) 다(자체 OAuth 서버·이메일+비번 로그인 없음).
따라서 GUI 는 "Google 로 로그인" → Google ID 토큰을 받고, 이 모듈이 그 토큰을 검증해 email 을 얻는다.
- 비밀번호를 받지 않는다(Google 이 처리). 토큰은 Google 공개키로 검증 → email 위변조 불가.
- email → 역할 매핑은 authz.py(Postgres).

토큰 종류 자동 판별:
- 점 2개(header.payload.sig) = Google ID 토큰(JWT) → Google 검증.
- 점 1개(body.sig) = 내부 HMAC capability 토큰(운영/테스트용).
운영자 자가호스팅: DCTY_OPERATOR_EMAIL 로 특정 사용자를 대행(이 경우에도 역할 검증 적용).

Kakao 로그인 사용자는 Kakao OIDC 검증을 별도 추가해야 한다(TODO).
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import time

from core.errors import PrincipalError  # canonical — not a local def


# ── 내부 HMAC capability 토큰(운영/테스트) ─────────────────────────────────────


def _secret() -> bytes:
    s = os.getenv("DCTY_MCP_TOKEN_SECRET")
    if not s:
        raise PrincipalError("DCTY_MCP_TOKEN_SECRET 가 설정되지 않았습니다.")
    return s.encode()


def _b64u_encode(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


def _b64u_decode(s: str) -> bytes:
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


def mint_token(email: str, ttl_seconds: int = 900) -> str:
    """내부 HMAC 토큰 생성(테스트/운영용). payload = {email, exp}."""
    payload = {"email": email, "exp": int(time.time()) + ttl_seconds}
    body = _b64u_encode(json.dumps(payload, separators=(",", ":")).encode())
    sig = hmac.new(_secret(), body.encode(), hashlib.sha256).hexdigest()
    return f"{body}.{sig}"


def verify_hmac_token(token: str) -> str:
    """내부 HMAC 토큰 검증 → email."""
    try:
        body, sig = token.split(".", 1)
    except ValueError as e:
        raise PrincipalError("토큰 형식 오류") from e
    expected = hmac.new(_secret(), body.encode(), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(expected, sig):
        raise PrincipalError("토큰 서명 불일치")
    payload = json.loads(_b64u_decode(body))
    if int(payload.get("exp", 0)) < int(time.time()):
        raise PrincipalError("토큰 만료")
    email = payload.get("email")
    if not email:
        raise PrincipalError("토큰에 email 없음")
    return email


# ── Google ID 토큰(OIDC) 검증 ─────────────────────────────────────────────────


def verify_google_id_token(token: str) -> str:
    """Google ID 토큰을 Google 공개키로 검증 → 검증된 email.

    audience(DCTY_GOOGLE_CLIENT_ID)는 GUI 가 쓰는 Google OAuth 클라이언트 ID. email_verified 필수.
    """
    client_id = os.getenv("DCTY_GOOGLE_CLIENT_ID")
    if not client_id:
        raise PrincipalError("DCTY_GOOGLE_CLIENT_ID 가 설정되지 않았습니다(GUI 의 Google OAuth 클라이언트 ID).")
    try:
        from google.auth.transport import requests as google_requests
        from google.oauth2 import id_token as google_id_token
    except ImportError as e:  # pragma: no cover
        raise PrincipalError("google-auth 미설치: pip install google-auth") from e

    try:
        info = google_id_token.verify_oauth2_token(token, google_requests.Request(), client_id)
    except Exception as e:
        raise PrincipalError(f"Google 토큰 검증 실패: {type(e).__name__}") from e
    if info.get("iss") not in ("accounts.google.com", "https://accounts.google.com"):
        raise PrincipalError("iss 불일치")
    if not info.get("email") or not info.get("email_verified"):
        raise PrincipalError("email 미검증")
    return info["email"]


# ── 통합 해석 ─────────────────────────────────────────────────────────────────


def resolve_subject(user_token: str | None) -> str:
    """우선순위: 토큰(Google JWT 또는 HMAC) > 운영자 대행 env. 둘 다 없으면 거부(익명 금지). 반환=email."""
    if user_token:
        # 점 개수로 토큰 종류 판별: JWT=2, HMAC=1
        if user_token.count(".") == 2:
            return verify_google_id_token(user_token)
        return verify_hmac_token(user_token)
    operator = os.getenv("DCTY_OPERATOR_EMAIL")
    if operator:
        return operator
    raise PrincipalError("신원이 없습니다. user_token(Google/내부) 또는 DCTY_OPERATOR_EMAIL 이 필요합니다.")
