"""Confidentiality and recovery checks using only local synthetic data."""
import asyncio
import json
import os
import stat
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi.testclient import TestClient

from adapters import http_api
from core import operations, private_files, token_store
from core.errors import BackendError, PrincipalError, ScopeNotSupportedError, ValidationError


@pytest.fixture
def resume(monkeypatch, ctx):
    monkeypatch.setattr(operations, "split_markdown", lambda _: ["part 1", "part 2"])
    return dict(bot_uid="demo", source_title="notes", markdown="document", scope="internal")


@pytest.mark.parametrize("changed", [
    {"bot_uid": "different"}, {"source_title": "different"}, {"markdown": "different"},
    {"scope": "customer"}, {"scope": None}, {"actor": "different@example.test"},
])
async def test_resume_keeps_original_context(ctx, resume, changed):
    first = await operations.ingest_markdown(ctx, **resume)
    ctx.backend.ingest_markdown.reset_mock()
    if "actor" in changed:
        ctx.actor_email = changed["actor"]
    else:
        resume.update(changed)
    with pytest.raises(ValidationError):
        await operations.ingest_markdown(ctx, **resume, start_part=2, resume_token=first["resume_token"])
    ctx.backend.ingest_markdown.assert_not_awaited()


async def test_resume_same_scope_writes_only_requested_part(ctx, resume):
    first = await operations.ingest_markdown(ctx, **resume)
    ctx.backend.ingest_markdown.reset_mock()
    await operations.ingest_markdown(ctx, **resume, start_part=2, resume_token=first["resume_token"])
    assert ctx.backend.ingest_markdown.await_count == 1
    body = ctx.backend.ingest_markdown.await_args.args[1]
    assert body["markdown"] == "part 2" and body["scope"] == "internal"


@pytest.mark.parametrize("metadata", [{}, None, {"scope": None}, {"scope": "unknown"}])
async def test_internal_needs_evidence_of_scope_support(ctx, metadata):
    ctx.backend.list_knowledge_sources.return_value = [{"docMeta": metadata}]
    with pytest.raises(ScopeNotSupportedError):
        await operations.ingest_markdown(ctx, "demo", "title", "example", scope="internal")
    ctx.backend.ingest_markdown.assert_not_awaited()


async def test_incomplete_import_does_not_echo_transport_details(ctx, resume):
    ctx.backend.ingest_markdown.side_effect = RuntimeError("transport-canary")
    with pytest.raises(BackendError) as error:
        await operations.ingest_markdown(ctx, **resume)
    assert "transport-canary" not in str(error.value)
    assert "resume_token" in str(error.value)
    assert ctx.backend.records[-1]["outcome"] == "unknown"


@pytest.fixture
def client(ctx, monkeypatch):
    monkeypatch.setattr(http_api, "_ctx", lambda _: ctx)
    with TestClient(http_api.create_app(), raise_server_exceptions=False) as instance:
        instance.headers["Authorization"] = "Bearer fixture"
        yield instance


@pytest.mark.parametrize("body", [
    {"source_title": "test", "markdown": "example", "scope": "input-canary"},
    {"source_title": "test", "markdown": "example", "unknown-canary": "input-canary"},
    {"markdown": "body-canary"},
])
def test_validation_response_has_no_raw_input(client, body):
    r = client.post("/v1/bots/demo/knowledge/markdown", json=body)
    assert r.status_code == 422 and "canary" not in r.text
    assert r.json()["detail"][0]["type"]
    assert r.headers["cache-control"] == "no-store"


@pytest.mark.parametrize("status", [200, 401, 502, 500])
def test_admin_responses_never_cached(client, ctx, status):
    ctx.backend.bots_for_actor.return_value = []
    if status == 401:
        client.headers.pop("authorization")
    elif status == 502:
        ctx.backend.bots_for_actor.side_effect = httpx.ConnectError("upstream-canary")
    elif status == 500:
        ctx.backend.bots_for_actor.side_effect = RuntimeError("unexpected-canary")
    r = client.get("/v1/bots")
    assert r.status_code == status and "canary" not in r.text
    assert r.headers["cache-control"] == "no-store"
    assert r.headers["x-content-type-options"] == "nosniff"


@pytest.fixture
def cache(monkeypatch, tmp_path):
    path = tmp_path / "state" / "token"
    monkeypatch.setattr(token_store, "TOKEN_PATH", path)
    monkeypatch.setattr(token_store, "_superseded_env", None)
    monkeypatch.delenv("DCTY_USER_TOKEN", raising=False)
    return path


def test_login_uses_private_cache_without_exporting_token(cache):
    assert token_store._read_cached() is None
    token_store._persist("fresh-fixture")
    assert "DCTY_USER_TOKEN" not in os.environ
    assert token_store._read_cached() == "fresh-fixture"
    if os.name == "posix":
        assert stat.S_IMODE(cache.parent.stat().st_mode) == 0o700
        assert stat.S_IMODE(cache.stat().st_mode) == 0o600


def test_explicit_refresh_supersedes_old_env_without_mutating_it(cache, monkeypatch):
    monkeypatch.setenv("DCTY_USER_TOKEN", "previous")
    token_store._persist("current")
    assert os.environ["DCTY_USER_TOKEN"] == "previous"
    assert token_store._read_cached() == "current"
    monkeypatch.setenv("DCTY_USER_TOKEN", "explicit")
    assert token_store._read_cached() == "explicit"


def test_cache_write_failure_preserves_previous_token(cache, monkeypatch):
    token_store._persist("old-fixture")

    def fail(*_):
        raise OSError("private-canary")

    monkeypatch.setattr(private_files.os, "replace", fail)
    with pytest.raises(PrincipalError) as error:
        token_store._persist("another-fixture")
    assert "canary" not in str(error.value)
    assert list(cache.parent.iterdir()) == [cache]
    assert token_store._read_cached() == "old-fixture"


@pytest.mark.skipif(os.name != "posix", reason="POSIX file semantics")
def test_cache_rejects_links(cache, tmp_path):
    cache.parent.mkdir()
    other = tmp_path / "other"
    other.write_text("unchanged")
    cache.symlink_to(other)
    with pytest.raises(PrincipalError):
        token_store._read_cached()
    with pytest.raises(PrincipalError):
        token_store._persist("new-fixture")
    assert other.read_text() == "unchanged"


@pytest.mark.parametrize("action", [
    "recent_chats", "chat_transcript", "unresolved_questions", "unresolved_summary", "export_chats",
])
@pytest.mark.parametrize("cancelled", [False, True])
async def test_sensitive_read_audit_on_all_exits(ctx, action, cancelled):
    method = "recent_chats" if action == "export_chats" else action
    kind = asyncio.CancelledError if cancelled else RuntimeError
    setattr(ctx.backend, method, AsyncMock(side_effect=kind("error-canary")))
    args = ["demo", "chat-canary"] if action == "chat_transcript" else ["demo"]
    with pytest.raises(kind):
        await getattr(operations, action)(ctx, *args)
    record, = ctx.backend.records
    assert record["actor_email"] == ctx.actor_email and record["action"] == action
    assert record["outcome"] == ("cancelled" if cancelled else "failed")
    assert "canary" not in json.dumps(record)


async def test_partial_export_has_counts_not_message_text(ctx):
    ctx.backend.recent_chats.return_value = [{"id": "1"}, {"id": "2"}]
    ctx.backend.chat_transcript.side_effect = [[{"text": "private-canary"}], RuntimeError("error-canary")]
    result = await operations.export_chats(ctx, "demo", with_transcript=True)
    assert result["failed_transcripts"] == 1
    record, = ctx.backend.records
    assert record["outcome"] == "partial" and record["chats"] == 2 and record["failed"] == 1
    assert "canary" not in json.dumps(record)


@pytest.mark.parametrize("value", ["", "two words", "line\nbreak", "x" * 16385])
def test_bad_login_response_keeps_old_cache(cache, value):
    token_store._persist("old-fixture")
    with pytest.raises(PrincipalError):
        token_store._persist(value)
    assert token_store._read_cached() == "old-fixture"


def test_key_registration_requires_hidden_input(monkeypatch):
    import sys
    import warnings
    from getpass import GetPassWarning
    from unittest.mock import Mock

    from core import channel_credentials

    store = Mock()
    monkeypatch.setattr(channel_credentials, "_store", lambda: store)
    monkeypatch.setattr(sys, "argv", ["channel_credentials", "add", "office"])
    monkeypatch.setattr(sys, "stdin", Mock(isatty=lambda: True))

    def warn_before_echo(_prompt):
        warnings.warn("no hidden input", GetPassWarning)
        return "placeholder"

    monkeypatch.setattr(channel_credentials, "getpass", warn_before_echo)
    with pytest.raises(SystemExit) as error:
        channel_credentials.main()
    assert error.value.code == 2
    store.set_password.assert_not_called()
