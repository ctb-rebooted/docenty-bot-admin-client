import json
from unittest.mock import AsyncMock, Mock

import pytest
from fastapi.testclient import TestClient
from typer.testing import CliRunner

from adapters import cli, http_api, mcp_server
from core import channel_credentials, channeltalk, operations
from core.errors import ScopeNotAppliedError, ScopeNotSupportedError, ValidationError


@pytest.fixture
def upload(ctx, monkeypatch):
    monkeypatch.setattr(http_api, "_ctx", lambda _: ctx)
    client = TestClient(http_api.create_app())

    def post(**args):
        return client.post("/v1/bots/b1/knowledge/markdown",
                           headers={"Authorization": "Bearer fixture"},
                           json={"markdown": "sample", "source_title": "test", **args})

    return post


def test_http_internal_roundtrip(ctx, upload):
    r = upload(scope="internal")
    assert r.status_code == 200
    assert r.json()["docMeta"]["scope"] == "internal"
    ctx.backend.list_knowledge_sources.assert_awaited_once()


@pytest.mark.parametrize("fields", [{"scpoe": "internal"}, {"scope": "private"}])
def test_http_bad_input_does_not_write(ctx, upload, fields):
    assert upload(**fields).status_code == 422
    ctx.backend.ingest_markdown.assert_not_awaited()


def test_http_internal_fails_closed(ctx, upload):
    ctx.backend.list_knowledge_sources.return_value = []
    assert upload(scope="internal").status_code >= 400
    ctx.backend.ingest_markdown.assert_not_awaited()


def test_http_storage_mismatch_is_not_success(ctx, upload):
    ctx.backend.ingest_markdown.side_effect = None
    ctx.backend.ingest_markdown.return_value = {"docMeta": {"scope": "customer"}}
    assert upload(scope="internal").status_code >= 400


def test_cli_scope(ctx, tmp_path, monkeypatch):
    monkeypatch.setattr(cli, "_ctx", lambda *_: ctx)
    md = tmp_path / "sample.md"
    md.write_text("example")
    args = ["knowledge", "ingest-md", "b1", "--title", "test", "--file", str(md), "--scope", "internal"]
    preview = CliRunner().invoke(cli.app, args)
    assert preview.exit_code == 0 and "internal" in preview.stdout
    ctx.backend.ingest_markdown.assert_not_awaited()
    assert CliRunner().invoke(cli.app, [*args, "--apply"]).exit_code == 0
    assert ctx.backend.ingest_markdown.await_args.args[1]["scope"] == "internal"


@pytest.fixture
def channel(ctx, monkeypatch):
    articles = [
        {"id": str(i), "title": "item" + str(i), "language": "ko", "state": state,
         "body": [{"type": "plain", "attrs": {"text": f"content{i}"}}]}
        for i, state in enumerate(("published", "unpublished", "draft", None))
    ]
    monkeypatch.setattr(channeltalk.DocumentsClient, "space", AsyncMock(return_value={"id": "space"}))
    monkeypatch.setattr(channeltalk.DocumentsClient, "all_articles", AsyncMock(return_value=(articles, [])))

    async def run(**options):
        return await operations.channeltalk_import(ctx, "b1", access_key="fixture",
                                                   access_secret="secret-canary", **options)
    return articles, run


async def test_channel_separates_private_content_and_faq(channel, tmp_path, ctx):
    _, run = channel
    faq = tmp_path / "faq.jsonl"
    faq.write_text("\n".join(json.dumps({"question1": "faq", "answer": f"answer{i}", "publishState": state})
                             for i, state in enumerate(("published", "unpublished", None))))
    preview = await run(faq_file=str(faq))
    assert preview["planned"] == 2
    assert {p["scope"] for p in preview["plan"]} == {"customer"}
    options = dict(faq_file=str(faq), include_private=True, include_drafts=True)
    full = await run(**options)
    assert full["planned"] == 6
    assert "answer0" not in json.dumps(full)
    ctx.backend.ingest_markdown.assert_not_awaited()
    result = await run(**options, dry_run=False, plan_digest=full["plan_digest"])
    assert result["created"] == 6
    sent = [call.args[1] for call in ctx.backend.ingest_markdown.await_args_list]
    public = "".join(r["markdown"] for r in sent if r["scope"] == "customer")
    private = "".join(r["markdown"] for r in sent if r["scope"] == "internal")
    for text in ("content1", "content2", "content3", "answer1", "answer2"):
        assert text in private and text not in public
    assert "content0" in public and "answer0" in public
    assert "secret-canary" not in json.dumps(ctx.backend.records)


async def test_plan_and_content_match_required(channel, ctx):
    articles, run = channel
    plan = await run()
    with pytest.raises(ValidationError):
        await run(dry_run=False)
    articles[0]["body"][0]["attrs"]["text"] = "changed!"
    with pytest.raises(ValidationError):
        await run(dry_run=False, plan_digest=plan["plan_digest"])
    ctx.backend.ingest_markdown.assert_not_awaited()


async def test_unsupported_private_scope_stops_whole_batch(channel, ctx):
    _, run = channel
    ctx.backend.list_knowledge_sources.return_value = []
    plan = await run(include_private=True)
    with pytest.raises(ScopeNotSupportedError):
        await run(include_private=True, dry_run=False, plan_digest=plan["plan_digest"])
    ctx.backend.ingest_markdown.assert_not_awaited()


async def test_wrong_stored_scope_stops_private_batch(channel, ctx):
    articles, run = channel
    del articles[0]
    plan = await run(include_private=True)
    ctx.backend.ingest_markdown.side_effect = None
    ctx.backend.ingest_markdown.return_value = {"docMeta": {"scope": "customer"}}
    with pytest.raises(ScopeNotAppliedError):
        await run(include_private=True, dry_run=False, plan_digest=plan["plan_digest"])
    assert ctx.backend.ingest_markdown.await_count == 1


@pytest.mark.parametrize("uid_field", ["sourceUid", "source_uid", "uid"])
async def test_explicit_replacement_only(channel, ctx, uid_field):
    _, run = channel
    ctx.backend.list_knowledge_sources.return_value = [
        {"sourceName": "[채널톡] item0", uid_field: "s2", "docMeta": {"scope": "customer"}},
    ]
    plan = await run()
    assert plan["blocked"]
    with pytest.raises(ValidationError):
        await run(dry_run=False, plan_digest=plan["plan_digest"])
    mapping = {plan["plan"][0]["origin"]: "s2"}
    review = await run(target_sources=mapping)
    assert review["plan"][0]["mode"] == "replace"
    result = await run(target_sources=mapping, dry_run=False, plan_digest=review["plan_digest"])
    assert result["updated"] == 1 and result["sources"][0]["source_uid"] == "s2"


async def test_mcp_channel_profile_bound_to_confirmation(ctx, monkeypatch, channel):
    monkeypatch.setattr(mcp_server, "_ctx", lambda: ctx)
    read = Mock(return_value=("fixture", "secret-canary"))
    monkeypatch.setattr(channel_credentials, "credentials", read)
    args = dict(connection="office", bot_uid="b1")
    prepare = await mcp_server.prepare_mutation("channeltalk_import", args)
    with pytest.raises(ValidationError):
        await mcp_server.channeltalk_import("b1", "other", prepare["confirmation_token"])
    read.assert_not_called()
    prepare = await mcp_server.prepare_mutation("channeltalk_import", args)
    plan = await mcp_server.channeltalk_import("b1", "office", prepare["confirmation_token"])
    assert plan["planned"] == 1
    assert "secret-canary" not in json.dumps([prepare, plan])
    with pytest.raises(ValidationError):
        await mcp_server.prepare_mutation("channeltalk_import", {"channeltalk_access_secret": "fixture"})


async def test_limit_duplicate_titles_and_empty_body(channel, ctx):
    articles, run = channel
    for a in articles:
        a.update(state="published", title="same")
    articles[-1]["body"] = []
    plan = await run(limit=2)
    assert (plan["planned"], plan["total_candidates"], plan["deferred"]) == (2, 3, 1)
    assert len(plan["skipped"]) == 1
    assert len({p["source_title"] for p in plan["plan"]}) == 2
    result = await run(limit=2, dry_run=False, plan_digest=plan["plan_digest"])
    assert result["created"] == ctx.backend.ingest_markdown.await_count == 2


@pytest.mark.parametrize("inactive", [{"deletedAt": "2025-01-01"}, {"status": "DELETE"}, {"status": "UNUSED"}])
async def test_inactive_target_cannot_be_updated(channel, ctx, inactive):
    _, run = channel
    ctx.backend.list_knowledge_sources.return_value = [{"sourceName": "[채널톡] item0", "uid": "s1", **inactive}]
    plan = await run()
    entry = plan["plan"][0]
    assert entry["mode"] == "create"
    with pytest.raises(ValidationError):
        await run(target_sources={entry["origin"]: "s1"})


async def test_existing_version_change_requires_review(channel, ctx):
    _, run = channel
    row = {"sourceName": "item0", "sourceUid": "s1", "version": 2}
    ctx.backend.list_knowledge_sources.return_value = [row]
    plan = await run(source_prefix=" ")
    assert plan["blocked"]
    options = {"source_prefix": " ", "target_sources": {plan["plan"][0]["origin"]: "s1"}}
    reviewed = await run(**options)
    row["version"] = 3
    with pytest.raises(ValidationError):
        await run(**options, dry_run=False, plan_digest=reviewed["plan_digest"])
    ctx.backend.ingest_markdown.assert_not_awaited()


async def test_partial_public_failure_does_not_expose_upstream_error(channel, ctx):
    articles, run = channel
    articles[1]["state"] = "published"
    ctx.backend.ingest_markdown.side_effect = [RuntimeError("upstream-canary"), {"source_uid": "s2"}]
    review = await run()
    result = await run(dry_run=False, plan_digest=review["plan_digest"])
    assert result["ingested"] == 1 and len(result["failed"]) == 1
    assert "upstream-canary" not in json.dumps(result)


async def test_faq_split_preserves_all_published_answers(channel, tmp_path, ctx):
    articles, run = channel
    articles.clear()
    f = tmp_path / "large.jsonl"
    f.write_text("\n".join(json.dumps({"question1": f"q{i}", "answer": "x" * 500, "publishState": "published"})
                           for i in range(900)))
    plan = await run(faq_file=str(f))
    assert plan["planned"] > 1
    await run(faq_file=str(f), dry_run=False, plan_digest=plan["plan_digest"])
    text = "".join(c.args[1]["markdown"] for c in ctx.backend.ingest_markdown.await_args_list)
    assert all(f"## q{i}\n" in text for i in range(900))
