from unittest.mock import AsyncMock

import pytest

from core import AdminContext


@pytest.fixture
def ctx(monkeypatch):
    for key in ("DCTY_BE_API_KEY", "DCTY_OPERATOR_EMAIL", "DCTY_PG_URL", "DCTY_MONGO_URI",
                "DCTY_MCP_TOKEN_SECRET", "CHANNELTALK_DOC_API_BASE", "DCTY_FE_BASE"):
        monkeypatch.delenv(key, raising=False)
    backend = AsyncMock()
    backend.assert_admin = AsyncMock(return_value={"role": "Owner"})
    backend.assert_read = AsyncMock(return_value={})
    backend.list_knowledge_sources.return_value = [
        {"sourceUid": "s1", "sourceName": "old", "docMeta": {"scope": "internal"}},
    ]

    async def ingest(bot, body):
        return {"docMeta": {"scope": body.get("scope", "customer")}, "sourceUid": body["source_uid"] or "new"}

    backend.ingest_markdown.side_effect = ingest
    backend.records = []
    return AdminContext("owner@example.test", backend, lambda **kw: backend.records.append(kw))
