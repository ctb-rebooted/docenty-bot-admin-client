"""FE 모드 토큰 캐시 + 자동 재발급.

MCP 는 FE 로그인으로 받은 getUser JWT 를 쓴다. 이 토큰의 **수명은 FE 가 서명 시점에 고정**하며
(만료는 FE 가 서명·검증하므로) 클라이언트가 늘릴 수 없다. 따라서 여기서는 수명을 늘리는 게 아니라,
**만료가 임박하면 loopback 로그인을 자동 재실행해 새 토큰을 받는다.** 브라우저 세션이 살아있으면
재로그인 입력 없이 조용히 갱신되지만, 매 재발급마다 브라우저 탭이 한 번 열린다(무중단 세션의 대가).

⚠️ stdio MCP 안전성: 이 모듈은 **절대 stdout 에 쓰지 않는다**(stdout 은 JSON-RPC 전용).
모든 사람용 메시지는 stderr(logging) 로만 나간다. CLI(gui_login) 는 log 콜백으로 stdout 출력을 주입한다.
"""

from __future__ import annotations

import base64
import binascii
import json
import logging
import os
import secrets
import socket
import threading
import time
import webbrowser
from collections.abc import Callable
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlparse

from core.errors import PrincipalError
from core.private_files import atomic_write, open_private, private_directory

logger = logging.getLogger("docenty_bot_admin.token")

TOKEN_PATH = Path.home() / ".docenty-bot-admin" / "token"

# 만료 이 초 전이면 '곧 만료' 로 보고 선제 갱신(재발급 왕복 지연을 요청 밖으로 뺀다).
_REFRESH_SKEW_SECONDS = 60


FE_ORIGIN = "https://www.docenty.ai"


def check_fe_base(base: str) -> str:
    """Only the production origin may receive a desktop credential."""
    if isinstance(base, str) and base.rstrip("/") == FE_ORIGIN:
        return FE_ORIGIN
    from core.fe_client import FeConfigError

    raise FeConfigError("인증 정보는 https://www.docenty.ai 로만 전송할 수 있습니다.")


def _fe_base() -> str:
    return check_fe_base(os.getenv("DCTY_FE_BASE", FE_ORIGIN))


def _login_port() -> int:
    return int(os.getenv("DCTY_LOGIN_PORT", "8766"))


def decode_exp(token: str) -> int | None:
    """JWT payload 의 exp(epoch 초)를 **서명 검증 없이** 읽는다.

    타이밍(언제 갱신할지)만 필요하므로 검증하지 않는다. 진짜 검증은 FE 가 한다.
    파싱 불가/무만료면 None.
    """
    try:
        payload_b64 = token.split(".")[1]
        payload_b64 += "=" * (-len(payload_b64) % 4)  # base64url 패딩 보정
        payload = json.loads(base64.urlsafe_b64decode(payload_b64))
        if not isinstance(payload, dict):
            return None
        exp = payload.get("exp")
        return int(exp) if exp is not None else None
    except (IndexError, TypeError, ValueError, OverflowError, binascii.Error):
        return None


def is_stale(token: str | None, skew: int = _REFRESH_SKEW_SECONDS) -> bool:
    """토큰이 없거나, exp 가 (지금 + skew) 이내면 True(=갱신 필요)."""
    if not token:
        return True
    exp = decode_exp(token)
    if exp is None:
        return False  # 만료 정보 없음 → 유효한 것으로 취급(불필요한 팝업 방지)
    return time.time() + skew >= exp


# A successful browser refresh supersedes the inherited token in this process.
# Do not publish a refreshed credential to the environment of child processes.
_superseded_env: str | None = None
_MAX_TOKEN_BYTES = 16 * 1024


def _valid_token_text(value: str) -> bool:
    # Validate the transport representation only. The server authenticates it.
    return (0 < len(value) <= _MAX_TOKEN_BYTES and value.isascii()
            and value.isprintable() and " " not in value)


def _read_cached() -> str | None:
    """Prefer an explicit usable env token, then the refreshed file cache.

    A child process cannot update its parent's exported environment. If an
    inherited JWT is already stale but a prior login wrote a fresh file token,
    choosing the environment forever would reopen the browser on every command.
    """
    env_token = (os.getenv("DCTY_USER_TOKEN") or "").strip()
    if env_token == _superseded_env:
        env_token = ""
    if env_token and not is_stale(env_token):
        return env_token
    try:
        private_directory(TOKEN_PATH.parent, create=False)
        with open(TOKEN_PATH, "rb", opener=open_private) as f:
            data = f.read(_MAX_TOKEN_BYTES + 1)
        if len(data) > _MAX_TOKEN_BYTES:
            raise PrincipalError("토큰 캐시 크기를 확인하세요.")
        file_token = data.decode("ascii").strip()
        if file_token and not _valid_token_text(file_token):
            raise PrincipalError("토큰 캐시 형식을 확인하세요.")
    except FileNotFoundError:
        file_token = ""
    except (OSError, UnicodeError):
        raise PrincipalError("토큰 캐시의 파일 형식과 소유권·권한을 확인하세요.") from None
    return file_token or env_token or None


def has_cached_token() -> bool:
    """Whether implicit consumer credentials exist without starting login."""
    return bool(_read_cached())


def _persist(token: str) -> None:
    global _superseded_env
    if not _valid_token_text(token):
        raise PrincipalError("로그인 응답의 토큰 형식을 확인하세요.")
    try:
        private_directory(TOKEN_PATH.parent, create=True)
        atomic_write(TOKEN_PATH, token.encode("ascii"))
    except OSError:
        raise PrincipalError("토큰을 안전하게 저장하지 못했습니다. 캐시 폴더와 권한을 확인하세요.") from None
    _superseded_env = (os.getenv("DCTY_USER_TOKEN") or "").strip() or None


def browser_login(log: Callable[[str], None] | None = None) -> str:
    """loopback 브라우저 로그인으로 새 토큰을 받아 캐시에 저장하고 반환한다.

    log: 사람용 메시지 콜백. None 이면 stderr(logging.info) 로만 출력(stdio MCP 안전).
    CLI 에서는 log=print 를 넘겨 stdout 으로 안내해도 된다.
    """
    emit = log or (lambda m: logger.info("%s", m))
    origin = _fe_base()
    port = _login_port()
    # FE preserves the redirect path, so the nonce binds this callback to this
    # login attempt without requiring a new FE query parameter contract.
    callback_path = f"/cb/{secrets.token_urlsafe(32)}"
    box: dict[str, str] = {}

    class _CB(BaseHTTPRequestHandler):
        def setup(self):
            super().setup()
            # Socket timeouts alone restart on every byte. Shut down the
            # accepted connection at the absolute attempt deadline as well.
            def expire():
                try:
                    self.connection.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass

            remaining = max(0.001, deadline - time.monotonic())
            self.connection.settimeout(remaining)
            self.deadline_timer = threading.Timer(remaining, expire)
            self.deadline_timer.start()

        def handle(self):
            try:
                super().handle()
            except OSError:
                if time.monotonic() < deadline:
                    raise

        def finish(self):
            try:
                super().finish()
            finally:
                self.deadline_timer.cancel()
                self.deadline_timer.join()

        def log_message(self, *a):  # 표준 접근로그(stderr) 소음 억제
            pass

        def do_GET(self):
            if time.monotonic() >= deadline:
                return
            parsed = urlparse(self.path)
            if (
                parsed.path != callback_path
                or parsed.scheme
                or parsed.netloc
                or parsed.params
                or parsed.fragment
            ):
                self.send_error(404)
                return
            tokens = parse_qs(parsed.query, keep_blank_values=True).get("jwt", [])
            if len(tokens) != 1 or not _valid_token_text(tokens[0]):
                self.send_error(400, "Expected one nonempty jwt")
                return
            jwt = tokens[0]
            # The current FE redirects with a bearer JWT. Replace the visible
            # history entry immediately, without reflecting any request fields.
            nonce = secrets.token_urlsafe(24)
            page = (
                f"""<!doctype html><meta charset="utf-8"><script nonce="{nonce}">"""
                """history.replaceState(null, "", "/complete");</script>"""
                "<h2>로그인 완료 ✓</h2><p>이 창은 닫으셔도 됩니다.</p>"
            ).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header("Content-Security-Policy", f"default-src 'none'; script-src 'nonce-{nonce}'; frame-ancestors 'none'")
            self.end_headers()
            box["jwt"] = jwt
            self.wfile.write(page)

    timeout_s = int(os.getenv("DCTY_LOGIN_TIMEOUT", "120"))
    server = HTTPServer(("127.0.0.1", port), _CB)
    redirect = f"http://127.0.0.1:{server.server_port}{callback_path}"
    url = f"{origin}/api/v2/desktop-token?{urlencode({'redirect': redirect})}"
    timer = threading.Timer(0.6, lambda: webbrowser.open(url))
    deadline = time.monotonic() + timeout_s
    try:
        emit(f"브라우저에서 도슨티 로그인 페이지가 열립니다. ({origin})")
        emit("(이미 로그인돼 있으면 재입력 없이 바로 완료됩니다.)")
        timer.start()
        while "jwt" not in box:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise PrincipalError("로그인 시간 초과 — 다시 시도하세요.")
            server.timeout = remaining
            server.handle_request()
        if time.monotonic() >= deadline:
            raise PrincipalError("로그인 시간 초과 — 다시 시도하세요.")
    finally:
        timer.cancel()
        server.server_close()
    jwt = box["jwt"]
    _persist(jwt)
    emit(f"✅ 토큰 저장: {TOKEN_PATH}")
    return jwt


# 동시 요청이 겹쳐 브라우저를 여러 번 열지 않도록 재발급을 직렬화.
_refresh_lock = threading.Lock()


def ensure_token(
    force: bool = False,
    log: Callable[[str], None] | None = None,
    rejected_token: str | None = None,
) -> str:
    """유효한 토큰을 반환한다. 없거나 곧 만료면 loopback 로그인으로 재발급.

    force=True 면 캐시 상태와 무관하게 재발급(예: 서버가 401 을 준 직후).
    """
    with _refresh_lock:
        cached = _read_cached()
        # Another request may have refreshed while this caller waited for the
        # lock. Reuse that token instead of opening a second browser login.
        if (
            force
            and rejected_token is not None
            and cached != rejected_token
            and not is_stale(cached)
        ):
            return cached  # type: ignore[return-value]
        if not force and not is_stale(cached):
            return cached  # type: ignore[return-value]  # is_stale(None) 은 True 라 여기선 not None
        return browser_login(log=log)
