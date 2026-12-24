"""VoC·수요분석 지표 한 곳 정의.

전에는 operations / FeClient / BeClient 세 곳에 목록이 따로 있어 한쪽만 고치면
조용히 어긋났다. 경로와 이름을 여기서만 정한다.
"""

# 지표 이름 -> BE 경로
PATHS = {
    "inquiry-status": "/api/v1/voc/inquiry-status",
    "topic-distribution": "/api/v1/voc/topic-distribution",
    "chatbot-stats": "/api/v1/voc/chatbot-stats",
    "quickbutton-path": "/api/v1/voc/quickbutton-path-analytics",
    "product-ranking": "/api/v1/analytics/product-questions/ranking",
    "product-channel-ranking": "/api/v1/analytics/product-questions/channel-ranking",
    "product-trend": "/api/v1/analytics/product-questions/trend",
    "product-breakdown": "/api/v1/analytics/product-questions/breakdown",
}

NAMES = tuple(PATHS)

# 상품분석 계열은 BE 가 X-USER-ID 로 워크스페이스 교집합을 계산한다.
# 헤더가 없으면 오류가 아니라 '빈 결과'가 와서 장애를 수요 없음으로 오독하게 된다.
NEEDS_USER_HEADER = frozenset(n for n in NAMES if n.startswith("product-"))
