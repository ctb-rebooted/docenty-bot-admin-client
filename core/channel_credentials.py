"""Local provisioning for ChannelTalk. Only the profile name crosses MCP."""
from __future__ import annotations

import argparse
import json
import re
import sys
import warnings
from getpass import GetPassWarning, getpass
from pathlib import Path

from core.errors import PrincipalError, ValidationError

_SERVICE = "docenty-bot-admin/channeltalk"


def _store():
    # Pick OS stores explicitly. Do not fall back to plaintext keyring plugins.
    if sys.platform == "darwin":
        from keyring.backends.macOS import Keyring
    elif sys.platform == "win32":
        from keyring.backends.Windows import WinVaultKeyring as Keyring
    elif sys.platform.startswith("linux"):
        from keyring.backends.SecretService import Keyring
    else:
        raise PrincipalError("지원하지 않는 자격 증명 저장소입니다.")
    return Keyring()


def _profile(name: str) -> str:
    if not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,63}", name):
        raise ValidationError("연결 이름은 1~64자의 소문자, 숫자, 밑줄, 하이픈으로 지정하세요.")
    return name


def credentials(connection: str) -> tuple[str, str]:
    name = _profile(connection)
    try:
        saved = _store().get_password(_SERVICE, name)
        if saved:
            pair = json.loads(saved)
            if isinstance(pair, list) and len(pair) == 2 and all(isinstance(v, str) and v for v in pair):
                return pair[0], pair[1]
    except Exception:
        # OS errors can contain keychain metadata. Keep them out of MCP.
        pass
    raise PrincipalError("채널톡 연결을 열 수 없습니다. 로컬 자격 증명 저장소와 등록 상태를 확인하세요.")


def faq_path(filename: str | None) -> str | None:
    """Only explicitly staged exports, never a model-selected absolute path."""
    if filename is None:
        return None
    if not re.fullmatch(r"[\w][\w. -]*\.(?:xlsx|jsonl)", filename, re.IGNORECASE):
        raise ValidationError("FAQ 폴더 안의 JSONL/XLSX 파일명만 지정하세요.")
    root = Path.home() / ".docenty-bot-admin" / "faq"
    path = root / filename
    if root.is_symlink() or path.is_symlink() or not path.is_file():
        raise ValidationError("FAQ 전용 폴더에 내보낸 파일을 복사하세요.")
    return str(path)


def main() -> None:
    parser = argparse.ArgumentParser(description="채널톡 Documents 키를 OS 자격 증명 저장소에서 관리")
    parser.add_argument("action", choices=["add", "remove"])
    parser.add_argument("connection")
    args = parser.parse_args()
    try:
        name = _profile(args.connection)
        store = _store()
        if args.action == "remove":
            store.delete_password(_SERVICE, name)
            return
        if not sys.stdin.isatty():
            parser.error("로컬 대화형 터미널에서 실행하세요.")
        # Reject getpass's echoing fallback even on a misconfigured interactive TTY.
        with warnings.catch_warnings():
            warnings.simplefilter("error", GetPassWarning)
            pair = [getpass("Access key: ").strip(), getpass("Access secret: ").strip()]
        if not all(pair):
            parser.error("두 키 모두 입력하세요.")
        store.set_password(_SERVICE, name, json.dumps(pair))
    except Exception:
        parser.error("연결 이름과 OS 자격 증명 저장소를 확인하세요.")


if __name__ == "__main__":
    main()
