"""Exercise privacy defaults without touching real credentials or services."""
import base64
import io
import json
import logging
import os
import stat
import zipfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest

import setup_user
from adapters import mcp_server
from core import build_context, channel_credentials, channeltalk, media_upload, operations, token_store
from core.audit import file_sink
from core.errors import PrincipalError, ValidationError
from core.fe_client import FeClient, FeConfigError


@pytest.mark.parametrize("destination", [
    "https://other.example", "https://www.docenty.ai:444", "https://www.docenty.ai/path",
    "http://127.0.0.1:3000", "https://fe.test",
])
def test_ambient_tokens_cannot_follow_other_origins(monkeypatch, destination):
    monkeypatch.setenv("DCTY_FE_BASE", destination)
    with pytest.raises(FeConfigError):
        FeClient(token="fixture")
    with pytest.raises(FeConfigError):
        FeClient(base_url=destination)
    with pytest.raises(FeConfigError):
        token_store._fe_base()


@pytest.mark.parametrize("destination", ["http://document-api.channel.io", "https://other.example"])
def test_channel_rejects_custom_destinations(monkeypatch, destination):
    monkeypatch.setenv("CHANNELTALK_DOC_API_BASE", destination)
    with pytest.raises(ValidationError):
        channeltalk.DocumentsClient("key", "secret")


def test_profile_uses_os_store(monkeypatch):
    store = Mock()
    store.get_password.return_value = json.dumps(["fixture", "dummy"])
    monkeypatch.setattr(channel_credentials, "_store", lambda: store)
    assert channel_credentials.credentials("office") == ("fixture", "dummy")
    store.get_password.side_effect = RuntimeError("canary")
    with pytest.raises(PrincipalError) as exc:
        channel_credentials.credentials("office")
    assert "canary" not in str(exc.value)


def test_faq_staging_and_limits(monkeypatch, tmp_path):
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    root = tmp_path / ".docenty-bot-admin" / "faq"
    root.mkdir(parents=True)
    sample = root / "test.jsonl"
    sample.write_text('{"answer":"sample"}')
    assert channel_credentials.faq_path(sample.name) == str(sample)
    for name in ("../test.jsonl", str(sample), "other.xlsx", "test.txt"):
        with pytest.raises(ValidationError):
            channel_credentials.faq_path(name)
    monkeypatch.setattr(channeltalk, "MAX_FAQ_BYTES", 4)
    with pytest.raises(ValidationError):
        channeltalk.parse_faq_export(str(sample))
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("xl/worksheets/sheet1.xml", "<sheet/>")
    monkeypatch.setattr(channeltalk, "MAX_XLSX_BYTES", 4)
    with pytest.raises(ValidationError, match="압축"):
        channeltalk.parse_faq_xlsx(buf.getvalue())


async def test_mcp_sensitive_read_schema():
    tools = {tool.name: tool.inputSchema for tool in await mcp_server.mcp.list_tools()}
    for name in ("channeltalk_preview", "channeltalk_import"):
        assert "connection" in tools[name]["required"]
        assert not any("access_key" in k or "secret" in k for k in tools[name]["properties"])
    for name in ("export_chats", "chat_transcript", "recent_chats", "unresolved_questions", "unresolved_summary"):
        assert "confirmation_token" in tools[name]["required"]


async def test_first_export_resolves_actor_and_omits_body(monkeypatch, ctx):
    records = []
    real = build_context(user_token="fixture", backend="fe", audit_sink=lambda **kw: records.append(kw))
    monkeypatch.setattr(real.backend, "identity", AsyncMock(return_value={"email": "test@example.test"}))
    monkeypatch.setattr(real.backend, "recent_chats", AsyncMock(return_value=[{"id": "1", "messages": ["raw"]}]))
    transcript = AsyncMock(return_value=[{"text": "raw"}])
    monkeypatch.setattr(real.backend, "chat_transcript", transcript)
    result = await operations.export_chats(real, "b1")
    transcript.assert_not_awaited()
    assert result["chats"] == [{"id": "1"}]
    assert records[0]["actor_email"] == "test@example.test"
    assert await operations.chat_transcript(real, "b1", "1") == [{"text": "raw"}]
    assert records[-1]["count"] == 1
    assert "raw" not in json.dumps(records)


async def test_briefing_never_fetches_customer_text(ctx):
    ctx.backend.bot_stats.return_value = {"health": {"unresolved_rate": {"label": "주의"}}}
    result = await operations.status_briefing(ctx, "b1")
    assert "top_unresolved" not in result["bots"][0]
    ctx.backend.unresolved_summary.assert_not_awaited()


@pytest.mark.parametrize("existing", [False, True])
async def test_audit_permissions_and_redaction(ctx, tmp_path, existing):
    path = tmp_path / "audit.log"
    if existing:
        path.touch()
        path.chmod(0o644)
    ctx.audit_sink = file_sink(str(path))
    ctx.backend.get_skill.return_value = {"instructions": "old-canary"}
    await operations.update_skill_instructions(ctx, "b1", "s1", "new-canary")
    row = path.read_text()
    assert "canary" not in row
    assert json.loads(row)["chars"] == len("new-canary")
    if os.name == "posix":
        assert stat.S_IMODE(path.stat().st_mode) == 0o600


async def test_mcp_signed_url_not_logged(ctx, monkeypatch, caplog):
    caplog.set_level(logging.INFO)
    url = "https://storage.googleapis.com/test/photo.png?X-Goog-Signature=canary"
    ctx.backend.upload_media.return_value = {
        "genUrls": {"photo.png": url}, "upload_receipt": "fixture." + "a" * 43,
    }
    client = httpx.AsyncClient
    transport = httpx.MockTransport(lambda request: httpx.Response(200))
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: client(transport=transport, **kw))
    content = base64.b64encode(b"\x89PNG\r\n\x1a\nfixture").decode()
    await media_upload.upload_media_content(ctx, "b1", "photo.png", "image/png", content)
    assert "canary" not in caplog.text


def test_callback_clears_address_without_echoing_jwt(monkeypatch, ctx):
    redirects, logs, headers = [], [], {}
    writes = io.BytesIO()

    class Server:
        server_port = 3000

        def __init__(self, address, handler):
            assert address[0] == "127.0.0.1"
            self.handler = handler

        def handle_request(self):
            path = urlsplit(redirects[-1]).path
            req = SimpleNamespace(path=path + "?jwt=fixture-canary", wfile=writes,
                                  send_response=Mock(), send_header=headers.__setitem__, end_headers=Mock())
            self.handler.do_GET(req)

        def server_close(self):
            pass

    def open_browser(url):
        redirects.extend(parse_qs(urlsplit(url).query)["redirect"])

    save = Mock()
    monkeypatch.setattr(token_store, "HTTPServer", Server)
    monkeypatch.setattr(token_store.webbrowser, "open", open_browser)
    monkeypatch.setattr(token_store.threading, "Timer", lambda _, fn: SimpleNamespace(start=fn, cancel=Mock()))
    monkeypatch.setattr(token_store, "_persist", save)
    token_store.browser_login(log=logs.append)
    save.assert_called_once_with("fixture-canary")
    assert headers["Referrer-Policy"] == "no-referrer" and headers["Cache-Control"] == "no-store"
    assert b"history.replaceState" in writes.getvalue()
    assert b"canary" not in writes.getvalue() and redirects[0] not in str(logs)


def test_config_preserves_invalid_file_and_backs_up_existing(monkeypatch, tmp_path):
    config = tmp_path / "client.json"
    monkeypatch.setattr(setup_user, "_config_path", lambda: config)
    config.write_text("{broken")
    with pytest.raises(ValueError):
        setup_user._write_config(setup_user.FE_BASE)
    assert config.read_text() == "{broken"
    previous = {"mcpServers": {"other": {"command": "demo"}}}
    config.write_text(json.dumps(previous))
    setup_user._write_config(setup_user.FE_BASE)
    assert json.loads(config.with_suffix(".json.docenty.bak").read_text()) == previous
    assert set(json.loads(config.read_text())["mcpServers"]) == {"other", "docenty-bot-admin"}
