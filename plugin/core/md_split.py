"""큰 Markdown 을 업로드 한 번에 들어가는 크기로 나눈다.

서버는 업로드 한 건을 요청 안에서 끝까지 처리한다(형태소 분석 → 저장 → 벡터화). 형태소 분석이 문서 길이에
비해 제곱에 가깝게 느려져서, prod 실측(2026-12-24·28) 기준 300KB 는 약 25초인데 1MB 는 약 3분, 3MB 는 약
18분이 걸렸다. 클라이언트는 60초를 넘기면 응답을 기다리지 않으므로, 300KB 이하로 나눠 차례로 올리면
조각마다 25초 안팎으로 끝나고 3MB 전체도 4분 남짓이다.

나누는 기준은 Markdown 구조를 따른다: 제목 줄 → 블록(빈 줄로 나뉜 문단·코드 블록 통째) → 줄 → 글자 순으로,
앞 단계로 조각이 기준 크기 안에 들어오면 더 쪼개지 않는다. 줄은 `\\n` 으로만 나눈다(U+2028·폼피드 등은
본문 글자로 둔다). 코드 블록(``` · ~~~) 안의 `#` 줄은 제목으로 보지 않고, 코드 블록 중간에서는 자르지 않는다.
코드 블록 하나가 기준보다 커서 어쩔 수 없이 자르면, 앞 조각 끝에서 블록을 닫고 다음 조각 앞에서 같은 여는
줄로 다시 연다. 한 절(section)이 너무 커서 블록 단위로 나뉘면, 이어지는 조각 맨 앞에 그 절의 제목 줄을
다시 붙인다(제목 줄이 HEADING_REPEAT_MAX_BYTES 를 넘으면 붙이지 않는다).
조각을 이어 붙이면, 다시 붙인 제목 줄과 다시 닫고 연 코드 블록 줄을 빼면 원문과 같다.
"""

from __future__ import annotations

import re

# 조각 하나의 최대 크기(UTF-8 바이트). prod 실측 300KB ≈ 24~26초, 600KB ≈ 58초(60초 제한에 닿음).
PART_MAX_BYTES = 300_000
# 이어지는 조각에 다시 붙일 제목 줄의 상한. 더 긴 제목을 조각마다 반복하면 올리는 양만 늘어난다
HEADING_REPEAT_MAX_BYTES = 1_000

_HEADING = re.compile(r"^#{1,6}[ \t]")
_FENCE = re.compile(r"^[ \t]{0,3}(`{3,}|~{3,})")


def _nbytes(s: str) -> int:
    return len(s.encode("utf-8"))


def _lines(text: str) -> list[str]:
    """`\\n` 에서만 나눈 줄(줄 끝 포함). str.splitlines 는 U+2028 등도 줄 끝으로 본다."""
    return [line for line in re.split(r"(?<=\n)", text) if line]


class _Fence:
    """코드 블록 열림·닫힘 추적. 닫는 줄은 여는 줄과 같은 문자로 같은 길이 이상, 뒤에 공백만 온다(CommonMark)."""

    def __init__(self) -> None:
        self.open: str | None = None  # 여는 줄(그대로, 줄 끝 포함)
        self._marker = ""

    def feed(self, line: str) -> None:
        m = _FENCE.match(line)
        if not m:
            return
        marker = m.group(1)
        if self.open is None:
            self.open, self._marker = (line if line.endswith("\n") else line + "\n"), marker
        elif marker[0] == self._marker[0] and len(marker) >= len(self._marker) and not line[m.end():].strip():
            self.open, self._marker = None, ""


def _sections(md: str) -> list[str]:
    """제목 줄마다 새 절을 시작한다. 코드 블록 안의 줄은 제목으로 보지 않는다."""
    out: list[str] = []
    cur: list[str] = []
    fence = _Fence()
    for line in _lines(md):
        if fence.open is None and _HEADING.match(line) and cur:
            out.append("".join(cur))
            cur = []
        cur.append(line)
        fence.feed(line)
    if cur:
        out.append("".join(cur))
    return out


def _blocks(text: str) -> list[tuple[str, str | None]]:
    """빈 줄에서 나눈 블록. 코드 블록은 통째로 한 블록이다. (블록, 코드 블록이면 여는 줄)"""
    out: list[tuple[str, str | None]] = []
    cur: list[str] = []
    cur_fence: str | None = None
    fence = _Fence()
    for line in _lines(text):
        was_open = fence.open
        fence.feed(line)
        if was_open is None and fence.open is not None:
            # 코드 블록이 시작된다 — 앞 문단과 떼어 따로 묶는다
            if cur:
                out.append(("".join(cur), None))
                cur = []
            cur_fence = fence.open
        cur.append(line)
        if was_open is not None and fence.open is None:
            out.append(("".join(cur), cur_fence))
            cur, cur_fence = [], None
        elif fence.open is None and line.strip() == "":
            out.append(("".join(cur), None))
            cur = []
    if cur:
        out.append(("".join(cur), cur_fence))
    return out


def _hard_split(text: str, max_bytes: int) -> list[str]:
    """줄 하나가 기준보다 클 때의 마지막 수단: 글자 경계에서 자른다(UTF-8 이 깨지지 않게)."""
    out: list[str] = []
    cur: list[str] = []
    size = 0
    for ch in text:
        b = _nbytes(ch)
        if cur and size + b > max_bytes:
            out.append("".join(cur))
            cur, size = [], 0
        cur.append(ch)
        size += b
    if cur:
        out.append("".join(cur))
    return out


def _split_lines(text: str, max_bytes: int) -> list[str]:
    out: list[str] = []
    for line in _lines(text):
        out.extend(_hard_split(line, max_bytes) if _nbytes(line) > max_bytes else [line])
    return _pack(out, max_bytes)


def _split_fenced(block: str, opener: str, max_bytes: int) -> list[str]:
    """기준보다 큰 코드 블록: 줄 단위로 자르고, 앞 조각 끝에서 블록을 닫고 다음 조각 앞에서 다시 연다.

    block 의 첫 줄이 여는 줄이다(_blocks 가 코드 블록을 여는 줄부터 묶는다).
    """
    first = _lines(block)[0]
    inner = block[len(first):]
    closer = re.match(r"[ \t]*(`+|~+)", opener).group(1) + "\n"
    budget = max_bytes - _nbytes(opener) - _nbytes(closer)
    if budget < 100:  # 여는 줄이 비정상적으로 길다 — 블록 보존을 포기하고 줄 단위로만 자른다
        return _split_lines(block, max_bytes)
    chunks = _split_lines(inner, budget)
    out = []
    for i, chunk in enumerate(chunks):
        head = first if i == 0 else opener
        tail = closer if i < len(chunks) - 1 else ""
        out.append(head + chunk + tail)
    return out


def _pieces(text: str, max_bytes: int) -> list[str]:
    """text 를 max_bytes 이하 조각들로 나눈다(블록 → 줄 → 글자).

    기준보다 큰 블록을 자를 때는 바로 앞의 작은 블록들(제목 줄 등)을 첫 조각 앞에 붙인다 — 그러려고
    큰 블록은 그만큼 작게 자른다. 안 그러면 제목만 담긴 조각이 따로 남는다.
    """
    if _nbytes(text) <= max_bytes:
        return [text]
    out: list[str] = []
    pending: list[str] = []
    for block, opener in _blocks(text):
        if _nbytes(block) <= max_bytes:
            pending.append(block)
            continue
        lead = "".join(pending)
        pending = []
        if _nbytes(lead) * 2 > max_bytes:
            out.append(lead)
            lead = ""
        budget = max_bytes - _nbytes(lead)
        chunks = _split_fenced(block, opener, budget) if opener is not None else _split_lines(block, budget)
        chunks[0] = lead + chunks[0]
        out.extend(chunks)
    out.extend(pending)
    return out


def _pack(units: list[str], max_bytes: int) -> list[str]:
    """이어지는 조각들을 max_bytes 안에서 앞에서부터 묶는다(각 조각은 이미 max_bytes 이하)."""
    parts: list[str] = []
    cur: list[str] = []
    size = 0
    for u in units:
        b = _nbytes(u)
        if cur and size + b > max_bytes:
            parts.append("".join(cur))
            cur, size = [], 0
        cur.append(u)
        size += b
    if cur:
        parts.append("".join(cur))
    return parts


# 이보다 작은 절(문서 제목 한 줄 등)은 다음 절과 묶는다 — 큰 절 앞에서 제목만 담긴 조각이 따로 생기지 않게
_TINY_SECTION_BYTES = 2_000


def _merge_tiny(sections: list[str], max_bytes: int) -> list[str]:
    out: list[str] = []
    carry = ""
    for sec in sections:
        if carry and _nbytes(carry) + _nbytes(sec) > max_bytes and _nbytes(sec) <= max_bytes:
            out.append(carry)  # 묶으면 넘치는데 다음 절은 혼자 들어간다 — 따로 둔다(_pack 이 다시 묶는다)
            carry = ""
        carry += sec
        if _nbytes(carry) >= _TINY_SECTION_BYTES:
            out.append(carry)
            carry = ""
    if carry:
        out.append(carry)
    return out


def split_markdown(md: str, max_bytes: int = PART_MAX_BYTES) -> list[str]:
    """md 를 max_bytes 이하 조각 목록으로 나눈다. md 가 이미 작으면 [md] 를 돌려준다."""
    if max_bytes < 1_000:
        raise ValueError("max_bytes 가 너무 작습니다.")
    if _nbytes(md) <= max_bytes:
        return [md]

    # 1) 절 단위로 담되, 기준을 넘는 절은 블록 단위 조각으로 바꾸고 이어지는 조각에 제목 줄을 다시 붙인다
    units: list[str] = []
    for sec in _merge_tiny(_sections(md), max_bytes):
        if _nbytes(sec) <= max_bytes:
            units.append(sec)
            continue
        first = _lines(sec)[0]
        heading = first if _HEADING.match(first) and first.endswith("\n") else ""
        if _nbytes(heading) > HEADING_REPEAT_MAX_BYTES:
            heading = ""
        body_budget = max_bytes - _nbytes(heading)
        groups = _pack(_pieces(sec, body_budget), body_budget)
        for i, group in enumerate(groups):
            units.append(group if i == 0 or not heading else heading + group)

    # 2) 순서대로 담는다
    return _pack(units, max_bytes)
