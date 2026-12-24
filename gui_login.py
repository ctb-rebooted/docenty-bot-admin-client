"""도슨티 로그인(loopback) — gcloud 없이 브라우저 로그인으로 토큰 받기.

흐름:
1. 로컬 포트에 콜백 서버 기동
2. 브라우저로 `<FE>/api/v2/desktop-token?redirect=http://127.0.0.1:PORT/cb` 열기
3. (미로그인이면) 도슨티 로그인 → FE 가 loopback 으로 `?jwt=...` 리다이렉트
4. 토큰을 ~/.docenty-bot-admin/token 에 저장(MCP 가 DCTY_USER_TOKEN 으로 사용)

로그인 loopback 구현은 token_store 에 있다(MCP 실행 중 자동 재발급과 동일 경로를 쓰기 위함).
이 CLI 는 stdout 으로 안내를 찍어도 되므로 log=print 를 넘긴다.

env: DCTY_FE_BASE (기본 https://www.docenty.ai — 로컬/프리뷰 테스트 시 교체)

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


async def _verify():
    """로그인 검증 — whoami + 내 봇 목록(setup_user._verify 와 동일 경로).

    토큰을 인자로 받지 않는다: browser_login 은 반환 전 반드시 _persist 를 거치고 거기서
    DCTY_USER_TOKEN 을 세팅하므로(core/token_store.py), FeClient 가 알아서 같은 토큰을 집는다.
    """
    from core.fe_client import FeClient

    fe = FeClient()
    me = await fe.me()
    print("\n[whoami]", me.get("email"), "/ 워크스페이스", len(me.get("workspaces", [])))
    bots = await fe.my_bots()
    print(f"[내 봇] {len(bots)}개")
    for b in bots[:15]:
        print("  -", b.get("name"), "|", b.get("bot_uid"), "|", b.get("workspace"), "|", b.get("role"))


def main():
    login()
    if "--test" in sys.argv:
        asyncio.run(_verify())


if __name__ == "__main__":
    main()
