"""도슨티 로그인(loopback) — gcloud 없이 브라우저 로그인으로 토큰 받기.

흐름:
1. 로컬 포트에 콜백 서버 기동
2. 브라우저로 `<FE>/api/v2/desktop-token?redirect=http://127.0.0.1:PORT/cb` 열기
3. (미로그인이면) 도슨티 로그인 → FE 가 loopback 으로 `?jwt=...` 리다이렉트
4. 토큰을 ~/.docenty-bot-admin/token 에 저장(MCP가 캐시에서 읽음)

로그인 loopback 구현은 token_store 에 있다(MCP 실행 중 자동 재발급과 동일 경로를 쓰기 위함).
이 CLI 는 stdout 으로 안내를 찍어도 되므로 log=print 를 넘긴다.

env: DCTY_FE_BASE (기본 https://www.docenty.ai 전용)

사용:
  python gui_login.py            # 로그인만
  python gui_login.py --test     # 로그인 후 me / my-bots 출력(검증)
"""

from __future__ import annotations

import asyncio
import sys

from core import token_store


def login() -> str:
    """브라우저 로그인 → JWT 반환(+파일 저장). token_store 의 loopback 을 그대로 사용."""
    return token_store.browser_login(log=print)


async def _verify(token: str):
    """방금 브라우저에서 받은 토큰으로 로그인한 계정을 확인한다."""
    from core.fe_client import FeClient

    fe = FeClient(token=token)
    me = await fe.me()
    print("\n[whoami]", me.get("email"), "/ 워크스페이스", len(me.get("workspaces", [])))
    bots = await fe.my_bots()
    print(f"[내 봇] {len(bots)}개")
    for b in bots[:15]:
        print("  -", b.get("name"), "|", b.get("bot_uid"), "|", b.get("workspace"), "|", b.get("role"))


def main():
    token = login()
    if "--test" in sys.argv:
        asyncio.run(_verify(token))


if __name__ == "__main__":
    main()
