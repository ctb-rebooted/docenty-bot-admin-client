"""Bounded image upload to a backend-issued GCS signed PUT URL.

Signing may allocate a task and a failed PUT may leave an object behind. This
operation does not claim ingestion or perform automatic remote-object cleanup.
The current BE signs application/octet-stream; the image MIME is reference
metadata, not the signed transport Content-Type. The backend must support scoped
upload_receipt responses; upgrade older backends before using this operation.
Pass the returned upload_receipt and file_ref to ingest_markdown within 15 minutes.
"""

from __future__ import annotations

import base64
import binascii
from datetime import datetime, timezone
import re
from urllib.parse import urlsplit

import httpx

from core.context import AdminContext
from core.errors import BackendError, ValidationError

MAX_MEDIA_BYTES = 5 * 1024 * 1024
_EXTENSIONS = {
    "image/png": {"png"},
    "image/jpeg": {"jpg", "jpeg"},
    "image/webp": {"webp"},
    "image/gif": {"gif"},
}


def _matches_image_signature(content_type: str, content: bytes) -> bool:
    if content_type == "image/png":
        return content.startswith(b"\x89PNG\r\n\x1a\n")
    if content_type == "image/jpeg":
        return content.startswith(b"\xff\xd8\xff")
    if content_type == "image/gif":
        return content.startswith((b"GIF87a", b"GIF89a"))
    if content_type == "image/webp":
        return (
            len(content) >= 12
            and content.startswith(b"RIFF")
            and content[8:12] == b"WEBP"
        )
    return False


def _decode(file_name: str, content_type: str, content_base64: str) -> bytes:
    try:
        name_size = len(file_name.encode("utf-8")) if isinstance(file_name, str) else 0
    except UnicodeEncodeError:
        raise ValidationError(
            "file_name must contain valid Unicode characters."
        ) from None
    if (
        not isinstance(file_name, str)
        or name_size > 255
        or not re.fullmatch(r"[\w][\w. -]*", file_name)
        or ".." in file_name
        or file_name.endswith((" ", "."))
    ):
        raise ValidationError(
            "file_name must be a simple image filename, without paths or control characters."
        )
    if not isinstance(content_type, str) or content_type not in _EXTENSIONS:
        raise ValidationError(
            "content_type must be image/png, image/jpeg, image/webp, or image/gif."
        )
    if file_name.rsplit(".", 1)[-1].lower() not in _EXTENSIONS[content_type]:
        raise ValidationError("file_name extension must match content_type.")
    if not isinstance(content_base64, str) or not content_base64:
        raise ValidationError(
            "content_base64 must contain nonempty standard base64 data."
        )
    if len(content_base64) > ((MAX_MEDIA_BYTES + 2) // 3) * 4:
        raise ValidationError("Decoded media must be at most 5 MiB.")
    try:
        content = base64.b64decode(content_base64, validate=True)
    except (ValueError, binascii.Error):
        raise ValidationError(
            "content_base64 must contain standard base64 data without a data-URL prefix."
        ) from None
    if not content or len(content) > MAX_MEDIA_BYTES:
        raise ValidationError("Decoded media must be nonempty and at most 5 MiB.")
    if base64.b64encode(content).decode("ascii") != content_base64:
        raise ValidationError(
            "content_base64 must use canonical standard base64 encoding."
        )
    if not _matches_image_signature(content_type, content):
        raise ValidationError("Decoded media signature must match content_type.")
    return content


def _signed_url(response: dict, file_name: str) -> str:
    urls = response.get("genUrls") if isinstance(response, dict) else None
    url = urls.get(file_name) if isinstance(urls, dict) else None
    if (
        not isinstance(url, str)
        or not url
        or any(not 33 <= ord(char) <= 126 for char in url)
        or "\\" in url
    ):
        raise BackendError(
            "Backend did not return a valid signed upload URL for the requested file."
        )
    try:
        parsed = urlsplit(url)
        host = parsed.hostname or ""
        trusted = host == "storage.googleapis.com" or bool(
            re.fullmatch(r"[a-z0-9][a-z0-9.-]*[a-z0-9]\.storage\.googleapis\.com", host)
        )
        if (
            parsed.scheme != "https"
            or not trusted
            or parsed.username is not None
            or parsed.password is not None
            or parsed.port not in (None, 443)
            or parsed.fragment
            or not parsed.path.strip("/")
            or not parsed.query
        ):
            raise ValueError
        if (
            host == "storage.googleapis.com"
            and len(parsed.path.strip("/").split("/")) < 2
        ):
            raise ValueError
    except ValueError:
        raise BackendError(
            "Backend upload URL must be a signed HTTPS Google Cloud Storage object URL."
        ) from None
    return url


async def upload_media_content(
    ctx: AdminContext,
    bot_uid: str,
    file_name: str,
    content_type: str,
    content_base64: str,
) -> dict:
    """Upload up to 5 MiB of caller-supplied image bytes; return reference metadata.

    Never reads local paths, follows redirects, forwards FE credentials, or returns
    the signed URL. Call ingest_markdown separately to attach the uploaded image.
    """
    content = _decode(file_name, content_type, content_base64)
    await ctx.resolve_actor()
    authorization = await ctx.backend.assert_admin(ctx.actor_email, bot_uid)

    def audit(success: bool) -> None:
        ctx.audit_sink(
            ts=datetime.now(timezone.utc).isoformat(),
            action="upload_media_content",
            actor_email=ctx.actor_email,
            bot_uid=bot_uid,
            role=authorization.get("role"),
            files=1,
            size_bytes=len(content),
            success=success,
        )

    try:
        signed = await ctx.backend.upload_media(bot_uid, {"file_names": [file_name]})
        url = _signed_url(signed, file_name)
        receipt = signed.get("upload_receipt")
        if not isinstance(receipt, str) or not re.fullmatch(
            r"[A-Za-z0-9_-]{1,8100}\.[A-Za-z0-9_-]{43}", receipt
        ):
            raise BackendError("Backend must supply an attachment upload receipt.")
        metadata = {}
        for key in ("acntUid", "wsUid", "taskUid", "basePath", "upload_receipt"):
            value = signed.get(key)
            if value is None:
                continue
            if (
                not isinstance(value, str)
                or any(char in value for char in ("?", "#", "\r", "\n"))
                or "://" in value
            ):
                raise BackendError(
                    "Backend returned invalid upload reference metadata."
                )
            metadata[key] = value
        async with httpx.AsyncClient(
            timeout=60.0, follow_redirects=False, trust_env=False
        ) as client:
            response = await client.put(
                url,
                content=content,
                headers={"Content-Type": "application/octet-stream"},
            )
        if not 200 <= response.status_code < 300:
            raise BackendError(
                "Storage upload failed; the object may require cleanup before retrying."
            )
    except (BackendError, httpx.HTTPError):
        audit(False)
        raise BackendError(
            "Media upload failed; any allocated task or partial object may require cleanup."
        ) from None
    audit(True)
    return {
        "uploaded": True,
        "file_name": file_name,
        "content_type": content_type,
        "size_bytes": len(content),
        "file_ref": {"fileName": file_name, "fileType": content_type},
        **metadata,
    }
