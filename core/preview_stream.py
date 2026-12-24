"""Bounded SSE final-response decoding; intermediate agent traces are omitted."""

import json

from core.errors import BackendError


def final_preview_response(payload: bytes) -> dict:
    try:
        text = payload.decode("utf-8").replace("\r\n", "\n")
        final = None
        for frame in text.split("\n\n"):
            event = "message"
            data = []
            for line in frame.splitlines():
                if line.startswith("event:"):
                    event = line[6:].strip()
                elif line.startswith("data:"):
                    data.append(line[5:].lstrip(" "))
            if event == "error":
                raise BackendError("답변 시험 스트림이 실패했습니다. 저장된 질문을 확인하세요.")
            if event == "chat-data":
                value = json.loads("\n".join(data))
                if not isinstance(value, dict) or not isinstance(value.get("answer"), str):
                    raise ValueError("invalid chat-data")
                final = value
        if final is None:
            raise ValueError("missing final chat-data")
        return final
    except (ValueError, UnicodeError) as exc:
        raise BackendError("답변 시험의 최종 응답이 없거나 올바르지 않습니다. 자동 재전송하지 말고 메시지를 확인하세요.") from exc
